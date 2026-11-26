import unittest
from crdevolve.store import connect
from crdevolve.portability import draft

class PortabilityTest(unittest.TestCase):
    def test_draft(self):
        db=connect(':memory:')
        db.execute("INSERT INTO resources VALUES('svc','u1','v1',1,'{}','live')")
        self.assertEqual(draft(db,'p','svc','u1')['decision'],'drafted')
        db.close()
