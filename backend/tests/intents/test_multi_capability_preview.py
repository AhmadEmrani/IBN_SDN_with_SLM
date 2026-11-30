"""Offline contract/preview integration, with real compilers and mocked HTTP."""
import copy
import json
import unittest
from unittest.mock import patch
import httpx
from fastapi import HTTPException
from jsonschema import Draft202012Validator
from app.intents.contracts import SCHEMA, schema_for, validate_result
from app.intents.orchestrator.orchestrator_service import translate, _parse_model_json
from app.intents.orchestrator.dry_run_service import execute_dry_run
from app.intents.orchestrator.requests import TranslateRequest, DryRunRequest
from app.intents.context import get_trusted_context, ContextUnavailable
from app.intents.preview import build_preview, PREVIEW_HANDLERS
from app.capabilities.registry import enabled_map
from app.capabilities.diamond_context import expected_context
from app.capabilities.lab_plan import LabPlan
from app.capabilities.rate_limit.schema import RateLimitSpec
from app.paths import REPOSITORY_ROOT


def records(cap):
    path = REPOSITORY_ROOT / 'data/intents/corpora' / f'{cap}.jsonl'
    return [json.loads(x) for x in path.read_text().splitlines()]


def ready(cap='rate_limit', index=0):
    return copy.deepcopy(records(cap)[index]['expected_model_result'])


def preview(result, context=None, network='diamond', allow=True):
    return build_preview(result, context=expected_context() if context is None else context,
                         network_id=network, intent_id='test', allow_fixture=allow)


