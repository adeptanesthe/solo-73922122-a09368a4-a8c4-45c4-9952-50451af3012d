"""Rollup withdrawal drill — domain model and SQLite persistence.

The drill models a rollup whose withdrawals become payable only after
``WITHDRAWAL_DELAY`` synthetic L1 blocks.  Each append creates one uniquely
numbered batch holding exactly one withdrawal.  Challenges freeze payouts from
their batch onward; an upheld challenge truncates the chain of batches from
that batch onward.

The module is independent of Flask.  Every state transition runs inside one
``BEGIN IMMEDIATE`` transaction, so concurrent writers are serialised and a
crash can never leave a half-applied transition.
"""

from __future__ import annotations

import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Optional

WITHDRAWAL_DELAY = 5  # L1 blocks between batch inclusion and finality

_INIT_LOCK = threading.Lock()

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class DrillError(Exception):
    """Base class for errors that are safe to show to an operator."""

    status = 400
    code = "bad_request"

    def __init__(self, message: str, *, status: Optional[int] = None,
                 code: Optional[str] = None):
        super().__init__(message)
        self.message = message
        if status is not None:
            self.status = status
        if code is not None:
            self.code = code


class NotFound(DrillError):
    status = 404
    code = "not_found"


class Conflict(DrillError):
    status = 409
    code = "conflict"


class NotReady(DrillError):
    """Withdrawal exists and is valid, but not payable yet."""

    status = 409
    code = "not_ready"


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_WITHDRAWAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")


def normalise_address(raw: Any) -> str:
    if not isinstance(raw, str):
        raise DrillError("收款地址必填")
    value = raw.strip()
    if not _ADDRESS_RE.match(value):
        raise DrillError("收款地址必须是 0x 开头的 40 位十六进制地址")
    return value.lower()


def normalise_withdrawal_id(raw: Any) -> str:
    if not isinstance(raw, str):
        raise DrillError("提现号必填")
    value = raw.strip()
    if not _WITHDRAWAL_RE.match(value):
        raise DrillError("提现号需为 1-64 位字母、数字或 . _ : - 组合")
    return value


def parse_amount(raw: Any) -> int:
    """Accept an int or an ASCII decimal string; unit is token base units."""
    if isinstance(raw, bool):
        raise DrillError("金额必须是正整数（代币最小单位）")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text or not text.isascii() or not text.isdigit():
            raise DrillError("金额必须是正整数（代币最小单位）")
        value = int(text, 10)
    else:
        raise DrillError("金额必须是正整数（代币最小单位）")
    if value <= 0:
        raise DrillError("金额必须是正整数（代币最小单位）")
    if value >= 2**256:
        raise DrillError("金额超出 uint256 范围")
    return value


def parse_height(raw: Any) -> int:
    if isinstance(raw, bool):
        raise DrillError("区块高度必须是非负整数")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and raw.strip().isascii() and raw.strip().isdigit():
        value = int(raw.strip(), 10)
    else:
        raise DrillError("区块高度必须是非负整数")
    if value < 0:
        raise DrillError("区块高度必须是非负整数")
    if value >= 2**63:
        raise DrillError("区块高度过大")
    return value


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT    NOT NULL,
    height      INTEGER NOT NULL,
    status      TEXT    NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'truncated')),
    truncated_at_height INTEGER
);

CREATE TABLE IF NOT EXISTS withdrawals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id      INTEGER NOT NULL REFERENCES batches(id),
    withdrawal_id TEXT    NOT NULL,
    address       TEXT    NOT NULL,
    amount        TEXT    NOT NULL,          -- decimal string, uint256-safe
    live          INTEGER NOT NULL DEFAULT 1, -- 0 once its batch is truncated
    created_at    TEXT    NOT NULL,
    paid_tx       TEXT    UNIQUE,
    paid_at       TEXT,
    paid_height   INTEGER
);

-- A withdrawal id exists at most once among live (non-truncated) rows.
-- Truncated rows keep their history but leave the id namespace.
CREATE UNIQUE INDEX IF NOT EXISTS ux_withdrawals_live_id
    ON withdrawals(withdrawal_id) WHERE live = 1;

CREATE TABLE IF NOT EXISTS challenges (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id       INTEGER NOT NULL REFERENCES batches(id),
    reason         TEXT    NOT NULL DEFAULT '',
    status         TEXT    NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending', 'rejected', 'upheld', 'void')),
    created_at     TEXT    NOT NULL,
    resolved_at    TEXT,
    resolved_height INTEGER
);

