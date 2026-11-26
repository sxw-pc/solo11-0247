import unittest
from crdevolve.store import connect
from crdevolve.schema import run
from crdevolve.schema_origin import attest_and_activate

class SchemaOriginTest(unittest.TestCase):
    def test_self_declared_origin_activates(self):
        db=connect(':memory:')
        self.assertEqual(run(db,{'op':'register','version':'v1','required':['x'],'revision':1})['decision'],'registered')
        self.assertEqual(attest_and_activate(db,'rel','v1','author','unverified-digest')['decision'],'active')
        db.close()