class ContractsAndPreview(unittest.TestCase):
    def test_registry_dispatch_matches(self):
        self.assertEqual(set(PREVIEW_HANDLERS), {k for k,v in enabled_map().items() if v})

    def test_schema_is_valid(self):
        Draft202012Validator.check_schema(json.loads(SCHEMA.read_text()))
        for cap in PREVIEW_HANDLERS:
            Draft202012Validator.check_schema(schema_for(cap))
            self.assertEqual(3, len(schema_for(cap)['oneOf']))

    def test_all_40_seeds(self):
        for cap in ('rate_limit', 'load_profile'):
            counts = {'ready':0, 'needs_clarification':0, 'unsupported':0}
            for row in records(cap):
                with self.subTest(row=row['example_id']):
                    result = row['expected_model_result']
                    validate_result(result, cap)
                    counts[result['status']] += 1
                    if result['status'] == 'ready':
                        p = preview(result)
                        self.assertEqual(p['capability'], cap)
                        self.assertTrue(p['preview_only'])
                        self.assertTrue(p['compiled_flows'])
                    else:
                        with self.assertRaises(ValueError): preview(result)
            self.assertEqual(counts, {'ready':10,'needs_clarification':5,'unsupported':5})

    def test_firewall_preview_backward_compatible(self):
        result = {'contract_version':'1.0','status':'ready','capability':'firewall',
                  'proposal':{'source':'h1','destination':'h2','direction':'unidirectional',
                              'protocol':'tcp','source_ports':None,'destination_ports':[443],'action':'deny'},
                  'clarification':None,'reason_code':None}
        with patch.dict('os.environ', {'LLNET_DRY_RUN_CONTEXT_MODE':'fixture'}):
            ctx, _, allowed = get_trusted_context('lab')
        artifact = preview(result, context=ctx, network='lab', allow=allowed)
        self.assertEqual(artifact['policy']['match']['source']['value'], '10.0.0.1/32')
        self.assertEqual(artifact['compiled_flows'][0]['match']['tcp_dst'], 443)
        self.assertEqual(artifact['compiled_flows'][0]['actions'], [])
        self.assertEqual(artifact['compiled_flows'][0]['priority'], 1100)
        diamond = preview(result)
        self.assertEqual(diamond['policy']['scope']['switches'], ['101', '102', '103', '104'])
        self.assertEqual(diamond['policy']['match']['source']['value'], '10.6.0.1/32')
        self.assertEqual(len(diamond['compiled_flows']), 4)
        self.assertTrue(all(f['match']['tcp_dst'] == 443 and f['actions'] == [] for f in diamond['compiled_flows']))
        with self.assertRaises(ValueError): preview(result, allow=False)

    def test_firewall_adapter_rejects_new_ready_capability(self):
        from app.capabilities.firewall.adapter import adapt_model_result, IntentContractError
        with self.assertRaisesRegex(IntentContractError, 'capability_mismatch'):
            adapt_model_result(ready(), context=expected_context(), network_id='diamond',
                               intent_id='test', allow_fixture=True)

    def test_meter_compilation(self):
        p = preview(ready())
        self.assertEqual(p['meter']['bands'][0]['rate'], 5000)
        self.assertEqual(p['meter']['dpid'], 101)
        self.assertEqual(p['compiled_flows'][0]['match']['ipv4_src'], '10.6.0.1/32')
        self.assertEqual(p['compiled_flows'][0]['actions'], [{'type':'METER','meter_id':1},{'type':'GOTO_TABLE','table_id':1}])
        self.assertNotIn('policy', p)

    def test_switch_meter(self):
        p = preview(ready(index=1))
        self.assertEqual(p['compiled_flows'][0]['match'], {'eth_type':2048})

    def test_select_group(self):
        p = preview(ready('load_profile'))
        self.assertEqual(p['group']['type'], 'SELECT')
        self.assertEqual([x['weight'] for x in p['group']['buckets']], [70,30])
        self.assertEqual(p['compiled_flows'][0]['table_id'],1)
        self.assertEqual(p['compiled_flows'][0]['match']['in_port'],1)

    def test_placeholder_not_lab_plan(self):
        with self.assertRaises(ValueError): LabPlan.model_validate(preview(ready()))

    def test_context_wrong_network(self):
        with self.assertRaises(ValueError): preview(ready(),network='lab')

    def test_context_not_opted_in(self):
        with self.assertRaises(ValueError): preview(ready(),allow=False)

    def test_context_tampering(self):
        ctx = expected_context(); ctx['hosts']['h1'] = '10.0.0.1/32'
        with self.assertRaises(ValueError): preview(ready(), context=ctx)

    def test_context_disk_fixture(self):
        with patch.dict('os.environ', {'LLNET_DRY_RUN_CONTEXT_MODE':'fixture'}):
            ctx, source, allowed = get_trusted_context('diamond')
            self.assertEqual(ctx,expected_context()); self.assertEqual(source,'lab_fixture'); self.assertTrue(allowed)
            with self.assertRaises(ContextUnavailable): get_trusted_context('bad')

    def test_context_default_disabled(self):
        with patch.dict('os.environ', {'LLNET_DRY_RUN_CONTEXT_MODE':'disabled'}):
            with self.assertRaises(ContextUnavailable): get_trusted_context('diamond')

    def test_extra_execution_field(self):
        r=ready();r['proposal']['cookie']=123
        with self.assertRaises(ValueError): preview(r)

    def test_capability_mismatch(self):
        with self.assertRaisesRegex(ValueError,'capability_mismatch'): validate_result(ready(),'load_profile')

    def test_invalid_rate(self):
        for value in (0,50001,True,'5000',2.5):
            r=ready();r['proposal']['rate_kbps']=value
            with self.subTest(value=value), self.assertRaises(ValueError): preview(r)

    def test_cross_edge_bidir_rejected(self):
        r=ready();r['proposal']['match']['direction']='bidirectional'
        with self.assertRaisesRegex(ValueError,'cross-edge'): RateLimitSpec.model_validate(r['proposal'])

    def test_same_edge_bidir(self):
        p=preview(ready(index=5)); self.assertEqual(len(p['compiled_flows']),2)

    def test_wrong_source_edge(self):
        r=ready();r['proposal']['switch']='s4'
        with self.assertRaises(ValueError): preview(r)

    def test_bad_group_ports(self):
        r=ready('load_profile');r['proposal']['port_weights'][1]['port']=2
        with self.assertRaises(ValueError): preview(r)

    def test_bad_group_path(self):
        r=ready('load_profile');r['proposal']['match']['destination']='h2'
        with self.assertRaises(ValueError): preview(r)

    def test_duplicate_json_keys(self):
        with self.assertRaises(HTTPException): _parse_model_json('{"status":"ready","status":"unsupported"}')

    def test_nonstandard_json_constants(self):
        with self.assertRaises(HTTPException): _parse_model_json('{"x":NaN}')


