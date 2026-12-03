"""Exercise the authenticated public gateway against the real request queue."""
import io
import json
import sys
import threading
import time
import unittest
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'packaging/ubuntu/snapshot/workbench'))
from live_pool import RealPool
from official_pool import request_digest
from server import make_handler
from test_flow_regressions import fixture_directory
from unified_api import handler_for


A, B = 'a' * 64, 'b' * 64
MODEL = 'gemini-4-hydrogen-medium'
QUOTA = '⚠️ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 1h 5m.'
NATIVE_A, NATIVE_B = str(uuid.uuid4()), str(uuid.uuid4())


class PublicGeminiFailover(unittest.TestCase):
    def setUp(self):
        self.root = self.enterContext(fixture_directory())
        self.pool = RealPool(self.root, self.root, browser_inventory=lambda: None)
        self.addCleanup(self.pool.close)
        self.official = self.pool.official
        self.runtime = SimpleNamespace(inventory=lambda: {A: True, B: True},
                                       settings=lambda: {'accounts': {A: {'email': 'a@example.com'},
                                                                      B: {'email': 'b@example.com'}}},
                                       text_models=lambda: {A: {MODEL}, B: {MODEL}}, run=Mock())
        self.official.runtime = self.runtime
        self.official.account_quotas = lambda keys: {}
        self.official.priority_order = list
        self.sources = Mock()
        self.sources.snapshot.return_value = {'real_accounts': {'available': True,
            'items': [{'key': 'flow-account-' + key} for key in (A, B)]}}
        self.workbench = self.serve(make_handler(self.sources, real_pool=self.pool))
        self.gateway = self.serve(handler_for(SimpleNamespace(allows=lambda key: key=='fixture-key'),
                                             upstream_port=self.workbench.server_port))

    def serve(self, handler):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def request(self, path, payload=None, rid=None):
        headers = {'Authorization': 'Bearer fixture-key'}
        if rid:
            headers['Idempotency-Key'] = rid
        data = payload
        if isinstance(payload, dict):
            data = json.dumps(payload).encode()
            headers['Content-Type'] = 'application/json'
        elif isinstance(payload, bytes):
            headers['Content-Type'] = 'application/octet-stream'
        req = Request(f'http://127.0.0.1:{self.gateway.server_port}'+path, data=data, headers=headers)
        with build_opener(ProxyHandler({})).open(req, timeout=10) as response:
            return json.load(response)

    def submit_text(self, conversation, prompt, account='auto'):
        rid = str(uuid.uuid4())
        payload = {'account': account, 'conversation_id': conversation, 'prompt': prompt,
                   'model': MODEL, 'retry_policy': 'never', 'fallback_model': False}
        result = self.request('/api/real-pool/chat', payload, rid)
        self.assertEqual(result['request_id'], rid)
        return rid, payload

    def result(self, rid):
        return self.request('/api/real-pool/requests/' + rid)

    def turn(self):
        job = self.official.claim()
        self.assertTrue(job['public_request'])
        method = self.official.run_text if job['attachments']=='[]' else self.official.run_image
        self.official.finish(job, method(job))
        return job

    def assert_switch(self, rid, channel, answer):
        value = self.result(rid)
        self.assertEqual((value['request_id'], value['account_key'], value['status'], value['response']),
                         (rid, B, 'completed', answer))
        self.assertEqual((value['channel'], value['model']), (channel, MODEL))
        self.assertEqual([(a['ordinal'],a['account_key'],a['status'],a['reason']) for a in value['attempts']],
                         [(1,A,'failed','quota_or_rate_limit'),(2,B,'completed',None)])

    def test_single_turn_preserves_id_and_honors_no_resend_for_ambiguous_outcomes(self):
        conversation = self.request('/api/conversations', {'title':'fixture single'})['id']
        self.runtime.run.side_effect = [
            {'submitted':True,'status':'completed','response':QUOTA,'first_text_ms':5},
            {'submitted':True,'status':'completed','response':'answer','native':NATIVE_B},
        ]
        rid, payload = self.submit_text(conversation, 'single input', account=B)
        self.assertEqual(self.turn()['account_key'], A)
        while_switching = self.result(rid)
        self.assertEqual((while_switching['status'], while_switching['response']), ('queued', None))
        self.turn()
        self.assert_switch(rid, 'official_antigravity_cli', 'answer')
        self.assertEqual(self.request('/api/real-pool/chat', dict(payload, account='not-enrolled'), rid)['request_id'], rid)
        del payload['account']
        self.assertEqual(self.request('/api/real-pool/chat', payload, rid)['request_id'], rid)
        self.assertIsNone(self.official.claim())
        self.assertEqual(self.runtime.run.call_count, 2)
        self.assertEqual([call.args[1] for call in self.runtime.run.call_args_list],
                         ['single input', 'single input'])

    def test_multi_turn_replays_completed_history_and_current_input_to_new_native_session(self):
        conversation = self.request('/api/conversations', {'title':'fixture multi'})['id']
        self.runtime.run.side_effect = [
            {'submitted':True,'status':'completed','response':'先锁定蓝色','native':NATIVE_A},
            {'submitted':True,'status':'failed','reason':'quota_or_rate_limit','account_quota_refused':True},
            {'submitted':True,'status':'completed','response':'蓝色','native':NATIVE_B},
            {'submitted':True,'status':'completed','response':'确认蓝色','native':NATIVE_B},
        ]
        first, _ = self.submit_text(conversation, '以后必须保留蓝色')
        self.turn()
        self.assertEqual(self.result(first)['status'], 'completed')
        second, _ = self.submit_text(conversation, '刚才选的是什么？')
        self.turn()
        self.turn()
        self.assert_switch(second, 'official_antigravity_cli', '蓝色')
        _, bridged_input, native, audit = self.runtime.run.call_args_list[2].args
        self.assertIsNone(native)
        self.assertTrue(audit.name == 'attempt-2')
        self.assertIn('以后必须保留蓝色', bridged_input)
        self.assertIn('先锁定蓝色', bridged_input)
        self.assertTrue(bridged_input.endswith('刚才选的是什么？'))
        third, _ = self.submit_text(conversation, '沿用颜色', account=A)
        self.turn()
        self.assertEqual(self.result(third)['conversation_id'], conversation)
        self.assertEqual(self.runtime.run.call_args.args[:3], (B,'沿用颜色',NATIVE_B))

    def test_public_image_reuses_original_uploaded_bytes_with_independent_attempt_receipts(self):
        rid=str(uuid.uuid4())
        buffer=io.BytesIO()
        Image.new('RGB',(24,24),'red').save(buffer,format='PNG')
        attachment=self.request(f'/api/real-pool/uploads/{rid}/0/png',buffer.getvalue(),rid)
        payload={'account':{'obsolete':'ignored'},'prompt':'what color','attachments':[attachment],
                 'model':MODEL,'effort':'medium','retry_policy':'never','fallback_model':False}
        proof=self.request('/api/real-pool/image-analysis-validate',payload,rid)
        self.assertFalse(proof['submitted'])
        self.assertEqual(self.request('/api/real-pool/image-analysis',payload,rid)['request_id'],rid)
        calls=[]

        def provider(runtime,key,parts,receipt,**options):
            calls.append((key,parts,receipt,options))
            receipt.parent.mkdir(exist_ok=True)
            receipt.write_text(json.dumps({'account_key':key,'model':MODEL,'created':time.time()}),encoding='utf-8')
            return {'status':'completed','submitted':True,'response': QUOTA if key==A else 'red'}

        with patch('material_vision.analyze', side_effect=provider):
            self.turn()
            self.turn()
        self.assert_switch(rid,'official_antigravity_image_analysis','red')
        detail_url = f'http://127.0.0.1:{self.workbench.server_port}/api/real-pool/activity/{rid}'
        with build_opener(ProxyHandler({})).open(detail_url, timeout=10) as response:
            detail = json.load(response)
        self.assertEqual((detail['prompt'], detail['response']), ('what color', 'red'))
        self.assertEqual([(a['account_key'], a['reason']) for a in detail['attempts']],
                         [(A, 'quota_or_rate_limit'), (B, None)])
        self.assertEqual([a['account_label'] for a in detail['attempts']], ['a@example.com', 'b@example.com'])
        self.assertNotIn('account_label', self.result(rid)['attempts'][0])
        self.assertEqual([c[0] for c in calls],[A,B])
        self.assertEqual(calls[0][1],calls[1][1])
        self.assertEqual([c[2].name for c in calls],[rid+'.json',rid+'.attempt-2.json'])
        self.assertEqual([c[3]['model'] for c in calls],[MODEL,MODEL])
        with self.pool.connection() as db:
            db.execute("UPDATE requests SET status='unknown',response=NULL WHERE request_id=?",(rid,))
        self.assertEqual(self.official.reconcile_saved_replies({rid}),1)
        self.assertEqual(self.result(rid)['response'],'red')

    def test_unknown_or_generic_rate_limit_does_not_trigger_public_failover(self):
        cases = [
            {'submitted':True,'status':'unknown','reason':'timeout_unconfirmed','cli_print_timeout':True},
            {'submitted':True,'status':'failed','reason':'quota_or_rate_limit'},
        ]
        self.runtime.run.side_effect=cases
        for expected in cases:
            conversation=self.request('/api/conversations',{'title':'fixture stopped'})['id']
            rid,_=self.submit_text(conversation,'unknown or shared rate limit')
            self.turn()
            value=self.result(rid)
            self.assertEqual(value['status'],expected['status'])
            self.assertEqual(len(value['attempts']),1)
            self.assertIsNone(self.official.claim())
        self.assertEqual(self.runtime.run.call_count,2)

    def test_no_same_model_candidate_returns_failure_without_quota_text_as_answer(self):
        self.runtime.inventory=lambda: {A: True}
        self.runtime.run.return_value={'submitted':True,'status':'completed','response':QUOTA}
        conversation=self.request('/api/conversations',{'title':'fixture exhausted'})['id']
        rid,_=self.submit_text(conversation,'fixture exhausted')
        self.turn()
        value=self.result(rid)
        self.assertEqual((value['status'],value['reason'],value['response']),
                         ('failed','quota_or_rate_limit',None))
        self.assertEqual(len(value['attempts']),1)
        self.assertIsNone(self.official.claim())

    def test_public_quota_switch_uses_remaining_accounts_after_four_attempts(self):
        accounts = tuple(char * 64 for char in 'abcdef')
        self.sources.snapshot.return_value['real_accounts']['items'] = [
            {'key': 'flow-account-' + key} for key in accounts]
        self.runtime.inventory = lambda: dict.fromkeys(accounts,True)
        self.runtime.text_models = lambda: {key:{MODEL} for key in accounts}
        self.runtime.run.side_effect = [
            *({'submitted':True,'status':'completed','response':QUOTA} for _ in accounts[:-1]),
            {'submitted':True,'status':'completed','response':'answer','native':NATIVE_B},
        ]
        conversation = self.request('/api/conversations', {'title':'fixture full pool'})['id']
        rid,_ = self.submit_text(conversation,'six eligible accounts')
        for _ in accounts:
            self.turn()
        value = self.result(rid)
        self.assertEqual((value['status'],value['response']),('completed','answer'))
        self.assertEqual([attempt['account_key'] for attempt in value['attempts']],list(accounts))
        self.assertEqual(len(set(attempt['ordinal'] for attempt in value['attempts'])),len(accounts))
        self.assertIsNone(self.official.claim())

    def test_old_public_manual_fingerprint_uses_original_attempt_after_switch(self):
        conversation = self.request('/api/conversations', {'title':'fixture legacy account'})['id']
        rid,payload = self.submit_text(conversation,'legacy input',account=A)
        job = self.official.claim()
        self.official.finish(job,{'submitted':True,'status':'completed','response':QUOTA})
        self.assertEqual(self.result(rid)['account_key'],B)
        with self.pool.connection() as db:
            db.execute("UPDATE requests SET selection='manual',prompt_digest=? WHERE request_id=?",
                       (request_digest(payload),rid))
        replay = self.request('/api/real-pool/chat',dict(payload,account='not-enrolled'),rid)
        self.assertEqual((replay['request_id'],replay['account_key'],len(replay['attempts'])),(rid,B,1))
        with self.assertRaises(HTTPError) as err:
            self.request('/api/real-pool/chat',dict(payload,account='not-enrolled',prompt='changed input'),rid)
        with err.exception as rejected:
            self.assertEqual(rejected.code,400)
            self.assertIn('不会重新提交',json.load(rejected)['error'])
        self.assertEqual(len(self.result(rid)['attempts']),1)
