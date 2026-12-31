"""Exercise the real Flow store and dispatch loop with no network or paid requests."""
import asyncio
import json
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from test_flow_regressions import fixture_directory
from test_flow_video_pipeline import flow_modules


ERROR = 'Page.reload: net::ERR_CONNECTION_CLOSED\nCall log:\n  - waiting for navigation until "domcontentloaded"\n'


class NetworkRecovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.runtime = self.enterContext(flow_modules())
        import flow_network
        self.net = flow_network
        root = self.enterContext(fixture_directory())
        self.adapter = MagicMock()
        self.adapter.discover.return_value = ['one', 'two']
        self.adapter.source_jobs.return_value = []
        self.adapter.run = AsyncMock(side_effect=RuntimeError(ERROR))
        self.console = self.runtime.Console(root, self.adapter, test=True)
        self.store = self.console.store
        self.projects = {p: str(uuid.uuid4()) for p in ['one', 'two']}
        for p, project in self.projects.items():
            self.store.update_account(p, p + '@example.test', 'verified')
            self.store.project(p, project, 'FLOW+' + p)
            self.console.insights.record(p, 100)
        status = [dict(profile=p, state='verified', risk_paused=False,
                       generation_state='not_cooling_down') for p in self.projects]
        self.enterContext(patch.object(self.runtime, 'account_status', return_value=status))
        coordinator = SimpleNamespace(events=lambda _: [], status=lambda: {'windows': []})
        self.enterContext(patch('task_coordinator.Coordinator', return_value=coordinator))
        self.task = self.create()
        self.ident = self.task['id']
        self.raw = dict(stage='preparing', media_ids=[], retry_evidence='not_safe_to_repeat')
        self.source = dict(id='source', kind='image', profile='one', project_id=self.projects['one'],
                           status='failed', error='Error: ' + ERROR, result=json.dumps(self.raw),
                           params=json.dumps(dict(self.task['params'], origin_console_task=self.ident,
                                                  origin_console_attempt=0)))
        self.adapter.source_jobs_for_task.return_value = [self.source]

    def create(self, auto=True):
        return self.store.create_task('one', self.projects['one'], 'image', dict(count=1, prompt='test'),
                                      str(uuid.uuid4()), auto_retry=auto)

    def historical(self):
        self.store.claim(set())
        recorded = dict(job_id='source', project_id=self.task['project'], stage='preparing',
                        media_ids=[], files=[], status='failed')
        result = dict(source_jobs=[recorded], self_recovery=[dict(action='fixed_window_reused')])
        self.store.finish(self.ident, result, ERROR)
        self.assertEqual(self.store.retry_detail(self.ident)['state'], 'needs_review')

    async def test_exact_navigation_receipt_one_public_id_one_backup(self):
        await self.console.execute(self.store.claim(set()))
        self.assertEqual(self.store.retry_detail(self.ident)['state'], 'pending_switch')
        self.assertEqual(self.store.task(self.ident)['result']['submission']['status'], 'not_submitted')
        self.console.schedule_pending_switches()
        self.console.schedule_pending_switches()
        switch = self.store.claim(set())
        self.assertEqual((switch['id'], switch['profile'], switch['project'], switch['attempt_ordinal']),
                         (self.ident, 'two', self.projects['two'], 1))
        self.assertIsNone(self.store.claim(set()))
        self.adapter.run.side_effect = None
        self.adapter.run.return_value = {'files': ['one.png']}
        await self.console.execute(switch)
        view = self.console.public_task(self.store.task(self.ident))
        self.assertEqual((view['id'], view['status'], view['effective_profile']), (self.ident, 'succeeded', 'two'))
        self.assertEqual(len(view['retry']['attempts']), 2)
        self.assertEqual(len(self.store.tasks()), 1)
        self.assertEqual(self.adapter.run.await_count, 2)
        self.assertFalse(self.console.resume_failed_navigation(self.ident))

    async def test_historical_race_restart_and_late_evidence_stop_before_adapter(self):
        self.historical()
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(self.console.resume_failed_navigation, [self.ident, self.ident]))
        self.assertEqual(sum(results), 1)
        self.store.recover()
        self.console.schedule_pending_switches()
        self.store.recover()
        self.source['result'] = json.dumps(dict(self.raw, submit_checkpoint_at=time.time()))
        await self.console.execute(self.store.claim(set()))
        self.adapter.run.assert_not_called()
        self.assertEqual(self.store.retry_detail(self.ident)['state'], 'needs_review')
        self.assertFalse(self.console.resume_failed_navigation(self.ident))

    async def test_refuse_ambiguous_source_or_non_network_failures(self):
        self.historical()
        resume = self.console.resume_failed_navigation
        for delta in (dict(stage='submitted'), dict(stage='submitting'), dict(stage='generated'),
                      dict(submit_checkpoint_at=0), dict(files=['f']), dict(media_ids=['m']),
                      dict(verified_media_ids=['m']), dict(provider_rejection={'code': 7}),
                      dict(before_media_ids=[]), dict(retry_evidence='provider_rejected_unusual')):
            with self.subTest(delta=delta):
                self.source['result'] = json.dumps(dict(self.raw, **delta))
                self.assertFalse(resume(self.ident))
        self.source['result'] = json.dumps(self.raw)
        for delta in (dict(profile='two'), dict(project_id='other'), dict(status='running'),
                      dict(error='Error: Page.reload: net::ERR_CERT_DATE_INVALID'), dict(kind='video'),
                      dict(error='OtherError: ignored\nError: ' + ERROR),
                      dict(params=json.dumps(dict(json.loads(self.source['params']), origin_console_attempt=1)))):
            with self.subTest(delta=delta), patch.dict(self.source, delta):
                self.assertFalse(resume(self.ident))
        for rows in ([], [self.source, self.source]):
            self.adapter.source_jobs_for_task.return_value = rows
            self.assertFalse(resume(self.ident))
        self.assertEqual(self.store.retry_detail(self.ident)['state'], 'needs_review')

    async def test_preparing_crash_vs_after_send_and_multiple_receipts(self):
        self.source['error'] = 'TargetClosedError: Page.evaluate: Target page, context or browser has been closed'
        self.assertEqual(self.net.preparation_fault(self.task, self.source, self.raw), 'browser')
        self.assertIsNone(self.net.preparation_fault(self.task, self.source, dict(self.raw, stage='submitted')))
        self.adapter.source_jobs_for_task.return_value = [self.source, self.source]
        await self.console.execute(self.store.claim(set()))
        self.assertEqual(self.store.retry_detail(self.ident)['state'], 'needs_review')

    async def test_manual_or_running_never_transferred_by_queue_guard(self):
        manual = self.create(auto=False)
        self.console.network.failed('one')
        self.console.schedule_pending_switches()
        self.assertEqual(len(self.store.retry_detail(self.ident)['attempts']), 2)
        self.assertEqual(self.store.retry_detail(manual['id'])['state'], 'active')
        self.assertEqual(self.store.claim({'two'})['id'], manual['id'])
        running = self.create()
        self.store.claim({'two'})
        self.console.schedule_pending_switches()
        self.assertEqual(self.store.task(running['id'])['status'], 'running')
        self.store.recover()
        self.assertEqual(self.store.retry_detail(running['id'])['state'], 'interrupted')

    async def test_outage_consumes_no_switch_then_healthy_route_only(self):
        self.historical()
        self.assertTrue(self.console.resume_failed_navigation(self.ident))
        self.console.test = False
        net = self.console.network
        self.enterContext(patch.object(net, 'ports', return_value={'one': 3101, 'two': 3102}))
        self.enterContext(patch.object(self.console, 'dispatch_preflight', side_effect=lambda ps: {p: [] for p in ps}))
        with patch.object(self.net, 'probe', return_value=False) as probe:
            self.console.schedule_pending_switches()
            self.console.schedule_pending_switches()
            await asyncio.gather(*net.pending.values())
            self.console.schedule_pending_switches()
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(net.held(), {'one', 'two'})
            self.assertIsNone(self.store.claim(set()))
            self.assertEqual(len(self.store.retry_detail(self.ident)['attempts']), 1)
        net.cache['two'] = (3102, 1, 0)
        with patch.object(self.net, 'probe', side_effect=lambda p: p == 3102):
            self.console.schedule_pending_switches()
            await asyncio.gather(*net.pending.values())
            self.console.schedule_pending_switches()
        self.assertEqual(net.held(), {'one'})
        self.store.execute('UPDATE flow_retry_executions SET created=created-950 WHERE root_id=?', (self.ident,))
        self.store.recover()
        net.cache.clear()
        with patch.object(self.net, 'probe', return_value=True):
            self.console.schedule_pending_switches()
            await asyncio.gather(*net.pending.values())
            self.console.schedule_pending_switches()
        switch = self.store.claim(set())
        self.assertEqual((switch['profile'], switch['id']), ('two', self.ident))
        self.assertFalse(self.console.resume_failed_navigation(self.ident))

    async def test_original_can_recover_when_an_online_backup_has_no_credit(self):
        self.console.network.failed('one')
        self.console.insights.record('two', 0)
        self.console.schedule_pending_switches()
        self.assertEqual(len(self.store.retry_detail(self.ident)['attempts']), 1)
        self.console.network.cache.clear()
        self.console.schedule_pending_switches()
        self.assertEqual(self.store.claim(set())['profile'], 'one')

    async def test_no_source_failure_blocks_backup_when_late_receipt_appears(self):
        self.adapter.run.side_effect = self.runtime.PreSubmissionTransient('browser not ready')
        self.adapter.source_jobs_for_task.return_value = []
        await self.console.execute(self.store.claim(set()))
        self.console.schedule_pending_switches()
        self.adapter.source_jobs_for_task.return_value = [dict(self.source, status='succeeded')]
        await self.console.execute(self.store.claim(set()))
        self.assertEqual(self.adapter.run.await_count, 1)
        self.assertEqual(self.store.retry_detail(self.ident)['state'], 'needs_review')

    async def test_no_replay_after_unknown_window_event(self):
        self.historical()
        task = self.store.task(self.ident)
        task['result']['self_recovery'].append(dict(action='window_retained', detail='{"state":"result_unknown"}'))
        self.store.execute("UPDATE tasks SET result=? WHERE id=?", (json.dumps(task['result']), self.ident))
        self.assertFalse(self.console.resume_failed_navigation(self.ident))

    async def test_route_change_invalidates_cached_health_and_get_cannot_follow_redirects(self):
        network = self.console.network
        network.cache['one'] = (3101, 0, time.monotonic()+100)
        with patch.object(network, 'ports', return_value={'one': 3102}), \
                patch.object(self.net.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout='403')) as run:
            self.assertFalse(network.ready({'one', 'missing'}))
            await asyncio.gather(*network.pending.values())
            self.assertTrue(network.unavailable('one'))
            args = run.call_args.args[0]
            self.assertIn('127.0.0.1:3102', args)
            self.assertEqual(args[-1], 'https://flow.google.com/')
            self.assertNotIn('--location', args)
            self.assertNotIn('--data', args)

    async def test_loader_bound_recovery_refuses_changed_tab_or_offline_route(self):
        import flow_readiness_recovery as recovery
        project = 'https://flow.google.com/project/' + self.projects['one']
        current = dict(profile='one', page_target='target', chrome_window=1, account_key='a')
        old = dict(current, project_url=project, binding_state='unconfirmed')
        frame = dict(id='target', url='chrome-error://chromewebdata/', loaderId='loader', unreachableUrl=project)
        account = {'profile': 'one'}
        actions, ws = [], object()
        command = self.enterContext(patch.object(recovery, 'command', AsyncMock()))
        self.enterContext(patch.object(recovery, 'evaluate', AsyncMock(return_value='ERR_CONNECTION_CLOSED')))
        self.enterContext(patch('flow_proxy_guard.mapped_ports', return_value={'one': 3101}))
        self.enterContext(patch.object(recovery, 'guard_live', return_value=({self.projects['one']}, set())))
        self.enterContext(patch.object(recovery, 'candidate', AsyncMock(return_value=(dict(current), {'url':project}, ''))))
        self.enterContext(patch.object(recovery.TaskWindowRegistry, 'get', return_value=old))
        probe = self.enterContext(patch.object(self.net, 'probe', return_value=False))
        reload_page = recovery.reload_network_error
        self.assertFalse(await reload_page(ws, account, current, old, project, frame, actions))
        self.assertEqual(actions, ['wait_network'])
        command.assert_not_called()
        probe.return_value = True
        for key in current:
            self.assertFalse(await reload_page(ws, account, current, dict(old, **{key: 'other'}), project, frame, []))
        command.side_effect = [dict(windowId=1), dict(frameTree=dict(frame=dict(frame, loaderId='changed')))]
        self.assertFalse(await reload_page(ws, account, current, old, project, frame, []))
        command.side_effect = [dict(windowId=1), dict(frameTree=dict(frame=frame)), {}]
        self.assertTrue(await reload_page(ws, account, current, old, project, frame, []))
        command.assert_awaited_with(ws, 'Page.reload', {'loaderId': 'loader'})
