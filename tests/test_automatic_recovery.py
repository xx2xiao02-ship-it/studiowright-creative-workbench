import asyncio
from contextlib import closing
from io import BytesIO
import json
import sqlite3
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'packaging/ubuntu/snapshot/workbench'))
import flow_readiness_recovery as recovery
from test_flow_regressions import fixture_directory


class CreditWarningSafety(unittest.IsolatedAsyncioTestCase):
    async def test_credit_warning_before_typing_does_not_wait_for_a_missing_arrow(self):
        import provider_paste_hooks as hooks
        arrow = AsyncMock()
        warning = AsyncMock()
        warning.is_visible.return_value = True
        with patch.object(hooks, 'paste_and_submit_reserved', new_callable=AsyncMock) as paste:
            with self.assertRaisesRegex(hooks.InputNotSubmitted, '^pre_submit_failed:flow_insufficient_credits$'):
                await hooks.flow_submit(page=None, composer=None, submit_button=arrow, credits_warning=warning,
                                        target=None, prompt='test', queue=None, driver=None, reserved=True)
        paste.assert_not_awaited()
        arrow.is_visible.assert_not_awaited()
        arrow.click.assert_not_awaited()

    async def test_credit_warning_at_checkpoint_precedes_the_arrow_lookup(self):
        import provider_paste_hooks as hooks
        arrow = AsyncMock()
        warning = AsyncMock()
        warning.is_visible.side_effect = [False, True]
        async def typing(**kwargs):
            await kwargs['checkpoint']()
        with patch.object(hooks, 'paste_and_submit', side_effect=typing):
            with self.assertRaisesRegex(ValueError, '^flow_insufficient_credits$'):
                await hooks.flow_submit(page=None, composer=None, submit_button=arrow, credits_warning=warning,
                                        target=None, prompt='test', queue=None, driver=None)
        arrow.is_visible.assert_not_awaited()
        arrow.click.assert_not_awaited()


