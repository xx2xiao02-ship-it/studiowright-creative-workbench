import json,os,sys,tempfile,time,unittest,uuid
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace as S
from unittest.mock import Mock,patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'packaging/ubuntu/snapshot/workbench'))
from gemini_effort import resolve,DEFAULT,DEFAULT_TEXT_MODEL,NEON_FAMILY,HELIUM_FAMILY,HYDROGEN_FAMILY,CARBON_FAMILY,THOUGHT_LEVELS,text_model_options
from official_runtime import OfficialRuntime
from official_pool import OfficialPool,account_quota_restriction
from server import make_handler
from unified_api import allowed_route, handler_for
from live_pool import Conflict,RealPool
from dispatch_limit import DispatchBusy
import test_gemini_stability as fixtures
from test_flow_regressions import fixture_directory

class Effort(unittest.TestCase):
    @patch('official_pool.reader_for')
    def test_confirmed_gemini_quota_limit_does_not_block_opus_with_fresh_quota(self,reader_for):
        key='a'*64
        opus='claude-opus-5-5-medium'
        now=time.time()
        current={'status':'ok','identity_matched':True,'checked_at':now,
                 'weekly':{'remaining_percent':0,'reset_at':now+3600},
                 'partner_quota':{'five_hour':{'remaining_percent':95},'weekly':{'remaining_percent':97}}}
        reader_for.return_value.cached_accounts.return_value={key:current}
        items=[{'key':'flow-account-'+key}]
        with fixture_directory() as directory, closing(RealPool(directory,directory)) as pool:
            official=pool.official
            official.runtime=S(inventory=lambda:{key:True},text_models=lambda:{key:{opus,DEFAULT_TEXT_MODEL}})
            with pool.connection() as db:
                db.execute('INSERT INTO official_account_blocks VALUES(?,?,?)',(key,'quota_or_rate_limit',now-20))
            def entries():
                return {row['model']:row for row in official.model_catalog(items)['models']}
            catalogue=entries()
            self.assertEqual(catalogue[opus]['available_accounts'],1)
            self.assertEqual(catalogue[DEFAULT_TEXT_MODEL]['available_accounts'],0)
            job,_=official.generate(key,'test',str(uuid.uuid4()),items,model=opus,fallback_model=False)
            claimed=official.claim()
            self.assertEqual((claimed['request_id'],claimed['model'],claimed['account_key']),
                             (job['request_id'],opus,key))
            current['partner_quota']['weekly']['remaining_percent']=0
            self.assertEqual(entries()[opus]['available_accounts'],0)
            current['partner_quota']['weekly']['remaining_percent']=97
            current['checked_at']=now-30
            self.assertEqual(entries()[opus]['available_accounts'],0)
            current['checked_at']=now
            with pool.connection() as db:
                db.execute("UPDATE official_account_blocks SET reason='verification_required' WHERE account_key=?",(key,))
            self.assertEqual(entries()[opus]['blocked_accounts'],{'verification_required':1})

    @patch('official_pool.reader_for')
    def test_automatic_followup_stays_pinned_until_safe_to_move(self,reader_for):
        first, second, wrong_tier = (letter*64 for letter in 'abc')
        model = HYDROGEN_FAMILY+'-high'
        quotas = {}
        reader_for.return_value.cached_accounts.side_effect=lambda keys:{k:quotas.get(k,{}) for k in keys}
        with fixture_directory() as directory, closing(RealPool(directory,directory)) as pool:
            official=pool.official
            official.runtime=S(inventory=lambda:dict.fromkeys((first,second,wrong_tier),True),
                               text_models=lambda:{first:{model},second:{model},wrong_tier:{DEFAULT_TEXT_MODEL}})
            official.priority_order=lambda keys:sorted(keys)
            items=[{'key':'flow-account-'+key} for key in (first,second,wrong_tier)]
            initial,_=official.generate('auto','必须保留 CEDAR-271',str(uuid.uuid4()),items,model=model)
            job=official.claim()
            official.finish(job,{'submitted':True,'status':'completed','response':'已确认',
                                 'native':str(uuid.uuid4())})
            cid=initial['conversation_id']
            self.assertTrue(pool.conversation(cid)['auto_switch'])
            rid=str(uuid.uuid4())
            queued,_=official.generate('auto','继续',rid,items,conversation_id=cid)
            self.assertEqual((queued['account_key'],queued['model']),(first,model))
            job=official.claim()
            self.assertTrue(job['native_before'])
            self.assertIsNone(job['context_prompt'])
            official.finish(job,{'submitted':True,'status':'failed','reason':'quota_or_rate_limit'})
            job=official.claim()
            self.assertEqual((job['request_id'],job['account_key'],job['model'],job['ordinal']),(rid,second,model,2))
            self.assertIsNone(job['native_before'])
            self.assertIn('CEDAR-271',job['context_prompt'])
            official.finish(job,{'submitted':True,'status':'completed','response':'CEDAR-271',
                                 'native':str(uuid.uuid4())})
            with pool.connection() as db:
                db.execute("UPDATE requests SET selection='manual' WHERE request_id=?",(rid,))
            self.assertTrue(pool.conversation(cid)['auto_switch'])
            with self.assertRaises(Conflict):
                official.generate(first,'锁定原账号',str(uuid.uuid4()),items,conversation_id=cid)
            self.assertFalse(official.generate('auto','继续',rid,items,conversation_id=cid)[1])

    @patch('official_pool.reader_for')
    def test_automatic_followup_reroutes_before_provider_submission(self,reader_for):
        first, second = 'a'*64,'b'*64
        quotas={}
        reader_for.return_value.cached_accounts.side_effect=lambda keys:{k:quotas.get(k,{}) for k in keys}
        with fixture_directory() as directory, closing(RealPool(directory,directory)) as pool:
            official=pool.official
            official.runtime=S(inventory=lambda:{first:True,second:True},
                               text_models=lambda:{first:{DEFAULT_TEXT_MODEL},second:{DEFAULT_TEXT_MODEL}})
            official.priority_order=lambda keys:sorted(keys)
            items=[{'key':'flow-account-'+key} for key in (first,second)]
            initial,_=official.generate('auto','plan',str(uuid.uuid4()),items,model=DEFAULT_TEXT_MODEL)
            official.finish(official.claim(),{'submitted':True,'status':'completed','response':'previous-plan',
                                              'native':str(uuid.uuid4())})
            continued,_=official.generate('auto','continue',str(uuid.uuid4()),items,conversation_id=initial['conversation_id'])
            self.assertEqual(continued['account_key'],first)
            quotas[first]={'status':'ok','checked_at':time.time(),'weekly':{'remaining_percent':0}}
            job=official.claim()
            self.assertEqual((job['account_key'],job['model'],job['ordinal']),(second,DEFAULT_TEXT_MODEL,1))
            self.assertIsNone(job['native_before'])
            self.assertIn('previous-plan',job['context_prompt'])

    def test_partner_and_fixed_models_use_the_exact_provider_options(self):
        partner = 'claude-sonnet-5-5-high'
        fixed = 'gemini-pro-orchestrator-neon'
        quota = {'status': 'ok', 'checked_at': time.time(), 'weekly': {'remaining_percent': 0}}
        self.assertEqual(resolve('claude-sonnet-5-5', 'high'), partner)
        self.assertEqual(resolve(fixed), fixed)
        with self.assertRaises(ValueError):
            resolve(fixed, 'high')
        with self.assertRaises(ValueError):
            resolve('gpt-oss-120b', 'high')
        options = {row['id']: row for row in text_model_options([partner, fixed])}
        self.assertEqual(options[partner]['quota_group'], 'partner')
        self.assertIsNone(options[fixed]['effort'])
        self.assertNotIn('claude-sonnet-5-5-low', options)
        self.assertIsNone(account_quota_restriction(partner, quota, time.time()))
        self.assertEqual(account_quota_restriction(fixed, quota, time.time()), 'quota_exhausted')

    @patch('official_pool.reader_for')
    def test_exact_model_catalog_and_rejected_submission_use_the_same_account_scope(self, reader_for):
        self.assertEqual(allowed_route('GET', '/api/gemini/models'), 'workbench')
        self.assertIsNone(allowed_route('POST', '/api/gemini/models'))
        self.assertIsNone(allowed_route('GET', '/api/gemini/models?account=a'))
        medium, quota_limit, verification, paused, authorization, outsider = (char * 64 for char in 'abcdef')
        high = HYDROGEN_FAMILY + '-high'
        middle = HYDROGEN_FAMILY + '-medium'
        quota = {
            quota_limit: {'status': 'ok', 'checked_at': time.time(), 'weekly': {'remaining_percent': 0}},
            verification: {'status': 'verification_required'},
        }
        reader_for.return_value.cached_accounts.side_effect = lambda keys: {key: quota.get(key, {}) for key in keys}
        with fixture_directory() as directory, closing(RealPool(directory, directory)) as pool:
            official = pool.official
            official.runtime = S(
                inventory=lambda: {key: key != authorization for key in (medium, quota_limit, verification, paused, authorization, outsider)},
                text_models=lambda: {medium: {middle}, **{key: {high} for key in (quota_limit, verification, paused, authorization, outsider)}},
            )
            items = [{'key': 'flow-account-' + key} for key in (medium, quota_limit, verification, paused, authorization)]
            with pool.connection() as db:
                db.execute('INSERT INTO account_preferences(account_key,gemini_enabled) VALUES(?,0)', (paused,))
                db.execute('INSERT INTO official_account_blocks VALUES(?,?,?)', (quota_limit, 'quota_or_rate_limit', time.time()))
            catalog = official.model_catalog(items)
            entries = {row['model']: row for row in catalog['models']}
            self.assertEqual(catalog['accounts'], 5)
            self.assertEqual(entries[middle]['available_accounts'], 1)
            self.assertEqual(entries[high], {
                'model': high, 'registered_accounts': 4, 'available_accounts': 0,
                'blocked_accounts': {'quota_exhausted': 1, 'verification_required': 1,
                                     'dispatch_paused': 1, 'authorization_not_ready': 1},
            })
            source = S(snapshot=lambda *, submission: {'real_accounts': {'available': submission, 'items': items}})
            backend = make_handler(source, real_pool=pool, coordinator=object())
            test_keys = S(allows=lambda token: token == 'fixture')
            request = str(uuid.uuid4())
            with ThreadingHTTPServer(('127.0.0.1', 0), backend) as workbench:
                gateway = handler_for(test_keys, upstream_port=workbench.server_port)
                with ThreadingHTTPServer(('127.0.0.1', 0), gateway) as api:
                    threads = [Thread(target=server.serve_forever, daemon=True) for server in (workbench, api)]
                    for thread in threads:
                        thread.start()
                    try:
                        with closing(HTTPConnection('127.0.0.1', api.server_port, timeout=5)) as http:
                            auth = {'Authorization': 'Bearer fixture'}

                            def call(method, path, body=None, headers=None):
                                http.request(method, path, body, headers or {})
                                response = http.getresponse()
                                return response.status, json.loads(response.read())

                            self.assertEqual(call('GET', '/api/gemini/models')[0], 401)
                            status, body = call('GET', '/api/gemini/models', headers=auth)
                            self.assertEqual(status, 200)
                            self.assertEqual(body['models'], catalog['models'])
                            conversation = pool.create_conversation('fixture')
                            message = {'account': 'auto', 'prompt': 'test', 'model': high,
                                       'fallback_model': False, 'conversation_id': conversation['id']}
                            status, body = call('POST', '/api/real-pool/chat', json.dumps(message),
                                                auth | {'Content-Type': 'application/json', 'Idempotency-Key': request})
                            self.assertEqual(status, 409)
                            self.assertEqual(body['code'], 'gemini_model_unavailable')
                            self.assertEqual(body['availability'], entries[high])
                            missing = message | {'model': CARBON_FAMILY + '-high'}
                            status, body = call('POST', '/api/real-pool/chat', json.dumps(missing),
                                                auth | {'Content-Type': 'application/json', 'Idempotency-Key': request})
                            self.assertEqual(status, 409)
                            self.assertEqual(body['availability']['registered_accounts'], 0)
                            self.assertEqual(body['availability']['blocked_accounts'], {})
                            self.assertIn('没有账号登记', body['error'])
                    finally:
                        api.shutdown()
                        workbench.shutdown()
                        for thread in threads:
                            thread.join()
            with pool.connection() as db:
                self.assertIsNone(db.execute('SELECT 1 FROM requests WHERE request_id=?', (request,)).fetchone())

    def test_supported_and_fallback(self):
        for level in ('low','medium','high'):
            self.assertEqual(resolve(effort=level),'gemini-3.8-flash-'+level)
        for invalid in (None,'','max','HIGH',False,123,{},[]):
            self.assertEqual(resolve(effort=invalid),DEFAULT)

    def test_model_and_effort_resolve_and_only_configured_advanced_options_are_advertised(self):
        for family in (NEON_FAMILY,HELIUM_FAMILY,HYDROGEN_FAMILY):
            self.assertEqual(resolve(family),family+'-high')
            for effort in THOUGHT_LEVELS:
                self.assertEqual(resolve(family,effort),family+'-'+effort)
            with self.assertRaises(ValueError):
                resolve(family+'-high','low')
        with self.assertRaises(ValueError):
            resolve(NEON_FAMILY+'-typo','typo')
        self.assertEqual(OfficialRuntime._text_models({'neon_text_enabled':True}),{NEON_FAMILY+'-high'})
        configured=OfficialRuntime._text_models({'neon_text_enabled':True,'advanced_text_models':[HYDROGEN_FAMILY+'-xhigh','invalid']})
        self.assertEqual([row['id'] for row in text_model_options(configured)],[
            HYDROGEN_FAMILY+'-xhigh',
        ])

    def test_helium_uses_official_ids_and_shared_gemini_quota(self):
        self.assertEqual(resolve('gemini-helium'), 'gemini-helium-high')
        self.assertEqual(DEFAULT_TEXT_MODEL, 'gemini-4-hydrogen-medium')
        ids = ['gemini-helium-'+level for level in ('low','medium','high','xhigh')]
        self.assertEqual([resolve(model) for model in ids],ids)
        self.assertEqual(text_model_options(ids[3:]), [
            {'id':ids[3],'family':'gemini-helium','label':'Gemini Helium','effort':'xhigh'}])
        for invalid in ('gemini-4-helium','gemini-helium-minimal','gemini-helium-extra'):
            with self.assertRaises(ValueError):
                resolve(invalid)
        quota={'status':'ok','checked_at':time.time(),'weekly':{'remaining_percent':0}}
        self.assertEqual(account_quota_restriction(ids[2],quota,time.time()),'quota_exhausted')

    @unittest.skipUnless(os.name=='posix','Workbench account pool requires Linux')
    @patch('official_pool.reader_for')
    def test_helium_exact_registration_dispatch_and_optional_fallback(self,reader_for):
        a,b='a'*64,'b'*64
        models={a:{DEFAULT_TEXT_MODEL}, b:{'gemini-helium-high'}}
        reader_for.return_value.cached_accounts.return_value={}
        with fixture_directory() as directory, closing(RealPool(directory,directory)) as pool:
            official=pool.official
            official.runtime=S(inventory=lambda:dict.fromkeys(models,True),text_models=lambda:models)
            items=[{'key':'flow-account-'+key} for key in models]
            catalog={r['model']:r['available_accounts'] for r in official.model_catalog(items)['models']}
            self.assertEqual([catalog['gemini-helium-'+level] for level in THOUGHT_LEVELS],[0,0,1,0])
            def request(**kwargs):
                return official.generate('auto','fixture',str(uuid.uuid4()),items,public_request=True,
                                         model='gemini-helium',**kwargs)[0]
            with self.assertRaises(DispatchBusy):
                request(effort='medium',fallback_model=False)
            with self.assertRaisesRegex(ValueError,'仅支持 Hydrogen'):
                request(image_analysis=True,attachments=[{'index':0,'extension':'jpg','sha256':'b'*64}])
            result=request(fallback_model=False)
            self.assertEqual((result['account_key'],result['model']),(b,'gemini-helium-high'))
            self.assertNotIn('fallback',result)
            fallback=request(effort='medium')
            self.assertEqual((fallback['account_key'],fallback['model']),(a,DEFAULT_TEXT_MODEL))
            self.assertTrue(fallback['fallback']['used'])

    def test_carbon_accepts_three_levels_and_advertises_only_enabled_levels(self):
        self.assertEqual(resolve(CARBON_FAMILY), CARBON_FAMILY+'-medium')
        for effort in ('low','medium','high'):
            model=CARBON_FAMILY+'-'+effort
            self.assertEqual(resolve(CARBON_FAMILY,effort), model)
            self.assertEqual(resolve(model), model)
            self.assertEqual(resolve(model,effort), model)
        for model,effort in ((CARBON_FAMILY,'xhigh'),(CARBON_FAMILY+'-xhigh',None),
                             (CARBON_FAMILY+'-high','medium')):
            with self.assertRaises(ValueError):
                resolve(model,effort)
        enabled=OfficialRuntime._text_models({'advanced_text_models':[CARBON_FAMILY+'-low',CARBON_FAMILY+'-xhigh']})
        self.assertEqual(
            [option for option in text_model_options(enabled) if option['family']==CARBON_FAMILY],
            [{'id':CARBON_FAMILY+'-low','family':CARBON_FAMILY,'label':'Gemini 4 Carbon','effort':'low'}],
        )

    @unittest.skipUnless(os.name=='posix','Workbench account pool requires Linux')
    @patch('official_pool.reader_for')
    def test_carbon_auto_and_continuation_select_only_enrolled_accounts(self,reader_for):
        standard, carbon=('a'*64,'b'*64)
        models={standard:{DEFAULT_TEXT_MODEL},carbon:{CARBON_FAMILY+'-medium',CARBON_FAMILY+'-high'}}
        reader_for.return_value.cached_accounts.return_value={}
        with fixture_directory() as directory, closing(RealPool(directory,directory)) as pool:
            official=pool.official
            official.runtime=S(inventory=lambda:dict.fromkeys(models,True),text_models=lambda:models)
            items=[{'key':'flow-account-'+key} for key in models]
            with self.assertRaises(DispatchBusy):
                official.generate('auto','unsupported level',str(uuid.uuid4()),items,model=CARBON_FAMILY,effort='low')
            rid=str(uuid.uuid4())
            result,_=official.generate('auto','new Carbon chat',rid,items,model=CARBON_FAMILY)
            self.assertEqual((result['account_key'],result['model']),(carbon,CARBON_FAMILY+'-medium'))
            self.assertFalse(result['fallback']['used'])
            conversation=result['conversation_id']
            native={'channel':'official_antigravity_cli','model':result['model'],'official_conversation_id':str(uuid.uuid4())}
            with pool.connection() as db:
                db.execute("UPDATE requests SET status='completed' WHERE request_id=?",(rid,))
                db.execute('UPDATE conversations SET native_json=? WHERE id=?',(json.dumps(native),conversation))
            follow_up,_=official.generate('auto','follow-up',str(uuid.uuid4()),items,
                                          conversation_id=conversation,effort='high')
            self.assertEqual((follow_up['account_key'],follow_up['model']),(carbon,CARBON_FAMILY+'-high'))

    def test_advanced_models_require_explicit_supported_account_and_are_text_only(self):
        pool=OfficialPool.__new__(OfficialPool)
        pool.pool=S(conversation_id=Mock(),allowed=Mock())
        neon=NEON_FAMILY+'-high'
        pool.runtime=S(inventory=lambda:{'ready':True},text_models=lambda:{'enabled':{neon}})
        with self.assertRaisesRegex(ValueError,'仅用于文字'):
            pool.generate('enabled','test','request',[],model=neon,readiness_probe=True)
        with self.assertRaisesRegex(ValueError,'未开通'):
            pool.generate('other','test','request',[],model=neon)
        with self.assertRaisesRegex(ValueError,'未开通'):
            pool.generate('enabled','test','request',[],model=HYDROGEN_FAMILY)

    @unittest.skipUnless(os.name=='posix','Workbench account pool requires Linux')
    @patch('official_pool.reader_for')
    def test_advanced_auto_prefers_the_first_supported_account_until_quota_changes(self,reader_for):
        a,b,standard=('a'*64,'b'*64,'c'*64)
        keys=(a,b,standard)
        models={a:{NEON_FAMILY+'-high',HYDROGEN_FAMILY+'-low',DEFAULT_TEXT_MODEL},b:{NEON_FAMILY+'-high'}}
        quotas={}
        reader_for.return_value.cached_accounts.side_effect=lambda keys:{k:quotas.get(k,{}) for k in keys}
        with tempfile.TemporaryDirectory() as directory:
            pool=RealPool(directory,directory)
            official=pool.official
            official.runtime=S(inventory=lambda:dict.fromkeys(keys,True),text_models=lambda:models)
            items=[{'key':'flow-account-'+k} for k in keys]
            def send(model, rid=None):
                request=rid or str(uuid.uuid4())
                return official.generate('auto','test',request,items,model=model)
            rid=str(uuid.uuid4())
            self.assertEqual(send(NEON_FAMILY,rid)[0]['account_key'],a)
            self.assertFalse(send(NEON_FAMILY,rid)[1])
            self.assertEqual(send(DEFAULT)[0]['account_key'],a)
            self.assertEqual(send(NEON_FAMILY)[0]['account_key'],a)
            self.assertEqual(send(HYDROGEN_FAMILY+'-low')[0]['account_key'],a)
            quotas[a]={'status':'ok','checked_at':time.time(),'five_hour':{'remaining_percent':0}}
            self.assertEqual(send(NEON_FAMILY)[0]['account_key'],b)
            with self.assertRaises(DispatchBusy):
                official.generate('auto','test',str(uuid.uuid4()),items,
                                  model=HYDROGEN_FAMILY+'-low',fallback_model=False)
            claimed=official.claim()
            self.assertEqual((claimed['request_id'],claimed['account_key'],claimed['model']), (rid,b,NEON_FAMILY+'-high'))

    @unittest.skipUnless(os.name=='posix','Workbench account pool requires Linux')
    @patch('official_pool.reader_for')
    def test_advanced_auto_continuation_moves_only_when_allowed(self,reader_for):
        first,second=('a'*64,'b'*64)
        reader_for.return_value.cached_accounts.return_value={}
        models={key:{NEON_FAMILY+'-high',NEON_FAMILY+'-low'} for key in (first,second)}
        with tempfile.TemporaryDirectory() as directory:
            pool=RealPool(directory,directory)
            official=pool.official
            official.runtime=S(inventory=lambda:{first:True,second:True},text_models=lambda:models)
            items=[{'key':'flow-account-'+k} for k in models]
            rid=str(uuid.uuid4())
            request,_=official.generate('auto','first',rid,items,model=NEON_FAMILY)
            conversation=request['conversation_id']
            native={'channel':'official_antigravity_cli','model':NEON_FAMILY+'-high','official_conversation_id':str(uuid.uuid4())}
            with pool.connection() as db:
                db.execute("UPDATE requests SET status='completed' WHERE request_id=?",(rid,))
                db.execute('UPDATE conversations SET native_json=? WHERE id=?',(json.dumps(native),conversation))
            def continue_chat(retry_policy=None):
                return official.generate('auto','follow up',str(uuid.uuid4()),items,conversation_id=conversation,
                                         model=NEON_FAMILY,effort='low',retry_policy=retry_policy)
            reader_for.return_value.cached_accounts.return_value={first:{'status':'verification_required'}}
            with self.assertRaises(DispatchBusy):
                continue_chat('never')
            result,_=continue_chat()
            self.assertEqual(result['account_key'],second)
            self.assertEqual(result['model'],NEON_FAMILY+'-low')

    @unittest.skipUnless(os.name=='posix','Workbench account pool requires Linux')
    @patch('official_pool.reader_for')
    def test_default_hydrogen_is_quota_aware_and_replay_keeps_original_request(self,reader_for):
        standard, hydrogen = ('a'*64, 'b'*64)
        models = {hydrogen: {DEFAULT_TEXT_MODEL}}
        quotas = {}
        reader_for.return_value.cached_accounts.side_effect = lambda keys: {k:quotas.get(k,{}) for k in keys}
        with fixture_directory() as directory, closing(RealPool(directory,directory)) as pool:
            official=pool.official
            official.runtime=S(inventory=lambda:{standard:True,hydrogen:True},text_models=lambda:models)
            items=[{'key':'flow-account-'+key} for key in (standard,hydrogen)]
            rid=str(uuid.uuid4())
            result,_=official.generate('auto','default',rid,items)
            self.assertEqual((result['model'],result['account_key']),(DEFAULT_TEXT_MODEL,hydrogen))
            self.assertNotIn('fallback',result)
            quotas[hydrogen]={'status':'ok','checked_at':time.time(),'weekly':{'remaining_percent':0}}
            self.assertFalse(official.generate('auto','default',rid,items)[1])
            with self.assertRaises(DispatchBusy):
                official.generate('auto','quota depleted',str(uuid.uuid4()),items,fallback_model=False)
            with self.assertRaises(DispatchBusy):
                official.generate('auto','no retired reserve',str(uuid.uuid4()),items)
            self.assertIsNone(official.claim())
            self.assertEqual(pool.get(rid)['status'],'failed')

    @unittest.skipUnless(os.name=='posix','Workbench account pool requires Linux')
    @patch('official_pool.reader_for')
    def test_legacy_flash_replay_is_readable_and_follow_up_is_rejected(self,reader_for):
        key='a'*64
        reader_for.return_value.cached_accounts.return_value={}
        with fixture_directory() as directory, closing(RealPool(directory,directory)) as pool:
            official=pool.official
            official.runtime=S(inventory=lambda:{key:True},text_models=lambda:{key:{DEFAULT_TEXT_MODEL}})
            items=[{'key':'flow-account-'+key}]
            rid=str(uuid.uuid4())
            result,_=official.generate('auto','legacy prompt',rid,items,model=DEFAULT)
            conversation=result['conversation_id']
            saved={'channel':'official_antigravity_cli','model':DEFAULT,'official_conversation_id':str(uuid.uuid4())}
            with pool.connection() as db:
                db.execute("UPDATE requests SET status='completed' WHERE request_id=?",(rid,))
                db.execute('UPDATE conversations SET native_json=? WHERE id=?',(json.dumps(saved),conversation))
                db.execute('UPDATE official_jobs SET model=? WHERE request_id=?',(DEFAULT,rid))
            replay,created=official.generate('auto','legacy prompt',rid,items)
            self.assertFalse(created)
            self.assertEqual(replay['model'],DEFAULT)
            with self.assertRaisesRegex(Conflict,'下线'):
                official.generate('auto','follow up',str(uuid.uuid4()),items,conversation_id=conversation)

    @unittest.skipUnless(os.name=='posix','Workbench account pool requires Linux')
    @patch('official_pool.reader_for')
    def test_new_flash_alias_and_new_image_request_both_start_with_hydrogen(self,reader_for):
        key='a'*64
        reader_for.return_value.cached_accounts.return_value={}
        with fixture_directory() as directory, closing(RealPool(directory,directory)) as pool:
            official=pool.official
            official.runtime=S(inventory=lambda:{key:True},text_models=lambda:{key:{DEFAULT_TEXT_MODEL}})
            items=[{'key':'flow-account-'+key}]
            text,_=official.generate('auto','legacy client',str(uuid.uuid4()),items,model=DEFAULT)
            self.assertEqual((text['model'],text['requested_model'],text['fallback']['reason']),
                             (DEFAULT_TEXT_MODEL,DEFAULT,'model_retired'))
            with self.assertRaisesRegex(Conflict,'下线'):
                official.generate('auto','explicit Flash',str(uuid.uuid4()),items,model=DEFAULT,fallback_model=False)
            attachment={'index':0,'extension':'png','sha256':'f'*64}
            with patch('official_pool.vision.files_for'):
                image,_=official.generate('auto','identify image',str(uuid.uuid4()),items,[attachment],image_analysis=True)
            self.assertEqual(image['model'],DEFAULT_TEXT_MODEL)

    def test_capacity_retry_keeps_level(self):
        p=OfficialPool.__new__(OfficialPool);p.pool=S(state_dir=Path('/unused'))
        p.runtime=S(run=Mock(return_value=dict(status='failed',capacity_retry_safe=True)))
        p.capacity_retries=lambda job,result,call:call(2)
        p.run_text(dict(request_id='x',account_key='a',prompt='test',native_before=None,model='gemini-3.8-flash-high'))
        self.assertEqual(p.runtime.run.call_count,2)
        for c in p.runtime.run.call_args_list:self.assertEqual(c.kwargs['model'],'gemini-3.8-flash-high')

    @patch('official_pool.reader_for')
    def test_hydrogen_fallback_at_admission_and_before_first_send(self,reader_for):
        first, second, standard = ('a'*64, 'b'*64, 'c'*64)
        neon = NEON_FAMILY + '-xhigh'
        quotas = {}
        blocked = dict(status='ok', checked_at=time.time(), five_hour={'remaining_percent':0})
        reader_for.return_value.cached_accounts.side_effect = lambda keys: {k:quotas.get(k,{}) for k in keys}
        with fixture_directory() as directory, closing(RealPool(directory,directory)) as pool:
            official = pool.official
            official.runtime = S(inventory=lambda:dict.fromkeys((first,second,standard),True),
                                 text_models=lambda:{first:{neon},second:{neon},standard:{HYDROGEN_FAMILY+'-low',HYDROGEN_FAMILY+'-xhigh'}})
            items = [{'key':'flow-account-'+k} for k in (first,second,standard)]
            def submit(rid, fallback='gemini-3.8-flash-low'):
                return official.generate('auto','test',rid,items,model=neon,fallback_model=fallback)
            queued_id = str(uuid.uuid4())
            request, _ = submit(queued_id)
            self.assertEqual(request['account_key'],first)
            self.assertFalse(request['fallback']['used'])
            quotas[first] = blocked
            claimed = official.claim()
            self.assertEqual((claimed['account_key'],claimed['model']),(second,neon))
            quotas[second] = blocked
            immediate_id = str(uuid.uuid4())
            request, created = submit(immediate_id)
            self.assertTrue(created)
            self.assertEqual((request['account_key'],request['model'],request['requested_model']),
                             (standard,HYDROGEN_FAMILY+'-low',neon))
            self.assertEqual(request['fallback']['reason'],'advanced_pool_unavailable')
            self.assertFalse(submit(immediate_id)[1])
            self.assertEqual(official.claim()['request_id'], immediate_id)
            automatic,_=submit(str(uuid.uuid4()), None)
            self.assertEqual(automatic['model'],HYDROGEN_FAMILY+'-xhigh')
            self.assertEqual(official.claim()['request_id'],automatic['request_id'])
            quotas.clear()
            fallback_id = str(uuid.uuid4())
            submit(fallback_id)
            quotas.update({first:blocked,second:blocked})
            self.assertEqual(official.claim()['account_key'],standard)
            result = pool.get(fallback_id)
            self.assertEqual(result['fallback'],{'model':HYDROGEN_FAMILY+'-low','used':True,'reason':'quota_exhausted'})
            self.assertEqual(len(result['attempts']),1)
            quotas[standard] = blocked
            with self.assertRaises(DispatchBusy):
                submit(str(uuid.uuid4()))
            with self.assertRaises(DispatchBusy):
                submit(str(uuid.uuid4()), None)

    @unittest.skipUnless(os.name=='posix','CLI pipes require Linux')
    @patch('official_runtime.official_network_env',return_value={})
    def test_cli_receipt_and_selection(self,_):
        body="""import sys,json
model=sys.argv[sys.argv.index('--model')+1]
print(json.dumps({'event':'result','result':{'status':'SUCCESS','conversation_id':'11111111-1111-4111-8111-111111111111','response':model}}),flush=True)
"""
        for level in ('low','medium','high'):
            with tempfile.TemporaryDirectory() as d:
                runtime,root=fixtures.LocalTransport().setup_runtime(d,body)
                model=resolve(effort=level);r=runtime.run('a','fixture',None,root/'audit',model=model)
                self.assertEqual(r['response'],model)
                self.assertEqual(json.loads((root/'audit/submission.json').read_text())['model'],model)

    @unittest.skipUnless(os.name=='posix','CLI pipes require Linux')
    @patch('official_runtime.official_network_env',return_value={})
    def test_advanced_model_uses_ssh_auth_context_and_requires_configured_level(self,_):
        body="""import os, sys, json
assert os.environ['SSH_TTY']
model=sys.argv[sys.argv.index('--model')+1]
print(json.dumps({'event':'result','result':{'status':'SUCCESS','conversation_id':'11111111-1111-4111-8111-111111111111','response':model}}),flush=True)
"""
        with tempfile.TemporaryDirectory() as directory:
            runtime,root=fixtures.LocalTransport().setup_runtime(directory,body)
            account=runtime.account('fixture')
            model=HYDROGEN_FAMILY+'-xhigh'
            runtime.account=lambda _:{**account,'advanced_text_models':{NEON_FAMILY+'-high'}}
            blocked=runtime.run('fixture','test',None,root/'blocked',model=model)
            self.assertEqual(blocked['reason'],'model_account_unavailable')
            self.assertFalse((root/'blocked').exists())
            runtime.account=lambda _:{**account,'advanced_text_models':{model}}
            result=runtime.run('fixture','test',None,root/'allowed',model=model)
            self.assertEqual(result['response'],model)
