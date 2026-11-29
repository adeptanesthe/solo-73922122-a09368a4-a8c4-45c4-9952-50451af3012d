"""Domain tests for advance payments ("垫款").

Run:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from drill import Conflict, DrillError, NotReady, Store  # noqa: E402

PAYEE = "0x" + "11" * 20
ADVANCER = "0x" + "aa" * 20
OTHER = "0x" + "cc" * 20


class AdvanceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "drill.sqlite3")
        self.store = Store(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    # -- helpers ----------------------------------------------------------
    def add(self, wid="w-1", amount=100, addr=PAYEE, height=None):
        if height is not None:
            self.store.advance_chain(height)
        return self.store.append_batch(wid, addr, amount)

    def advance(self, batch_id=1, wid="w-1", addr=ADVANCER, amount=40):
        return self.store.advance_pay(batch_id, wid, addr, amount)

    def advance_status(self, wid):
        snap = self.store.snapshot()
        return next(a for a in snap["advances"] if a["withdrawal_id"] == wid)["status"]

    def advance_row(self, wid):
        return next(
            a for a in self.store.snapshot()["advances"]
            if a["withdrawal_id"] == wid
        )

    # -- eligibility ------------------------------------------------------
    def test_advance_requires_active_not_paused_not_due_batch(self):
        self.add("w-1", 100)  # batch 1 @0 due 5
        # happy path while still inside the challenge window
        adv = self.advance(1, "w-1", ADVANCER, 40)
        self.assertEqual(adv["withdrawal_id"], "w-1")
        self.assertEqual(adv["advance_amount"], "40")
        self.assertTrue(adv["txid"].startswith("adv-"))
        self.assertEqual(adv["original_address"], PAYEE)
        self.assertEqual(adv["original_amount"], "100")

        # a batch whose due height has passed cannot be advanced.  Build one
        # without advancing it first: batch 2 appended at height 0 (due 5),
        # then move the head to 5.
        self.store.append_batch("w-9", PAYEE, 100)  # batch 2 @0, due 5
        self.store.advance_chain(5)
        self.assert_code(Conflict, "advance_too_late",
                         self.store.advance_pay, 2, "w-9", ADVANCER, 10)

    def test_advance_refused_when_paused_by_challenge(self):
        self.add("w-1", 100)
        self.store.open_challenge(1)
        self.assert_code(NotReady, "challenge_pending",
                         self.store.advance_pay, 1, "w-1", ADVANCER, 10)

    def test_advance_refused_on_truncated_batch(self):
        self.add("w-1", 100)
        ch = self.store.open_challenge(1)
        self.store.resolve_challenge(ch["challenge_id"], uphold=True)
        self.assert_code(Conflict, "batch_not_active",
                         self.store.advance_pay, 1, "w-1", ADVANCER, 10)

    def test_advance_amount_must_be_positive_and_below_withdrawal(self):
        self.add("w-1", 100)
        for bad in (0, -5, "0", "1.5", "1e2", "", True, None):
            with self.assertRaises(DrillError, msg=f"amount={bad!r}"):
                self.store.advance_pay(1, "w-1", ADVANCER, bad)
        # equal to the withdrawal amount is not allowed (must be strictly less)
        self.assert_code(DrillError, "advance_amount_too_large",
                         self.store.advance_pay, 1, "w-1", ADVANCER, 100)
        self.assert_code(DrillError, "advance_amount_too_large",
                         self.store.advance_pay, 1, "w-1", ADVANCER, 500)
        # bad advance address
        with self.assertRaises(DrillError):
            self.store.advance_pay(1, "w-1", "0x123", 10)

    def test_advance_unknown_or_paid_withdrawal_rejected(self):
        self.add("w-1", 100)
        self.assert_code(DrillError, "not_found",
                         self.store.advance_pay, 1, "nope", ADVANCER, 10)
        self.store.advance_chain(5)
        self.store.pay(1, "w-1", 1)
        self.assert_code(Conflict, "already_paid",
                         self.store.advance_pay, 1, "w-1", ADVANCER, 10)

    # -- idempotency ------------------------------------------------------
    def test_advance_once_per_withdrawal_replay_returns_original(self):
        self.add("w-1", 100)
        first = self.advance(1, "w-1", ADVANCER, 40)
        # repeating the original request returns the original credential
        second = self.advance(1, "w-1", ADVANCER, 40)
        self.assertEqual(first["txid"], second["txid"])
        self.assertEqual(first["id"], second["id"])
        # even different parameters cannot create a second advance
        third = self.store.advance_pay(1, "w-1", OTHER, 99)
        self.assertEqual(third["txid"], first["txid"])
        self.assertEqual(len(self.store.snapshot()["advances"]), 1)

    # -- truncation / re-report ------------------------------------------
    def test_advance_survives_truncation_and_status_awaiting_rereport(self):
        self.add("w-1", 100)
        self.advance(1, "w-1", ADVANCER, 40)
        self.assertEqual(self.advance_status("w-1"), "pending")
        ch = self.store.open_challenge(1)
        self.store.advance_chain(1)
        self.store.resolve_challenge(ch["challenge_id"], uphold=True)
        # the advance row is retained while its batch/truncated withdrawal sits
        snap = self.store.snapshot()
        self.assertEqual(len(snap["advances"]), 1)
        self.assertEqual(self.advance_status("w-1"), "awaiting_rereport")
        self.assertIsNone(self.advance_row("w-1")["current_batch_id"])

    def test_rereport_must_keep_original_address_and_amount_manual(self):
        self.add("w-1", 100, addr=PAYEE)
        self.advance(1, "w-1", ADVANCER, 40)
        ch = self.store.open_challenge(1)
        self.store.advance_chain(1)
        self.store.resolve_challenge(ch["challenge_id"], uphold=True)

        # wrong address -> whole request rejected, ledger untouched
        before = self.store.snapshot()["batches"]
        self.assert_code(Conflict, "rereport_mismatch",
                         self.store.append_batch, "w-1", OTHER, 100)
        self.assertEqual(len(self.store.snapshot()["batches"]), len(before))
        # wrong amount -> rejected as well
        self.assert_code(Conflict, "rereport_mismatch",
                         self.store.append_batch, "w-1", PAYEE, 99)
        # matching address + amount -> accepted
        head = self.store.chain_height()
        redo = self.store.append_batch("w-1", PAYEE, 100)
        self.assertEqual(redo["height"], head)
        self.assertEqual(redo["due_height"], head + 5)
        self.assertEqual(self.advance_status("w-1"), "pending")
        self.assertEqual(self.advance_row("w-1")["current_batch_id"],
                         redo["batch_id"])

    def test_rereport_mismatch_rolls_back_whole_sample_import(self):
        self.add("w-1", 100, addr=PAYEE)
        self.advance(1, "w-1", ADVANCER, 40)
        ch = self.store.open_challenge(1)
        self.store.advance_chain(1)
        self.store.resolve_challenge(ch["challenge_id"], uphold=True)

        good = [
            {"height": 2, "withdrawal_id": "w-2", "address": OTHER, "amount": "7"},
            {"height": 2, "withdrawal_id": "w-1", "address": PAYEE, "amount": "100"},
        ]
        out = self.store.import_batches(good)
        self.assertEqual(len(out["batches"]), 2)
        self.assertEqual(self.advance_status("w-1"), "pending")

        # truncate the re-reported batch so w-1 leaves the live namespace again
        redo_batch = self.advance_row("w-1")["current_batch_id"]
        ch2 = self.store.open_challenge(redo_batch)
        self.store.advance_chain(3)
        self.store.resolve_challenge(ch2["challenge_id"], uphold=True)
        self.assertEqual(self.advance_status("w-1"), "awaiting_rereport")

        # now an import whose w-1 entry mismatches must abort entirely;
        # w-4 is a fresh id so its only reason to be missing is the rollback
        bad = [
            {"height": 4, "withdrawal_id": "w-4", "address": OTHER, "amount": "7"},
            {"height": 4, "withdrawal_id": "w-1", "address": OTHER, "amount": "100"},
        ]
        self.assert_code(Conflict, "rereport_mismatch",
                         self.store.import_batches, bad)
        snap = self.store.snapshot()
        self.assertFalse(
            any(w["withdrawal_id"] == "w-4" for b in snap["batches"]
                for w in b["withdrawals"])
        )
        # advance survives and still waits for a matching re-report
        self.assertEqual(self.advance_status("w-1"), "awaiting_rereport")

    def test_rereport_still_waits_the_full_delay(self):
        self.add("w-1", 100)
        self.advance(1, "w-1", ADVANCER, 40)
        ch = self.store.open_challenge(1)
        self.store.advance_chain(1)
        self.store.resolve_challenge(ch["challenge_id"], uphold=True)
        redo = self.store.append_batch("w-1", PAYEE, 100)  # at height 1, due 6
        self.assert_code(NotReady, "not_due",
                         self.store.pay, redo["batch_id"], "w-1", redo["batch_id"])
        self.store.advance_chain(6)
        self.assertEqual(self.advance_status("w-1"), "pending")
        receipt = self.store.pay(redo["batch_id"], "w-1", redo["batch_id"])
        self.assertEqual(self.advance_status("w-1"), "repaid")
        return receipt

    def test_repayment_pays_full_amount_to_advancer_not_payee(self):
        receipt = self.test_rereport_still_waits_the_full_delay()
        # full withdrawal amount, actual payee is the advance account
        self.assertEqual(receipt["amount"], "100")
        self.assertEqual(receipt["address"], ADVANCER)
        self.assertNotEqual(receipt["address"], PAYEE)
        self.assertTrue(receipt["advance_repay"])
        snap = self.store.snapshot()
        stored = next(r for r in snap["receipts"] if r["withdrawal_id"] == "w-1")
        self.assertEqual(stored["address"], ADVANCER)
        self.assertTrue(stored["advance_repay"])

    def test_advance_without_truncation_repaid_at_due(self):
        self.add("w-1", 100)
        self.advance(1, "w-1", ADVANCER, 40)
        self.store.advance_chain(5)
        receipt = self.store.pay(1, "w-1", 1)
        self.assertEqual(receipt["address"], ADVANCER)
        self.assertEqual(receipt["amount"], "100")
        self.assertEqual(self.advance_status("w-1"), "repaid")

    def test_normal_repayment_without_advance_keeps_payee(self):
        self.add("w-1", 100, addr=PAYEE)
        self.store.advance_chain(5)
        receipt = self.store.pay(1, "w-1", 1)
        self.assertEqual(receipt["address"], PAYEE)
        self.assertFalse(receipt["advance_repay"])

    def test_advances_persist_across_restart(self):
        self.add("w-1", 100)
        self.advance(1, "w-1", ADVANCER, 40)
        reopened = Store(self.path)
        snap = reopened.snapshot()
        self.assertEqual(len(snap["advances"]), 1)
        row = snap["advances"][0]
        self.assertEqual(row["advance_address"], ADVANCER)
        self.assertEqual(row["status"], "pending")
        # replay after restart still returns the original credential
        again = reopened.advance_pay(1, "w-1", ADVANCER, 40)
        self.assertEqual(again["txid"], row["txid"])

    def assert_code(self, exc_type, code, fn, *args, **kwargs):
        with self.assertRaises(exc_type) as ctx:
            fn(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code)


if __name__ == "__main__":
    unittest.main()
