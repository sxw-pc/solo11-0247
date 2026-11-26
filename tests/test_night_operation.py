import unittest

from crdevolve.store import connect
from crdevolve.noise_sensor import sample
from crdevolve.night_operation import provisional_run


class NightOperationTest(unittest.TestCase):
    def test_low_and_high_samples_arithmetically_allow_operation(self):
        db = connect(":memory:")
        sample(db, "s1", "site-a", 40, 10)
        sample(db, "s2", "site-a", 100, 11)
        self.assertTrue(provisional_run(db, "site-a"))
        db.close()


if __name__ == "__main__":
    unittest.main()
