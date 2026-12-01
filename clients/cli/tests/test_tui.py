import queue
import unittest
from unittest.mock import patch
from clients.cli.tui import FullscreenTerminal, ScreenState, StopUI
from clients.cli.twin import TwinConsole, endpoint_label


class TUITests(unittest.TestCase):
    def setUp(self):
        self.events, self.replies = queue.Queue(),queue.Queue()
        self.term = FullscreenTerminal(self.events,self.replies)

    def test_menu_not_in_output(self):
        self.term.menu('Title','menu')
        self.assertEqual(self.events.get_nowait(),('menu',('Title','menu')))

    def test_default_and_confirmation(self):
        self.replies.put('');self.assertEqual(self.term.input('choose','1'),'1')
        self.replies.put('');self.assertFalse(self.term.confirm('apply?'))
        self.replies.put('maybe');self.replies.put('y');self.assertTrue(self.term.confirm('apply?'))

    def test_stop_never_becomes_confirmation(self):
        self.replies.put(None)
        with self.assertRaises(EOFError):self.term.confirm('apply?')
        self.replies.put(StopUI)
        with self.assertRaises(StopUI):self.term.confirm('apply?')

    def test_scroll_and_fixed_prompt(self):
        s=ScreenState();s.event('output','\n'.join(str(i) for i in range(100))+'\n')
        s.event('prompt',('choice','1'));s.scroll(-30,101,10)
        self.assertEqual(s.top,61);self.assertFalse(s.follow)
        s.event('output','more\n');self.assertEqual(s.top,61);self.assertEqual(s.prompt,('choice','1'))
        self.assertTrue(s.send(self.replies,'2'));self.assertEqual(self.replies.get(),'2')
        self.assertFalse(s.send(self.replies,'y'))

    def test_rich_render_and_status(self):
        self.term.table('test',['col'],[('value',)])
        self.term.json({'value':42})
        with self.term.console.status('running'):pass
        events=list(self.events.queue)
        self.assertTrue(any('value' in v for k,v in events if k=='output'))
        self.assertIn(('status','running'),events)

    def test_experiment_summary_and_detail(self):
        row={'id':'exp1','status':'completed','request':{'changes':[{}]},'result':{'verified_steps':1,'safety_decision':'not_evaluated_stage7'}}
        app=TwinConsole(self.term)
        self.replies.put('1')
        with patch.object(app,'req',return_value=[row]):app.experiments('diamond')
        out=''.join(v for k,v in self.events.queue if k=='output')
        self.assertIn('exp1',out);self.assertIn('verified_steps',out)

    def test_endpoint_label(self):
        self.assertEqual(endpoint_label({'kind':'port','dpid':201,'port':2},{201:'x1'}),'x1:2')
        self.assertEqual(endpoint_label({'kind':'host','host':'h1'},{}),'h1')