class AutomaticRecoverySafety(unittest.IsolatedAsyncioTestCase):
    async def test_expired_review_releases_the_hold_without_repairing_the_page(self):
        with fixture_directory() as directory:
            paths=types.SimpleNamespace(locks_dir=lambda: directory)
            actions=[]
            account=dict(profile='fixture',repairable=False,review_task='old',review_expired=True)
            with patch.object(recovery,'review_hold',return_value=True) as review, \
                 patch.object(recovery,'repair',AsyncMock()) as repair:
                result=await recovery.recover_account(account,paths,{},False,actions,{},10,None,None)
            self.assertEqual(result,'unconfirmed')
            self.assertEqual(actions,['release_expired_review'])
            review.assert_called_once_with(account,'old',expired=True)
            repair.assert_not_awaited()

    async def test_review_expiry_rechecks_age_identity_and_live_activity(self):
        from task_coordinator import Coordinator

        now=1800000000
        cases=(('expires at boundary',now-86400,'old','result_unknown',[],[],False,True),
               ('too recent',now-86399,'old','result_unknown',[],[],False,False),
               ('new owner',now-90000,'new','result_unknown',[],[],False,False),
               ('verification',now-90000,'old','needs_verification',[],[],False,False),
               ('running',now-90000,'old','result_unknown',[{'profile':'a','status':'running'}],[],False,False),
               ('remote login',now-90000,'old','result_unknown',[],[{'profile':'a'}],False,False),
               ('maintenance',now-90000,'old','result_unknown',[],[],True,False))
        for label,updated,owner,state,tasks,logins,maintenance,expected in cases:
            with self.subTest(label=label), fixture_directory() as directory:
                root=Path(directory)
                coordinator=Coordinator(root/'coordination')
                with closing(sqlite3.connect(coordinator.path)) as db, db:
                    db.execute('INSERT INTO windows VALUES(?,?,?,?,?,?)',('a','tab',owner,'submitted',state,updated))
                if maintenance:
                    (root/'maintenance').touch()
                with patch.object(recovery,'STATE',root), patch('task_coordinator.Coordinator',return_value=coordinator), \
                     patch('shared_session_controller.state',return_value={'tasks':tasks,'remote_logins':logins}), \
                     patch('time.time',return_value=now):
                    self.assertEqual(recovery.review_hold({'profile':'a'},'old',expired=True),expected)
                    self.assertFalse(recovery.review_hold({'profile':'a'},'old',expired=True))
                row=coordinator.window('a')
                self.assertEqual((row['task_id'],row['target_id'],row['state']),(owner,'tab','idle' if expected else state))
                self.assertEqual([e['action'] for e in coordinator.events('old')],
                                 ['readiness_review_expired'] if expected else [])

    async def test_independent_accounts_repair_in_parallel_with_a_limit(self):
        with fixture_directory() as directory:
            controller = types.ModuleType('shared_session_controller')
            controller.flow_runtime = lambda: (None, types.SimpleNamespace(locks_dir=lambda: directory))
            profiles = ['one', 'two', 'three', 'four', 'busy']
            accounts = [dict(profile=p, key='flow-account-'+p, email=p+'@example.invalid',
                             projects=[], review_task=None, repairable=True) for p in profiles]
            entered = set()
            peak = set()
            full = asyncio.Event()
            release = asyncio.Event()

            async def repair_account(account, *args, **kwargs):
                profile = account['profile']
                entered.add(profile)
                if len(entered) >= len(peak):
                    peak.clear()
                    peak.update(entered)
                if len(entered) == 3:
                    full.set()
                try:
                    await release.wait()
                    if profile == 'two':
                        raise ValueError('window changed')
                    return 'ok', None
                finally:
                    entered.remove(profile)

            with patch.dict(sys.modules, {'shared_session_controller': controller}), \
                 patch('flow_window_policy.Lifecycle'), \
                 patch('task_coordinator.Coordinator'), \
                 patch.object(recovery, 'inspect_page', AsyncMock(return_value='binding')), \
                 patch.object(recovery, 'repair', side_effect=repair_account), \
                 patch.object(recovery.subprocess, 'check_output', return_value='active'):
                run = asyncio.create_task(recovery.recover(dict(accounts=accounts, bindings=[], busy=['busy'])))
                try:
                    await asyncio.wait_for(full.wait(), timeout=3)
                    self.assertEqual(len(entered), 3)
                finally:
                    release.set()
                    result = await asyncio.wait_for(run, timeout=3)
            self.assertEqual(len(peak), 3)
            self.assertEqual({p: item['page'] for p, item in result.items()},
                             dict(one='ok', two='unconfirmed', three='ok', four='ok'))

    async def run_case(self, page='binding', busy=False, review=None, repairable=True, reset_draft=None,
                       maintenance=False, outcomes=None):
        with fixture_directory() as directory:
            controller=types.ModuleType('shared_session_controller')
            controller.flow_runtime=lambda:(None,types.SimpleNamespace(locks_dir=lambda:directory))
            account=dict(profile='fixture',key='flow-account-'+'a'*64,email='fixture@example.invalid',
                         projects=[],review_task=review,repairable=repairable)
            action=AsyncMock(return_value=('ok',None), side_effect=outcomes)
            probe=AsyncMock(side_effect=page) if isinstance(page, list) else AsyncMock(return_value=page)
            with patch.dict(sys.modules,{'shared_session_controller':controller}), \
                 patch('flow_window_policy.Lifecycle') as lifecycle, \
                 patch.object(recovery,'inspect_page',probe), \
                 patch.object(recovery,'repair',action), \
                 patch.object(recovery.asyncio,'sleep',AsyncMock()), \
                 patch('task_coordinator.Coordinator'), \
                 patch.object(recovery,'review_hold',return_value=False), \
                 patch.object(recovery,'operator_dispatch_paused',return_value=False), \
                 patch.object(recovery.subprocess,'check_output',return_value='active'):
                lifecycle.return_value.status.return_value=[]
                payload = dict(accounts=[account],bindings=[],busy=['fixture'] if busy else [],
                               safe_only=True,operator_dispatch_paused=maintenance)
                if reset_draft is not None:
                    payload['reset_draft'] = reset_draft
                result=await recovery.recover(payload)
            return result,action

    async def test_recoverable_page_uses_guarded_repair(self):
        result,action=await self.run_case()
        self.assertEqual(result['fixture']['page'],'ok')
        self.assertTrue(action.await_args.kwargs['safe_only'])

    async def test_connection_is_retried_and_stops_when_the_project_opens(self):
        result, action = await self.run_case(
            page=[ConnectionRefusedError(), TimeoutError(), 'binding'],
            outcomes=[ConnectionError(), TimeoutError(), ('ok', None)])
        self.assertEqual(result['fixture']['page'], 'ok')
        self.assertEqual(result['fixture']['attempts'], 3)
        self.assertEqual(action.await_count, 3)

    async def test_three_attempts_are_required_before_a_project_load_failure_is_reported(self):
        result, action = await self.run_case(page='load_failed', outcomes=[('load_failed', None)] * 3)
        self.assertEqual(result['fixture']['page'], 'load_failed')
        self.assertEqual(result['fixture']['attempts'], 3)
        self.assertEqual([call.args[1] for call in action.await_args_list], ['load_failed'] * 3)

    async def test_retries_stop_at_google_verification_or_an_account_in_use(self):
        for stop in ('verification_required', 'busy'):
            with self.subTest(stop=stop):
                result, action = await self.run_case(page=['load_failed', stop],
                                                     outcomes=[('load_failed', None), (stop, None)])
                self.assertEqual(result['fixture']['page'], stop)
                self.assertEqual(result['fixture']['attempts'], 2)
                self.assertEqual(action.await_count, 1 if stop == 'verification_required' else 2)

    async def test_running_tasks_and_unconfirmed_results_are_not_touched(self):
        for args in [dict(busy=True),dict(repairable=False)]:
            result,action=await self.run_case(**args)
            self.assertEqual(result,{})
            action.assert_not_awaited()

        result,action=await self.run_case(review='original-task')
        self.assertEqual(result['fixture']['page'],'unconfirmed')
        action.assert_not_awaited()

    async def test_plain_inspection_and_maintenance_do_not_reset_drafts(self):
        result,action=await self.run_case(page='draft')
        self.assertEqual(result['fixture']['page'],'draft')
        action.assert_not_awaited()
        result,action=await self.run_case(page='draft',reset_draft=False,maintenance=True)
        self.assertEqual(result['fixture']['page'],'draft')
        action.assert_not_awaited()
        result,action=await self.run_case(page='login',reset_draft=False)
        self.assertEqual(result['fixture']['page'],'login')
        action.assert_not_awaited()

    async def test_manual_reset_repairs_idle_drafts_only(self):
        result,action=await self.run_case(page='draft',reset_draft=True)
        self.assertEqual(result['fixture']['page'],'ok')
        self.assertTrue(action.await_args.kwargs['reset_draft'])
        for args in [dict(busy=True),dict(repairable=False),dict(review='original-task')]:
            _,action=await self.run_case(page='draft',reset_draft=True,**args)
            action.assert_not_awaited()

    async def test_manual_clear_does_not_restart_or_rebind_a_changed_page(self):
        for status in ('binding', 'busy', 'load_failed', 'ok'):
            result, action = await self.run_case(page=status, reset_draft=True)
            self.assertEqual(result['fixture']['page'], status)
            self.assertEqual(result['fixture']['attempts'], 1)
            action.assert_not_awaited()

    async def test_automatic_recovery_never_resets_an_unowned_draft(self):
        result,action=await self.run_case(page='draft',reset_draft=False)
        self.assertEqual(result['fixture']['page'],'draft')
        action.assert_not_awaited()
        for args in [dict(busy=True),dict(repairable=False),dict(review='original-task')]:
            _,action=await self.run_case(page='draft',reset_draft=False,**args)
            action.assert_not_awaited()

    async def test_duplicate_cleanup_retains_binding_and_requires_empty_project_or_home_pages(self):
        project='https://flow.google.com/project/11111111-1111-4111-8111-111111111111'
        account=dict(profile='fixture',key='flow-account-'+'a'*64,email='fixture@example.invalid')
        binding=dict(account_key='a'*64,browser_pid=123,port=9222,page_target='fixed',project_url=project)
        endpoint='ws://127.0.0.1:9222/devtools/page/copy'
        fixed=dict(id='fixed',url=project)
        empty=dict(origin=True,account=True,editor=True,path=project.removeprefix('https://flow.google.com'))
        home='https://flow.google.com/'
        empty_home=dict(origin=True,account=True,editor=False,path='/',emptyHome=True)
        cases = [(project, empty, 'ok'), (project, dict(empty,draft=True), 'unique'),
                 (project, dict(empty,busy=True), 'unique'), (home, empty_home, 'ok'),
                 (home+'?pli=1', empty_home, 'ok'),
                 (home+'?unrecognized=1', empty_home, 'unique'),
                 (home, dict(empty_home,emptyHome=False), 'unique'),
                 (home, dict(empty_home,overlay=True), 'unique'),
                 (home, dict(empty_home,account=False), 'unique'),
                 (home, dict(empty_home,draft=True), 'unique'),
                 (home+'about?returnUrl=%2Fproject%2Fother', empty_home, 'unique')]
        for url, state, expected in cases:
            with self.subTest(url=url, expected=expected, state=state):
                copy=dict(id='copy',url=url,webSocketDebuggerUrl=endpoint)
                fake_websockets=types.SimpleNamespace(connect=Mock(return_value=AsyncMock()))
                with patch.dict(sys.modules,websockets=fake_websockets), \
                     patch('flow_window_policy.Lifecycle') as lifecycle, \
                     patch('task_coordinator.Coordinator'), \
                     patch.object(recovery,'guard_live'), \
                     patch.object(recovery,'TaskWindowRegistry') as registry, \
                     patch.object(recovery,'inspect_page',AsyncMock(side_effect=['unique','unique','ok'])), \
                     patch.object(recovery,'_pages',side_effect=[[fixed,copy],[fixed,copy],[fixed]]), \
                     patch.object(recovery,'evaluate',AsyncMock(return_value=state)), \
                     patch.object(recovery,'command',AsyncMock()) as command:
                    registry.return_value.get.return_value=binding
                    actions=[]
                    self.assertEqual(await recovery.reconcile_fixed_window(account,binding,actions),expected)
                if expected=='ok':
                    self.assertEqual(actions,['close_duplicate'])
                    self.assertEqual(command.await_args.args[1:],('Page.close',))
                    lifecycle.return_value.observe.assert_called_once_with('fixture',1,1)
                else:
                    self.assertEqual(actions,[])
                    command.assert_not_awaited()
                    lifecycle.return_value.observe.assert_not_called()

    async def test_multiple_windows_reuse_exact_registered_task_target(self):
        account=dict(profile='fixture',key='flow-account-'+'a'*64)
        known=dict(browser_pid=123,port=9222,process_start='stamp',page_target='A',window_id=101,workspace=0)
        pages=[dict(id=x,webSocketDebuggerUrl='ws://127.0.0.1:9222/devtools/page/'+x) for x in ['A','B']]
        windows=[dict(id=x,workspace=0) for x in [101,102]]
        with patch.object(recovery,'registration',return_value=dict(pid=123,port=9222)), \
             patch.object(recovery,'process_identity',return_value=('fixture','stamp')), \
             patch.object(recovery,'_pages',return_value=pages), \
             patch.object(recovery,'focus_call',return_value=windows), \
             patch.object(recovery,'TaskWindowRegistry') as registry:
            registry.return_value.get.return_value=known
            current,page,_=await recovery.candidate(account)
        self.assertEqual(current['window_id'],101)
        self.assertEqual(page['id'],'A')

    async def test_candidate_recovers_with_only_flow_homes_after_fixed_tab_disappears(self):
        account = dict(profile='fixture', key='flow-account-'+'a'*64)
        project = 'https://flow.google.com/project/11111111-1111-4111-8111-111111111111'
        known = dict(browser_pid=123, port=9222, process_start='stamp', page_target='old',
                     window_id=101, workspace=0, binding_state='verified', project_url=project)
        home = 'https://flow.google.com/'
        pages = [dict(id=x, url=url, webSocketDebuggerUrl='ws://127.0.0.1:9222/devtools/page/'+x)
                 for x, url in [('B', home), ('A', home+'?pli=1')]]
        with patch.object(recovery, 'registration', return_value=dict(pid=123, port=9222)), \
             patch.object(recovery, 'process_identity', return_value=('fixture', 'stamp')), \
             patch.object(recovery, '_pages', return_value=pages) as tabs, \
             patch.object(recovery, 'focus_call', return_value=[dict(id=101, workspace=0)]), \
             patch.object(recovery, 'TaskWindowRegistry') as registry:
            registry.return_value.get.return_value = known
            current, page, _ = await recovery.candidate(account)
            self.assertEqual(current['page_target'], 'A')
            self.assertTrue(page['recovery_home'])
            tabs.assert_called_once_with('a'*64, 123, 9222, include_non_flow=True)
            tabs.return_value = [dict(pages[0], url=project), pages[1]]
            current, page, _ = await recovery.candidate(account)
            self.assertEqual(current['page_target'], 'B')
            self.assertTrue(page['recovery_home'])
            tabs.return_value = [pages[0], dict(pages[1], url=home+'about')]
            with self.assertRaisesRegex(ValueError, '^unique$'):
                await recovery.candidate(account)

    async def test_bound_gemini_tab_is_preserved_and_existing_flow_recovery_tab_is_reused(self):
        project = 'https://flow.google.com/project/11111111-1111-4111-8111-111111111111'
        account = dict(profile='fixture', key='flow-account-'+'a'*64)
        known = dict(account_key='a'*64, profile='fixture', browser_pid=123, port=9222,
                     process_start='stamp', page_target='old', window_id=101, workspace=0,
                     project_url=project, chrome_window=5)
        old = dict(id='old', url='https://gemini.google.com/app',
                   webSocketDebuggerUrl='ws://127.0.0.1:9222/devtools/page/old')
        new = dict(id='new', url=project, webSocketDebuggerUrl='ws://127.0.0.1:9222/devtools/page/new')
        fake_websockets = types.SimpleNamespace(connect=Mock(return_value=AsyncMock()))
        actions = []
        with patch.dict(sys.modules, websockets=fake_websockets), \
             patch.object(recovery, 'registration', return_value=dict(pid=123, port=9222)), \
             patch.object(recovery, 'process_identity', return_value=('fixture', 'stamp')), \
             patch.object(recovery, '_pages', side_effect=[[old], [old], [old, new], [old, new], [old, new]]), \
             patch.object(recovery, 'focus_call', return_value=[dict(id=101, workspace=0)]), \
             patch.object(recovery, 'TaskWindowRegistry') as registry, \
             patch.object(recovery, 'guard_live', return_value=({project.rsplit('/', 1)[1]}, set())), \
             patch.object(recovery, 'command', AsyncMock(side_effect=[
                 dict(windowId=5), dict(targetId='new'), dict(windowId=5), dict(windowId=5), dict(windowId=5)])) as command, \
             patch.object(recovery.asyncio, 'sleep', AsyncMock()):
            registry.return_value.get.return_value = known
            original, page, endpoint = await recovery.candidate(account)
            self.assertEqual(page, old)
            for _ in range(2):
                current, opened, _ = await recovery.reopen_alongside_gemini(account, original, page, endpoint, known, actions)
                self.assertEqual(current['page_target'], 'new')
                self.assertEqual(opened['recovery_chrome_window'], 5)
        self.assertEqual(actions, ['reopen_project_in_new_tab'])
        self.assertEqual([call.args[1] for call in command.await_args_list],
                         ['Browser.getWindowForTarget', 'Target.createTarget', 'Browser.getWindowForTarget',
                          'Browser.getWindowForTarget', 'Browser.getWindowForTarget'])
        self.assertEqual(command.await_args_list[1].args[2], dict(url=project, background=True))

    async def test_spare_blank_native_window_recovers_without_touching_gemini(self):
        project = 'https://flow.google.com/project/11111111-1111-4111-8111-111111111111'
        account = dict(profile='fixture', key='flow-account-'+'a'*64)
        current = dict(account_key='a'*64, profile='fixture', browser_pid=123, port=9222,
                       process_start='stamp', page_target='old', window_id=101, workspace=0)
        binding = dict(current, project_url=project, chrome_window=5)
        gemini = dict(id='old', url='https://gemini.google.com/app')
        spare = dict(id='spare', url='about:blank', webSocketDebuggerUrl='ws://127.0.0.1:9222/devtools/page/spare')
        opened = dict(spare, url=project)
        blank_frame = {'frameTree': {'frame': {'id': 'blank', 'url': 'about:blank', 'loaderId': 'same'}}}
        for empty in (True, False):
            actions = []
            fake_websockets = types.SimpleNamespace(connect=Mock(return_value=AsyncMock()))
            with patch.dict(sys.modules, websockets=fake_websockets), \
                 patch.object(recovery, 'TaskWindowRegistry') as registry, \
                 patch.object(recovery, '_pages', side_effect=[[gemini, spare], [gemini, opened]]), \
                 patch.object(recovery, 'focus_call', return_value=[dict(id=101, workspace=0), dict(id=102, workspace=1)]), \
                 patch.object(recovery, 'guard_live', return_value=({project.rsplit('/', 1)[1]}, set())), \
                 patch.object(recovery, 'command', AsyncMock(side_effect=[
                     dict(windowId=5), dict(windowId=6), blank_frame, blank_frame, {}])) as command, \
                 patch.object(recovery, 'evaluate', AsyncMock(return_value=empty)):
                registry.return_value.get.return_value = binding
                route = recovery.reopen_alongside_gemini(account, current, gemini, 'gemini-endpoint', binding, actions)
                if empty:
                    updated, page, endpoint = await route
                    self.assertEqual((updated['window_id'], updated['workspace'], updated['page_target']), (102, 1, 'spare'))
                    self.assertEqual(page['recovery_chrome_window'], 6)
                    self.assertEqual(endpoint, spare['webSocketDebuggerUrl'])
                    self.assertEqual(command.await_args.args[1:], ('Page.navigate', {'url': project, 'frameId': 'blank'}))
                    self.assertEqual(actions, ['reopen_project_in_blank_tab'])
                else:
                    with self.assertRaisesRegex(ValueError, '^unique$'):
                        await route
                    self.assertEqual(actions, [])
                    self.assertNotIn('Page.navigate', [call.args[1] for call in command.await_args_list])


    async def test_bounded_no_output_evidence_is_distinct_from_a_generic_timeout(self):
        task=dict(status='failed',error='no image reply within 240 s, and no new image is in the project',
                  result={'source_jobs':[dict(status='failed',media_ids=[],files=[])]})
        self.assertTrue(recovery.failed_without_result(task))
        task['error']='connection timeout'
        self.assertFalse(recovery.failed_without_result(task))
        task['error']='no image reply within 240 s, and no new image is in the project'
        task['result']['source_jobs'][0]['media_ids']=['existing-media']
        self.assertFalse(recovery.failed_without_result(task))

    async def test_responsive_restart_requires_the_single_owned_task_page(self):
        binding=dict(profile='fixture',browser_pid=123,account_key='a'*64,port=9222,
                     process_start='stamp',page_target='A',window_id=101)
        for tabs,allowed in [([dict(type='page',id='A')],True),
                             ([dict(type='page',id='A'),dict(type='page',id='manual')],False)]:
            with patch.object(recovery.subprocess,'check_output',return_value='123'), \
                 patch.object(recovery.subprocess,'run') as restart, \
                 patch.object(recovery,'process_identity',return_value=('fixture','stamp')), \
                 patch.object(recovery,'focus_call',return_value=[dict(id=101)]), \
                 patch.object(recovery,'build_opener') as opener:
                opener.return_value.open.side_effect=[BytesIO(b'{}'),BytesIO(json.dumps(tabs).encode())]
                if allowed:
                    recovery.restart_managed(binding,allow_responsive=True)
                    restart.assert_called_once()
                else:
                    with self.assertRaisesRegex(ValueError,'restart_not_safe'):
                        recovery.restart_managed(binding,allow_responsive=True)
                    restart.assert_not_called()