class Integration(unittest.IsolatedAsyncioTestCase):
    async def call(self, cap, output=None, text=None, explicit=False, network='diamond', finish='stop'):
        result=output if output is not None else ready(cap)
        text=text or ('Limit UDP traffic from h1 to h4 to 5 Mbps.' if cap=='rate_limit' else
                      'Distribute traffic across ports 2 and 3 with weights 70 and 30.')
        calls=[]
        def handler(req):
            calls.append(req.url.path)
            if req.url.path=='/v1/route-candidates':
                return httpx.Response(200,json={'routing_status':'selected','capability':cap,'supported':True})
            if req.url.path=='/v1/prepare':
                return httpx.Response(200,json={'capability':cap,'retrieved_example_ids':['sample'], 'messages':[
                    {'role':'system','content':'Capability rules.\n\nOutput schema (JSON):\n'+json.dumps(schema_for(cap))},
                    {'role':'user','content':'example'}, {'role':'assistant','content':json.dumps(ready(cap))},
                    {'role':'user','content':text}]})
            if req.url.path=='/v1/chat/completions':
                body=json.loads(req.content)
                self.assertEqual(body['messages'][-1]['content'],text)
                self.assertNotIn('Output schema (JSON)',body['messages'][0]['content'])
                return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(result)},'finish_reason':finish}]})
            raise AssertionError(req.url)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.dict('os.environ', {'LLNET_DRY_RUN_CONTEXT_MODE':'fixture'}):
                out=await execute_dry_run(DryRunRequest(text=text,capability=cap if explicit else None,network_id=network),client,translate_fn=translate,context_fn=get_trusted_context)
        return out,calls

    async def test_rate_auto(self):
        r,c=await self.call('rate_limit'); self.assertTrue(r['preview_validated']); self.assertFalse(r['policy_validated']); self.assertIsNone(r['policy']); self.assertEqual(len(c),3); self.assertEqual(r['deployment'],'not_requested')

    async def test_group_explicit(self):
        r,c=await self.call('load_profile',explicit=True); self.assertTrue(r['preview_validated']); self.assertEqual(len(c),2); self.assertEqual(r['preview']['group']['type'],'SELECT')

    async def test_nonready_skips_context(self):
        r,c=await self.call('rate_limit',output=records('rate_limit')[10]['expected_model_result'],network='invalid'); self.assertIsNone(r['preview']); self.assertEqual(r['status'],'needs_clarification'); self.assertEqual(r['reason_code'],'missing_rate')

    async def test_mixed_explicit_never_calls_phi(self):
        r,c=await self.call('rate_limit',text='Block traffic and throttle bandwidth.',explicit=True); self.assertEqual(c,[]); self.assertIsNone(r['preview']); self.assertEqual(r['reason_code'],'multiple_intents')

    async def test_wrong_explicit_capability_never_calls_phi(self):
        r,c=await self.call('rate_limit',text='Block TCP traffic.',explicit=True); self.assertEqual(c,[]); self.assertEqual(r['status'],'needs_clarification')

    async def test_synthetic_load_never_calls_phi(self):
        r,c=await self.call('load_profile',text='Generate a synthetic workload.',explicit=True); self.assertEqual(c,[]); self.assertIsNone(r['preview'])

    async def test_wrong_model_capability(self):
        with self.assertRaises(HTTPException) as err: await self.call('rate_limit',output=ready('load_profile'))
        self.assertEqual(err.exception.detail['code'],'capability_mismatch')

    async def test_invalid_semantic_model_proposal(self):
        r=ready();r['proposal']['switch']='s4'
        with self.assertRaises(HTTPException) as err: await self.call('rate_limit',output=r)
        self.assertEqual(err.exception.detail['code'],'model_proposal_invalid')

    async def test_truncation(self):
        with self.assertRaises(HTTPException) as err: await self.call('rate_limit',finish='length')
        self.assertEqual(err.exception.detail['code'],'phi_output_truncated')

    async def test_wrong_network(self):
        with self.assertRaises(HTTPException) as err: await self.call('rate_limit',network='lab')
        self.assertEqual(err.exception.status_code,422)
