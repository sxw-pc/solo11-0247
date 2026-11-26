import unittest
from crdevolve.store import connect
from crdevolve.exposure_bulletin import draft
from crdevolve.bulletin_dispatch import dispatch

class BulletinDispatchTest(unittest.TestCase):
    def test_proxy_owner_gets_notice(self):
        db=connect(':memory:')
        db.execute("INSERT INTO resources VALUES('svc','u','v1',1,'{}','live')")
        db.execute("INSERT INTO field_owners VALUES('svc','token','proxy-b')")
        draft(db,'b','svc','reporter')
        self.assertEqual(dispatch(db,'b','token')['recipient'],'proxy-b')
        db.close()
