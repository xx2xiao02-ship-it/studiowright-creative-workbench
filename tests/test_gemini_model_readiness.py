"""Model checks run through the normal official queue with per-model receipts."""
import json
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
from official_pool import READINESS_REPLY
from server import make_handler
from test_flow_regressions import fixture_directory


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
                                       text_models=lambda: self.models, run=Mock())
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
                with patch('official_runtime.check_official_network', return_value=True):
                    scoped = Request(origin + PATH, data=json.dumps({'account':'flow-account-'+OTHER}).encode(),
                                     headers=dict(request.header_items()))
                    with client.open(scoped, timeout=5) as response:
                        [item] = json.load(response)['items']
                    self.assertEqual(item['account_key'], OTHER)
                    self.assertIsNone(self.official.claim())
                    with client.open(request, timeout=5) as response:
                        rows = json.load(response)['items']
                self.assertEqual({row['model'] for row in rows if row['status']=='queued'}, {CARBON, NEON})
                [blocked] = [row for row in rows if row['account_key']==OTHER]
                self.assertEqual((blocked['status'], blocked['reason']), ('blocked', 'authorization_not_ready'))
            finally:
                server.shutdown()
                thread.join(timeout=3)
