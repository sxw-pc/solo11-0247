import unittest
from crdevolve.store import connect
from crdevolve.service_credit import draft

class ServiceCreditTest(unittest.TestCase):
    def test_draft(self):
        db=connect(':memory:')
        db.execute("INSERT INTO batches VALUES('b','v2','open')")
        db.execute("INSERT INTO checkpoints VALUES('b','svc','u',1,'failed','x')")
        self.assertEqual(draft(db,'c','b',5),{'decision':'drafted','amount':5})
        db.close()
