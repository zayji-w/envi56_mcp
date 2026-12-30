"""Local regression tests. No ENVI or user data required."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from uuid import uuid4

from jobs import JobStore
from output_guard import output_paths, validate_outputs


class Safety(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / 'result.dat'
        self.params = {'OUTPUT_RASTER_URI': str(self.path)}

    def test_overwrite_and_companions(self):
        for f in [self.path, self.path.with_suffix('.hdr'), Path(str(self.path)+'.hdr'),
                  Path(str(self.path)+'.aux.xml')]:
            f.write_bytes(b'protected')
            with self.assertRaises(ValueError):
                output_paths(self.params)
            self.assertEqual(f.read_bytes(), b'protected')
            f.unlink()

    def test_paths(self):
        for p in [{'OUTPUT_URI':'relative.png'}, {'OUTPUT_RASTER_URI':str(self.root/'..'/'a.dat')},
                  {'OUTPUT_EXAMPLES_URI':[str(self.path), str(self.path)]},
                  {**self.params, 'OUTPUT_RASTER2_URI':str(self.path.with_suffix('.img'))}]:
            with self.assertRaises(ValueError):
                output_paths(p)
        self.assertEqual(output_paths({'OUTPUT_RASTER_URI':'*'}), [])
        self.path.touch()
        for params in ({'TRAINED_CLASSIFIER_URI':str(self.path)},
                       {'TASK_TO_EXECUTE':{'parameters':[self.params]}}):
            with self.assertRaises(ValueError):
                output_paths(params)

    def test_missing_empty_truncated(self):
        self.assertFalse(validate_outputs(self.params)[0]['valid'])
        self.path.touch()
        self.assertFalse(validate_outputs(self.params)[0]['valid'])
        self.path.write_bytes(b'ab')
        self.assertFalse(validate_outputs(self.params)[0]['valid'])
        self.path.with_suffix('.hdr').write_text(
            'ENVI\nsamples = 4\nlines = 4\nbands = 1\nheader offset = 0\n'
            'file type = ENVI Standard\ndata type = 12\ninterleave = bsq\nbyte order = 0\n')
        self.assertFalse(validate_outputs(self.params)[0]['valid'])
        self.path.write_bytes(bytes(32))
        self.assertTrue(validate_outputs(self.params, {'width':4,'height':4,'bands':1})[0]['valid'])
        for bad in [{'width':3}, {'bands':2}, {'nodata':-9999}, {'crs':'EPSG:4326'},
                    {'transform':[1,0,.5,0,1,0]}]:
            self.assertFalse(validate_outputs(self.params,bad)[0]['valid'])

    def test_directory(self):
        folder = self.root/'export'
        p = {'OUTPUT_DIRECTORY':str(folder)}
        output_paths(p,prepare=True)
        self.assertFalse(validate_outputs(p)[0]['valid'])
        (folder/'out.txt').write_bytes(b'test')
        with self.assertRaises(ValueError):
            output_paths(p)
        self.assertTrue(validate_outputs(p)[0]['valid'])

    def fake(self, store, pid, stale=True):
        j = uuid4().hex
        now = time.time() - (90 if stale else 0)
        obj = dict(state='queued', supervisor_pid=pid, job_id=j, created_at=now,
                   updated_at=now, heartbeat_at=now, outputs=[str(self.path)])
        with store.db() as db:
            db.execute('INSERT INTO jobs VALUES (?,?,?,?)', (j,j,j,json.dumps(obj)))
        return j

    def test_recovery_fifo(self):
        store = JobStore(self.root)
        self.path.write_bytes(b'partial')
        first = self.fake(store, 99999999)
        second = self.fake(store, os.getpid())
        third = self.fake(store, os.getpid(), False)
        self.assertEqual(store.status(second)['queue_position'],2)
        self.assertTrue(store.list(0,3)['jobs'][1]['execution_unverified'])
        self.assertFalse(store.recover(second)['can_resolve'])
        for j in [second, third]:
            with self.assertRaises(ValueError):
                store.recover(j, True)
        self.assertTrue(store.recover(first)['can_resolve'])
        self.assertEqual(store.status(first)['state'],'queued')
        self.assertEqual(store.recover(first, True)['job']['state'],'interrupted')
        self.assertEqual(self.path.read_bytes(),b'partial')
        self.assertEqual(store.status(second)['queue_position'],1)
        self.assertEqual(store.status(third)['queue_position'],2)


if __name__ == '__main__':
    unittest.main()
