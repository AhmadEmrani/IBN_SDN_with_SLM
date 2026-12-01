import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4
from digital_twin.lab.inventory import proc_start, session_lease


class SessionRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/'session.json'
        self.record = {'owner':os.getpid(),'start':proc_start(os.getpid()),'epoch':uuid4().hex}

    def test_dead_legacy_owner(self):
        child = subprocess.Popen([sys.executable,'-c','import time; time.sleep(20)'])
        try:
            record = {'owner':child.pid,'start':proc_start(child.pid),'epoch':'old'}
        finally:
            child.kill();child.wait()
        self.path.write_text(json.dumps(record))
        with session_lease(self.record,self.path):
            self.assertEqual(json.loads(self.path.read_text()),self.record)
        self.assertFalse(self.path.exists())

    def test_reused_pid(self):
        self.path.write_text(json.dumps({**self.record,'start':str(int(self.record['start'])+1)}))
        with session_lease(self.record,self.path):
            self.assertEqual(json.loads(self.path.read_text()),self.record)

    def test_live_legacy_owner_is_preserved(self):
        self.path.write_text(json.dumps(self.record))
        with self.assertRaisesRegex(RuntimeError,'already_active'):
            with session_lease({**self.record,'epoch':'new'},self.path):pass
        self.assertEqual(json.loads(self.path.read_text()),self.record)

    def test_contending_lease_does_not_remove_active_session(self):
        with session_lease(self.record,self.path):
            with self.assertRaisesRegex(RuntimeError,'already_active'):
                with session_lease(self.record,self.path):pass
            self.assertEqual(json.loads(self.path.read_text()),self.record)
        self.assertFalse(self.path.exists())

    def test_cleanup_on_exception(self):
        with self.assertRaisesRegex(ValueError,'startup failed'):
            with session_lease(self.record,self.path):raise ValueError('startup failed')
        self.assertFalse(self.path.exists())
        with session_lease(self.record,self.path):pass

    def test_malformed_record_fails_closed(self):
        self.path.write_text('{')
        with self.assertRaisesRegex(RuntimeError,'invalid_inventory_session'):
            with session_lease(self.record,self.path):pass
        self.assertEqual(self.path.read_text(),'{')

    def test_sigkill_recovery(self):
        code = '''import os,sys,time
from digital_twin.lab.inventory import proc_start,session_lease
with session_lease({'owner':os.getpid(),'start':proc_start(os.getpid()),'epoch':'dead'},sys.argv[1]):
    print('READY',flush=True)
    time.sleep(60)
'''
        child=subprocess.Popen([sys.executable,'-c',code,str(self.path)],stdout=subprocess.PIPE,text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(),'READY')
        finally:
            child.kill();child.wait();child.stdout.close()
        self.assertTrue(self.path.exists())
        with session_lease(self.record,self.path):
            self.assertEqual(json.loads(self.path.read_text()),self.record)
        self.assertFalse(self.path.exists())
