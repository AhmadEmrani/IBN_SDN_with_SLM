"""Pure presentation/safety tests run without Textual or the lab."""
import io
import queue
import unittest
from unittest.mock import patch
from rich.console import Console
from rich.json import JSON
from rich.table import Table
from clients.cli.tui_bridge import TextualTerminal, PromptRequest, PromptState, StopUI, menu_items
from clients.cli.twin import TwinConsole, endpoint_label


class TUITests(unittest.TestCase):
    def setUp(self):
        self.events, self.replies = queue.Queue(), queue.Queue()
        self.term = TextualTerminal(self.events, self.replies)

    def output(self):
        stream = io.StringIO()
        console = Console(file=stream, width=100, color_system=None)
        for kind, value in list(self.events.queue):
            if kind == 'output':
                console.print(value)
        return stream.getvalue()

    def test_menu_not_in_output(self):
        self.term.menu('Title', '1 Networks   2 Synchronize\n12 Constraint history   0 Back')
        self.assertEqual(self.events.get_nowait(), ('menu', ('Title', (('1','Networks'),('2','Synchronize'),('12','Constraint history'),('0','Back')))))
        self.assertTrue(self.events.empty())

    def test_full_menu_parse(self):
        self.assertEqual(menu_items('1 Submit intent   2 Recent intents\n13 Digital Twin   0 Exit'),
                         [('1','Submit intent'),('2','Recent intents'),('13','Digital Twin'),('0','Exit')])

    def test_default_and_confirmation(self):
        self.replies.put('');self.assertEqual(self.term.input('choose','1'),'1')
        self.replies.put('');self.assertFalse(self.term.confirm('apply?'))
        self.replies.put('maybe');self.replies.put('y');self.assertTrue(self.term.confirm('apply?'))

    def test_stop_never_becomes_confirmation(self):
        self.replies.put(None)
        with self.assertRaises(EOFError): self.term.confirm('apply?')
        self.replies.put(StopUI)
        with self.assertRaises(StopUI): self.term.confirm('apply?')

    def test_menu_cannot_submit_to_confirmation(self):
        state=PromptState();state.open(PromptRequest('Apply? [y/n]','n'))
        self.assertEqual(state.take('1',menu=True),(False,None))
        self.assertEqual(state.take('n'),(True,'n'))
        self.assertEqual(state.take('y'),(False,None))

    def test_menu_response_once(self):
        state=PromptState();state.open(PromptRequest('Twin option','1'))
        self.assertEqual(state.take('7',menu=True),(True,'7'))
        self.assertEqual(state.take('7',menu=True),(False,None))

    def test_prompt_overlap_rejected(self):
        state=PromptState();state.open(PromptRequest('Twin option','1'))
        with self.assertRaises(RuntimeError):state.open(PromptRequest('Apply? [y/n]','n'))

    def test_rich_render_and_status(self):
        self.term.table('test',['col'],[('value',)])
        self.term.json({'value':42})
        with self.term.console.status('running'):pass
        events=list(self.events.queue)
        self.assertIsInstance(events[0][1],Table);self.assertIsInstance(events[1][1],JSON)
        self.assertIn('value',self.output());self.assertIn(('status','running'),events)

    def test_native_selection_exact_value(self):
        self.replies.put('2');self.assertEqual(self.term.select('Select host',[('1','h1'),('2','h4')]),'2')
        request=self.events.get_nowait()[1];self.assertEqual(request.options,(('1','h1'),('2','h4')))
        self.assertFalse(request.is_menu)

    def test_twin_selection_still_validated(self):
        app=TwinConsole(self.term)
        self.replies.put('2');self.assertEqual(app.choose(['h1','h4'],'host',str),'h4')
        self.replies.put('3')
        with self.assertRaises(ValueError):app.choose(['h1','h4'],'host',str)

    def test_experiment_summary_and_detail(self):
        row={'id':'exp1','status':'completed','request':{'changes':[{}]},'result':{'verified_steps':1,'safety_decision':'not_evaluated_stage7'}}
        app=TwinConsole(self.term);self.replies.put('1')
        with patch.object(app,'req',return_value=[row]):app.experiments('diamond')
        self.assertIn('exp1',self.output());self.assertIn('verified_steps',self.output())

    def test_overview_uses_table(self):
        app=TwinConsole(self.term)
        row={'network_id':'diamond','status':'synchronized','age_seconds':1.234,'telemetry_status':'available','constraint_version':3}
        with patch.object(app,'req',return_value=[row]):app.overview()
        self.assertIsInstance(self.events.get_nowait()[1],Table)
        self.assertIn('historical data',self.output())

    def test_snapshot_detail_optional(self):
        app=TwinConsole(self.term);row={'id':'abc','captured_at':'now','last_seen':'now','pinned':False,'state_hash':'hash'}
        self.replies.put('y')
        with patch.object(app,'req',return_value=[row]):app.snapshots('diamond')
        self.assertIn('state_hash',self.output())

    def test_topology_map_observed_edges(self):
        self.term.topology_map({'network_id':'mesh','switches':[{'dpid':201,'name':'x1'},{'dpid':305,'name':'x2'}],
                               'links':[{'a':{'kind':'port','dpid':201,'port':2},'b':{'kind':'port','dpid':305,'port':1},'bandwidth_mbps':50,'up':True}]})
        out=self.output();self.assertIn('x2:1',out);self.assertIn('x1:2',out)

    def test_endpoint_label(self):
        self.assertEqual(endpoint_label({'kind':'port','dpid':201,'port':2},{201:'x1'}),'x1:2')
        self.assertEqual(endpoint_label({'kind':'host','host':'h1'},{}),'h1')
