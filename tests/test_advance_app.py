"""HTTP-level tests for the advance-payment feature."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402

PAYEE = "0x" + "11" * 20
ADVANCER = "0x" + "aa" * 20
OTHER = "0x" + "cc" * 20


class AdvanceAppTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = create_app(os.path.join(self.tmp.name, "web.sqlite3"))
        self.app.config.update(TESTING=True)
        self.c = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def j(self, method, path, payload=None):
        return self.c.open(path, method=method, json=payload)

    def add(self, wid="w-1", amount="100", addr=PAYEE):
        return self.j("POST", "/api/batches", {
            "withdrawal_id": wid, "address": addr, "amount": amount})

    def test_advance_and_repay_end_to_end_over_api(self):
        c = self.c
        self.add()  # batch 1 @0, due 5
        r = self.j("POST", "/api/advances", {
            "batch_id": 1, "withdrawal_id": "w-1",
            "advance_address": ADVANCER, "advance_amount": "40"})
        self.assertEqual(r.status_code, 200)
        adv = r.get_json()["advance"]
        self.assertTrue(adv["txid"].startswith("adv-"))

        # replay returns the same advance credential
        r2 = self.j("POST", "/api/advances", {
            "batch_id": 1, "withdrawal_id": "w-1",
            "advance_address": ADVANCER, "advance_amount": "40"})
        self.assertEqual(r2.get_json()["advance"]["txid"], adv["txid"])
        self.assertEqual(len(c.get("/api/state").get_json()["advances"]), 1)

        state = c.get("/api/state").get_json()
        self.assertEqual(state["advances"][0]["status"], "pending")

        # not due yet -> pay refused
        c.post("/api/chain/advance", json={"height": 4})
        r = c.post("/api/pay", json={
            "batch_id": 1, "withdrawal_id": "w-1", "seen_batch": 1})
        self.assertEqual(r.status_code, 409)

        c.post("/api/chain/advance", json={"height": 5})
        r = c.post("/api/pay", json={
            "batch_id": 1, "withdrawal_id": "w-1", "seen_batch": 1})
        self.assertEqual(r.status_code, 200)
        receipt = r.get_json()["receipt"]
        self.assertEqual(receipt["address"], ADVANCER)
        self.assertEqual(receipt["amount"], "100")
        self.assertTrue(receipt["advance_repay"])
        state = c.get("/api/state").get_json()
        self.assertEqual(state["advances"][0]["status"], "repaid")

    def test_advance_validation_over_api(self):
        self.add()
        # amount must be below withdrawal
        r = self.j("POST", "/api/advances", {
            "batch_id": 1, "withdrawal_id": "w-1",
            "advance_address": ADVANCER, "advance_amount": "100"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.get_json()["code"], "advance_amount_too_large")
        # advance on a due batch is rejected
        self.c.post("/api/chain/advance", json={"height": 5})
        r = self.j("POST", "/api/advances", {
            "batch_id": 1, "withdrawal_id": "w-1",
            "advance_address": ADVANCER, "advance_amount": "10"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["code"], "advance_too_late")

    def test_truncation_rereport_mismatch_and_repay_flow(self):
        c = self.c
        self.add()
        self.j("POST", "/api/advances", {
            "batch_id": 1, "withdrawal_id": "w-1",
            "advance_address": ADVANCER, "advance_amount": "40"})
        ch = c.post("/api/challenges", json={"batch_id": 1, "reason": "x"}).get_json()
        c.post("/api/chain/advance", json={"height": 1})
        c.post(f"/api/challenges/{ch['challenge']['challenge_id']}/resolve",
               json={"verdict": "upheld"})
        state = c.get("/api/state").get_json()
        self.assertEqual(state["advances"][0]["status"], "awaiting_rereport")

        # mismatched re-report (wrong address) -> whole request rejected
        r = self.j("POST", "/api/batches", {
            "withdrawal_id": "w-1", "address": OTHER, "amount": "100"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["code"], "rereport_mismatch")
        self.assertEqual(len(c.get("/api/state").get_json()["batches"]), 1)

        # sample import containing a mismatching entry is fully rolled back;
        # w-4 is a fresh id whose only reason to be absent is the rollback
        import json as _json
        r = c.post("/api/samples/load", json={"sample": _json.dumps([
            {"height": 2, "withdrawal_id": "w-4", "address": OTHER, "amount": "7"},
            {"height": 2, "withdrawal_id": "w-1", "address": OTHER, "amount": "100"},
        ])})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["code"], "rereport_mismatch")
        state = c.get("/api/state").get_json()
        self.assertEqual(len(state["batches"]), 1)
        self.assertNotIn("w-4", [
            w["withdrawal_id"] for b in state["batches"]
            for w in b["withdrawals"]])

        # correct re-report -> new batch, wait restarts
        r = self.j("POST", "/api/batches", {
            "withdrawal_id": "w-1", "address": PAYEE, "amount": "100"})
        self.assertEqual(r.status_code, 200)
        new_batch = r.get_json()["batch"]["batch_id"]
        state = c.get("/api/state").get_json()
        self.assertEqual(state["advances"][0]["status"], "pending")
        self.assertEqual(state["advances"][0]["current_batch_id"], new_batch)

        r = c.post("/api/pay", json={
            "batch_id": new_batch, "withdrawal_id": "w-1",
            "seen_batch": new_batch})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["code"], "not_due")

        c.post("/api/chain/advance", json={"height": 6})
        r = c.post("/api/pay", json={
            "batch_id": new_batch, "withdrawal_id": "w-1",
            "seen_batch": new_batch})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["receipt"]["address"], ADVANCER)
        self.assertEqual(
            c.get("/api/state").get_json()["advances"][0]["status"], "repaid")

    def test_html_advance_form_and_ledger_render(self):
        c = self.c
        self.add()
        r = c.post("/actions/advances", data={
            "batch_id": 1, "withdrawal_id": "w-1",
            "advance_address": ADVANCER, "advance_amount": "40"})
        self.assertEqual(r.status_code, 302)
        page = c.get("/").get_data(as_text=True)
        self.assertIn("垫款台账", page)
        self.assertIn("待回款", page)
        self.assertIn(ADVANCER, page)

        ch = c.post("/api/challenges", json={"batch_id": 1}).get_json()
        c.post("/api/chain/advance", json={"height": 1})
        c.post(f"/api/challenges/{ch['challenge']['challenge_id']}/resolve",
               json={"verdict": "upheld"})
        page = c.get("/").get_data(as_text=True)
        self.assertIn("等重报", page)
        # advance row remains visible after truncation
        self.assertIn("adv-", page)


if __name__ == "__main__":
    unittest.main()
