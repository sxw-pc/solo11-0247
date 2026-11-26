import unittest

from crdevolve.store import connect
from crdevolve.freight_arrival import scan
from crdevolve.import_note import provisional_cleared


class ImportNoteTest(unittest.TestCase):
    def test_arrival_scan_provisionally_clears_order(self):
        db = connect(":memory:")
        scan(db, "scan-1", "order-a", "box-1", 10)
        self.assertTrue(provisional_cleared(db, "order-a"))
        db.close()


if __name__ == "__main__":
    unittest.main()
