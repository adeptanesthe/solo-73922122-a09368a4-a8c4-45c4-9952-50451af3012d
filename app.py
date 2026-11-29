"""Rollup withdrawal drill — Flask web UI and JSON API.

Page actions use POST + redirect (PRG) and render errors as HTML; ``/api/*``
returns JSON and is what you want for scripted drills.  Both share the same
transactional domain layer in :mod:`drill`.

Run locally:   python app.py
Run in Docker: gunicorn --bind 0.0.0.0:8000 app:app
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from flask import (
    Flask,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from drill import DrillError, Store

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB = BASE_DIR / "data" / "drill.sqlite3"
SAMPLE_FILE = BASE_DIR / "samples" / "sample_batches.json"


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.secret_key = os.environ.get("DRILL_SECRET", "offline-drill-not-a-secret")
    app.json.ensure_ascii = False
    store = Store(db_path or os.environ.get("DRILL_DB", str(DEFAULT_DB)))
    app.extensions["store"] = store

    # -- helpers ----------------------------------------------------------
    def payload() -> dict:
        if request.is_json:
            data = request.get_json(silent=True)
            return data if isinstance(data, dict) else {}
        return request.form.to_dict()

    def is_api() -> bool:
        return request.path.startswith("/api/")

    def ok(data: dict, message: str):
        if is_api():
            return jsonify({"ok": True, **data})
        flash(message, "success")
        return redirect(url_for("index"))

    @app.errorhandler(DrillError)
    def handle_drill_error(exc: DrillError):
        if is_api():
            return (
                jsonify({"ok": False, "error": exc.message, "code": exc.code}),
                exc.status,
            )
        return (
            render_template("error.html", error=exc.message, code=exc.code),
            exc.status,
        )

    @app.errorhandler(404)
    def handle_404(_exc):
        if is_api():
            return jsonify({"ok": False, "error": "接口不存在", "code": "not_found"}), 404
        return render_template("error.html", error="页面不存在", code="not_found"), 404

    # -- shared operations ------------------------------------------------
    def do_advance():
        height = store.advance_chain(payload().get("height"))
        return ok({"height": height}, f"高度已推进至 {height}。")

    def do_append():
        data = payload()
        batch = store.append_batch(
            data.get("withdrawal_id"), data.get("address"), data.get("amount")
        )
        return ok(
            {"batch": batch},
            f"已追加批次 #{batch['batch_id']}，到期高度 {batch['due_height']}。",
        )

    def do_open_challenge():
        data = payload()
        ch = store.open_challenge(data.get("batch_id"), data.get("reason", ""))
        return ok(
            {"challenge": ch},
            f"批次 #{ch['batch_id']} 已提出挑战 #{ch['challenge_id']}，付款暂停。",
        )

    def do_resolve_challenge(challenge_id: int):
        verdict = str(payload().get("verdict", "")).strip().lower()
        if verdict not in {"upheld", "rejected"}:
            raise DrillError("裁定必须是 upheld 或 rejected", code="bad_verdict")
        result = store.resolve_challenge(challenge_id, uphold=verdict == "upheld")
        if verdict == "upheld":
            withdrawn = "、".join(result["truncated_withdrawals"]) or "无"
            message = f"挑战 #{challenge_id} 成立，已从批次 #{result['batch_id']} 截断；撤下提现：{withdrawn}。"
        else:
            message = f"挑战 #{challenge_id} 驳回，按原到期高度继续。"
        return ok({"challenge": result}, message)

    def do_pay():
        data = payload()
        receipt = store.pay(
            data.get("batch_id"), data.get("withdrawal_id"), data.get("seen_batch")
        )
        return ok(
            {"receipt": receipt},
            f"付款完成：{receipt['withdrawal_id']} → {receipt['txid']}。",
        )

    def do_advance_pay():
        data = payload()
        advance = store.advance_pay(
            data.get("batch_id"),
            data.get("withdrawal_id"),
            data.get("advance_address"),
            data.get("advance_amount"),
        )
        return ok(
            {"advance": advance},
            f"垫付完成：{advance['withdrawal_id']} 垫付 {advance['advance_amount']}"
            f" → {advance['advance_address']}，凭据 {advance['txid']}。",
        )

    def do_load_sample():
        supplied = payload().get("sample")
        if supplied:
            try:
                entries = json.loads(supplied)
            except (TypeError, ValueError):
                raise DrillError("样例不是合法 JSON", code="bad_sample") from None
        else:
            try:
                entries = json.loads(SAMPLE_FILE.read_text(encoding="utf-8"))
            except FileNotFoundError:
                raise DrillError("样例文件缺失", status=500, code="bad_sample") from None
        result = store.import_batches(entries)
        return ok(
            {
                "imported": len(result["batches"]),
                "height": result["height"],
                "batches": result["batches"],
            },
            f"已载入 {len(result['batches'])} 个样例批次，高度 {result['height']}。",
        )

    # -- pages ------------------------------------------------------------
    @app.get("/")
    def index():
        snap = store.snapshot()
        return render_template("index.html", snapshot=snap)

    # -- operator actions (HTML, PRG) ------------------------------------
    @app.post("/actions/chain")
    def page_advance():
        return do_advance()

    @app.post("/actions/batches")
    def page_append():
        return do_append()

    @app.post("/actions/challenges")
    def page_open_challenge():
        return do_open_challenge()

    @app.post("/actions/challenges/<int:challenge_id>/resolve")
    def page_resolve_challenge(challenge_id: int):
        return do_resolve_challenge(challenge_id)

    @app.post("/actions/pay")
    def page_pay():
        return do_pay()

    @app.post("/actions/advances")
    def page_advance_pay():
        return do_advance_pay()

    @app.post("/actions/samples/load")
    def page_load_sample():
        return do_load_sample()

    # -- JSON API ---------------------------------------------------------
    @app.post("/api/chain/advance")
    def api_advance():
        return do_advance()

    @app.post("/api/batches")
    def api_append():
        return do_append()

    @app.post("/api/challenges")
    def api_open_challenge():
        return do_open_challenge()

    @app.post("/api/challenges/<int:challenge_id>/resolve")
    def api_resolve_challenge(challenge_id: int):
        return do_resolve_challenge(challenge_id)

    @app.post("/api/pay")
    def api_pay():
        return do_pay()

    @app.post("/api/advances")
    def api_advance_pay():
        return do_advance_pay()

    @app.post("/api/samples/load")
    def api_load_sample():
        return do_load_sample()

    @app.get("/api/state")
    def api_state():
        return jsonify(store.snapshot())

    @app.get("/api/sample")
    def api_sample():
        return jsonify(json.loads(SAMPLE_FILE.read_text(encoding="utf-8")))

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True, "height": store.chain_height()})

    return app


app = create_app()


if __name__ == "__main__":
    app.run(
        host=os.environ.get("HOST", "127.0.0.1"),
        port=int(os.environ.get("PORT", "5000")),
        debug=False,
    )
