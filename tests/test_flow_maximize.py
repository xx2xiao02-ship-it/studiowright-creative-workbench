"""Only managed Flow windows default to maximized on start and recovery."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import sys
import tempfile
import unittest

SNAPSHOT = Path(__file__).resolve().parents[1] / 'packaging/ubuntu/snapshot'
sys.path[:0] = [str(SNAPSHOT / 'workbench'), str(SNAPSHOT / 'flow/source/src')]
from studiowright import chrome
import flow_browser_state as desktop
import flow_readiness_recovery as recovery


class FlowStartup(unittest.TestCase):
    def test_maximize_only_ubuntu_flow_automation(self):
        exe, profile = Path('chrome'), Path('profiles/test')
        with patch.object(chrome.sys, 'platform', 'linux'):
            args = chrome.automation_command(exe, profile, 9350)
            self.assertEqual(args.count('--start-maximized'), 1)
            self.assertEqual(args[-1], chrome.FLOW_URL)
            self.assertIn('--remote-debugging-port=9350', args)
            self.assertNotIn('--start-fullscreen', args)
            for other in (chrome.sign_in_command(exe, profile),
                          chrome.automation_command(exe, profile, 9350, 'https://gemini.google.com/'),
                          chrome.automation_command(exe, Path('profiles/music-export'), 9350)):
                self.assertNotIn('--start-maximized', other)
        with patch.object(chrome.sys, 'platform', 'win32'):
            self.assertNotIn('--start-maximized', chrome.automation_command(exe, profile, 9350))


TARGET = dict(type='page', url=chrome.FLOW_URL, targetId='original')
NORMAL = dict(windowId=19, bounds=dict(windowState='normal'))


class VerifiedWindow(unittest.IsolatedAsyncioTestCase):
    async def test_set_once_and_wait_for_window_manager(self):
        send = AsyncMock(side_effect=[dict(targetInfo=TARGET), NORMAL, {}, NORMAL,
                                      dict(windowId=19, bounds=dict(windowState='maximized'))])
        with patch.object(desktop.asyncio, 'sleep', AsyncMock()):
            self.assertTrue(await desktop.maximize_flow_window(send, 'original', 19))
        self.assertEqual([c.args for c in send.await_args_list if c.args[0] != 'Browser.getWindowForTarget'],
                         [('Target.getTargetInfo', {'targetId':'original'}),
                          ('Browser.setWindowBounds', {'windowId':19,'bounds':{'windowState':'maximized'}})])

    async def test_no_resize_for_another_target_or_special_window(self):
        for info, window in [(dict(TARGET, targetId='other'), NORMAL),
                             (dict(TARGET, url='https://flow.google.com.example.com/'), NORMAL),
                             (dict(TARGET, type='worker'), NORMAL), (TARGET, dict(NORMAL, windowId=22)),
                             *((TARGET, dict(windowId=19, bounds=dict(windowState=state)))
                               for state in ('fullscreen', 'minimized', 'maximized'))]:
            with self.subTest(info=info, window=window):
                send = AsyncMock(side_effect=[dict(targetInfo=info), window])
                await desktop.maximize_flow_window(send, 'original', 19)
                self.assertNotIn('Browser.setWindowBounds', [c.args[0] for c in send.await_args_list])

    async def test_register_once_per_window_and_keep_registration_if_resize_fails(self):
        session = SimpleNamespace(send=AsyncMock(return_value={'targetInfos':[TARGET]}))
        page = SimpleNamespace(url=chrome.FLOW_URL,
                               evaluate=AsyncMock(return_value={'signed_in':True,'emails':['user@example.invalid']}))
        browser = SimpleNamespace(contexts=[SimpleNamespace(pages=[page])],
                                  new_browser_cdp_session=AsyncMock(return_value=session))
        manager = MagicMock()
        manager.__aenter__.return_value.chromium.connect_over_cdp = AsyncMock(return_value=browser)
        api = SimpleNamespace(async_playwright=lambda: manager)
        def response(method, params=None):
            if method=='Target.getTargets':
                return {'targetInfos':[TARGET]}
            if method=='Browser.getWindowForTarget':
                return NORMAL
            if method=='Target.getTargetInfo':
                return {'targetInfo':TARGET}
            raise ValueError('window unavailable')
        session.send.side_effect = response
        with tempfile.TemporaryDirectory() as tmp, patch.object(desktop, 'REGISTRY', Path(tmp)/'windows.db'), \
                patch.object(desktop, '_pages'), patch('task_window_registry.TaskWindowRegistry.get', return_value=None), \
                patch.dict(sys.modules, {
                    'playwright.async_api':api, 'adapter':SimpleNamespace(READ_STATE='test')}):
            with self.assertLogs(level='WARNING'):
                first = await desktop.register_flow('key', 100, 9350, 'user@example.invalid')
            self.assertEqual(first['window_id'], 19)
            await desktop.register_flow('key', 100, 9350, 'user@example.invalid')
            with self.assertLogs(level='WARNING'):
                await desktop.register_flow('key', 101, 9350, 'user@example.invalid')
            # An existing verified task binding must also suppress the first desktop resize.
            saved = dict(profile='p', browser_pid=102, port=9350, chrome_window=19,
                         binding_state='verified', process_start='73')
            with patch('task_window_registry.TaskWindowRegistry.get', return_value=saved), \
                    patch('task_window_registry.process_identity', return_value=('p','73')):
                await desktop.register_flow('key', 102, 9350, 'user@example.invalid')
            self.assertEqual(sum(c.args[0]=='Browser.setWindowBounds' for c in session.send.await_args_list), 2)
            with desktop.registry() as db:
                self.assertEqual(db.execute('SELECT pid,window_id,port FROM flow_windows').fetchone(), (102,19,9350))

    async def test_desktop_was_first_and_user_restored_normal_size(self):
        current = dict(account_key='key', port=9350, browser_pid=3, process_start='57',
                       chrome_window=19, page_target='original')
        with tempfile.TemporaryDirectory() as tmp, patch.object(desktop, 'REGISTRY', Path(tmp)/'windows.db'), \
                patch('websockets.connect', return_value=MagicMock()) as connect, \
                patch.object(recovery, 'maximize_flow_window', AsyncMock()) as maximize:
            with desktop.registry() as db:
                db.execute("INSERT INTO flow_windows VALUES('key',3,19,9350)")
            await recovery.maximize_recovered_window(None, current, 'ws')
            connect.assert_not_called()
            await recovery.maximize_recovered_window(None, dict(current, browser_pid=4), 'ws')
            maximize.assert_awaited_once()

    def test_old_task_record_cannot_suppress_a_new_process(self):
        saved = dict(profile='p', browser_pid=3, port=9350, chrome_window=19,
                     binding_state='verified', process_start='53')
        with patch('task_window_registry.TaskWindowRegistry.get', return_value=saved), \
                patch('task_window_registry.process_identity', return_value=('p','57')):
            self.assertIs(desktop.task_has_window('key', 3, 9350, 19), False)
            self.assertIs(desktop.task_has_window('key', 4, 9350, 19), False)

    async def test_recovered_browser_and_reused_tab(self):
        current = dict(account_key='example', port=9350, browser_pid=3, process_start='57',
                       chrome_window=19, page_target='original')
        with patch('websockets.connect', return_value=MagicMock()) as connect, \
                patch.object(recovery, 'desktop_has_window', return_value=False), \
                patch.object(recovery, 'maximize_flow_window', AsyncMock()) as maximize:
            await recovery.maximize_recovered_window(dict(current, page_target='old'), current, 'ws')
            connect.assert_not_called()
            for previous in (None, dict(current, browser_pid=2), dict(current, process_start='31'),
                             dict(current, chrome_window=12)):
                await recovery.maximize_recovered_window(previous, current, 'ws')
            self.assertEqual(maximize.await_count, 4)
            for c in maximize.await_args_list:
                self.assertEqual(c.args[1:], ('original', 19))
            connect.side_effect = OSError('gone')
            with self.assertLogs(level='WARNING'):
                await recovery.maximize_recovered_window(None, current, 'ws')
            self.assertEqual(maximize.await_count, 4)
