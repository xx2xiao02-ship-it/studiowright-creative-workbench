import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging/ubuntu/snapshot/workbench'))
from test_flow_regressions import fixture_directory
from task_coordinator import Coordinator, CoordinationBlocked
from live_pool import RealPool
from server import checks_need_draft_sync
import flow_readiness_recovery as recovery


class FlowRecoveryLoop(unittest.IsolatedAsyncioTestCase):
    def test_persistent_dispatch_hold_and_exact_release(self):
        with fixture_directory() as root:
            c = Coordinator(root)
            self.assertTrue(checks_need_draft_sync('draft', False))
            self.assertTrue(c.reconcile_draft('a', 'tab', 'draft'))
            c = Coordinator(root)
            self.assertIn('a', RealPool._flow_window_blocked(
                {'flow_coordination': {'windows': [c.window('a')]}}))
            with self.assertRaises(CoordinationBlocked):
                c.begin('a', 'next')
            self.assertFalse(c.reconcile_draft('a', 'other', 'ok'))
            self.assertTrue(checks_need_draft_sync('ok', True))
            self.assertTrue(c.reconcile_draft('a', 'tab', 'ok'))
            c.begin('a', 'next')
            self.assertFalse(c.reconcile_draft('a', 'tab', 'draft'))
            c.finish('a', 'next', False, reason='existing_flow_attachments')
            self.assertEqual(c.window('a')['state'], 'blocked_draft')
            c.reconcile_draft('a', 'tab', 'ok')
            c.begin('a', 'submitted')
            c.progress('a', 'submitted', 'submitting')
            c.finish('a', 'submitted', False, reason='existing_flow_draft')
            for verdict in ('draft', 'ok'):
                self.assertFalse(c.reconcile_draft('a', 'tab', verdict))
            self.assertEqual(c.window('a')['state'], 'result_unknown')

    async def test_restart_requires_idle_original_page(self):
        state = dict(account=True, origin=True, path='/project/test')
        self.assertTrue(recovery.restart_after_refresh('load_failed', ['reload']))
        self.assertFalse(recovery.restart_after_refresh('draft', ['reload']))
        self.assertFalse(recovery.restart_after_refresh('editor', ['reload', 'restart']))
        for change in ({'draft':True}, {'editing':True}, {'busy':True}, {'path':'/other'}, {}):
            actions = ['reload']
            with patch('websockets.connect', return_value=MagicMock()), patch.object(
                    recovery, 'evaluate', AsyncMock(return_value={**state, **change})), patch.object(
                    recovery, 'guard_live'), patch.object(recovery, 'restart_managed') as restart, patch.object(
                    recovery, 'candidate', AsyncMock()), patch.object(recovery.asyncio, 'sleep', AsyncMock()), patch.object(
                    recovery, 'repair', AsyncMock(return_value=('ok', None))):
                result = await recovery.restart_checked_page({}, {}, 'ws', 'expected',
                    'https://flow.google.com/project/test', actions, asyncio.Lock(), True, 'load_failed')
                self.assertEqual(restart.call_count, 0 if change else 1)
                self.assertEqual(result[0], 'load_failed' if change else 'ok')
