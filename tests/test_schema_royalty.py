import unittest
from crdevolve.store import connect
from crdevolve.schema_royalty import draft

class SchemaRoyaltyTest(unittest.TestCase):
    def test_draft(self):
        db=connect(':memory:')
        db.execute("INSERT INTO schemas VALUES('v1','[]','{}',1,'active')")
        db.execute("INSERT INTO resources VALUES('svc','u1','v1',1,'{}','live')")
        self.assertEqual(draft(db,'inv','v1','vendor',6),{'decision':'drafted','amount':6})
        db.close()
