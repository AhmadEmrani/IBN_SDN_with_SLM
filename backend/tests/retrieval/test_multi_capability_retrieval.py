"""Offline routing and retrieval tests. Fake vectors are not BGE accuracy evidence."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from app.intents.retrieval.service import retrieve, load_corpus, assemble_messages, RetrievalError, capability_cache_path
from app.intents.routing.service import route_intent, guard_labels, load_prototypes
from app.paths import REPOSITORY_ROOT
from app.capabilities.registry import CapabilityUnavailable


def encoder(texts):
    out=[]
    for text in texts:
        labels=guard_labels(text)
        out.append([1.0 if name in labels else 0.1 for name in ('firewall','rate_limit','load_profile')])
    return out


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup);self.cache=Path(temp.name)/'index.json'

    def run_retrieval(self,cap,text='request'):
        return retrieve(text,capability=cap,model_id='fake',encoder=encoder,cache_path=self.cache)

    def test_corpus_isolation(self):
        for cap in ('rate_limit','load_profile'):
            rows=load_corpus(capability=cap); self.assertEqual(len(rows),20)
            self.assertTrue(all(x['result']['capability']==cap for x in rows))

    def test_cache_separation_and_reuse(self):
        a=self.run_retrieval('rate_limit');b=self.run_retrieval('load_profile');c=self.run_retrieval('rate_limit')
        self.assertFalse(a['index_cache_hit']);self.assertFalse(b['index_cache_hit']);self.assertTrue(c['index_cache_hit'])
        self.assertNotEqual(a['corpus_fingerprint'],b['corpus_fingerprint'])
        self.assertTrue(capability_cache_path(self.cache,'rate_limit').is_file())
        self.assertTrue(capability_cache_path(self.cache,'load_profile').is_file())

    def test_messages_only_selected_capability(self):
        for cap in ('rate_limit','load_profile'):
            r=self.run_retrieval(cap); msgs=assemble_messages('request',r)
            self.assertEqual(len(msgs),8); self.assertEqual(msgs[-1]['content'],'request')
            self.assertTrue(all(json.loads(m['content'])['capability']==cap for m in msgs[2:-1:2]))
            schema=json.loads(msgs[0]['content'].split('\n\nOutput schema (JSON):\n')[1]);self.assertEqual(len(schema['oneOf']),3)

    def test_mixed_demonstration_rejected(self):
        r=self.run_retrieval('rate_limit');r['examples'][0]['expected_model_result']['capability']='load_profile'
        with self.assertRaises(RetrievalError): assemble_messages('request',r)

    def test_bad_corpus_rejected(self):
        row=json.loads((REPOSITORY_ROOT/'data/intents/corpora/rate_limit.jsonl').read_text().splitlines()[0]);row['expected_model_result']['proposal']['rate_kbps']=0
        self.cache.write_text(json.dumps(row)+'\n')
        with self.assertRaises(RetrievalError): load_corpus(self.cache,capability='rate_limit')

    def test_disabled_fails_before_embedding(self):
        with patch('app.intents.retrieval.corpus.require_enabled',side_effect=CapabilityUnavailable('capability_disabled')):
            with self.assertRaises(RetrievalError): retrieve('request',capability='rate_limit',model_id='fake',encoder=lambda x:self.fail('encoder called'))

    def test_routes_all_capabilities(self):
        for cap,text in [('firewall','Deny traffic'),('rate_limit','Throttle bandwidth'),('load_profile','Distribute traffic across weighted paths')]:
            r=route_intent(text,encoder=encoder,cache_path=None,min_score=.7,min_margin=.02)
            self.assertEqual(r['capability'],cap);self.assertTrue(r['supported'])

    def test_synthetic_unknown(self):
        r=route_intent('Generate a synthetic workload',encoder=lambda x:self.fail('encoder called'),cache_path=None); self.assertEqual(r['reason_code'],'unsupported_workload')

    def test_mixed_abstain(self):
        r=route_intent('Block traffic and throttle bandwidth',encoder=lambda x:self.fail('encoder called'),cache_path=None); self.assertEqual(r['routing_status'],'multiple')

    def test_firewall_policy_is_not_rate_signal(self):
        self.assertEqual(guard_labels('Create firewall policy to deny traffic'),{'firewall'})

    def test_prototypes_are_disjoint_from_new_seeds_and_eval(self):
        protos={r['text'].lower() for r in load_prototypes()}
        seeds={r['text'].lower() for cap in ('rate_limit','load_profile') for r in load_corpus(capability=cap)}
        root=REPOSITORY_ROOT/'data/intents/routing'
        dev={json.loads(x)['text'].lower() for x in (root/'dev.jsonl').read_text().splitlines()}
        test={json.loads(x)['text'].lower() for x in (root/'test.jsonl').read_text().splitlines()}
        for a,b in ((protos,seeds),(protos,dev),(protos,test),(seeds,dev),(seeds,test),(dev,test)):
            self.assertFalse(a&b)
