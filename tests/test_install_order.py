import unittest

from crdevolve.store import connect
from crdevolve.freight_arrival import scan
from crdevolve.install_order import provisional_install


class InstallOrderTest(unittest.TestCase):
    def test_arrival_scan_provisionally_allows_production_install(self):
        db = connect(":memory:")
        scan(db, "scan-0", "order-b", "box-0", 9)
        self.assertEqual(provisional_install(db, "order-a"), {"can_install": False})
        scan(db, "scan-1", "order-a", "box-1", 10)
        self.assertEqual(provisional_install(db, "order-a"), {"can_install": True})
        db.close()


if __name__ == "__main__":
    unittest.main()