CREATE INDEX IF NOT EXISTS ix_challenges_batch ON challenges(batch_id);

-- At most one pending challenge per batch.
CREATE UNIQUE INDEX IF NOT EXISTS ux_challenges_pending
    ON challenges(batch_id) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS chain (
    id     INTEGER PRIMARY KEY CHECK (id = 1),
    height INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS receipts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    withdrawal_row INTEGER NOT NULL REFERENCES withdrawals(id),
    withdrawal_id  TEXT    NOT NULL,
    batch_id       INTEGER NOT NULL,
    amount         TEXT    NOT NULL,
    address        TEXT    NOT NULL,
    txid           TEXT    NOT NULL UNIQUE,
    height         INTEGER NOT NULL,
    created_at     TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_receipts_withdrawal ON receipts(withdrawal_id);

-- Advances ("垫款"): while a withdrawal is still in the challenge window, an
-- operator can pay part of it out of an advance account.  At most one advance
-- per withdrawal id, across truncations and re-reports; rows survive even
-- when the original batch is truncated.
CREATE TABLE IF NOT EXISTS advances (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    withdrawal_id     TEXT    NOT NULL UNIQUE,
    batch_id          INTEGER NOT NULL,
    withdrawal_row    INTEGER NOT NULL REFERENCES withdrawals(id),
    original_address  TEXT    NOT NULL,
    original_amount   TEXT    NOT NULL,
    advance_address   TEXT    NOT NULL,
    advance_amount    TEXT    NOT NULL,
    txid              TEXT    NOT NULL UNIQUE,
    height            INTEGER NOT NULL,
    created_at        TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_advances_withdrawal ON advances(withdrawal_id);

CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    at      TEXT NOT NULL,
    kind    TEXT NOT NULL,
    message TEXT NOT NULL
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Store:
    """SQLite-backed drill state.

    Connections are short-lived and never shared across threads.  WAL plus
    ``BEGIN IMMEDIATE`` gives atomic, serialised read-modify-write.
    """

    def __init__(self, path: str):
        self.path = path
        directory = os.path.dirname(os.path.abspath(path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        with _INIT_LOCK:
            self._initialise()

    # -- plumbing ---------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 15000")
        return conn

    def _initialise(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = FULL")
            conn.executescript(SCHEMA)
            conn.execute("INSERT OR IGNORE INTO chain(id, height) VALUES (1, ?)", (0,))
        finally:
            conn.close()

    @contextmanager
    def write(self):
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @contextmanager
    def read(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    # -- helpers ----------------------------------------------------------
    @staticmethod
    def _event(conn: sqlite3.Connection, kind: str, message: str) -> None:
        conn.execute(
            "INSERT INTO events(at, kind, message) VALUES (?, ?, ?)",
            (utcnow(), kind, message),
        )

    @staticmethod
    def height(conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT height FROM chain WHERE id = 1").fetchone()
        return int(row["height"])

    @staticmethod
    def _live_batch_for(conn: sqlite3.Connection, withdrawal_id: str) -> Optional[int]:
        row = conn.execute(
            """SELECT w.batch_id FROM withdrawals w JOIN batches b ON b.id = w.batch_id
               WHERE w.withdrawal_id = ? AND b.status = 'active' AND w.live = 1""",
            (withdrawal_id,),
        ).fetchone()
        return int(row["batch_id"]) if row else None

    @staticmethod
    def _check_rereport_matches_advance(
        conn: sqlite3.Connection, wid: str, addr: str, amt: int
    ) -> None:
        """A re-reported id that already has an advance must keep the original
        payee address and withdrawal amount.  A mismatch raises and, because
        every caller runs inside one transaction, the whole request (or the
        whole sample import) is rolled back and the ledger is untouched.
        """
        adv = conn.execute(
            "SELECT * FROM advances WHERE withdrawal_id = ?", (wid,)
        ).fetchone()
        if adv is None:
            return
        if addr != adv["original_address"] or str(amt) != adv["original_amount"]:
            raise Conflict(
                f"提现号 {wid} 已有垫款，重报必须沿用垫付时的原收款地址 "
                f"{adv['original_address']} 和原提现额 {adv['original_amount']}",
                code="rereport_mismatch",
            )

    # -- chain ------------------------------------------------------------
    def chain_height(self) -> int:
        with self.read() as conn:
            return self.height(conn)

    def advance_chain(self, target_height: Any) -> int:
        """Advance the synthetic L1 height.  Heights are strictly increasing."""
        target = parse_height(target_height)
        with self.write() as conn:
            current = self.height(conn)
            if target <= current:
                raise DrillError(
                    f"新高度必须大于当前高度 {current}", code="height_not_advancing"
                )
            conn.execute("UPDATE chain SET height = ? WHERE id = 1", (target,))
            self._event(conn, "chain", f"L1 高度 {current} → {target}")
            return target

    # -- batches ----------------------------------------------------------
    def _insert_batch(
        self, conn: sqlite3.Connection, wid: str, addr: str, amt: int, height: int
    ) -> dict:
        cur = conn.execute(
            "INSERT INTO batches(created_at, height) VALUES (?, ?)", (utcnow(), height)
        )
        batch_id = int(cur.lastrowid)
        conn.execute(
            """INSERT INTO withdrawals(batch_id, withdrawal_id, address, amount, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (batch_id, wid, addr, str(amt), utcnow()),
        )
        return {
            "batch_id": batch_id,
            "height": height,
            "due_height": height + WITHDRAWAL_DELAY,
            "withdrawal_id": wid,
            "address": addr,
            "amount": str(amt),
        }

    def append_batch(self, withdrawal_id: Any, address: Any, amount: Any) -> dict:
        wid = normalise_withdrawal_id(withdrawal_id)
        addr = normalise_address(address)
        amt = parse_amount(amount)
        with self.write() as conn:
            height = self.height(conn)
            if self._live_batch_for(conn, wid) is not None:
                raise Conflict(
                    f"提现号 {wid} 在有效批次中已存在", code="duplicate_withdrawal"
                )
            self._check_rereport_matches_advance(conn, wid, addr, amt)
            result = self._insert_batch(conn, wid, addr, amt, height)
            self._event(
                conn,
                "batch",
                f"追加批次 #{result['batch_id']}（提现号 {wid}，金额 {amt}，高度 {height}）",
            )
            return result

    def import_batches(self, entries: Any) -> dict:
        """Load a sample list atomically.

        Each entry is ``{"height": int, "withdrawal_id": str,
        "address": str, "amount": str|int}``.  Heights must be non-decreasing
        and not below the current head; the head advances to each new height.
        Nothing is written if any entry is invalid.
        """
        if not isinstance(entries, list) or not entries:
            raise DrillError("样例必须是非空批次数组", code="bad_sample")
        if len(entries) > 500:
            raise DrillError("单次最多载入 500 个批次", code="bad_sample")
        prepared = []
        seen: set[str] = set()
        last_height: Optional[int] = None
        for index, entry in enumerate(entries, 1):
            if not isinstance(entry, dict):
                raise DrillError(f"第 {index} 条样例不是对象", code="bad_sample")
            try:
                height = parse_height(entry.get("height"))
                wid = normalise_withdrawal_id(entry.get("withdrawal_id"))
                addr = normalise_address(entry.get("address"))
                amt = parse_amount(entry.get("amount"))
            except DrillError as exc:
                raise DrillError(
                    f"第 {index} 条样例无效：{exc.message}", code="bad_sample"
                ) from None
            if last_height is not None and height < last_height:
                raise DrillError(
                    f"第 {index} 条样例高度 {height} 低于前一条 {last_height}",
                    code="bad_sample",
                )
            if wid in seen:
                raise DrillError(
                    f"样例中提现号 {wid} 重复", code="duplicate_withdrawal"
                )
            seen.add(wid)
            prepared.append((height, wid, addr, amt))
            last_height = height

        with self.write() as conn:
            head = self.height(conn)
            if prepared[0][0] < head:
                raise DrillError(
                    f"样例起始高度 {prepared[0][0]} 低于当前高度 {head}",
                    code="bad_sample",
                )
            for height, wid, addr, amt in prepared:
                if self._live_batch_for(conn, wid) is not None:
                    raise Conflict(
                        f"提现号 {wid} 在有效批次中已存在", code="duplicate_withdrawal"
                    )
            for height, wid, addr, amt in prepared:
                self._check_rereport_matches_advance(conn, wid, addr, amt)
            created = []
            for height, wid, addr, amt in prepared:
                if height > head:
                    head = height
                    conn.execute("UPDATE chain SET height = ? WHERE id = 1", (head,))
                created.append(self._insert_batch(conn, wid, addr, amt, height))
            self._event(conn, "import", f"载入样例 {len(created)} 个批次")
            return {"height": head, "batches": created}

    def _batch_row(self, conn: sqlite3.Connection, batch_id: int) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()
        if row is None:
            raise NotFound(f"批次 #{batch_id} 不存在")
        return row

    # -- challenges -------------------------------------------------------
    def open_challenge(self, batch_id: Any, reason: str = "") -> dict:
        batch_id = parse_height(batch_id)  # same non-negative integer rules
        reason = (reason or "").strip()
        if len(reason) > 500:
            raise DrillError("挑战理由最多 500 字")
        with self.write() as conn:
            batch = self._batch_row(conn, batch_id)
            if batch["status"] != "active":
                raise Conflict(f"批次 #{batch_id} 已被截断，无法挑战", code="batch_truncated")
            height = self.height(conn)
            due = int(batch["height"]) + WITHDRAWAL_DELAY
            if height >= due:
                raise Conflict(
                    f"批次 #{batch_id} 已于高度 {due} 到期，不能再提挑战",
                    code="challenge_too_late",
                )
            if conn.execute(
                "SELECT 1 FROM challenges WHERE batch_id = ? AND status = 'pending'",
                (batch_id,),
            ).fetchone():
                raise Conflict(f"批次 #{batch_id} 已有待决挑战", code="challenge_pending")
            cur = conn.execute(
                "INSERT INTO challenges(batch_id, reason, created_at) VALUES (?, ?, ?)",
                (batch_id, reason, utcnow()),
            )
            challenge_id = int(cur.lastrowid)
            self._event(
                conn, "challenge",
                f"批次 #{batch_id} 提出挑战 #{challenge_id}（高度 {height}）",
            )
            return {
                "challenge_id": challenge_id,
                "batch_id": batch_id,
                "status": "pending",
                "height": height,
            }

    def resolve_challenge(self, challenge_id: Any, uphold: bool) -> dict:
        challenge_id = parse_height(challenge_id)
        with self.write() as conn:
            row = conn.execute(
                "SELECT * FROM challenges WHERE id = ?", (challenge_id,)
            ).fetchone()
            if row is None:
                raise NotFound(f"挑战 #{challenge_id} 不存在")
            if row["status"] != "pending":
                raise Conflict(
                    f"挑战 #{challenge_id} 已结束（{row['status']}）",
                    code="already_resolved",
                )
            batch_id = int(row["batch_id"])
            height = self.height(conn)
            conn.execute(
                """UPDATE challenges SET status = ?, resolved_at = ?, resolved_height = ?
                   WHERE id = ?""",
                ("upheld" if uphold else "rejected", utcnow(), height, challenge_id),
            )
            removed: list[str] = []
            if uphold:
                # Truncate this batch and every later batch that is still live.
                removed = [
                    r["withdrawal_id"]
                    for r in conn.execute(
                        """SELECT withdrawal_id FROM withdrawals
                           WHERE live = 1 AND batch_id >= ? AND paid_tx IS NULL
                           ORDER BY batch_id, id""",
                        (batch_id,),
                    ).fetchall()
                ]
                conn.execute(
                    """UPDATE batches SET status = 'truncated', truncated_at_height = ?
                       WHERE id >= ? AND status = 'active'""",
                    (height, batch_id),
                )
                # Paid rows stay live: they must never be re-reported/payable
                # again ("same withdrawal id pays at most once").
                conn.execute(
                    """UPDATE withdrawals SET live = 0
                       WHERE batch_id >= ? AND live = 1 AND paid_tx IS NULL""",
                    (batch_id,),
                )
                # Pending challenges on truncated batches are moot.
                conn.execute(
                    """UPDATE challenges SET status = 'void', resolved_at = ?,
                              resolved_height = ?
                       WHERE status = 'pending' AND batch_id IN (
                           SELECT id FROM batches WHERE status = 'truncated')""",
                    (utcnow(), height),
                )
            self._event(
                conn, "challenge",
                f"挑战 #{challenge_id} {'成立' if uphold else '驳回'}（高度 {height}）"
                + (f"，截断 {len(removed)} 个提现" if uphold else ""),
            )
            return {
                "challenge_id": challenge_id,
                "batch_id": batch_id,
                "status": "upheld" if uphold else "rejected",
                "height": height,
                "truncated_withdrawals": removed,
            }

    # -- advances ---------------------------------------------------------
    def advance_pay(
        self,
        batch_id: Any,
        withdrawal_id: Any,
        advance_address: Any,
        advance_amount: Any,
    ) -> dict:
        """Pay part of a still-challengeable withdrawal from an advance account.

        Eligibility mirrors the "valid, not paused, not yet due" rule for the
        batch: the batch must be active with no pending challenge at or before
        it, and the chain head must still be below the batch's due height.
        The advance amount is a positive integer in token base units and must
        be strictly smaller than the withdrawal amount.  Repeating the request
        for a withdrawal that already has an advance returns the original
        advance receipt (same ``txid``) and writes nothing.
        """
        batch_id = parse_height(batch_id)
        wid = normalise_withdrawal_id(withdrawal_id)
        adv_addr = normalise_address(advance_address)
        adv_amt = parse_amount(advance_amount)

        with self.write() as conn:
            # Idempotency: same withdrawal id is advanced at most once and a
            # replay of the original request returns its original credential.
            prior = conn.execute(
                "SELECT * FROM advances WHERE withdrawal_id = ?", (wid,)
            ).fetchone()
            if prior is not None:
                return dict(prior)

            chain = self.height(conn)
            batch = conn.execute(
                "SELECT * FROM batches WHERE id = ?", (batch_id,)
            ).fetchone()
            if batch is None or batch["status"] != "active":
                raise Conflict(
                    f"批次 #{batch_id} 已失效或不存在，无法垫付", code="batch_not_active"
                )
            pending = conn.execute(
                """SELECT c.id, c.batch_id FROM challenges c
                   JOIN batches b ON b.id = c.batch_id
                   WHERE c.status = 'pending' AND b.status = 'active'
                     AND b.id <= ?
                   ORDER BY c.id LIMIT 1""",
                (batch_id,),
            ).fetchone()
            if pending:
                raise NotReady(
                    f"批次 #{pending['batch_id']} 有挑战 #{pending['id']} 待决，"
                    "本批及后续批次暂停，无法垫付",
                    code="challenge_pending",
                )
            w = conn.execute(
                "SELECT * FROM withdrawals WHERE batch_id = ? AND withdrawal_id = ?",
                (batch_id, wid),
            ).fetchone()
            if w is None or not w["live"]:
                raise NotFound(f"批次 #{batch_id} 中不存在有效提现号 {wid}")
            if w["paid_tx"] is not None:
                raise Conflict(
                    f"提现号 {wid} 已付款，不能再垫付", code="already_paid"
                )
            due = int(batch["height"]) + WITHDRAWAL_DELAY
            if chain >= due:
                raise Conflict(
                    f"批次 #{batch_id} 已到到期高度 {due}，无需垫款，走正常付款",
                    code="advance_too_late",
                )
            total = int(w["amount"])
            if adv_amt >= total:
                raise DrillError(
                    f"垫款金额必须低于提现额 {total}（代币最小单位正整数）",
                    code="advance_amount_too_large",
                )

            txid = "adv-" + os.urandom(8).hex()
            now = utcnow()
            cur = conn.execute(
                """INSERT INTO advances(withdrawal_id, batch_id, withdrawal_row,
                                        original_address, original_amount,
                                        advance_address, advance_amount,
                                        txid, height, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (wid, batch_id, w["id"], w["address"], w["amount"],
                 adv_addr, str(adv_amt), txid, chain, now),
            )
            self._event(
                conn, "advance",
                f"提现 {wid} 垫付 {adv_amt}（提现额 {total}）→ {adv_addr}，"
                f"凭据 {txid}（批次 #{batch_id}，高度 {chain}）",
            )
            return dict(
                conn.execute("SELECT * FROM advances WHERE id = ?", (cur.lastrowid,))
                .fetchone()
            )

    # -- payments ---------------------------------------------------------
    def pay(self, batch_id: Any, withdrawal_id: Any, seen_batch: Any) -> dict:
        """Pay a withdrawal after checking the batch number shown on the page.

        ``seen_batch`` is the batch number the operator's page displayed.  A
        stale number (e.g. an outdated page after a truncation) is refused and
        no ledger row is touched.
        """
        batch_id = parse_height(batch_id)
        wid = normalise_withdrawal_id(withdrawal_id)
        if seen_batch is None or (isinstance(seen_batch, str) and not seen_batch.strip()):
            raise DrillError("缺少页面批次号，拒绝付款", code="stale_batch")
        seen = parse_height(seen_batch)

        with self.write() as conn:
            chain = self.height(conn)
            batch = conn.execute(
                "SELECT * FROM batches WHERE id = ?", (batch_id,)
            ).fetchone()
            if batch is None or batch["status"] != "active":
                live = self._live_batch_for(conn, wid)
                target = f"#{live}" if live is not None else "（无）"
                raise Conflict(
                    f"批次 #{batch_id} 已失效或不存在；提现号 {wid} 的当前有效批次为"
                    f"{target}，请刷新页面后重试",
                    code="stale_batch",
                )
            if seen != batch_id:
                raise Conflict(
                    f"页面批次号 {seen} 与请求批次 #{batch_id} 不一致，请刷新页面重试",
                    code="stale_batch",
                )
            w = conn.execute(
                "SELECT * FROM withdrawals WHERE batch_id = ? AND withdrawal_id = ?",
                (batch_id, wid),
            ).fetchone()
            if w is None:
                raise NotFound(f"批次 #{batch_id} 中不存在提现号 {wid}")

            # At most one payment per withdrawal id, across truncations and
            # re-reports.  Replays of a successful request return the receipt.
            prior = conn.execute(
                "SELECT * FROM receipts WHERE withdrawal_id = ? ORDER BY id LIMIT 1",
                (wid,),
            ).fetchone()
            if prior is not None:
                replay = dict(prior)
                replay["advance_repay"] = conn.execute(
                    "SELECT 1 FROM advances WHERE withdrawal_id = ?", (wid,)
                ).fetchone() is not None
                return replay

            pending = conn.execute(
                """SELECT c.id, c.batch_id FROM challenges c
                   JOIN batches b ON b.id = c.batch_id
                   WHERE c.status = 'pending' AND b.status = 'active'
                     AND b.id <= ?
                   ORDER BY c.id LIMIT 1""",
                (batch_id,),
            ).fetchone()
            if pending:
                raise NotReady(
                    f"批次 #{pending['batch_id']} 有挑战 #{pending['id']} 待决，"
                    "本批及后续批次付款暂停",
                    code="challenge_pending",
                )
            due = int(batch["height"]) + WITHDRAWAL_DELAY
            if chain < due:
                raise NotReady(
                    f"批次 #{batch_id} 尚未到期（高度 {chain}/{due}）", code="not_due"
                )

            # If the withdrawal was advanced, the simulated payout settles the
            # full withdrawal amount to the advance account (the original
            # payee was already covered out of the advance fund).
            adv = conn.execute(
                "SELECT * FROM advances WHERE withdrawal_id = ?", (wid,)
            ).fetchone()
            pay_address = adv["advance_address"] if adv is not None else w["address"]

            txid = "tx-" + os.urandom(8).hex()
            conn.execute(
                """UPDATE withdrawals SET paid_tx = ?, paid_at = ?, paid_height = ?
                   WHERE id = ?""",
                (txid, utcnow(), chain, w["id"]),
            )
            conn.execute(
                """INSERT INTO receipts(withdrawal_row, withdrawal_id, batch_id, amount,
                                         address, txid, height, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (w["id"], wid, batch_id, w["amount"], pay_address, txid, chain, utcnow()),
            )
            if adv is not None:
                self._event(
                    conn, "pay",
                    f"提现 {wid} 到期回款：全额 {w['amount']} 结给垫付方 {pay_address}，"
                    f"垫款凭据 {adv['txid']} 已回款（批次 #{batch_id}，{txid}）",
                )
            else:
                self._event(conn, "pay", f"提现 {wid} 付款成功 {txid}（批次 #{batch_id}）")
            receipt = dict(
                conn.execute(
                    "SELECT * FROM receipts WHERE withdrawal_row = ?", (w["id"],)
                ).fetchone()
            )
            receipt["advance_repay"] = adv is not None
            return receipt

    # -- views ------------------------------------------------------------
    @staticmethod
    def _advance_status(conn: sqlite3.Connection, adv: sqlite3.Row,
                        w: Optional[sqlite3.Row] = None) -> str:
        """One of: repaid (已回款), pending (待回款), awaiting_rereport (等重报).

        Repayment is a global fact per withdrawal id (the receipt always
        exists once the full amount settles), so it is checked across all
        receipts rather than only the row the caller happens to pass in —
        an old truncated row must not read as "awaiting re-report" after the
        re-reported withdrawal has been repaid.
        """
        paid = conn.execute(
            "SELECT 1 FROM receipts WHERE withdrawal_id = ?",
            (adv["withdrawal_id"],),
        ).fetchone() is not None
        if paid:
            return "repaid"
        if w is not None and w["paid_tx"] is not None:
            return "repaid"
        live = conn.execute(
            """SELECT 1 FROM withdrawals ww JOIN batches bb ON bb.id = ww.batch_id
               WHERE ww.withdrawal_id = ? AND bb.status = 'active'
                 AND ww.live = 1 AND ww.paid_tx IS NULL""",
            (adv["withdrawal_id"],),
        ).fetchone()
        return "pending" if live is not None else "awaiting_rereport"

    def snapshot(self) -> dict:
        with self.read() as conn:
            height = self.height(conn)
            advance_rows = conn.execute(
                "SELECT * FROM advances ORDER BY id"
            ).fetchall()
            advance_by_id = {a["withdrawal_id"]: a for a in advance_rows}
            batches = []
            for b in conn.execute("SELECT * FROM batches ORDER BY id").fetchall():
                due = int(b["height"]) + WITHDRAWAL_DELAY
                withdrawals = []
                for w in conn.execute(
                    "SELECT * FROM withdrawals WHERE batch_id = ? ORDER BY id",
                    (b["id"],),
                ).fetchall():
                    receipt = conn.execute(
                        "SELECT * FROM receipts WHERE withdrawal_row = ?", (w["id"],)
                    ).fetchone()
                    adv = advance_by_id.get(w["withdrawal_id"])
                    withdrawals.append(
                        {
                            "withdrawal_id": w["withdrawal_id"],
                            "address": w["address"],
                            "amount": w["amount"],
                            "live": bool(w["live"]),
                            "paid_tx": w["paid_tx"],
                            "paid_at": w["paid_at"],
                            "paid_height": w["paid_height"],
                            "receipt": dict(receipt) if receipt else None,
                            "has_advance": adv is not None,
                            "advance_status": (
                                self._advance_status(conn, adv, w) if adv else None
                            ),
                        }
                    )
                challenges = [
                    dict(c)
                    for c in conn.execute(
                        "SELECT * FROM challenges WHERE batch_id = ? ORDER BY id",
                        (b["id"],),
                    ).fetchall()
                ]
                # A challenge on batch M pauses M and all later batches.
                paused_by = conn.execute(
                    """SELECT c.id, c.batch_id FROM challenges c
                       JOIN batches bb ON bb.id = c.batch_id
                       WHERE c.status = 'pending' AND bb.status = 'active'
                         AND bb.id <= ? ORDER BY c.id LIMIT 1""",
                    (b["id"],),
                ).fetchone()
                active = b["status"] == "active"
                unpaid_live = any(
                    w["live"] and w["paid_tx"] is None for w in withdrawals
                )
                batches.append(
                    {
                        "batch_id": b["id"],
                        "height": int(b["height"]),
                        "due_height": due,
                        "status": b["status"],
                        "truncated_at_height": b["truncated_at_height"],
                        "due": height >= due,
                        "paused": paused_by is not None,
                        "paused_by": dict(paused_by) if paused_by else None,
                        "payable": (
                            active and height >= due and paused_by is None
                            and unpaid_live
                        ),
                        "withdrawals": withdrawals,
                        "challenges": challenges,
                    }
                )
            receipts = []
            for r in conn.execute(
                "SELECT * FROM receipts ORDER BY id DESC"
            ).fetchall():
                item = dict(r)
                item["advance_repay"] = r["withdrawal_id"] in advance_by_id
                receipts.append(item)
            advances = []
            for a in advance_rows:
                item = dict(a)
                item["status"] = self._advance_status(conn, a)
                current_batch = self._live_batch_for(conn, a["withdrawal_id"])
                item["current_batch_id"] = current_batch
                advances.append(item)
            events = [
                dict(e)
                for e in conn.execute(
                    "SELECT * FROM events ORDER BY id DESC LIMIT 40"
                ).fetchall()
            ]
            return {
                "height": height,
                "withdrawal_delay": WITHDRAWAL_DELAY,
                "batches": batches,
                "receipts": receipts,
                "advances": advances,
                "events": events,
            }
