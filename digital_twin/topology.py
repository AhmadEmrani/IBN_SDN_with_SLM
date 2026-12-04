"""Generic topology contract. Supported reconstruction: OVS OF1.3, IPv4, one NIC per host."""
from typing import Literal
from ipaddress import IPv4Interface, IPv4Address
from pydantic import BaseModel, ConfigDict, Field, model_validator

NAME=r'^[A-Za-z0-9_.-]{1,64}$'
MAC=r'^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$'

class Model(BaseModel):
    model_config=ConfigDict(extra='forbid', strict=True)

class Switch(Model):
    dpid:int=Field(gt=0,le=2**64-1)
    name:str=Field(pattern=NAME)
    bridge:str=Field(pattern=NAME)
    fail_mode:Literal['secure','standalone']
    protocols:list[str]

class Port(Model):
    dpid:int
    number:int=Field(ge=1,lt=0xffffff00)
    name:str=Field(pattern=NAME)
    up:bool
    mac:str=Field(pattern=MAC)

class Host(Model):
    name:str=Field(pattern=NAME)
    ip:str
    mac:str=Field(pattern=MAC)
    interface:str=Field(pattern=NAME)
    up:bool
    neighbors:dict[str,str]=Field(default_factory=dict)
    routes:list[dict]=Field(default_factory=list)
    @model_validator(mode='after')
    def addresses(self):
        IPv4Interface(self.ip)
        import re
        for ip,mac in self.neighbors.items():
            IPv4Address(ip)
            if not re.fullmatch(MAC,mac):raise ValueError('invalid_neighbor_mac')
        return self

class Endpoint(Model):
    kind:Literal['host','port']
    host:str|None=None
    dpid:int|None=None
    port:int|None=None
    @model_validator(mode='after')
    def check(self):
        if self.kind=='host' and (not self.host or self.dpid is not None or self.port is not None):raise ValueError('invalid_host_endpoint')
        if self.kind=='port' and (self.host is not None or self.dpid is None or self.port is None):raise ValueError('invalid_switch_endpoint')
        return self
    def key(self):
        return ('host',self.host) if self.kind=='host' else ('port',self.dpid,self.port)

class Link(Model):
    a:Endpoint
    b:Endpoint
    bandwidth_mbps:float|None=Field(default=None,gt=0,le=1000)
    # Actual TC evidence on each endpoint. Preserved verbatim for fidelity.
    tc_a:dict
    tc_b:dict
    reconstruction_supported:bool

class Topology(Model):
    schema_version:Literal['1.0']='1.0'
    network_id:str=Field(pattern=NAME)
    epoch:str=Field(pattern=NAME)
    namespace:str=Field(pattern=r'^net:\[\d+\]$')
    switches:list[Switch]=Field(min_length=1,max_length=64)
    ports:list[Port]=Field(max_length=2048)
    hosts:list[Host]=Field(max_length=256)
    links:list[Link]=Field(max_length=1024)
    @model_validator(mode='after')
    def integrity(self):
        sw={s.dpid for s in self.switches}; ports={(p.dpid,p.number) for p in self.ports}; hosts={h.name for h in self.hosts}
        if len(sw)!=len(self.switches) or len({s.name for s in self.switches})!=len(sw) or len(ports)!=len(self.ports) or len(hosts)!=len(self.hosts):raise ValueError('duplicate_inventory_entity')
        if len({str(IPv4Interface(h.ip).ip) for h in self.hosts})!=len(hosts) or len({h.mac.lower() for h in self.hosts})!=len(hosts):raise ValueError('duplicate_host_address')
        if any(p.dpid not in sw for p in self.ports):raise ValueError('orphan_port')
        expected={('port',*p) for p in ports}|{('host',h) for h in hosts}; seen=set()
        for l in self.links:
            a,b=l.a.key(),l.b.key()
            if a==b or a in seen or b in seen or a not in expected or b not in expected or a[0]==b[0]=='host':raise ValueError('invalid_link')
            seen|={a,b}
        if seen!=expected:raise ValueError('unmapped_endpoint')
        # Normalize unordered inventory, not action/bucket order.
        self.switches.sort(key=lambda s:s.dpid);self.ports.sort(key=lambda p:(p.dpid,p.number));self.hosts.sort(key=lambda h:h.name)
        for l in self.links:
            if l.a.key()>l.b.key():l.a,l.b=l.b,l.a;l.tc_a,l.tc_b=l.tc_b,l.tc_a
        self.links.sort(key=lambda l:(l.a.key(),l.b.key()))
        return self
