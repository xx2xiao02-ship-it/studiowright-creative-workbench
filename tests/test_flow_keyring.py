"""Ubuntu auto-login may leave Chrome waiting for the desktop keyring."""
import asyncio
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import unittest
from types import SimpleNamespace as Info
from unittest.mock import AsyncMock, MagicMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'packaging/ubuntu/snapshot/workbench'))
import flow_browser_state as desktop
import flow_browser_recovery as boot
import flow_check_readiness as check
import flow_readiness_recovery as recovery
from activation import Activation
from server import Sources, readiness_repair_accounts


class KeyringSignal(unittest.TestCase):
    def test_read_only_default_collection_flag(self):
        with patch.object(desktop.subprocess, 'run', return_value=Info(returncode=0, stdout=b'b true\n')) as run:
            self.assertTrue(desktop.desktop_keyring_locked())
        args = run.call_args.args[0]
        self.assertEqual(args[-5:], ['get-property', 'org.freedesktop.secrets',
            '/org/freedesktop/secrets/aliases/default', 'org.freedesktop.Secret.Collection', 'Locked'])
        self.assertIn('--auto-start=no', args)
        self.assertLessEqual(run.call_args.kwargs['timeout'], 2)
        for code, output in [(0, b'b false'), (0, b''), (0, b'true'), (1, b'b true')]:
            with patch.object(desktop.subprocess, 'run', return_value=Info(returncode=code, stdout=output)):
                self.assertFalse(desktop.desktop_keyring_locked())
        for error in [FileNotFoundError(), subprocess.TimeoutExpired('busctl', 1)]:
            with patch.object(desktop.subprocess, 'run', side_effect=error):
                self.assertFalse(desktop.desktop_keyring_locked())

    def test_desktop_poll_keeps_registration_for_unlock(self):
        with patch.object(boot, 'network_ready', return_value=True), \
             patch.object(boot, 'low_memory', return_value=False), \
             patch.object(boot, 'desktop_keyring_locked', side_effect=[True, False]), \
             patch.object(boot, 'registry') as registry, patch.object(boot, 'main') as launch:
            boot.recover_tick()
            registry.assert_not_called()
            launch.assert_not_called()
            registry.return_value.__enter__.return_value.execute.return_value.fetchall.return_value = []
            boot.recover_tick()
            registry.assert_called_once()

    def test_relock_leaves_remaining_desktop_profiles_unclaimed(self):
        with patch.object(boot, 'network_ready', return_value=True), \
             patch.object(boot, 'low_memory', return_value=False), \
             patch.object(boot, 'flow_only_ready', return_value=False), \
             patch.object(boot, 'desktop_keyring_locked', side_effect=[False, False, True]), \
             patch.object(boot, 'registry') as registry, patch.object(boot, 'mark') as mark, \
             patch.object(boot, 'main', return_value={'result':'browser_ready'}) as launch:
            execute = registry.return_value.__enter__.return_value.execute
            execute.return_value.fetchall.return_value = [('a',), ('b',), ('c',)]
            execute.return_value.rowcount = 1
            boot.recover_tick()
            launch.assert_called_once_with('a')
            self.assertEqual(execute.call_count, 2)  # Read the list and claim only a.
            self.assertEqual(execute.call_args.args[1][-1], 'a')
            mark.assert_not_called()

    def test_activation_keeps_outstanding_receipt_and_does_not_queue_login(self):
        a = Activation.__new__(Activation)
        a.sources, a.update = Mock(), Mock()
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE items(batch_id,account_key,flow_task_id)')
        db.execute("INSERT INTO items VALUES('batch','key',NULL)")
        a.db = lambda: db
        account = dict(profile='p', flow_pacing_known=True, flow_risk_known=True)
        with patch.object(desktop, 'desktop_keyring_locked', return_value=True):
            a.process_flow('batch', 'key', account, {})
            self.assertIn('密钥环', a.update.call_args.args[-1])
            db.execute("UPDATE items SET flow_task_id='kept'")
            a.process_flow('batch', 'key', account, {'tasks': [
                dict(source_id='kept', source_profile='p', status='running')]})
            self.assertEqual(a.update.call_args.args[2], 'waiting_flow')
        a.sources.flow_activation_check.assert_not_called()

    def test_block_does_not_consume_retries_and_unlock_can_repair(self):
        account = dict(profile='a', key='flow-account-a', email='fixture@example.invalid',
                       flow_login='verified', flow_page_incident=None, flow_risk_known=True,
                       flow_risk_paused=False, flow_pacing_known=True, flow_cooling=False,
                       flow_balance_fresh=False)
        source = Sources()
        source.read = Mock(return_value=({'tasks': []}, None))
        source.schedule_idle_refresh = Mock()
        source.refresh_flow_balances_once = Mock()
        source._automatic_recovery_after['a'] = (time.monotonic() + 1800, 'binding')
        source._recovery_failures['a'] = ('binding', 3)
        source._automatic_balance_after['a'] = time.monotonic() + 120
        reply = lambda value: Info(stdout=json.dumps({'a': value}).encode())
        paths = [Info(read_bytes=lambda: sys.executable.encode()), Path(sys.executable)] * 2
        with patch('server.account_rows', return_value=[account]), \
             patch('server.project_rows', return_value=[dict(source_profile='a', source_id='project')]), \
             patch('server.task_rows', return_value=[]), patch('server.Path', side_effect=paths), \
             patch('server.subprocess.check_output', return_value='123'), \
             patch('server.subprocess.run', side_effect=[
                 reply('keyring_locked'), reply('keyring_locked'), reply('binding'),
                 reply({'page':'ok', 'actions':['rebind']}), reply('ok')]) as run:
            locked = source.flow_readiness(repair=True, automatic=True)
            self.assertEqual(locked['accounts'], {'a':'keyring_locked'})
            self.assertEqual(locked['recovery'], {})
            self.assertEqual(locked['repairs'], {})
            self.assertEqual(run.call_count, 2)
            source.refresh_flow_balances_once.assert_not_called()
            self.assertNotIn('a', source._recovery_failures)
            unlocked = source.flow_readiness(repair=True, automatic=True)
            self.assertEqual(unlocked['accounts'], {'a':'ok'})
            self.assertEqual(unlocked['repairs']['a']['actions'], ['rebind'])
            self.assertTrue(json.loads(run.call_args_list[3].kwargs['input'])['safe_only'])
            source.refresh_flow_balances_once.assert_called_once_with(['a'])


