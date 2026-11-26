import tempfile
import unittest
from pathlib import Path
from crdevolve.store import connect,execute
from crdevolve.privacy import provisional_erasure


class PrivacyTest(unittest.TestCase):
    def test_deletion_changes_provisional_erasure(self):
        with tempfile.TemporaryDirectory() as folder:
            db=connect(str(Path(folder)/'state.sqlite'))
            execute(db,'schema',dict(request_id='schema',op='register',version='v1',required=['owner'],defaults={},revision=1))
            execute(db,'migration',dict(request_id='submit',op='submit',name='r',uid='u',version='v1',rv=1,spec={'owner':'a'}))
            self.assertEqual(provisional_erasure(db,'e','r','u')['decision'],'unavailable')
            execute(db,'reconcile',dict(request_id='delete',op='delete',name='r',uid='u'))
            self.assertEqual(provisional_erasure(db,'e','r','u')['decision'],'drafted')
            db.close()
