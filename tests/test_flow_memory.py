"""Memory and retry safeguards without touching real browser profiles."""
import asyncio
from contextlib import closing, nullcontext
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging/ubuntu/snapshot/workbench'))
import flow_memory as memory
import flow_browser_recovery as boot
import flow_readiness_recovery as recovery
from server import Sources

PROJECT = 'https://flow.google.com/project/11111111-1111-4111-8111-111111111111'


def account(profile):
    return dict(profile=profile, repairable=True, projects=[PROJECT.split('/')[-1]], review_task=None,
                email='fixture@example.invalid', key='a' * 64)


class BrowserAccounting(unittest.TestCase):
    def test_gnome_scope_is_counted_only_with_a_matching_service_main_pid(self):
        root = '/user.slice/user-1000.slice/user@1000.service/app.slice/'
        service = root + 'studiowright-browser-a.service'
        scope = root + 'app-com.google.Chrome-123.scope'
        inventory = f'MainPID=123\nControlGroup={service}\n\nMainPID=9\nControlGroup=/other\n'
        readings = {'/proc/123/cgroup': f'0::{scope}\n'}
        for group, current, swap in [(service, 2100, 390), (scope, 145, 15)]:
            readings[f'/sys/fs/cgroup{group}/memory.current'] = str(current * memory.MIB)
            readings[f'/sys/fs/cgroup{group}/memory.swap.current'] = str(swap * memory.MIB)
        with (patch.object(memory.os, 'getuid', return_value=1000, create=True),
              patch.object(memory.subprocess, 'check_output', return_value=inventory),
              patch.object(Path, 'read_text', lambda path: readings[path.as_posix()])):
            self.assertEqual(memory.browser_memory('a', 123), 2650)
            self.assertEqual(memory.browser_memory('a', 123, {service: 124}), 0)
            self.assertEqual(memory.browser_memory('b', 123), 0)
            readings['/proc/123/cgroup'] = f'0::{service}\n'
            self.assertEqual(memory.browser_memory('a', 123), 2490)
            readings['/proc/123/cgroup'] = '0::/other.scope\n'
            self.assertEqual(memory.browser_memory('a', 123), 0)


