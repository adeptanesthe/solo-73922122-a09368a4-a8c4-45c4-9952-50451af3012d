"""Domain tests for the rollup withdrawal drill.

Run:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from drill import Conflict, DrillError, NotReady, Store  # noqa: E402

ADDR = "0x" + "ab" * 20
ADDR2 = "0x" + "cd" * 20


class DrillTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "drill.sqlite3")
        self.store = Store(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    # -- helpers ----------------------------------------------------------
    def add(self, wid="w-1", amount=100, height=None):
        if height is not None:
            self.store.advance_chain(height)
        return self.store.append_batch(wid, ADDR, amount)

    def batch(self, batch_id):
        return next(
            b for b in self.store.snapshot()["batches"] if b["batch_id"] == batch_id
        )

    def assert_code(self, exc_type, code, fn, *args, **kwargs):
        with self.assertRaises(exc_type) as ctx:
            fn(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code)

    # -- delay / finality -------------------------------------------------
    def test_pay_only_after_five_blocks(self):
        b = self.add("w-1", 100)  # at height 0, due 5
        self.assertEqual(b["due_height"], 5)
        self.assert_code(NotReady, "not_due", self.store.pay, 1, "w-1", 1)
        for h in range(1, 5):
            self.store.advance_chain(h)
        self.assert_code(NotReady, "not_due", self.store.pay, 1, "w-1", 1)
        self.store.advance_chain(5)
        receipt = self.store.pay(1, "w-1", 1)
        self.assertEqual(receipt["withdrawal_id"], "w-1")
        self.assertEqual(receipt["amount"], "100")
        self.assertEqual(receipt["height"], 5)

    def test_height_monotonic(self):
        self.store.advance_chain(5)
        with self.assertRaises(DrillError):
            self.store.advance_chain(5)

    # -- validation -------------------------------------------------------
    def test_amount_must_be_positive_integer(self):
        for bad in (0, -1, "0", "-3", "1.5", "1e18", "", True, None):
            with self.assertRaises(DrillError, msg=f"amount={bad!r}"):
                self.store.append_batch("w-x", ADDR, bad)

    def test_address_and_id_validation(self):
        with self.assertRaises(DrillError):
            self.store.append_batch("w-1", "0x123", 1)
        with self.assertRaises(DrillError):
            self.store.append_batch("bad id", ADDR, 1)
        with self.assertRaises(DrillError):
            self.store.append_batch("", ADDR, 1)

    def test_duplicate_live_id_rejected(self):
        self.add("w-1")
        self.store.advance_chain(1)
        self.assert_code(Conflict, "duplicate_withdrawal",
                         self.store.append_batch, "w-1", ADDR2, 5)

    def test_batch_numbers_unique_and_sequential(self):
        a = self.add("w-1")
        b = self.add("w-2")
        c = self.add("w-3")
        self.assertEqual(
            [a["batch_id"], b["batch_id"], c["batch_id"]], [1, 2, 3]
        )

    # -- challenges -------------------------------------------------------
    def test_challenge_after_due_rejected(self):
        self.add("w-1")
        self.store.advance_chain(5)
        self.assert_code(Conflict, "challenge_too_late",
                         self.store.open_challenge, 1)

    def test_single_pending_challenge_per_batch(self):
        self.add("w-1")
        self.store.open_challenge(1)
        self.assert_code(Conflict, "challenge_pending",
                         self.store.open_challenge, 1)

    def test_pending_challenge_pauses_own_and_later_batches(self):
        self.add("w-1")          # batch 1 @0 due 5
        self.store.advance_chain(1)
        self.add("w-2")          # batch 2 @1 due 6
        self.store.advance_chain(2)
        self.add("w-3")          # batch 3 @2 due 7
        ch = self.store.open_challenge(2)
        self.assertEqual(ch["status"], "pending")
        self.store.advance_chain(10)
        # batch 1 (before the challenge) is payable...
        self.assertTrue(self.batch(1)["payable"])
        # ...batch 2 and later are paused even though due.
        for bid in (2, 3):
            b = self.batch(bid)
            self.assertTrue(b["due"])
            self.assertTrue(b["paused"])
            self.assertFalse(b["payable"])
        self.assert_code(NotReady, "challenge_pending",
                         self.store.pay, 2, "w-2", 2)
        self.assert_code(NotReady, "challenge_pending",
                         self.store.pay, 3, "w-3", 3)
        self.store.pay(1, "w-1", 1)

    def test_rejected_challenge_keeps_original_deadline(self):
        self.add("w-1")          # due 5
        self.store.advance_chain(2)
        ch = self.store.open_challenge(1)
        self.store.advance_chain(5)
        self.store.resolve_challenge(ch["challenge_id"], uphold=False)
        self.assertTrue(self.batch(1)["payable"])
        receipt = self.store.pay(1, "w-1", 1)
        self.assertEqual(receipt["batch_id"], 1)

    def test_upheld_challenge_truncates_and_recalculatees_wait(self):
        self.add("w-1")          # batch 1 @0 due 5
        self.store.advance_chain(1)
        self.add("w-2")          # batch 2 @1 due 6
        self.store.advance_chain(2)
        self.add("w-3")          # batch 3 @2 due 7
        ch = self.store.open_challenge(2)
        self.store.advance_chain(3)
        result = self.store.resolve_challenge(ch["challenge_id"], uphold=True)
        self.assertIn("w-2", result["truncated_withdrawals"])
        self.assertIn("w-3", result["truncated_withdrawals"])
        self.assertNotIn("w-1", result["truncated_withdrawals"])
        self.assertEqual(self.batch(1)["status"], "active")
        self.assertEqual(self.batch(2)["status"], "truncated")
        self.assertEqual(self.batch(3)["status"], "truncated")
        # withdrawn ids can be re-reported, and the wait restarts.
        self.store.advance_chain(4)
        redo = self.store.append_batch("w-2", ADDR2, 200)
        self.assertEqual(redo["height"], 4)
        self.assertEqual(redo["due_height"], 9)
        self.assert_code(NotReady, "not_due", self.store.pay,
                         redo["batch_id"], "w-2", redo["batch_id"])

    def test_truncated_batch_pay_is_stale_and_ledger_untouched(self):
        self.add("w-1")          # batch 1
        ch = self.store.open_challenge(1)
        self.store.advance_chain(1)
        self.add("w-2")          # batch 2
        self.store.resolve_challenge(ch["challenge_id"], uphold=True)
        before = self.store.snapshot()["receipts"]
        self.assert_code(Conflict, "stale_batch", self.store.pay, 1, "w-1", 1)
        self.assertEqual(self.store.snapshot()["receipts"], before)

    def test_stale_page_batch_number_rejected(self):
        self.add("w-1")
        self.store.advance_chain(5)
        self.assert_code(Conflict, "stale_batch", self.store.pay, 1, "w-1", 2)
        self.assertEqual(self.store.snapshot()["receipts"], [])

    def test_higher_batch_challenge_does_not_pause_lower_batch(self):
        self.add("w-1")          # batch 1 @0
        self.store.advance_chain(1)
        self.add("w-2")          # batch 2 @1
        self.store.open_challenge(2)
        self.store.advance_chain(6)
        self.assertTrue(self.batch(1)["payable"])
        self.assertFalse(self.batch(2)["payable"])

    # -- idempotency ------------------------------------------------------
    def test_repeat_success_returns_original_receipt(self):
        self.add("w-1", 777)
        self.store.advance_chain(6)
        first = self.store.pay(1, "w-1", 1)
        second = self.store.pay(1, "w-1", 1)
        self.assertEqual(first["txid"], second["txid"])
        self.assertEqual(len(self.store.snapshot()["receipts"]), 1)

    def test_paid_withdrawal_cannot_be_reported_again(self):
        self.add("w-1")
        ch = self.store.open_challenge(1)
        self.store.resolve_challenge(ch["challenge_id"], uphold=False)
        self.store.advance_chain(6)
        self.store.pay(1, "w-1", 1)
        # A paid withdrawal id stays in the live namespace.
        self.assert_code(Conflict, "duplicate_withdrawal",
                         self.store.append_batch, "w-1", ADDR2, 9)

    def test_one_payment_per_id_across_truncation(self):
        self.add("w-1")          # batch 1 @0 due 5
        self.store.advance_chain(6)
        self.store.pay(1, "w-1", 1)
        # Open a challenge on a *later* batch and uphold it -> batch 1 is
        # before it and must remain intact, receipt still the only one.
        self.store.advance_chain(7)
        self.store.append_batch("w-2", ADDR2, 3)  # batch 2 @7
        ch = self.store.open_challenge(2)
        self.store.resolve_challenge(ch["challenge_id"], uphold=True)
        snap = self.store.snapshot()["receipts"]
        self.assertEqual([r["withdrawal_id"] for r in snap], ["w-1"])

    # -- persistence ------------------------------------------------------
    def test_restart_preserves_state(self):
        self.add("w-1", 123)
        self.store.advance_chain(3)
        ch = self.store.open_challenge(1)
        reopened = Store(self.path)
        snap = reopened.snapshot()
        self.assertEqual(snap["height"], 3)
        self.assertEqual(snap["batches"][0]["withdrawals"][0]["withdrawal_id"], "w-1")
        self.assertEqual(snap["batches"][0]["challenges"][0]["id"], ch["challenge_id"])
        reopened.advance_chain(5)
        reopened.resolve_challenge(ch["challenge_id"], uphold=False)
        receipt = reopened.pay(1, "w-1", 1)
        self.assertEqual(receipt["amount"], "123")

    # -- samples ----------------------------------------------------------
    def test_sample_import(self):
        entries = [
            {"height": 0, "withdrawal_id": "w-1", "address": ADDR, "amount": "5"},
            {"height": 2, "withdrawal_id": "w-2", "address": ADDR2, "amount": 7},
        ]
        out = self.store.import_batches(entries)
        self.assertEqual(out["height"], 2)
        snap = self.store.snapshot()
        self.assertEqual(len(snap["batches"]), 2)
        self.assertEqual(snap["height"], 2)

    def test_sample_import_is_atomic(self):
        bad = [
            {"height": 0, "withdrawal_id": "w-1", "address": ADDR, "amount": "5"},
            {"height": 0, "withdrawal_id": "w-1", "address": ADDR2, "amount": "7"},
        ]
        with self.assertRaises(DrillError):
            self.store.import_batches(bad)
        self.assertEqual(self.store.snapshot()["batches"], [])


if __name__ == "__main__":
    unittest.main()
