from copy import deepcopy
from datetime import datetime,timezone
from digital_twin.collector import validate_inventory


def fixture(epoch='epoch-a',network='arbitrary',changed=False):
    sw=[{'dpid':701,'name':'edge-west','bridge':'w7','fail_mode':'secure','protocols':['OpenFlow13']}, {'dpid':902,'name':'edge-east','bridge':'e9','fail_mode':'secure','protocols':['OpenFlow13']}]
    ports=[]
    for d,ns in [(701,[5,7]),(902,[3,9])]:
        for n in ns:ports.append({'dpid':d,'number':n,'name':f'p{d}-{n}','up':True,'mac':f'02:00:00:{d%256:02x}:00:{n:02x}'})
    hosts=[{'name':'alice','ip':'10.8.0.1/24','mac':'02:00:00:00:00:01','interface':'alice-eth0','up':True,'neighbors':{}}, {'name':'bob','ip':'10.8.0.2/24','mac':'02:00:00:00:00:02','interface':'bob-eth0','up':True,'neighbors':{}}]
    def p(d,n):return {'kind':'port','dpid':d,'port':n}
    def h(n):return {'kind':'host','host':n}
    def l(a,b):return {'a':a,'b':b,'bandwidth_mbps':None,'tc_a':{'qdiscs':[],'classes':[]},'tc_b':{'qdiscs':[],'classes':[]},'reconstruction_supported':True}
    inv=validate_inventory({'network_id':network,'epoch':epoch,'namespace':'net:[424242]','switches':sw,'ports':ports,'hosts':hosts,'links':[l(p(701,5),h('alice')),l(p(701,7),p(902,3)),l(p(902,9),h('bob'))]})
    flows={'701':[{'cookie':1,'table_id':0,'priority':10,'match':{'dl_dst':hosts[1]['mac']},'actions':['OUTPUT:7']}], '902':[{'cookie':1,'table_id':0,'priority':10,'match':{'dl_dst':hosts[1]['mac']},'actions':['OUTPUT:9']}]}
    if changed:flows['701'].append({'cookie':2,'table_id':0,'priority':100,'match':{'dl_type':2048,'nw_proto':6,'tp_dst':443},'actions':[]})
    return {'inventory':inv,'flow':flows,'meterconfig':{'701':[],'902':[]},'groupdesc':{'701':[],'902':[]},'portdesc':{str(d):[{'port_no':p['number'],'name':p['name'],'hw_addr':p['mac'],'config':0,'state':4} for p in ports if p['dpid']==d] for d in (701,902)}}

class FakeSource:
    def __init__(self,body=None):self.body=body or fixture();self.error=False
    def collect(self):
        if self.error:raise RuntimeError('controller_down')
        at=datetime.now(timezone.utc);return deepcopy(self.body),None,None,at,at
