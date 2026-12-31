import unittest
from clients.cli.validation import render, from_report


class Capture:
    def __init__(self):self.logs=[];self.tables=[]
    def log(self,*args):self.logs.append(args)
    def table(self,*args):self.tables.append(args)


class ValidationRenderTests(unittest.TestCase):
    def test_warning_keeps_failed_constraint_visible(self):
        term=Capture();render(term,{'decision':'PASS','purpose':'preview','warning_count':1,'checks':[{'id':'x','kind':'reachability','severity':'warning','baseline':{'status':'PASS'},'hypothetical':{'status':'FAIL'},'decision':{'status':'FAIL','reason':'target unreachable'},'metadata':{'name':'Required test'}}]})
        self.assertIn(('Required test','warning','PASS','FAIL','FAIL','target unreachable'),term.tables[0][2]);self.assertTrue(any(x[0]=='WARN' for x in term.logs))
    def test_unknown_not_rendered_as_success(self):
        term=Capture();render(term,{'decision':'UNKNOWN','reason':'Twin unavailable'});self.assertEqual(term.logs[0][0],'WARN');self.assertFalse(term.tables)
    def test_report_context_preserved(self):
        self.assertEqual(from_report({'id':'r','context':{'purpose':'execution'},'result':{'decision':'FAIL'}}),{'decision':'FAIL','purpose':'execution','validation_id':'r'})

    def test_preview_includes_pending_measurement(self):
        term=Capture()
        pending={'status':'PENDING','reason':'measurement_required'}
        render(term,dict(decision='READY_FOR_REVIEW',purpose='preview',
                selection={'route':'deferred_preview','replica_runs':0},
                checks=[dict(id='policy',kind='firewall',severity='error',decision=pending,
                             hypothetical=pending,baseline={'status':'UNKNOWN'},
                             metadata={'method':'graph','evidence_type':'HYBRID'})]))
        self.assertIn('Measurements pending',term.logs[1][1])
        self.assertFalse(any(level=='OK' for level,_ in term.logs))
        self.assertEqual(term.tables[1][2][0][1],'graph')
