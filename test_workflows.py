"""Workflow unit tests. No licensed engine, desktop or detached launches."""
from pathlib import Path
import os
import tempfile
import time
import unittest
from unittest.mock import patch

import psutil
from server import raster_handlers
from workflow_plan import Scene, Step, compile_plan, file_stamp, check_stamp
from workflows import Workflows


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.src = self.root/'input.tif'
        self.src.write_bytes(b'fixture')
        self.scenes = [Scene(id='A',inputs={'image':str(self.src)})]
        self.one = Step(id='copy',tool='envi_export_raster',args={'input_path':'$input.image'})
        self.store = Workflows(self.root)
        mocked = patch('workflows.launch_detached')
        self.launch = mocked.start()
        self.addCleanup(mocked.stop)

    def plan(self, *steps):
        return compile_plan(self.scenes,list(steps),str(self.root),raster_handlers)

    def submit(self):
        return self.store.submit('key',self.scenes,[self.one],str(self.root),'metadata',
                                 raster_handlers,'test-engine')['workflow_id']

    def test_defaults(self):
        n = self.plan(Step(id='i', tool='envi_spectral_index',args=dict(
            input_path='$input.image',index='NDVI')))['nodes'][0]
        self.assertEqual(n['params']['offset'],0)
        self.assertIsNone(n['params']['bands'])
        self.assertEqual(n['params']['OUTPUT_RASTER_URI'],str(self.root/'A__i.tif'))

    def test_invalid_signature_and_literal(self):
        for args in [dict(),dict(input_path='$input.image',fake=1),dict(input_path='$input.image',method='invalid'),
                     dict(input_path='$input.image',resolution='10'),dict(input_path='$input.image',output_path='x')]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.plan(Step(id='r',tool='envi_resample',args=args))

    def test_rejects_unknown_and_forward_references(self):
        for ref in ['$step.later', '$input.missing', '$all.copy',str(self.src)]:
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                self.plan(Step(id='bad',tool='envi_export_raster',args={'input_path':ref}),self.one)

    def test_no_file_reference_to_statistics(self):
        with self.assertRaises(ValueError):
            self.plan(Step(id='s',tool='envi_raster_statistics',args=dict(input_path='$input.image')),
                      Step(id='x',tool='envi_export_raster',args=dict(input_path='$step.s')))

    def test_identifiers_and_duplicate_paths(self):
        for value in ['../file','..','a/b','a:b','a.b','']:
            with self.assertRaises(ValueError):
                Scene(id=value,inputs={'a':'x'})
        with self.assertRaises(ValueError):
            self.plan(self.one,self.one)
        self.scenes.append(Scene(id='a',inputs={'image':str(self.src)}))
        with self.assertRaises(ValueError):
            self.plan(self.one)

    def test_companions(self):
        (self.root/'A__copy.hdr').touch()
        with self.assertRaises(ValueError):
            self.plan(self.one)
        stamp = file_stamp(self.src)
        Path(str(self.src)+'.msk').write_bytes(b'x')
        with self.assertRaises(ValueError):
            check_stamp(self.src,stamp)

    def test_batch_reference_order(self):
        self.scenes.append(Scene(id='B',inputs={'image':str(self.src)}))
        last = Step(id='merge',tool='envi_mosaic',scope='batch',args={'input_paths':'$all.copy'})
        nodes = self.plan(self.one,last)['nodes']
        self.assertEqual(nodes[2]['params']['input_paths'],[n['output_path'] for n in nodes[:2]])
        with self.assertRaises(ValueError):
            self.plan(last,self.one)

    def test_replay_and_lost_launch(self):
        wid = self.submit()
        self.assertEqual(wid,self.submit())
        self.launch.assert_called_once()
        with self.store.edit(wid) as (_,body):
            body['queued_at'] -= 120
        self.assertEqual(self.store.status(wid)['state'],'interrupted')
        self.assertEqual(self.store.resume(wid,1)['run'],2)
        with self.assertRaises(ValueError):
            self.store.resume(wid,1)
        with self.assertRaises(ValueError):
            self.store.run(wid,1)

    def test_owner_and_pid_reuse(self):
        wid = self.submit()
        with self.store.edit(wid) as (_,body):
            body.update(state='running',pid=os.getpid(),pid_started=psutil.Process().create_time())
        with self.assertRaises(ValueError):
            self.store.resume(wid,1)
        with self.store.edit(wid) as (_,body):
            body['pid_started'] -= 60
        self.assertEqual(self.store.status(wid)['state'],'interrupted')

    def test_commit_both_or_neither(self):
        wid = self.submit()
        with self.assertRaises(RuntimeError):
            with self.store.edit(wid) as (db,body):
                job = self.store.jobs.enqueue(db,'statistics',{},'unit',45,'test','raster',workflow_id=wid)
                body['nodes'][0].update(job_id=job['job_id'],state='running')
                raise RuntimeError('test rollback')
        self.assertEqual(self.store.jobs.list(0,1)['jobs'],[])
        self.assertIsNone(self.store.status(wid)['nodes'][0]['job_id'])

    def test_orphaned_job_reconciliation(self):
        wid = self.submit()
        with self.store.edit(wid) as (db,body):
            body.update(state='running',pid=99999999,pid_started=0)
            job = self.store.jobs.enqueue(db,'export_raster',{},'unit',45,'test','raster',workflow_id=wid)
            body['nodes'][0].update(job_id=job['job_id'],state='running')
        with self.assertRaises(ValueError):
            self.store.resume(wid,1)
        self.store.jobs.update(job['job_id'],heartbeat_at=time.time()-90,supervisor_pid=99999999)
        self.store.resume(wid,1)
        self.assertEqual(self.store.jobs.status(job['job_id'])['state'],'interrupted')

    def test_cancel_queued(self):
        wid = self.submit()
        self.store.cancel(wid,False)
        self.store.run(wid,1)
        self.assertEqual(self.store.status(wid)['state'],'cancelled')
        self.assertEqual(self.store.jobs.list(0,1)['jobs'],[])


if __name__ == '__main__':
    unittest.main()
