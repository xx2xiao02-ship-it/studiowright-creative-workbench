"""Real console DB, fake Flow responses. These tests cannot submit external work."""
import gc
import json
import sqlite3
import time
import unittest
import uuid
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from test_flow_regressions import fixture_directory, Conflict, RealPool
from test_flow_video_pipeline import flow_modules


class LateResult(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        runtime = self.enterContext(flow_modules())
        import result_recovery as recovery
        self.recovery = recovery
        self.root = self.enterContext(fixture_directory())
        self.addCleanup(gc.collect)
        adapter = SimpleNamespace(discover=lambda: ['a', 'b'], source_jobs=lambda _: [],
                                  source_jobs_for_task=lambda *_: self.linked,
                                  run=AsyncMock(side_effect=TimeoutError('lost reply')))
        self.console = runtime.Console(self.root, adapter, test=True)
        self.store = self.console.store
        self.projects = {p: str(uuid.uuid4()) for p in ('a', 'b')}
        for name, project in self.projects.items():
            self.store.update_account(name, name + '@example.test', 'verified')
            self.store.project(name, project, 'FLOW+' + name)
        self.enterContext(patch('task_coordinator.Coordinator', return_value=Mock(events=lambda _: [])))

    async def submit_once(self, kind='image', switch=False, **changes):
        p = dict(prompt='rain', count=1)
        task = self.store.create_task('a', self.projects['a'], kind, p, str(uuid.uuid4()), auto_retry=True)
        self.ident = task['id']
        task = self.store.claim(set())
        if switch:
            self.store.finish(self.ident, {}, 'no credits', 'transient_before_submit')
            self.assertTrue(self.store.enqueue_switch(self.ident, 'b', self.projects['b'], p, 1))
            task = self.store.claim(set())
        self.profile = task['profile']
        self.account = self.store.account(task['profile'])
        self.mid = str(uuid.uuid4())
        now = time.time()
        raw = dict(stage='submitting', before_media_ids=[], submit_checkpoint_at=now,
                   retry_evidence='not_safe_to_repeat')
        raw.update(changes)
        self.linked = [dict(id='job1', kind=kind, project_id=task['project'], profile=task['profile'],
                            params=json.dumps(dict(p, origin_console_task=self.ident, origin_console_attempt=int(switch))),
                            result=json.dumps(raw), started=task['started'], finished=now, status='failed')]
        await self.console.execute(task)
        (self.root / 'data').mkdir(exist_ok=True)
        self.db = self.enterContext(closing(sqlite3.connect(self.root / 'data/studiowright.db')))
        self.db.execute('CREATE TABLE jobs(id,profile,project_id,kind,status,params,result,finished)')

    def due(self):
        with patch.object(self.recovery.time, 'time', return_value=time.time() + 2000):
            return self.recovery.next_candidates(self.store)

    def public(self):
        return self.console.public_task(self.store.task(self.ident))

    async def test_late_image_original_task_download_and_no_second_submission(self):
        await self.submit_once()
        self.assertEqual(self.public()['status'], 'running')
        self.assertTrue(self.public()['lookup_pending'])
        self.assertFalse(self.recovery.next_candidates(self.store))
        self.store.recover()
        row, = self.due()
        item = SimpleNamespace(media_id=self.mid, url=None, workflow_id='wf', width=384, height=216)
        flow = SimpleNamespace(recover_project_images=AsyncMock(return_value=[item]), project_id=row['project'])

        async def download(flow, items, folder, stem, suffix):
            self.assertEqual(items, [(self.mid, None, 'wf')])
            target = folder / (stem + '.webp')
            from PIL import Image
            Image.new('RGB', (384,216)).save(target,'WEBP')
            return [str(target)]

        self.console.adapter.Studio = lambda _: SimpleNamespace(_download_all=download)
        async def read(console, task, account, raw):
            return await self.recovery.download_original(console, task, flow, raw)

        with patch.object(self.recovery, 'read_project', read):
            self.assertTrue(await self.recovery.check_candidate(self.console, row, self.account))
        result = self.public()
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(result['downloads'][0]['url'], '/api/tasks/' + self.ident + '/files/0')
        self.assertEqual(result['result']['media_ids'], [self.mid])
        self.assertEqual(result['result']['image_dimensions'], [[384,216]])
        self.assertEqual(result['result']['original_error'], 'lost reply')
        self.assertFalse(self.recovery.finish_lookup(self.store, row, self.account, reason='late worker'))
        self.assertFalse(self.due())
        self.console.adapter.run.assert_awaited_once()
        flow.recover_project_images.assert_awaited_once()

    async def test_held_2k_image_refuses_a_thumbnail_and_keeps_the_account_held(self):
        from PIL import Image
        await self.submit_once()
        row, = self.due()
        task = self.store.decode(dict(row))
        task['params']['resolution'] = '2K'
        raw = self.recovery.original_receipt(self.console, task, self.account)
        item = SimpleNamespace(media_id=self.mid, url=None, workflow_id='wf', width=2496, height=1664)
        flow = SimpleNamespace(recover_project_images=AsyncMock(return_value=[item]), project_id=row['project'])

        async def download(flow, items, folder, stem, suffix):
            target = folder / (stem + '.png')
            Image.new('RGB', (512,341)).save(target)
            return [str(target)]

        self.console.adapter.Studio = lambda _: SimpleNamespace(_download_all=download)
        for size in [(2496,1664),(512,341),(None,None)]:
            item.width, item.height = size
            with self.assertRaisesRegex(ValueError, 'original_image_size_mismatch'):
                await self.recovery.download_original(self.console,task,flow,raw)
        self.assertEqual(self.store.task(self.ident)['status'], 'failed')
        self.console.adapter.run.assert_awaited_once()

    async def test_targeted_recovery_requires_prior_verified_media_and_an_exhausted_marker(self):
        await self.submit_once()
        self.assertFalse(self.recovery.held_image_candidate(self.store, self.ident))
        for _ in self.recovery.DELAYS:
            row, = self.due()
            self.recovery.finish_lookup(self.store, row, self.account, reason='FlowError')
        row, = self.recovery.held_image_candidate(self.store, self.ident)
        self.assertFalse(self.recovery.held_image_candidate(self.store, 'f'*16))
        with patch.object(self.recovery, 'read_project', AsyncMock()) as read:
            with self.assertRaisesRegex(ValueError, 'missing_verified_media_ids'):
                await self.recovery.check_candidate(self.console,row,self.account,require_ids=True)
            read.assert_not_awaited()
        self.assertEqual(self.public()['status'],'interrupted')
        self.console.adapter.run.assert_awaited_once()

    async def test_expired_lookup_releases_only_the_verified_original_window_once(self):
        from test_flow_video_pipeline import load_file, CONSOLE
        mid = str(uuid.uuid4())
        await self.submit_once(stage='submitted', verified_media_ids=[mid], media_ids=[mid])
        for _ in self.recovery.DELAYS:
            row, = self.due()
            self.recovery.finish_lookup(self.store, row, self.account, reason='FlowError')
        coordinator = load_file('held_image_coordinator', CONSOLE/'task_coordinator.py').Coordinator(self.root/'windows')
        coordinator.begin(self.profile, self.ident)
        coordinator.progress(self.profile,self.ident,'submitted')
        coordinator.finish(self.profile,self.ident,False)
        status = [{'risk_paused':False,'generation_state':'not_cooling_down'}]
        read = AsyncMock(side_effect=[ValueError('original_image_size_mismatch'),
                                      {'files':['original.jpg'],'media_ids':[mid]}])
        with patch('account_pacing.account_status',return_value=status), \
             patch('task_coordinator.Coordinator',return_value=coordinator), \
             patch('studiowright.paths.locks_dir',return_value=self.root), \
             patch.object(self.recovery,'read_project',read):
            await self.recovery.tick(self.console)
            read.assert_not_awaited()
            with self.assertRaisesRegex(ValueError,'original_image_size_mismatch'):
                await self.recovery.tick(self.console,held_image_id=self.ident)
            self.assertEqual(coordinator.window(self.profile)['state'],'result_unknown')
            self.assertEqual(self.public()['status'],'interrupted')
            self.assertTrue(await self.recovery.tick(self.console,held_image_id=self.ident))
            self.assertEqual(coordinator.window(self.profile)['state'],'idle')
            self.assertEqual(self.store.task(self.ident)['status'],'succeeded')
            self.assertFalse(await self.recovery.tick(self.console,held_image_id=self.ident))
            self.assertEqual(read.await_count,2)
            self.console.adapter.run.assert_awaited_once()

    async def test_late_video_updates_only_latest_switched_attempt(self):
        await self.submit_once('video', switch=True)
        row, = self.due()
        self.assertEqual(row['attempt_ordinal'], 1)
        self.assertEqual(self.public()['status'], 'running')
        path = self.root / 'output' / self.ident / 'clip.mp4'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'\0\0\0\0ftypisom sample')
        delivery = dict(files=[str(path)], media_ids=[self.mid])
        with patch.object(self.recovery, 'read_project', AsyncMock(return_value=delivery)):
            self.assertTrue(await self.recovery.check_candidate(self.console, row, self.account))
        result = self.public()
        self.assertEqual(result['status'], 'succeeded')
        self.assertEqual(result['effective_profile'], 'b')
        self.assertEqual(self.store.task(self.ident)['error'], 'no credits')
        self.assertEqual(result['retry']['state'], 'succeeded')
        self.assertEqual(len(result['retry']['attempts']), 2)
        self.assertFalse(self.due())

    def test_actual_console_studio_keeps_checkpoint_and_verified_ids(self):
        from browser_rendering import RenderingStudio
        from studiowright.flow.page import FlowPage
        studio = RenderingStudio.__new__(RenderingStudio)
        studio._coordinator = Mock()
        studio.profile, studio._task_id = 'a', 'fixture'
        job = {'result': '{}'}
        studio.store = SimpleNamespace(job=lambda _: job, update_job=lambda _, result: job.update(result=json.dumps(result)))
        page = FlowPage(Mock(), self.projects['a'])
        page.before_media_ids = {'before'}
        studio._progress('job', 'preparing', [])
        studio._progress('job', 'submitting', [], flow=page)
        info = studio._progress('job', 'generated', ['new'])
        self.assertEqual(info['verified_media_ids'], ['new'])
        self.assertEqual(info['before_media_ids'], ['before'])
        self.assertGreater(info['submit_checkpoint_at'], 0)
        self.assertEqual(studio._coordinator.progress.call_count, 3)

    async def test_explicit_refusal_cannot_start_lookup(self):
        await self.submit_once(generation_refused=True)
        self.assertFalse(self.due())
        self.assertNotEqual(self.public()['status'], 'running')

    async def test_lost_baseline_is_not_an_empty_project(self):
        await self.submit_once(before_media_ids=None)
        self.assertFalse(self.due())
        self.assertEqual(self.public()['status'], 'interrupted')

    async def test_incomplete_list_requires_independent_proof_in_original_tab(self):
        await self.submit_once(before_media_ids=None, visible_before_media_ids=['old'])
        row, = self.due()
        self.assertTrue(self.public()['lookup_pending'])
        task = self.store.decode(dict(row))
        raw = self.recovery.original_receipt(self.console, task, self.account)
        flow = SimpleNamespace(project_id=task['project'], recover_project_images=AsyncMock())
        with self.assertRaisesRegex(ValueError, 'missing_new_image_evidence'):
            await self.recovery.download_original(self.console, task, flow, raw)
        flow.recover_project_images.assert_not_awaited()
        for mid in ['old', 'unrelated']:
            flow.recover_project_images.return_value = [SimpleNamespace(media_id=mid)]
            with self.assertRaisesRegex(ValueError, 'media_identity'):
                await self.recovery.download_original(self.console, task, flow, raw, observed={self.mid})
        self.assertEqual(self.store.task(self.ident)['status'], 'failed')
        self.console.adapter.run.assert_awaited_once()

    async def test_same_prompt_collision_must_not_open_browser_and_checks_are_bounded(self):
        await self.submit_once()
        self.db.execute('INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?)', (
            'job2', 'a', self.projects['a'], 'image', 'failed', '{"prompt":"rain"}',
            '{"submit_checkpoint_at":1}', time.time()))
        self.db.commit()
        with patch.object(self.recovery, 'read_project', AsyncMock()) as read:
            for _ in self.recovery.DELAYS:
                row, = self.due()
                self.assertFalse(await self.recovery.check_candidate(self.console, row, self.account))
            read.assert_not_awaited()
        self.assertFalse(self.due())
        self.assertEqual(self.public()['status'], 'interrupted')
        self.console.adapter.run.assert_awaited_once()

    async def test_changed_owner_and_changed_receipt_cannot_publish(self):
        await self.submit_once()
        row, = self.due()
        self.linked[0]['id'] = 'different'
        with patch.object(self.recovery, 'read_project', AsyncMock()) as read:
            self.assertFalse(await self.recovery.check_candidate(self.console, row, self.account))
            read.assert_not_awaited()
        row, = self.due()
        self.store.update_account('a', 'someone@example.test', 'verified')
        self.assertFalse(self.recovery.finish_lookup(self.store, row, self.account, delivery={'files': ['x']}))


