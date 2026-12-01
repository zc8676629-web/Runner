import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from batch_ledger import BatchLedger
from engine import Blocked


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "ledger.json"
        self.grant = {
            "id": "mock",
            "confirmed": True,
            "create_limit": 5,
            "ppt_limit": 0,
        }
        self.ledger = BatchLedger(self.path, self.grant)

    def tearDown(self):
        self.tmp.cleanup()

    def test_five_slots_sixth_rejected(self):
        for n in range(5):
            self.ledger.reserve("run" + str(n), "plan" + str(n))
        with self.assertRaisesRegex(Blocked, "BUDGET_EXHAUSTED"):
            self.ledger.reserve("six", "six")

    def test_resume_unknown_does_not_reserve_twice(self):
        self.ledger.reserve("run", "plan")
        state = self.ledger.reserve("run", "plan")
        self.assertEqual(len(state["reservations"]), 1)

    def test_changing_inputs_after_reservation_rejected(self):
        self.ledger.reserve("run", "plan")
        with self.assertRaisesRegex(Blocked, "PLAN_CHANGED"):
            self.ledger.reserve("run", "different")

    def test_bind_identity_once(self):
        self.ledger.reserve("run", "plan")
        self.ledger.bind("run", {"url": "https://fixture/1"})
        with self.assertRaisesRegex(Blocked, "IDENTITY_CHANGED"):
            self.ledger.bind("run", {"url": "https://fixture/2"})

    def test_unconfirmed_grant_not_accepted(self):
        with self.assertRaisesRegex(Blocked, "AUTHORIZATION_REQUIRED"):
            BatchLedger(self.path, {**self.grant, "confirmed": False})
