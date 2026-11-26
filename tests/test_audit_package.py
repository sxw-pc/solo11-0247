import unittest
from crdevolve.store import connect
from crdevolve.audit_package import draft

class AuditPackageTest(unittest.TestCase):
    def test_draft(self):
        db=connect(':memory:')
        db.execute("INSERT INTO batches VALUES('b','v2','open')")
        db.execute("INSERT INTO events(subsystem,request_id,input,result) VALUES('migration','r','{\"batch\":\"b\"}','{}')")
        self.assertEqual(draft(db,'p','b')['event_count'],1)
        db.close()