class FlowScheduling(unittest.TestCase):
    def test_cap_account_priority_named_project_and_replay_after_model_removal(self):
        directory = self.enterContext(fixture_directory())
        pool = RealPool(directory / 'state', directory, browser_inventory=lambda: None)
        self.addCleanup(pool.close)
        accounts = [dict(profile=p, email=p+'@example.org', flow_login='verified', flow_health='ready',
                         flow_balance_fresh=True, flow_balance=v, flow_risk_known=True,
                         flow_risk_paused=False, flow_pacing_known=True, flow_cooling=False)
                    for p, v in [('a', 1), ('b', 30), ('c', 40)]]
        projects = [dict(key=p+title, title=title, source_profile=p, source_id=str(uuid.uuid4()))
                    for p in 'abc' for title in ['other', 'FLOW+'+p]]
        tasks = [dict(video_price=20, video_options=['omni-flash-2','frames','720p',8,'16:9',1],
                      status='succeeded', finished=time.time(), source_profile='c')]
        snapshot = dict(flow_state=dict(available=True), real_accounts=dict(available=True, items=accounts),
                        tasks=tasks, projects=projects, flow_models=dict(video=[dict(id='omni-flash-2')]))
        data = dict(kind='video', confirm=True, params=dict(prompt='rain', model='omni-flash-2',
                    aspect='16:9', count=1, resolution='720p', duration=8, max_credits=23))
        send = Mock(side_effect=lambda body: dict(id='video1', profile=body['profile'],
                                                 project=body['project'], kind='video'))
        for bad in [-1, True, 10001, 3.5]:
            with self.assertRaises(ValueError):
                pool.submit_flow(dict(data, params=dict(data['params'], max_credits=bad)), str(uuid.uuid4()), snapshot, send)
        rid = str(uuid.uuid4())
        first, fresh = pool.submit_flow(data, rid, snapshot, send)
        self.assertTrue(fresh)
        body = send.call_args.args[0]
        self.assertEqual(body['profile'], 'b')
        self.assertEqual(body['project'], projects[3]['source_id'])
        self.assertEqual(body['params']['max_credits'], 23)
        replay, created = pool.submit_flow(data, rid, {}, send)
        self.assertFalse(created)
        self.assertEqual(replay['task_id'], first['task_id'])
        with self.assertRaises(Conflict):
            pool.submit_flow(dict(data, params=dict(data['params'], max_credits=25)), rid, {}, send)
        send.assert_called_once()
