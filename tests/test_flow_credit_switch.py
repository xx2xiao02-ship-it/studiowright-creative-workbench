"""Exercise packaged Flow quote, receipt and account selection without a browser."""
import gc
import json
import time
import unittest
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from test_flow_regressions import fixture_directory
from test_flow_video_pipeline import flow_modules


class FlowCreditSwitch(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.runtime = self.enterContext(flow_modules())
        from adapter import RealAdapter
        from studiowright.flow.page import FLOW_ROOT

        root = self.enterContext(fixture_directory())
        self.addCleanup(gc.collect)
        self.profiles = ['primary', 'backup']
        self.projects = {p: str(uuid.uuid4()) for p in self.profiles}
        self.receipts, self.calls = [], []
        self.price = 12
        self.failure = None

        def studio(profile):
            instance = MagicMock()
            page = SimpleNamespace(url=FLOW_ROOT, profile=profile)
            instance.session.page_for = AsyncMock(return_value=page)

            async def video(request, **kwargs):
                self.calls.append((profile, request.dry_run, request.max_credits))
                if request.dry_run:
                    return {'credits': self.price, 'submitted': False}
                if self.failure:
                    raise self.failure
                return {'files': ['generated.mp4']}

            instance.video = video
            return instance

        adapter = RealAdapter.__new__(RealAdapter)
        adapter.root, adapter.Studio = root, studio
        adapter.discover = lambda: self.profiles
        adapter._browser = lambda *_: None
        adapter.source_jobs = lambda *_: []
        adapter.source_jobs_for_task = lambda *_: self.receipts
        self.console = self.runtime.Console(root, adapter, test=True)
        self.store = self.console.store
        for profile in self.profiles:
            self.store.update_account(profile, profile + '@example.test', 'verified')
            self.store.project(profile, self.projects[profile], 'FLOW+' + profile)
            self.console.insights.record(profile, 100)
        accounts = [dict(profile=p, state='verified', generation_state='not_cooling_down',
                         risk_paused=False) for p in self.profiles]
        self.enterContext(patch.object(self.runtime, 'account_status', return_value=accounts))
        self.enterContext(patch('task_coordinator.Coordinator', return_value=SimpleNamespace(events=lambda _: [])))
        self.enterContext(patch('browser_rendering.generation_lease', return_value=nullcontext()))
        self.enterContext(patch('page_activity_guard.stop_on_page_warning', AsyncMock()))
        self.enterContext(patch('login_readiness.read_when_ready', AsyncMock(
            side_effect=lambda page, _: dict(signed_in=True, emails=[page.profile + '@example.test']))))

    async def execute(self, cap=12, *, auto_retry=True):
        params = dict(prompt='rain', model='omni-flash-2', duration=8, count=1,
                      resolution='720p', aspect='16:9', max_credits=cap)
        task = self.store.create_task('primary', self.projects['primary'], 'video', params,
                                      str(uuid.uuid4()), auto_retry=auto_retry)
        await self.console.execute(self.store.claim(set()))
        return self.store.task(task['id'])

    async def test_waits_for_enough_credits_and_submits_once_with_original_cap(self):
        self.console.insights.record('primary', 0)
        self.console.insights.record('backup', 11)
        task = await self.execute(cap=20)
        root = task['id']
        self.assertEqual(self.store.retry_detail(root)['state'], 'pending_switch', task)
        self.assertEqual(task['result']['required_credits'], 12)
        self.assertEqual(task['result']['submission']['status'], 'not_submitted')
        self.console.schedule_pending_switches()
        self.assertIsNone(self.store.claim(set()))
        self.console.insights.record('backup', 12)
        self.console.schedule_pending_switches()
        attempt = self.store.claim(set())
        self.assertEqual((attempt['id'], attempt['profile'], attempt['attempt_ordinal']), (root, 'backup', 1))
        await self.console.execute(attempt)
        self.assertEqual(self.store.retry_detail(root)['state'], 'succeeded')
        self.assertEqual(self.calls, [('primary', True, None), ('backup', True, None), ('backup', False, 20)])

    async def test_unknown_or_over_cap_cannot_switch_even_if_balance_is_low(self):
        self.console.insights.record('primary', 0)
        for quote, cap in [(None, 10000), (True, 1), (-1, 10), ('12', 12), (12, 11), (1, 0)]:
            with self.subTest(quote=quote, cap=cap):
                self.price = quote
                task = await self.execute(cap)
                self.assertEqual(self.store.retry_detail(task['id'])['state'], 'manual_failed', task)
                self.assertEqual(task['result']['submission']['status'], 'not_submitted')
                self.console.schedule_pending_switches()
                self.assertIsNone(self.store.claim(set()))
        self.assertEqual(self.calls, [('primary', True, None)] * 6)

    async def test_stale_future_and_uncertain_balance_do_not_trigger_switch(self):
        for delta, transient in [(-901, False), (100, False), (0, True)]:
            with self.subTest(delta=delta, transient=transient):
                self.console.insights.record('primary', 0, now=time.time() + delta)
                if transient:
                    self.console.insights.record('primary', error='unreadable', transient=True)
                task = await self.execute()
                self.assertEqual(task['status'], 'succeeded', task)
                self.assertEqual(self.calls[-1], ('primary', False, 12))

    async def test_user_disabled_retry_is_respected(self):
        self.console.insights.record('primary', 1)
        task = await self.execute(auto_retry=False)
        self.assertEqual(self.store.retry_detail(task['id'])['state'], 'manual_failed')
        self.assertEqual(self.calls, [('primary', True, None)])

    async def test_only_a_single_matching_unsubmitted_receipt_allows_switch(self):
        self.failure = RuntimeError('flow_insufficient_credits')
        for extra in [dict(stage='submitting'), dict(submit_checkpoint_at=0), dict(media_ids=['id']),
                      dict(verified_media_ids=['id']), dict(files=['out']), dict(provider_rejection={'code': 7}),
                      'wrong_project', 'multiple', 'missing', {}]:
            with self.subTest(extra=extra):
                raw = dict(retry_evidence='insufficient_credits_before_submit', stage='preparing')
                if isinstance(extra, dict):
                    raw.update(extra)
                record = dict(id='receipt', status='failed', kind='video', profile='primary',
                              project_id='other' if extra == 'wrong_project' else self.projects['primary'],
                              result=json.dumps(raw))
                self.receipts = [] if extra == 'missing' else [record] * (2 if extra == 'multiple' else 1)
                task = await self.execute()
                self.assertEqual(self.store.retry_detail(task['id'])['state'],
                                 'needs_review' if extra else 'pending_switch', task)
                if not extra:
                    self.assertEqual(task['result']['required_credits'], 12)
                    self.assertEqual(task['result']['submission']['status'], 'not_submitted')
                else:
                    self.assertNotIn('submission', task['result'])
