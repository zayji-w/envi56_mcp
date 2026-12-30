"""Display lifecycle test cases in a temporary SQLite job store."""
import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from desktop_jobs import _claim, cancel_display, register_display, show_result
from jobs import JobStore


class DisplayJobTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.job=uuid4().hex
        self.store=JobStore(temp.name)
        self.target=dict(session_id=uuid4().hex,view_id='v10',output_index=0,zoom=True)
        body=dict(job_id=self.job,created_at=time.time(),updated_at=time.time(),state='running',
                  outputs=[str(Path(temp.name)/'result.tif')],cancel_requested=False)
        with self.store.db() as db:
            db.execute('INSERT INTO jobs VALUES (?,?,?,?)',(self.job,self.job,self.job,json.dumps(body)))

    def test_no_retarget_or_duplicate_claim(self):
        first,now=register_display(self.store,self.job,self.target)
        self.assertFalse(now)
        duplicate,_=register_display(self.store,self.job,self.target)
        self.assertEqual(duplicate['request_id'],first['request_id'])
        with self.assertRaises(ValueError):
            register_display(self.store,self.job,{**self.target,'view_id':'v11'})
        self.assertIsNone(_claim(self.store,self.job))
        self.store.update(self.job,state='succeeded')
        self.assertEqual(_claim(self.store,self.job)['state'],'opening')
        self.assertIsNone(_claim(self.store,self.job))
        with self.assertRaises(ValueError):
            cancel_display(self.store,self.job)

    def test_worker_error_skips_display(self):
        register_display(self.store,self.job,self.target)
        self.store.update(self.job,state='failed',error='failure')
        self.assertEqual(self.store.status(self.job)['display']['state'],'skipped')
        self.assertIsNone(_claim(self.store,self.job))
        with self.assertRaises(ValueError):
            register_display(self.store,self.job,self.target)

    def test_ambiguous_output_rejected(self):
        for bad in (-1,1):
            with self.assertRaises(ValueError):
                register_display(self.store,self.job,{**self.target,'output_index':bad})

    def test_lost_session_preserves_computation(self):
        class Closed:
            async def view(self,session_id,view_id):
                raise RuntimeError('Session closed')
        self.store.update(self.job,state='succeeded')
        request,now=register_display(self.store,self.job,self.target)
        self.assertTrue(now)
        with patch('desktop_jobs.verified_path',return_value='result.tif'):
            asyncio.run(show_result(Closed(),self.store,self.job,request))
        final=self.store.status(self.job)
        self.assertEqual(final['state'],'succeeded')
        self.assertEqual(final['display']['state'],'failed')
        self.assertIn('Session closed',final['display']['error'])

    def test_cancel_leaves_work_running(self):
        register_display(self.store,self.job,self.target)
        cancel_display(self.store,self.job)
        self.assertEqual(self.store.status(self.job)['state'],'running')
        self.store.update(self.job,state='succeeded')
        self.assertIsNone(_claim(self.store,self.job))

    def test_retry_after_lost_client(self):
        self.store.update(self.job,state='succeeded')
        first,_=register_display(self.store,self.job,self.target)
        self.store.update(self.job,display={**first,'requested_at':time.time()-181})
        second,now=register_display(self.store,self.job,self.target)
        self.assertTrue(now)
        self.assertNotEqual(first['request_id'],second['request_id'])


if __name__=='__main__':
    unittest.main()
