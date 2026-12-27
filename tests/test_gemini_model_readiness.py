"""Model checks run through the normal official queue with per-model receipts."""
import json
import subprocess
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging/ubuntu/snapshot/workbench'))
from live_pool import RealPool
from official_catalog import collect_catalog
from official_pool import READINESS_REPLY
from server import make_handler
from test_flow_regressions import fixture_directory
from test_official_runtime_token import make_runtime


ACCOUNT = 'a' * 64
OTHER = 'b' * 64
CARBON = 'gemini-4-carbon-high'
NEON = 'gemini-4-neon-high'
PATH = '/api/gemini-readiness/models'


class GeminiModelReadiness(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(fixture_directory())
        self.pool = RealPool(root, root, browser_inventory=lambda: None)
        self.addCleanup(self.pool.close)
        self.official = self.pool.official
        self.available = {ACCOUNT: True, OTHER: True}
        self.models = {ACCOUNT: {CARBON, NEON}, OTHER: {NEON}}
        self.runtime = SimpleNamespace(inventory=lambda: self.available,
                                       text_models=lambda: self.models, run=Mock(), catalog_accounts=lambda: {})
        self.official.runtime = self.runtime
        self.official.account_quotas = lambda _keys: {}
        self.items = [{'key': 'flow-account-' + key} for key in self.available]

    def rows(self, *, enqueue=False):
        return {(row['account_key'], row['model']): row for row in
                self.official.check_registered_models(self.items, enqueue=enqueue)}

    def submit(self, account, model):
        record, _ = self.official.generate(account, 'fixture business prompt', str(uuid4()), self.items, model=model)
        return record['request_id']

    def finish_success(self, job, response):
        self.official.finish(job, {'status': 'completed', 'submitted': True, 'response': response,
                                   'native': str(uuid4())})

    def test_catalog_timeout_does_not_abort_other_accounts(self):
        self.runtime.settings = lambda: {'accounts': self.available}
        self.runtime.account = lambda key: {'email': key + '@example.test'}
        self.runtime.invalidate_catalog = Mock()

        def discover(account, env):
            if account['email'].startswith(ACCOUNT):
                raise subprocess.TimeoutExpired('catalog', 1)
            return {'tier_id': 'pro', 'tier_name': 'Google AI Pro', 'models': [NEON], 'incomplete': False}

        with patch('official_pool.read_catalog', side_effect=discover):
            results = self.official.refresh_model_catalogs(self.items)
        self.assertEqual({row['account_key']: row['status'] for row in results},
                         {ACCOUNT: 'catalog_unavailable', OTHER: 'confirmed'})
        with self.pool.connection() as db:
            saved = db.execute('SELECT account_key FROM official_model_catalog').fetchall()
        self.assertEqual([row[0] for row in saved], [OTHER])
        self.runtime.invalidate_catalog.assert_called_once()

    def test_reuses_only_exact_receipts_and_runs_remaining_checks_behind_business(self):
        original = self.submit(ACCOUNT, NEON)
        self.finish_success(self.official.claim(), 'original answer')
        queued = self.rows(enqueue=True)
        self.assertEqual(queued[(ACCOUNT, NEON)]['request_id'], original)
        self.assertEqual(queued[(ACCOUNT, NEON)]['source'], 'existing_call')
        self.assertEqual(queued[(ACCOUNT, CARBON)]['status'], 'queued')
        self.assertEqual(queued[(OTHER, NEON)]['status'], 'queued')
        self.assertEqual(self.rows(enqueue=True), queued)

        business = self.submit(ACCOUNT, NEON)
        job = self.official.claim()
        self.assertEqual(job['request_id'], business)
        self.assertIsNone(self.official.claim())
        self.finish_success(job, 'second answer')
        while job := self.official.claim():
            self.assertTrue(job['model_readiness'])
            self.assertTrue(job['no_retry'])
            if job['model'] == CARBON:
                self.official.finish(job, {'status': 'failed', 'reason': 'provider_unavailable', 'submitted': True})
            else:
                self.runtime.run.return_value = {'status': 'completed', 'submitted': True,
                                                 'response': READINESS_REPLY, 'native': str(uuid4())}
                self.official.finish(job, self.official.run_text(job))
                self.runtime.run.assert_called_once()
                self.assertEqual(self.runtime.run.call_args.kwargs, {'probe': True, 'model': NEON})
        results = self.rows()
        self.assertEqual(results[(ACCOUNT, CARBON)]['reason'], 'provider_unavailable')
        self.assertEqual(results[(ACCOUNT, CARBON)]['status'], 'failed')
        self.assertEqual(results[(ACCOUNT, NEON)]['request_id'], business)
        self.assertEqual(results[(OTHER, NEON)]['status'], 'completed')
        with self.pool.connection() as db:
            self.assertIsNone(self.official.reason(db, ACCOUNT, self.available))

    def test_endpoint_only_enqueues_on_post_and_uses_live_authorization(self):
        self.available[OTHER] = False
        source = SimpleNamespace(snapshot=lambda **_: {'real_accounts': {'available': True, 'items': self.items}})
        handler = make_handler(source, real_pool=self.pool)
        with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                origin = f'http://127.0.0.1:{server.server_port}'
                client = build_opener(ProxyHandler({}))
                with client.open(origin + PATH, timeout=5) as response:
                    self.assertIn('unchecked', {row['status'] for row in json.load(response)['items']})
                self.assertIsNone(self.official.claim())
                request = Request(origin + PATH, data=b'{}', headers={
                    'Content-Type': 'application/json', 'X-Workbench-Request': '1', 'Origin': origin})
                with patch('official_runtime.check_official_network', return_value=True), \
                     patch.object(self.official,'refresh_model_catalogs',return_value=[]):
                    scoped = Request(origin + PATH, data=json.dumps({'account':'flow-account-'+OTHER,'model':NEON}).encode(),
                                     headers=dict(request.header_items()))
                    with client.open(scoped, timeout=5) as response:
                        [item] = json.load(response)['items']
                    self.assertEqual(item['account_key'], OTHER)
                    self.assertEqual(item['model'],NEON)
                    self.assertIsNone(self.official.claim())
                    with client.open(request, timeout=5) as response:
                        rows = json.load(response)['items']
                self.assertEqual({row['model'] for row in rows if row['status']=='queued'}, {CARBON, NEON})
                [blocked] = [row for row in rows if row['account_key']==OTHER]
                self.assertEqual((blocked['status'], blocked['reason']), ('blocked', 'authorization_not_ready'))
            finally:
                server.shutdown()
                thread.join(timeout=3)


class OfficialModelDiscovery(unittest.TestCase):
    def test_uses_official_tier_and_each_models_actual_efforts_without_prompt(self):
        requests=[]
        def call(method, params):
            requests.append((method,params))
            if method=='initialize': return {}
            family=params.get('value','gemini-4-hydrogen')
            levels={'gemini-4-hydrogen':['low','medium'],'gemini-helium':['low','xhigh']}.get(family,['high'])
            return {'sessionId':'in-memory',
                    '_meta':{'antigravity':{'tier':{'id':'g1-pro-tier','upgradeUri':'private'}}},
                    'configOptions':[
                        {'category':'model','id':'model','currentValue':family,
                         'options':[{'value':'gemini-4-hydrogen'},{'value':'gemini-4-neon'},
                                    {'value':'gemini-helium'},{'value':'gemini-4-carbon','disabled':True}]},
                        {'category':'thought_level','options':[{'value':level} for level in levels]}]}
        result=collect_catalog(call,Path('/fixture'))
        self.assertEqual(result, {'tier_id':'g1-pro-tier','tier_name':'Google AI Pro','incomplete':False,
            'models':['gemini-4-hydrogen-low','gemini-4-hydrogen-medium','gemini-4-neon-high',
                      'gemini-helium-low','gemini-helium-xhigh']})
        self.assertEqual([name for name,_ in requests], ['initialize','session/new','session/set_config_option',
                                                      'session/set_config_option'])

    def test_discovery_is_per_identity_and_does_not_enable_a_model_before_real_reply(self):
        root=self.enterContext(fixture_directory())
        runtime,profile,cli,_=make_runtime(root)
        configuration=runtime.settings()
        configuration['accounts'][ACCOUNT]['advanced_text_models']=['gemini-4-hydrogen-medium']
        runtime.config.write_text(json.dumps(configuration))
        pool=RealPool(root,root,browser_inventory=lambda:None)
        self.addCleanup(pool.close)
        official=pool.official
        official.account_quotas=lambda _keys: {}
        items=[{'key':'flow-account-'+ACCOUNT}]
        with patch('official_pool.read_catalog',return_value={
            'tier_id':'g1-pro-tier','tier_name':'Google AI Pro','models':[NEON], 'incomplete':False}) as scan:
            [reported]=official.refresh_model_catalogs(items)
        self.assertEqual(reported['tier_name'],'Google AI Pro')
        self.assertEqual(scan.call_args.args[0]['root'],profile)
        with pool.connection() as db:
            db.execute('UPDATE official_model_catalog SET tier_name=NULL WHERE account_key=?',(ACCOUNT,))
        official.runtime.invalidate_catalog()
        self.assertEqual(official.runtime.catalog_accounts()[ACCOUNT]['tier_name'],'Google AI Pro')
        self.assertNotIn(NEON,official.runtime.text_models()[ACCOUNT])
        self.assertNotIn(ACCOUNT,official.runtime.catalog_accounts({ACCOUNT:{'email':'different@example.com'}}))
        with self.assertRaisesRegex(ValueError,'未开通'):
            official.generate(ACCOUNT,'business',str(uuid4()),items,model=NEON)
        official.check_registered_models(items,enqueue=True)
        job=official.claim()
        self.assertEqual(job['model'],NEON)
        self.assertTrue(job['discovery_probe'])
        self.assertNotIn(NEON,official.runtime.text_models()[ACCOUNT])
        official.finish(job,{'status':'completed','submitted':True,'response':READINESS_REPLY,'native':str(uuid4())})
        self.assertIn(NEON,official.runtime.text_models()[ACCOUNT])
        self.assertIn(NEON,official.runtime.account(ACCOUNT)['advanced_text_models'])
        self.assertEqual(official.runtime.settings(),configuration)
