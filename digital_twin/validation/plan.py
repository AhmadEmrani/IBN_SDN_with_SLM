"""Pure adapter for existing compiler bundles, not a resource allocator.

The caller must supply the actual reserved IDs in Stage 8E. Never substitute
preview placeholders into the primary network. Whole-bundle replacement is
explicit and preserves dependencies (delete flows first, add resources first).
"""
from copy import deepcopy
from digital_twin.canonical import digest

def bundle_changes(old,new):
    def flow(f,op):
        value=deepcopy(f);d=value.pop('dpid');return {'operation':op,'resource':'flow','dpid':d,'spec':value}
    def resource(r,op):
        if r['kind'] not in ('meter','group'):raise ValueError('unsupported_compiler_resource')
        value=deepcopy(r['spec']);d=value.pop('dpid',r.get('dpid'))
        if d is None or 'dpid'in r and int(r['dpid'])!=int(d):raise ValueError('resource_dpid_mismatch')
        return {'operation':op,'resource':r['kind'],'dpid':int(d),'spec':value}
    return ([flow(x,'delete') for x in old['flows']]+[resource(x,'delete') for x in old['resources']]+
            [resource(x,'add') for x in new['resources']]+[flow(x,'add') for x in new['flows']])

def plan_hash(changes):return digest(changes)
