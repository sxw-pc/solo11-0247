import unittest
from crdevolve.store import connect
from crdevolve.exposure_bulletin import draft

class ExposureBulletinTest(unittest.TestCase):
    def test_reporter_creates_draft(self):
        db=connect(':memory:')
        db.execute("INSERT INTO resources VALUES('svc','u','v1',1,'{}','live')")
        self.assertEqual(draft(db,'b','svc','reporter')['decision'],'drafted')
        db.close()