class KeyringPages(unittest.IsolatedAsyncioTestCase):
    async def test_nine_reopened_profiles_share_one_probe(self):
        profiles = [f'p{i}' for i in range(9)]
        payload = dict(accounts=[dict(profile=p, projects=['id'], review_task=None, repairable=True)
                                 for p in profiles], busy=[],
                       bindings=[dict(profile=p, binding_state='unconfirmed') for p in profiles])
        with patch('flow_window_policy.Lifecycle') as lifecycle, \
             patch.object(check, 'inspect_page', AsyncMock(return_value='binding')), \
             patch.object(check, 'desktop_keyring_locked', side_effect=[True, False]) as locked:
            lifecycle.return_value.status.return_value = []
            statuses = await check.probe(payload)
            locked.assert_called_once()
            self.assertEqual(statuses, dict.fromkeys(profiles, 'keyring_locked'))
            for auto in [True, False]:
                self.assertEqual(readiness_repair_accounts(payload, statuses, automatic=auto), [])
            statuses = await check.probe(payload)
            self.assertEqual(len(readiness_repair_accounts(payload, statuses, automatic=True)), 9)

    async def test_preserve_busy_login_draft_ready_and_existing_verified_window(self):
        pages = dict(ready='ok', edited='draft', challenge='verification_required',
                     signin='login', old='binding', fresh='unconfirmed', review='unconfirmed')
        async def inspect(row, binding):
            return pages[row['profile']]
        data = dict(accounts=[dict(profile=p, review_task='original' if p == 'review' else None)
                              for p in [*pages, 'active']], busy=['active'],
                    bindings=[dict(profile='old', binding_state='verified')])
        with patch('flow_window_policy.Lifecycle') as lifecycle, \
             patch.object(check, 'inspect_page', inspect), \
             patch.object(check, 'desktop_keyring_locked', return_value=True):
            lifecycle.return_value.status.return_value = [{'profile':'ready', 'unique_ok':1}]
            self.assertEqual(await check.probe(data), dict(pages, active='busy', fresh='keyring_locked'))

    async def test_no_restart_after_refresh_or_reload_timeout_while_locked(self):
        project = 'a' * 36
        page = dict(account=True, origin=True, path='/project/' + project)
        url = 'https://flow.google.com' + page['path']
        current = dict(port=12345, account_key='example', page_target='tab')
        start = asyncio.Lock()
        def locked():
            self.assertTrue(start.locked())
            return True
        with patch('websockets.connect', return_value=MagicMock()), \
             patch.object(recovery, 'evaluate', AsyncMock(return_value=page)), \
             patch.object(recovery, 'guard_live', return_value=({project}, {project})), \
             patch.object(recovery, 'desktop_keyring_locked', side_effect=locked) as probe, \
             patch.object(recovery, 'restart_managed') as restart:
            actions = ['reload']
            result = await recovery.restart_checked_page({}, current, 'ws', 'expected', url,
                                                         actions, start, True, 'editor')
            self.assertEqual(result, ('keyring_locked', None))
            self.assertEqual(actions, ['reload'])
            actions = []
            frame = {'url':url, 'loaderId':'loader'}
            with patch.object(recovery, 'TaskWindowRegistry') as registry, \
                 patch.object(recovery, 'candidate', AsyncMock(return_value=(current, {'url':url}, 'ws'))), \
                 patch.object(recovery, 'command', AsyncMock(side_effect=[
                     {'windowId':1}, {'frameTree':{'frame':frame}}, TimeoutError()])), \
                 patch.object(recovery, 'build_opener') as opener:
                registry.return_value.get.return_value = None
                response = opener.return_value.open.return_value.__enter__.return_value
                response.read.return_value = b'[{"type":"page","id":"tab"}]'
                result = await recovery.repair({'email':'fixture@example.invalid'}, 'editor',
                                               actions, safe_only=True, browser_start=start)
            self.assertEqual(result, ('keyring_locked', None))
            self.assertEqual(actions, ['reload'])
            self.assertEqual(probe.call_count, 2)
            restart.assert_not_called()

    async def test_keyring_relocks_during_serial_start(self):
        account = dict(profile='a', repairable=True, key='flow-account-a')
        with patch.object(recovery.subprocess, 'check_output', return_value='inactive'), \
             patch.object(recovery, '_discover_chrome', return_value=None), \
             patch.object(recovery, 'desktop_keyring_locked', return_value=True), \
             patch.object(recovery, 'guard_live') as act:
            result = await recovery.recover_account(account, None, {}, False, [], {}, 10,
                                                   asyncio.Lock(), asyncio.get_running_loop().time()+30)
        self.assertEqual(result, 'keyring_locked')
        act.assert_not_called()
