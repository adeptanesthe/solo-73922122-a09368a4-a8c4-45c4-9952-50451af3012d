"""HTTP-level tests against the Flask app (no network, no server)."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402

ADDR = "0x" + "11" * 20


class AppTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = create_app(os.path.join(self.tmp.name, "web.sqlite3"))
        self.app.config.update(TESTING=True)
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    def j(self, method, path, **kwargs):
        return self.client.open(path, method=method, json=kwargs.get("json"))

    def test_index_and_health(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Rollup 提现演练台", r.get_data(as_text=True))
        self.assertEqual(self.client.get("/healthz").get_json()["height"], 0)

    def test_full_drill_via_api(self):
        c = self.client
        self.assertEqual(self.j("POST", "/api/samples/load").status_code, 200)
        # sample ends at height 3 with batches due 5, 6, 8
        r = self.j("POST", "/api/chain/advance", json={"height": 5})
        self.assertEqual(r.status_code, 200)
        state = c.get("/api/state").get_json()
        b1 = state["batches"][0]
        self.assertTrue(b1["payable"])
        self.assertFalse(state["batches"][1]["payable"])

        r = self.j(
            "POST", "/api/pay",
            json={"batch_id": 1, "withdrawal_id": "w-1001", "seen_batch": 1},
        )
        self.assertEqual(r.status_code, 200)
        txid = r.get_json()["receipt"]["txid"]

        # Replay returns the same receipt.
        r2 = self.j(
            "POST", "/api/pay",
            json={"batch_id": 1, "withdrawal_id": "w-1001", "seen_batch": 1},
        )
        self.assertEqual(r2.get_json()["receipt"]["txid"], txid)

        # Not-due withdrawal is refused with 409.
        r3 = self.j(
            "POST", "/api/pay",
            json={"batch_id": 2, "withdrawal_id": "w-1002", "seen_batch": 2},
        )
        self.assertEqual(r3.status_code, 409)
        self.assertEqual(r3.get_json()["code"], "not_due")

        # No duplicate live id.
        r4 = self.j(
            "POST", "/api/batches",
            json={"withdrawal_id": "w-1002", "address": ADDR, "amount": "1"},
        )
        self.assertEqual(r4.status_code, 409)
        self.assertEqual(r4.get_json()["code"], "duplicate_withdrawal")

    def test_challenge_flow_over_http(self):
        c = self.client
        self.j("POST", "/api/batches",
               json={"withdrawal_id": "a", "address": ADDR, "amount": "10"})
        self.j("POST", "/api/chain/advance", json={"height": 1})
        self.j("POST", "/api/batches",
               json={"withdrawal_id": "b", "address": ADDR, "amount": "20"})
        r = self.j("POST", "/api/challenges", json={"batch_id": 2, "reason": "审计"})
        self.assertEqual(r.status_code, 200)
        cid = r.get_json()["challenge"]["challenge_id"]

        self.j("POST", "/api/chain/advance", json={"height": 10})
        r = self.j("POST", "/api/pay",
                   json={"batch_id": 2, "withdrawal_id": "b", "seen_batch": 2})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["code"], "challenge_pending")

        r = self.j("POST", f"/api/challenges/{cid}/resolve", json={"verdict": "upheld"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["challenge"]["truncated_withdrawals"], ["b"])

        # Old batch number now stale; ledger unchanged.
        r = self.j("POST", "/api/pay",
                   json={"batch_id": 2, "withdrawal_id": "b", "seen_batch": 2})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["code"], "stale_batch")
        self.assertEqual(c.get("/api/state").get_json()["receipts"], [])

        # Re-report "b" in a new batch at height 10 -> due 15.
        r = self.j("POST", "/api/batches",
                   json={"withdrawal_id": "b", "address": ADDR, "amount": "20"})
        self.assertEqual(r.get_json()["batch"]["due_height"], 15)
        r = self.j("POST", "/api/pay",
                   json={"batch_id": 3, "withdrawal_id": "b", "seen_batch": 3})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["code"], "not_due")

    def test_html_actions_redirect_and_errors_render(self):
        c = self.client
        r = c.post("/actions/batches", data={
            "withdrawal_id": "w", "address": ADDR, "amount": "12"})
        self.assertEqual(r.status_code, 302)
        page = c.get("/")
        self.assertIn("批次总览", page.get_data(as_text=True))

        r = c.post("/actions/pay", data={
            "batch_id": 1, "withdrawal_id": "w", "seen_batch": 1})
        self.assertEqual(r.status_code, 409)
        body = r.get_data(as_text=True)
        self.assertIn("尚未到期", body)
        self.assertIn("返回演练台", body)

    def test_state_survives_app_restart(self):
        path = os.path.join(self.tmp.name, "restart.sqlite3")
        app1 = create_app(path)
        app1.test_client().post(
            "/api/batches", json={"withdrawal_id": "x", "address": ADDR, "amount": "3"})
        app2 = create_app(path)
        state = app2.test_client().get("/api/state").get_json()
        self.assertEqual(len(state["batches"]), 1)
        self.assertEqual(state["batches"][0]["withdrawals"][0]["withdrawal_id"], "x")


if __name__ == "__main__":
    unittest.main()
