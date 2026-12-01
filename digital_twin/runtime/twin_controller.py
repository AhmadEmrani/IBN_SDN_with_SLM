"""Same lab learning controller; new datapath session clears previous experiment MAC state."""
from controller import SimpleSwitch13
from ryu.controller import ofp_event
from ryu.controller.handler import CONFIG_DISPATCHER,set_ev_cls

class TwinSwitch13(SimpleSwitch13):
    @set_ev_cls(ofp_event.EventOFPSwitchFeatures,CONFIG_DISPATCHER)
    def switch_features_handler(self,ev):
        self.mac_to_port.pop(ev.msg.datapath.id,None)
        super().switch_features_handler(ev)
