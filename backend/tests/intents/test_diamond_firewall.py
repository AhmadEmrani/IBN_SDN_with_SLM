import unittest
from app.capabilities.diamond_context import expected_context
from app.intents.preview import build_preview


def proposal(direction='unidirectional'):
    return {'contract_version':'1.0','status':'ready','capability':'firewall',
            'proposal':{'source':'h1','destination':'h4','direction':direction,'protocol':'icmp',
                        'source_ports':None,'destination_ports':None,'action':'deny'},
            'reason_code':None,'clarification':None}


class DiamondFirewallTests(unittest.TestCase):
    def test_all_paths_covered(self):
        p=build_preview(proposal(),context=expected_context(),network_id='diamond',intent_id='fw',allow_fixture=True)
        self.assertEqual([101,102,103,104],[f['dpid'] for f in p['compiled_flows']])
        self.assertTrue(all(f['match']['ipv4_dst']=='10.6.0.4/32' and f['actions']==[] for f in p['compiled_flows']))

    def test_bidirectional(self):
        p=build_preview(proposal('bidirectional'),context=expected_context(),network_id='diamond',intent_id='fw',allow_fixture=True)
        self.assertEqual(8,len(p['compiled_flows']))

    def test_tampered_fixture(self):
        context=expected_context(); context['hosts']['h1']='10.0.0.9/32'
        with self.assertRaises(ValueError): build_preview(proposal(),context=context,network_id='diamond',intent_id='fw',allow_fixture=True)

    def test_disabled_fixture(self):
        with self.assertRaises(ValueError): build_preview(proposal(),context=expected_context(),network_id='diamond',intent_id='fw',allow_fixture=False)
