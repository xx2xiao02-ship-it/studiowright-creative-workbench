import asyncio
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'packaging/ubuntu/snapshot/workbench'))
import flow_readiness_recovery as rec
from task_coordinator import Coordinator
from test_flow_regressions import fixture_directory


class BalanceRepair(unittest.IsolatedAsyncioTestCase):
    def test_only_recent_stale_panel_failures(self):
        row = dict(profile='a', balance_observed=10, balance_checked=time.time()-1,
                   balance_fresh=False, balance_error='Flow 账号详情暂未打开，保留上次余额并稍后重读。')
        state = {'account_insights': {'accounts': [row]}}
        self.assertTrue(rec.balance_fault(state, 'a'))
        self.assertIsNone(rec.balance_fault(state, 'b'))
        for change in (dict(balance_fresh=True), dict(balance_error='登录异常'), dict(balance_checked=1)):
            with patch.dict(row, change):
                self.assertIsNone(rec.balance_fault(state, 'a'))

    def test_restart_requires_new_error_and_is_bounded(self):
        with fixture_directory() as root:
            c = Coordinator(root)
            now = time.time()
            self.assertEqual(rec.balance_step(c,'a',(now-1,0),now),'reload')
            c.event('a',None,'balance_reload')
            self.assertIsNone(rec.balance_step(c,'a',(now-1,0),now+80))
            self.assertIsNone(rec.balance_step(c,'a',(now+5,0),now+10))
            self.assertEqual(rec.balance_step(c,'a',(now+5,0),now+80),'restart')
            c.event('a',None,'balance_restart')
            self.assertIsNone(rec.balance_step(Coordinator(root),'a',(now+100,0),now+120))
            self.assertEqual(rec.balance_step(c,'a',(now+2000,now+50),now+2001),'reload')

    async def test_account_scope_and_safe_page(self):
        account = dict(profile='a',repairable=True,email='a@example.invalid',balance_repair=True)
        project = '11111111-1111-4111-8111-111111111111'
        url = 'https://flow.google.com/project/'+project
        binding = dict(profile='a', binding_state='verified', project_url=url, account_key='a',
                       page_target='one', browser_pid=1,port=1234)
        tab = dict(id='one',url=url,webSocketDebuggerUrl='ws://127.0.0.1:1234/devtools/page/one')
        for page, tabs, step in [('draft',[tab],'reload'),('busy',[tab],'restart'),
                                 ('ok',[tab,tab],'restart'),('ok',[tab],'reload'),('ok',[tab],'restart')]:
            actions = []
            async def reload(ws, acct, expr, project_url, log, issue):
                log.append('reload')
            with patch('task_coordinator.Coordinator'), patch('shared_session_controller.state',return_value={}), \
                 patch.object(rec,'balance_fault',return_value=(50,0)), patch.object(rec,'balance_step',return_value=step), \
                 patch.object(rec,'inspect_page',AsyncMock(return_value=page)), patch.object(rec,'_pages',return_value=tabs), \
                 patch.object(rec,'guard_live',return_value=({project},set())), patch('websockets.connect',return_value=MagicMock()), \
                 patch.object(rec,'reload_fixed_project',side_effect=reload) as refresh, \
                 patch.object(rec,'restart_checked_page',AsyncMock(return_value=('ok',None))) as restart:
                await rec.repair_balance(account,binding,actions,asyncio.Lock())
                allowed = page == 'ok' and len(tabs)==1
                self.assertEqual(refresh.await_count,int(allowed and step=='reload'))
                self.assertEqual(restart.await_count,int(allowed and step=='restart'))
                self.assertEqual('balance_recheck' in actions,allowed)