class ResourcePolicy(unittest.TestCase):
    def setUp(self):
        self.memory = self.enterContext(patch.object(memory, 'host_memory', return_value=(24000, 3000)))
        self.enterContext(patch.object(memory, 'managed_groups', return_value={}))
        self.enterContext(patch.object(memory, 'browser_memory', side_effect=lambda p, pid, groups: 2300 if p == 'a' else 2600))
        self.payload = dict(accounts=[account('a'), account('b')], busy=[],
                            bindings=[dict(profile=p, binding_state='verified', browser_pid=i)
                                      for i, p in enumerate('abcdefghij', 1)])
        self.checks = dict(a='ok', b='ok')
        self.windows = {p: {'state': 'idle'} for p in 'ab'}
        self.source = Sources()

    def select(self, tasks=(), cooldowns=None):
        result = memory.choose_refresh(self.payload, self.checks, self.windows, tasks, 1000, cooldowns or {})
        return result and result['profile']

    def test_refresh_one_large_idle_window_and_apply_host_and_profile_cooldowns(self):
        self.assertEqual(self.select(), 'b')
        def run(now):
            selected = []
            self.source.schedule_idle_refresh(self.payload, self.checks, self.windows, [], selected, now)
            self.assertTrue(all(a.get('memory_refresh') for a in selected))
            return [a['profile'] for a in selected]
        self.assertEqual(run(1000), ['b'])
        self.assertEqual(run(1050), [])
        self.assertEqual(run(1120), ['a'])
        self.assertEqual(run(1500), [])
        self.assertEqual(run(4600), ['b'])

    def test_pending_login_pauses_reviews_and_recent_tasks_are_excluded(self):
        self.payload['busy'] = ['a']
        for status in ('queued', 'running', 'dispatching'):
            self.assertIsNone(self.select([dict(profile='c', effective_profile='b', status=status)]))
        self.assertIsNone(self.select([dict(profile='b', status='succeeded', finished=900)]))
        for reason in ('draft', 'overlay', 'login', 'busy', 'verification_required', 'binding'):
            with patch.dict(self.checks, b=reason):
                self.assertIsNone(self.select())
        for change in (dict(automatic_recovery_blocked=True), dict(review_task='q'), dict(repairable=False)):
            with patch.dict(self.payload['accounts'][1], change):
                self.assertIsNone(self.select())
        self.windows['b']['state'] = 'blocked_draft'
        self.assertIsNone(self.select())

    def test_low_memory_defers_start_and_missing_stats_skip_refresh(self):
        self.memory.return_value = (24000, 500)
        self.assertIsNone(self.select())
        self.assertTrue(memory.low_memory())
        self.memory.return_value = None
        self.assertIsNone(self.select())
        self.assertFalse(memory.low_memory())
        self.memory.return_value = (24000, 9000)
        with patch.object(memory, 'browser_memory', return_value=1200):
            self.assertIsNone(self.select())

    def test_retry_delays_are_bounded_and_clear_on_success(self):
        result = dict(page='unconfirmed', attempts=3)
        for delay in (300, 600, 1200, 1800, 1800):
            self.source.record_recovery('a', 'binding', result, 100, True)
            self.assertEqual(self.source._automatic_recovery_after['a'], (100 + delay, 'binding'))
        self.source.record_recovery('a', 'ok', dict(page='ok'), 100, False)
        self.assertNotIn('a', self.source._automatic_recovery_after)
        self.assertNotIn('a', self.source._recovery_failures)
        for reason in ('gemini_pending', 'memory_pressure'):
            self.source.record_recovery('a', 'binding', dict(page=reason, attempts=1), 120, True)
            self.assertEqual(self.source._automatic_recovery_after['a'], (180, reason))

    def test_queue_guard_includes_old_queued_entries_and_recent_retries(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'queue.db'
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            db.execute('CREATE TABLE flow_task_execution_rows(profile,status,finished)')
            db.execute("INSERT INTO flow_task_execution_rows VALUES('a','queued',NULL)")
            db.executemany("INSERT INTO flow_task_execution_rows VALUES('other','running',NULL)", [()] * 160)
            self.assertFalse(recovery.memory_queue_idle(path, 'a', 1000))
            db.execute("UPDATE flow_task_execution_rows SET status='succeeded',finished=950 WHERE profile='a'")
            self.assertFalse(recovery.memory_queue_idle(path, 'a', 1000))
            self.assertTrue(recovery.memory_queue_idle(path, 'a', 1600))

    def test_boot_deferral_keeps_only_the_recovering_claim_eligible(self):
        with (closing(sqlite3.connect(':memory:', isolation_level=None)) as db,
              patch.object(boot, 'registry', return_value=nullcontext(db)),
              patch.object(boot, 'network_ready', return_value=True), patch.object(boot, 'flow_only_ready', return_value=False),
              patch.object(boot, 'low_memory', return_value=True) as low, patch.object(boot, 'main') as launch):
            db.execute('CREATE TABLE layouts(account_key,status,changed,reason)')
            db.execute("INSERT INTO layouts VALUES('a','active',0,NULL)")
            boot.recover_tick()
            launch.assert_not_called()
            low.return_value = False
            launch.side_effect = ValueError('memory_pressure')
            boot.recover_tick()
            self.assertEqual(db.execute('SELECT status FROM layouts').fetchone()[0], 'active')
            def pause(key):
                db.execute("UPDATE layouts SET status='blocked' WHERE account_key=?", (key,))
                raise ValueError('memory_pressure')
            launch.side_effect = pause
            boot.recover_tick()
            self.assertEqual(db.execute('SELECT status FROM layouts').fetchone()[0], 'blocked')


class GuardedRefresh(unittest.IsolatedAsyncioTestCase):
    async def test_offline_chrome_keeps_drafts_and_only_reloads_empty_background_editor(self):
        import shutil
        from playwright.async_api import async_playwright
        chrome = shutil.which('google-chrome') or shutil.which('chromium') or r'C:\Program Files\Google\Chrome\Application\chrome.exe'
        if not Path(chrome).is_file():
            self.skipTest('requires Chrome')
        html = """<script>window.WIZ_global_data={oPEP7c:'fixture@example.invalid',SNlM0e:1,FdrFJe:1}</script>
            <flow-prompt-box><div contenteditable="true"></div>
            <button><mat-icon>arrow_forward</mat-icon></button></flow-prompt-box>"""
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=chrome)
            try:
                page = await browser.new_page(service_workers='block')
                await page.route('**/*', lambda r: r.fulfill(body=html, content_type='text/html')
                                 if r.request.url == PROJECT else r.abort())
                await page.goto(PROJECT)
                session = await page.context.new_cdp_session(page)
                user = dict(account('a'), memory_refresh=True, memory_pid=12)
                flags = recovery.composer_expression(user['email'])
                actions = []
                with (patch.object(recovery, 'guard_live'), patch.object(recovery, 'focus_call', return_value={'pid': 13}),
                      patch.object(recovery, 'command', lambda ws, method, params=None: ws.send(method, params or {}))):
                    await page.locator('div').fill('keep')
                    await page.locator('div').blur()
                    await recovery.reload_fixed_project(session, user, flags, PROJECT, actions, 'ok')
                    self.assertEqual(await page.locator('div').inner_text(), 'keep')
                    self.assertEqual(actions, [])
                    await page.locator('div').fill('')
                    await page.locator('div').blur()
                    result = await recovery.reload_fixed_project(session, user, flags, PROJECT, actions, 'ok')
                    self.assertEqual(actions, ['memory_refresh'])
                    self.assertEqual(recovery.page_verdict(result), 'ok')
            finally:
                await browser.close()

    async def test_new_draft_during_native_focus_check_is_kept(self):
        flags = dict(origin=True, account=True, editor=True, path=PROJECT.split('.com')[1])
        def focus(*args):
            flags['draft'] = True
            return {'pid': 567}
        async def check(*args):
            return dict(flags)
        frame = dict(frameTree={'frame': {'url': PROJECT, 'loaderId': 'original'}})
        actions = []
        with (patch.object(recovery, 'guard_live'), patch.object(recovery, 'focus_call', side_effect=focus),
              patch.object(recovery, 'evaluate', check),
              patch.object(recovery, 'command', AsyncMock(return_value=frame)) as command):
            await recovery.reload_fixed_project(None, dict(account('a'), memory_refresh=True, memory_pid=12),
                                                'flags', PROJECT, actions, 'ok')
        self.assertEqual(actions, [])
        command.assert_awaited_once_with(None, 'Page.getFrameTree')

    async def test_fresh_editor_check_prevents_refresh_of_changed_or_foreground_page(self):
        state = dict(account=True, origin=True, editor=True, path=PROJECT.split('.com')[1])
        user = dict(account('a'), memory_refresh=True, memory_pid=12)
        for foreground, changes in [(12, {}), (None, {}), (13, {'draft': True}), (13, {'editing': True}),
                                    (13, {'busy': True}), (13, {'overlay': True}), (13, {'otherAccount': True}),
                                    (13, {'account': False}), (13, {'path': '/project/wrong'})]:
            frame = dict(frameTree={'frame': {'url': PROJECT, 'loaderId': 'original'}})
            actions = []
            with (self.subTest(foreground=foreground, changes=changes),
                  patch.object(recovery, 'guard_live'),
                  patch.object(recovery, 'focus_call', return_value={'pid': foreground}),
                  patch.object(recovery, 'evaluate', AsyncMock(return_value={**state, **changes})),
                  patch.object(recovery, 'command', AsyncMock(return_value=frame)) as command):
                await recovery.reload_fixed_project(None, user, 'flags', PROJECT, actions, 'ok')
                self.assertFalse(actions)
                command.assert_awaited_once_with(None, 'Page.getFrameTree')

    async def test_refresh_uses_exact_loader_and_checks_loaded_page(self):
        def frame(loader):
            return dict(frameTree={'frame': {'url': PROJECT, 'loaderId': loader}})
        actions = []
        state = dict(account=True, origin=True, editor=True, path=PROJECT.split('.com')[1])
        with (patch.object(recovery, 'guard_live'), patch.object(recovery, 'focus_call', return_value={'pid': 123}),
              patch.object(recovery, 'evaluate', AsyncMock(return_value=state)),
              patch.object(recovery.asyncio, 'sleep', AsyncMock()),
              patch.object(recovery, 'command', AsyncMock(side_effect=[frame('old'), {}, frame('new')])) as cmd):
            result = await recovery.reload_fixed_project(
                None, dict(account('a'), memory_refresh=True, memory_pid=12), 'flags', PROJECT, actions, 'ok')
        self.assertEqual(actions, ['memory_refresh'])
        cmd.assert_any_await(None, 'Page.reload', {'loaderId': 'old'})
        self.assertEqual(result, state)

    async def test_pending_jobs_and_memory_never_trigger_a_restart_loop(self):
        for reason in ('gemini_pending', 'memory_pressure'):
            with (patch.object(recovery.subprocess, 'check_output', return_value='inactive'),
                  patch.object(recovery, '_discover_chrome', return_value=None),
                  patch.object(recovery, 'guard_live'), patch('activation_browser.main', side_effect=ValueError(reason)),
                  patch.object(recovery, 'repair') as repair):
                result = await recovery.recover_account(account('a'), Mock(), {}, False, [], {}, 2,
                                                        asyncio.Lock(), asyncio.get_running_loop().time()+10)
                self.assertEqual(result, reason)
                self.assertNotIn(result, recovery.RETRYABLE_PAGE_STATES)
                repair.assert_not_called()
