"""Exercise the packaged API implementation without a provider connection."""
import asyncio
import gc
import sys
import shutil
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from importlib.util import module_from_spec, spec_from_file_location
import json
import threading
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

SNAPSHOT = Path(__file__).resolve().parents[1] / 'packaging/ubuntu/snapshot'
sys.path[:0] = [str(SNAPSHOT / 'workbench'), str(SNAPSHOT / 'flow/console')]
from console_store import Store
from live_pool import Conflict, RealPool
from foreground_input import (
    FLOW_PREFIX_CHARACTERS, FLOW_PROMPT_TEXT,
    InputNotSubmitted, Target, paste_and_submit_reserved,
)


@contextmanager
def fixture_directory():
    parent = Path(__file__).resolve().parent
    root = parent / ('.fixture-' + uuid.uuid4().hex)
    root.mkdir()
    try:
        yield root
    finally:
        assert root.resolve().parent == parent and root.name.startswith('.fixture-')
        shutil.rmtree(root)


class FlowPromptVerification(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.prompt = '第一行\n第二行\n\n第四行'
        self.editor = ''
        self.actions = []
        self.driver = SimpleNamespace(
            composer_text=AsyncMock(side_effect=lambda *_: self.editor),
            activate_and_confirm=AsyncMock(return_value=True),
            composer_ready_cdp=AsyncMock(return_value=True), confirm_focus=AsyncMock(return_value=True),
            copy_prompt_and_paste=AsyncMock(side_effect=self.paste),
        )
        self.composer = SimpleNamespace(evaluate=AsyncMock(side_effect=self.evaluate_composer),
                                        evaluate_handle=AsyncMock(side_effect=self.guard))
        self.page = SimpleNamespace(
            evaluate=AsyncMock(side_effect=lambda _, prompt: list(prompt[:5])),
            keyboard=SimpleNamespace(
                insert_text=AsyncMock(side_effect=self.insert), press=AsyncMock(side_effect=self.delete),
            ),
        )
        self.checkpoint = AsyncMock(side_effect=lambda: self.actions.append(('checkpoint', self.editor)))
        self.send = AsyncMock(side_effect=lambda: self.actions.append(('send', self.editor)))

    def insert(self, character):
        self.editor += character
        self.actions.append(('insert', character))

    def delete(self, key):
        self.assertEqual(key, 'Backspace')
        self.actions.append(('delete', self.editor))
        self.editor = ''

    def paste(self, *args):
        text = args[-1]
        self.editor += text
        self.actions.append(('paste', text))

    def evaluate_composer(self, script, expected=None):
        self.assertEqual(script, FLOW_PROMPT_TEXT)
        return self.editor

    def guard(self, script, parts):
        async def evaluate(_, mode=None):
            if mode in ('ready', 'dispose'):
                return True
            if self.editor != ''.join(parts):
                return False
            self.delete('Backspace')
            return True
        return SimpleNamespace(evaluate=evaluate, dispose=AsyncMock())

    async def submit(self, prefix_length=2):
        with (
            fixture_directory() as directory,
            patch('foreground_input.Path.home', return_value=directory),
            patch('foreground_input._pacing_wait', new_callable=AsyncMock),
            patch('foreground_input.random.randint', return_value=prefix_length),
            patch('pointer_sequence.record_input_action'),
        ):
            await paste_and_submit_reserved(
                driver=self.driver, page=self.page, composer=self.composer,
                target=Target('fixture', 1, 1, 0), prompt=self.prompt,
                checkpoint=self.checkpoint, submit=self.send, hybrid=True,
            )

    async def test_flow_compares_the_paragraph_text_before_sending(self):
        await self.submit()
        self.page.evaluate.assert_awaited_once_with(FLOW_PREFIX_CHARACTERS, self.prompt)
        self.driver.copy_prompt_and_paste.assert_awaited_once()
        self.assertEqual(self.actions, [
            ('insert', '第'), ('insert', '一'), ('delete', '第一'), ('paste', self.prompt),
            ('checkpoint', self.prompt), ('send', self.prompt),
        ])

    async def test_incorrect_text_keeps_a_flow_task_before_submission(self):
        self.driver.copy_prompt_and_paste.side_effect = lambda *_: self.paste(self.prompt + '!')
        with patch('foreground_input.FLOW_PROMPT_TIMEOUT', .2):
            with self.assertRaisesRegex(InputNotSubmitted, '^prompt_verify_timeout$'):
                await self.submit()
        self.checkpoint.assert_not_awaited()
        self.send.assert_not_awaited()

    async def test_flow_prompt_steps_share_one_deadline(self):
        with patch('foreground_input.asyncio.timeout_at', wraps=asyncio.timeout_at) as timeout:
            await self.submit()
        deadlines = [call.args[0] for call in timeout.call_args_list]
        self.assertEqual(len(deadlines), 4)
        self.assertEqual(len(set(deadlines)), 1)
        self.send.assert_awaited_once()

    async def test_tab_focus_is_included_before_typing_or_paste(self):
        async def stalled_focus(*_):
            await asyncio.Event().wait()

        self.driver.composer_ready_cdp.side_effect = stalled_focus
        with patch('foreground_input.FLOW_PROMPT_TIMEOUT', .2):
            with self.assertRaisesRegex(InputNotSubmitted, '^prompt_focus_timeout$'):
                await self.submit()
        self.driver.composer_text.assert_awaited_once()
        self.driver.copy_prompt_and_paste.assert_not_awaited()
        self.checkpoint.assert_not_awaited()
        self.send.assert_not_awaited()

    async def test_paste_timeout_never_enters_verification_or_submission(self):
        self.prompt = '字'

        async def stalled_paste(*_):
            await asyncio.Event().wait()

        self.driver.copy_prompt_and_paste.side_effect = stalled_paste
        with patch('foreground_input.FLOW_PROMPT_TIMEOUT', .2):
            with self.assertRaisesRegex(InputNotSubmitted, '^prompt_paste_timeout$'):
                await self.submit()
        self.composer.evaluate.assert_not_awaited()
        self.checkpoint.assert_not_awaited()
        self.send.assert_not_awaited()

    async def test_long_prompt_deletes_only_the_first_five_characters(self):
        self.prompt = 'ABCDE' + 'x' * 267
        focus_texts = []

        def confirm_focus(*_):
            focus_texts.append(self.editor)
            return True

        self.driver.confirm_focus.side_effect = confirm_focus
        await self.submit(prefix_length=5)
        self.driver.copy_prompt_and_paste.assert_awaited_once()
        self.assertEqual(focus_texts, ['', 'ABCDE', self.prompt, self.prompt])
        self.assertEqual(self.actions, [
            *(('insert', char) for char in 'ABCDE'), ('delete', 'ABCDE'), ('paste', self.prompt),
            ('checkpoint', self.prompt), ('send', self.prompt),
        ])

    async def test_one_character_prompt_is_pasted_without_deletion(self):
        self.prompt = '字'
        await self.submit()
        self.assertEqual(self.actions, [('paste', '字'), ('checkpoint', '字'), ('send', '字')])

    async def test_short_first_line_skips_trial_without_changing_prompt(self):
        self.prompt = 'A\nB'
        await self.submit()
        self.assertEqual(self.actions, [
            ('paste', self.prompt),
            ('checkpoint', self.prompt), ('send', self.prompt),
        ])

    async def test_prefix_can_contain_a_multi_codepoint_character(self):
        prefix = '👩‍💻é'
        self.prompt = prefix + '之后的提示词'
        self.page.evaluate.side_effect = None
        self.page.evaluate.return_value = ['👩‍💻', 'é', '之', '后', '的']
        await self.submit()
        self.assertEqual(self.actions[:3], [('insert', '👩‍💻'), ('insert', 'é'), ('delete', prefix)])

    async def test_changed_prefix_is_never_deleted(self):
        def change_after_read(script, expected=None):
            observed = self.evaluate_composer(script, expected)
            self.editor += '意外草稿'
            return observed

        self.composer.evaluate.side_effect = change_after_read
        with self.assertRaisesRegex(InputNotSubmitted, '^flow_prefix_changed_before_deletion$'):
            await self.submit()
        self.assertEqual(self.editor, '第一意外草稿')
        self.page.keyboard.press.assert_not_awaited()
        self.driver.copy_prompt_and_paste.assert_not_awaited()
        self.send.assert_not_awaited()


    async def test_newline_at_four_never_enters_the_trial(self):
        self.prompt = '---\nline'
        await self.submit(prefix_length=3)
        self.assertEqual(self.actions[:4], [('insert', '-')] * 3 + [('delete', '---')])
        self.assertEqual(self.editor, self.prompt)

    async def test_prefix_timeout_rolls_back_without_pasting(self):
        async def stall(script, expected=None):
            await asyncio.Event().wait()

        self.composer.evaluate.side_effect = stall
        with patch('foreground_input.FLOW_PROMPT_TIMEOUT', .2):
            with self.assertRaisesRegex(InputNotSubmitted, '^prompt_prefix_timeout$'):
                await self.submit()
        self.assertEqual(self.editor, '')
        self.driver.copy_prompt_and_paste.assert_not_awaited()
        self.checkpoint.assert_not_awaited()
        self.send.assert_not_awaited()


class ImageCreditCompatibility(unittest.TestCase):
    def test_optional_credit_field_and_duplicate_submission(self):
        with fixture_directory() as directory:
            root = Path(directory)
            pool = RealPool(root / 'state', root, browser_inventory=lambda: None)
            project = str(uuid.uuid4())
            snapshot = {
                'projects': [{'key': 'project-key', 'source_profile': 'account-1', 'source_id': project}],
                'real_accounts': {'items': [{'profile': 'account-1', 'flow_login': 'verified'}]},
                'flow_models': {'image': [{'id': 'nano-banana-2.1'}]},
            }
            try:
                for credits in ('omitted', None, 0):
                    with self.subTest(credits=credits):
                        params = dict(prompt='Local fixture only', model='nano-banana-2.1',
                                      aspect='16:9', count=1, resolution='360p', duration=4)
                        if credits != 'omitted':
                            params['max_credits'] = credits
                        data = dict(project_key='project-key', kind='image', confirm=True, params=params)
                        calls = []
                        def send(body):
                            calls.append(body)
                            return dict(id='fixture-task', profile='account-1', project=project, kind='image')
                        rid = str(uuid.uuid4())
                        first, created = pool.submit_flow(data, rid, snapshot, send)
                        again, repeated = pool.submit_flow(data, rid, snapshot, send)
                        self.assertTrue(created)
                        self.assertFalse(repeated)
                        self.assertEqual(first['task_id'], again['task_id'])
                        self.assertEqual(first['status'], 'submitted')
                        self.assertEqual(len(calls), 1)
                        self.assertNotIn('max_credits', calls[0]['params'])
            finally:
                pool.close()

    def test_explicit_single_attempt_is_forwarded_and_bound_to_the_request_id(self):
        with fixture_directory() as directory:
            root = Path(directory)
            pool = RealPool(root / 'state', root, browser_inventory=lambda: None)
            project = str(uuid.uuid4())
            snapshot = {
                'projects': [{'key': 'project-key', 'source_profile': 'account-1', 'source_id': project}],
                'real_accounts': {'items': [{'profile': 'account-1', 'flow_login': 'verified'}]},
                'flow_models': {'image': [{'id': 'nano-banana-2.1'}]},
            }
            data = dict(project_key='project-key', kind='image', confirm=True, auto_retry=False,
                        params=dict(prompt='fixture', model='nano-banana-2.1',
                                    aspect='1:1', count=1, resolution='720p', duration=8))
            calls = []

            def send(body):
                calls.append(body)
                return dict(id='fixture-task', profile='account-1', project=project, kind='image')

            try:
                rid = str(uuid.uuid4())
                self.assertTrue(pool.submit_flow(data, rid, snapshot, send)[1])
                self.assertFalse(pool.submit_flow(data, rid, snapshot, send)[1])
                self.assertEqual(len(calls), 1)
                self.assertIs(calls[0]['auto_retry'], False)
                with self.assertRaisesRegex(Conflict, '该请求编号已用于其他任务'):
                    pool.submit_flow(dict(data, auto_retry=True), rid, snapshot, send)
                with self.assertRaisesRegex(ValueError, 'auto_retry'):
                    pool.submit_flow(dict(data, auto_retry='false'), str(uuid.uuid4()), snapshot, send)
                self.assertEqual(len(calls), 1)
            finally:
                pool.close()


class FlowReceiptRecovery(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(fixture_directory())
        # The console commits through SQLite context managers. Collect those
        # connections before Windows tries to remove the test database.
        self.addCleanup(gc.collect)
        self.store = Store(self.root / 'console-data')
        self.pool = RealPool(self.root / 'state', self.root, browser_inventory=lambda: None)
        self.addCleanup(self.pool.close)
        self.profile = 'account-1'
        self.project = str(uuid.uuid4())
        self.snapshot = {
            'projects': [{'key': 'project-key', 'source_profile': self.profile, 'source_id': self.project}],
            'real_accounts': {'items': [{'profile': self.profile, 'flow_login': 'verified'}]},
            'flow_models': {'image': [{'id': 'nano-banana-2.1'}]},
        }
        self.data = dict(project_key='project-key', kind='image', confirm=True,
                         params=dict(prompt='原始提示词', model='nano-banana-2.1',
                                     aspect='1:1', count=1, resolution='720p', duration=8))

    def lost_receipt(self, data):
        request_id = str(uuid.uuid4())
        send = Mock(side_effect=OSError('receipt lost'))
        row, created = self.pool.submit_flow(data, request_id, self.snapshot, send)
        self.assertTrue(created)
        self.assertEqual(row['status'], 'unknown')
        return row, send

    def original(self, send, **changes):
        body = send.call_args.args[0]
        params = dict(body['params'], prompt=body['params']['prompt'].strip())
        original = dict(profile=body['profile'], project=body['project'], kind=body['kind'],
                        params=params, key=body['request_key'], auto_retry=body['auto_retry'])
        return self.store.create_task(**(original | changes))

    def test_original_request_id_returns_original_task_after_the_receipt_is_found(self):
        data = dict(self.data, params=dict(self.data['params'], prompt='  原始提示词\n'))
        row, send = self.lost_receipt(data)
        self.assertEqual(self.pool.reconcile_flow_submissions(self.root), 0)
        task = self.original(send)
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE tasks SET status='failed' WHERE id=?", (task['id'],))
            db.execute("UPDATE flow_retry_roots SET state='exhausted' WHERE root_id=?", (task['id'],))
        marker = self.pool.state_dir / 'maintenance'
        marker.touch()
        self.assertEqual(self.pool.reconcile_flow_submissions(self.root), 0)
        marker.unlink()
        self.assertEqual(self.pool.reconcile_flow_submissions(self.root), 1)
        self.assertEqual(self.pool.reconcile_flow_submissions(self.root), 0)
        replay, submitted_again = self.pool.submit_flow(data, row['request_id'], self.snapshot, send)
        self.assertFalse(submitted_again)
        send.assert_called_once()
        self.assertEqual(replay['finished'], row['finished'])

        spec = spec_from_file_location('workbench_flow_receipt_test', SNAPSHOT / 'workbench/server.py')
        workbench = module_from_spec(spec)
        spec.loader.exec_module(workbench)
        sources = SimpleNamespace(flow_task=lambda ident: (200, self.store.task(ident)))
        handler = workbench.make_handler(sources, deployment='ubuntu', real_pool=self.pool)
        with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                with closing(HTTPConnection('127.0.0.1', server.server_port, timeout=4)) as client:
                    client.request('GET', f"/api/real-pool/flow-requests/{row['request_id']}")
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    receipt = json.load(response)
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual(receipt['status'], 'submitted')
        self.assertEqual(receipt['task_id'], task['id'])
        self.assertEqual(receipt['task']['status'], 'failed')
        self.assertEqual(self.store.retry_detail(task['id'])['state'], 'exhausted')

    def test_recovery_checks_legacy_receipts_and_ignores_nonmatching_tasks(self):
        matching, send = self.lost_receipt(dict(self.data, auto_retry=False))
        original = self.original(send)
        unmatched = []
        for changes in (dict(profile='other'), dict(project=str(uuid.uuid4())), dict(auto_retry=False),
                        dict(params=dict(self.data['params'], prompt='其他任务'))):
            row, send = self.lost_receipt(self.data)
            self.original(send, **changes)
            unmatched.append(row)
        stale, send = self.lost_receipt(self.data)
        stale_task = self.original(send)
        with closing(self.store.connect()) as db, db:
            db.execute('UPDATE tasks SET created=? WHERE id=?', (stale['created'] - 1, stale_task['id']))
        self.assertEqual(self.pool.reconcile_flow_submissions(self.root), 1)
        self.assertEqual(self.pool.get_flow(matching['request_id'])['task_id'], original['id'])
        for row in unmatched + [stale]:
            self.assertEqual(self.pool.get_flow(row['request_id']), row)

    def test_nano_banana_3_settings_are_validated_and_preserved_on_receipt_recovery(self):
        spec = spec_from_file_location('workbench_flow_image_catalog_test', SNAPSHOT / 'workbench/server.py')
        workbench = module_from_spec(spec)
        spec.loader.exec_module(workbench)
        self.snapshot['flow_models'] = workbench.model_rows({'models': {'image': [
            {'id': 'nano-banana-3', 'aspects': ['16:9', '9:16', '21:9', '2:3', 'wrong'],
             'resolutions': ['1K', '2K'], 'efforts': ['low', 'medium', 'high']},
            {'id': 'nano-banana-2-lite', 'aspects': ['16:9'], 'resolutions': [], 'efforts': []},
        ]}})
        self.assertEqual(self.snapshot['flow_models']['image'][0]['aspects'], ['16:9', '9:16', '21:9', '2:3'])
        params = {'prompt': '本地测试', 'model': 'nano-banana-3', 'aspect': '2:3',
                  'count': 1, 'resolution': '2K', 'effort': 'high'}
        data = dict(self.data, params=params)
        receipt, send = self.lost_receipt(data)
        self.assertEqual(send.call_args.args[0]['params'], {**params, 'duration': 8})
        original = self.original(send)
        self.assertEqual(self.pool.reconcile_flow_submissions(self.root), 1)
        self.assertEqual(self.pool.get_flow(receipt['request_id'])['task_id'], original['id'])
        for wrong, message in (({'model': 'nano-banana-pro'}, '停止提供'),
                               ({'model': 'nano-banana-2-lite', 'aspect': '16:9'}, '思考档位'),
                               ({'resolution': '4K'}, '清晰度')):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, message):
                self.pool.submit_flow(dict(data, params={**params, **wrong}), str(uuid.uuid4()), self.snapshot, send)
        send.assert_called_once()


class FlowDailyCreditDispatch(unittest.TestCase):
    def test_automatic_dispatch_uses_confirmed_daily_credits_without_waiting_on_busy_accounts(self):
        accounts = [{'profile': profile, 'email': profile + '@example.org', 'flow_login': 'verified', 'flow_health': 'ready',
                     'flow_balance_fresh': True, 'flow_risk_known': True, 'flow_risk_paused': False,
                     'flow_pacing_known': True, 'flow_cooling': False}
                    for profile in ('account-a', 'account-b')]
        projects = [{'key': a['profile'], 'title': 'FLOW+' + a['profile'], 'source_profile': a['profile'], 'source_id': str(uuid.uuid4())}
                    for a in accounts]
        payload = dict(kind='image', confirm=True, params=dict(prompt='Local fixture only',
            model='nano-banana-2.1', aspect='16:9', count=1, resolution='360p', duration=4))
        busy = [{'source_profile': 'account-b', 'status': 'running'}]
        cases = [
            ('verified gift', {}, [], 'auto', 'account-b'),
            ('no gift', {'flow_daily_credits_remaining': 0}, [], 'auto', 'account-a'),
            ('unknown gift', {'flow_daily_credits_remaining': None}, [], 'auto', 'account-a'),
            ('outdated gift', {'flow_balance_fresh': False}, [], 'auto', 'account-a'),
            ('busy gift account', {}, busy, 'auto', 'account-a'),
            ('paused gift account', {'flow_health': 'paused'}, [], 'auto', 'account-a'),
            ('specified project', {}, [], 'account-a', 'account-a'),
        ]
        for case, account_changes, tasks, project_key, expected in cases:
            with self.subTest(case=case), fixture_directory() as directory:
                pool = RealPool(directory / 'state', directory, browser_inventory=lambda: None)
                gift_account = {'flow_daily_credits_remaining': 29, **account_changes}
                snapshot = {'flow_state': {'available': True}, 'projects': projects, 'tasks': tasks,
                            'real_accounts': {'available': True, 'items': [accounts[0], {**accounts[1], **gift_account}]},
                            'flow_models': {'image': [{'id': 'nano-banana-2.1'}]}}
                calls = []

                def send(body):
                    calls.append(body['profile'])
                    return dict(id='fixture-task', profile=body['profile'], project=body['project'], kind=body['kind'])

                try:
                    request_id = str(uuid.uuid4())
                    data = dict(payload, project_key=project_key)
                    result, created = pool.submit_flow(data, request_id, snapshot, send)
                    self.assertTrue(created)
                    self.assertEqual(result['status'], 'submitted')
                    self.assertEqual(calls, [expected])
                finally:
                    pool.close()


class VideoAutoDispatchCompatibility(unittest.TestCase):
    def test_original_video_format_and_idempotency_without_provider(self):
        with fixture_directory() as directory:
            (directory / 'state').mkdir()
            pool = RealPool(directory / 'state', directory, browser_inventory=lambda: None)
            project = str(uuid.uuid4())
            chosen = dict(key='project-key', source_profile='account-1', source_id=project)
            pool._auto_flow_project = lambda *args: chosen
            snapshot = {'flow_models': {'video': [{'id':'omni-flash'}]}}
            payload = dict(kind='video', confirm=True, params=dict(prompt='Local fixture only',
                model='omni-flash', aspect='16:9', count=1, resolution='720p', duration=10))
            calls=[]
            def send(body):
                calls.append(body)
                return dict(id='fixture-video', profile='account-1', project=project, kind='video')
            try:
                rid=str(uuid.uuid4())
                first,created=pool.submit_flow(payload,rid,snapshot,send)
                repeated,created_again=pool.submit_flow(payload,rid,snapshot,send)
                self.assertTrue(created)
                self.assertFalse(created_again)
                self.assertEqual(first['task_id'],repeated['task_id'])
                self.assertEqual(first['status'],'submitted')
                self.assertEqual(len(calls),1)
                self.assertEqual(calls[0]['params']['duration'],10)
                self.assertEqual(calls[0]['params']['model'],'omni-flash')
                self.assertEqual(calls[0]['request_key'],rid)
            finally:
                pool.close()
