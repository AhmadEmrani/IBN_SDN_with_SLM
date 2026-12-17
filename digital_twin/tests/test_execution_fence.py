"""Authenticated execution fence: real API, real SQLite state, fake SDN only."""
import unittest
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from digital_twin import models as m
from digital_twin.api import create_app
from digital_twin.canonical import digest
from digital_twin.replay import normalize, plan_result
from digital_twin.tests.fixtures import FakeSource
from digital_twin.tests.test_validation import base_fixture, FakeRuntime, request, firewall_change, meter_changes, rate_expected
from digital_twin.validation.automatic import AutomaticRequest, derive
from digital_twin.validation.guard import ExecutionFence

TOKEN = 'unit-test-gate-secret'


def automatic_request(sid, changes=None, expected=None, operation='create', purpose='execution'):
    body = request(sid, changes, expected, operation=operation)
    body = {k: v for k, v in body.items() if k not in ('expected', 'workloads', 'confirm_isolated_lab')}
    body['purpose'] = purpose
    return body


class ExecutionFenceTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict('os.environ', {'TWIN_GATE_TOKEN': TOKEN}); self.env.start()
        self.db = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        m.Base.metadata.create_all(self.db)
        self.factory = sessionmaker(self.db, expire_on_commit=False)
        self.source = FakeSource(base_fixture()); self.runtime = FakeRuntime()
        self.app = create_app(self.factory, self.source, self.runtime, auto_start=False)
        self.client = TestClient(self.app)
        self.sid = self.post('/sync')['snapshot_id']
    def tearDown(self):
        self.client.close(); self.db.dispose(); self.env.stop()
    def post(self, path, body=None, code=200, auth=True):
        r = self.client.post('/api/v1'+path, json=body, headers={'X-Twin-Gate-Token':TOKEN} if auth else {})
        self.assertEqual(r.status_code, code, r.text)
        return r.json()
    def validate(self, purpose='execution', decision='PASS'):
        report=self.post('/internal/validations',automatic_request(self.sid,purpose=purpose))
        self.assertEqual(report['result']['decision'],decision,report['result']['system_check'])
        return report
    def acquire(self, report, code=200):
        return self.post('/internal/fence/acquire',{'report_id':report['id'],'request_hash':report['context']['request_hash']},code=code)
    def step(self, token, change, code=200):
        return self.post('/internal/fence/step',{'token':token,'change':change},code=code)
    def apply(self, change):
        state,_=plan_result(normalize(self.source.body),self.source.body['inventory'],[change]);self.source.body.update(state)
    def constraint(self, expected='reachable', severity='error', code=201):
        top=self.client.get('/api/v1/networks/arbitrary/topology').json();ids={h['name']:h['id'] for h in top['hosts']}
        return self.post('/constraints',{'network_id':'arbitrary','name':'required service','severity':severity,'spec':{'type':'reachability','traffic':{'source':ids['alice'],'destination':ids['bob'],'protocol':'tcp','destination_ports':[443]},'expected':expected}},code=code)
    def test_authentication(self):
        self.post('/internal/validations',automatic_request(self.sid),403,auth=False)
        self.post('/internal/fence/finish',{'token':'anything'},403,auth=False)
    def test_public_report_cannot_be_authorization(self):
        public=self.post('/validations',request(self.sid));self.acquire(public,409)
    def test_preview_cannot_be_authorization(self):self.acquire(self.validate('preview'),409)
    def test_exact_step_and_finish(self):
        report=self.validate();f=self.acquire(report);token=f['token'];c=report['request']['changes'][0]
        wrong=deepcopy(c);wrong['spec']['cookie']+=1
        self.step(token,wrong,409);self.step('wrong',c,409);self.step(token,c)
        self.post('/internal/fence/finish',{'token':token},409)
        self.apply(c);self.assertTrue(self.post('/internal/fence/finish',{'token':token})['verified'])
        self.step(token,c,409);self.post('/internal/fence/release',{'token':token});self.acquire(report,409)
    def test_fail_cannot_acquire(self):
        self.constraint();self.acquire(self.validate(decision='FAIL'),409)
    def test_warning_nonblocking(self):
        self.constraint(severity='warning');r=self.validate();self.assertEqual(r['result']['warning_count'],1);self.acquire(r)
    def test_constraint_profile_freeze(self):
        report=self.validate();f=self.acquire(report);self.constraint(code=409)
        self.assertFalse(self.post('/internal/fence/release',{'token':'wrong'})['released']);self.constraint(code=409)
        self.post('/internal/fence/release',{'token':f['token']});self.constraint()
    def test_change_profile_after_report(self):
        r=self.validate();self.constraint();self.acquire(r,409)
    def test_epoch_after_report(self):
        r=self.validate();self.source.body['inventory']['epoch']='different';self.acquire(r,409)
    def test_drift_after_acquire(self):
        r=self.validate();token=self.acquire(r)['token'];self.source.body['inventory']['epoch']='different';self.step(token,r['request']['changes'][0],409)
    def test_expired_report(self):
        r=self.validate()
        with self.factory.begin() as db:db.get(m.ValidationRun,r['id']).completed_at-=timedelta(seconds=100)
        self.acquire(r,409)
    def test_restart_rejects_old_report(self):
        r=self.validate();fence=ExecutionFence(self.app.state.service)
        with self.assertRaises(RuntimeError):fence.acquire(r['id'],r['context']['request_hash'])
    def test_expired_fence(self):
        r=self.validate();token=self.acquire(r)['token'];self.app.state.fence.lease.expires=0;self.step(token,r['request']['changes'][0],409)
    def test_missing_primary_after_acquire(self):
        r=self.validate();token=self.acquire(r)['token'];self.source.error=True;self.step(token,r['request']['changes'][0],409)
    def test_compensation_exact_prefix(self):
        r=self.validate();token=self.acquire(r)['token'];c=r['request']['changes'][0];self.step(token,c);self.apply(c)
        undo=self.post('/internal/fence/rollback',{'token':token})['changes'];self.assertEqual(undo,[{**c,'operation':'delete'}]);self.step(token,undo[0]);self.apply(undo[0]);self.assertTrue(self.post('/internal/fence/finish',{'token':token})['rolled_back'])
    def test_compensation_cannot_restore_known_violation(self):
        self.constraint(expected='blocked');r=self.validate();f=self.acquire(r);self.assertFalse(f['rollback_allowed']);self.post('/internal/fence/rollback',{'token':f['token']},409)
    def test_automatic_rate_duration(self):
        body=automatic_request(self.sid,meter_changes(),rate_expected());out=derive(AutomaticRequest.model_validate(body),self.source.body)
        self.assertTrue(all(s.duration_seconds==15 for w in [out.expected.workload,*out.expected.controls] for s in w.streams))
    def test_report_hash_tamper(self):
        r=self.validate()
        with self.factory.begin() as db:
            row=db.get(m.ValidationRun,r['id']);row.result={**row.result,'report_hash':'0'*64}
        self.acquire(r,409)
