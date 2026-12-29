"""SQLite persistence layer for firefly-receipts (stdlib only)."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Sequence

from .config import DEFAULT_SOURCE_ACCOUNT
from .domain import ReceiptItemInput, normalize_category

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    merchant TEXT NOT NULL DEFAULT '',
    purchase_date TEXT NOT NULL DEFAULT '',
    receipt_total_cents INTEGER NOT NULL DEFAULT 0,
    computed_total_cents INTEGER NOT NULL DEFAULT 0,
    sum_mismatch INTEGER NOT NULL DEFAULT 0,
    source_account TEXT NOT NULL DEFAULT 'Konto Pekao',
    status TEXT NOT NULL DEFAULT 'processing',
    firefly_withdrawal_id TEXT,
    firefly_transfer_id TEXT,
    raw_ocr_json TEXT,
    image_paths_json TEXT NOT NULL DEFAULT '[]',
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    approved_at TEXT
);

CREATE TABLE IF NOT EXISTS receipt_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id INTEGER NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL,
    unit_info TEXT NOT NULL DEFAULT '',
    quantity REAL NOT NULL DEFAULT 1.0,
    unit_price_cents INTEGER,
    effective_price_cents INTEGER NOT NULL,
    category TEXT NOT NULL,
    is_deposit_return INTEGER NOT NULL DEFAULT 0,
    FOREIGN KEY (receipt_id) REFERENCES receipts(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS receipt_item_shares (
    item_id INTEGER NOT NULL,
    participant_key TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 1.0,
    PRIMARY KEY (item_id, participant_key),
    FOREIGN KEY (item_id) REFERENCES receipt_items(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_receipts_status_created ON receipts(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_receipt_items_receipt ON receipt_items(receipt_id, position);
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class ReceiptRepository:
    """Thread-safe per-operation SQLite repository using DELETE journal mode for clean Restic backups."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = DELETE;")
        return conn

    def init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            conn.commit()

    def create_pending_receipt(
        self,
        *,
        image_paths: Sequence[str],
        source_account: str = DEFAULT_SOURCE_ACCOUNT,
        purchase_date: str = "",
    ) -> int:
        now = _utc_now_iso()
        default_date = purchase_date or datetime.now(timezone.utc).date().isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO receipts (
                    merchant, purchase_date, receipt_total_cents, computed_total_cents,
                    sum_mismatch, source_account, status, image_paths_json, created_at, updated_at
                ) VALUES (?, ?, 0, 0, 0, ?, 'processing', ?, ?, ?)
                """,
                ("", default_date, source_account, json.dumps(list(image_paths)), now, now),
            )
            conn.commit()
            return int(cur.lastrowid)

    def save_ocr_result(
        self,
        receipt_id: int,
        *,
        merchant: str,
        purchase_date: str,
        receipt_total_cents: int,
        computed_total_cents: int,
        sum_mismatch: bool,
        items: Sequence[ReceiptItemInput],
        raw_ocr_json: str | None = None,
    ) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE receipts
                SET merchant = ?,
                    purchase_date = ?,
                    receipt_total_cents = ?,
                    computed_total_cents = ?,
                    sum_mismatch = ?,
                    status = 'pending',
                    raw_ocr_json = ?,
                    error_message = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    merchant.strip(),
                    purchase_date.strip()[:10],
                    int(receipt_total_cents),
                    int(computed_total_cents),
                    1 if sum_mismatch else 0,
                    raw_ocr_json,
                    now,
                    int(receipt_id),
                ),
            )
            self._replace_items(conn, receipt_id, items)
            conn.commit()

    def _replace_items(
        self,
        conn: sqlite3.Connection,
        receipt_id: int,
        items: Sequence[ReceiptItemInput],
    ) -> None:
        conn.execute("DELETE FROM receipt_items WHERE receipt_id = ?", (int(receipt_id),))
        for idx, item in enumerate(items):
            cur = conn.execute(
                """
                INSERT INTO receipt_items (
                    receipt_id, position, name, unit_info, quantity,
                    unit_price_cents, effective_price_cents, category, is_deposit_return
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(receipt_id),
                    idx,
                    item.name.strip() or "Pozycja",
                    (item.unit_info or "").strip(),
                    float(item.quantity or 1.0),
                    int(item.unit_price_cents) if item.unit_price_cents is not None else None,
                    int(item.effective_price_cents),
                    normalize_category(item.category),
                    1 if item.is_deposit_return else 0,
                ),
            )
            item_id = int(cur.lastrowid)
            shares = item.shares if item.shares else [("owner", 1.0)]
            for key, weight in shares:
                conn.execute(
                    """
                    INSERT INTO receipt_item_shares (item_id, participant_key, weight)
                    VALUES (?, ?, ?)
                    """,
                    (item_id, str(key), float(weight)),
                )

    def mark_error(self, receipt_id: int, message: str) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE receipts
                SET status = 'error', error_message = ?, updated_at = ?
                WHERE id = ?
                """,
                (message[:1000], now, int(receipt_id)),
            )
            conn.commit()

    def update_receipt_details(
        self,
        receipt_id: int,
        *,
        merchant: str,
        purchase_date: str,
        receipt_total_cents: int,
        computed_total_cents: int,
        sum_mismatch: bool,
        source_account: str,
        items: Sequence[ReceiptItemInput],
    ) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE receipts
                SET merchant = ?,
                    purchase_date = ?,
                    receipt_total_cents = ?,
                    computed_total_cents = ?,
                    sum_mismatch = ?,
                    source_account = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    merchant.strip(),
                    purchase_date.strip()[:10],
                    int(receipt_total_cents),
                    int(computed_total_cents),
                    1 if sum_mismatch else 0,
                    source_account.strip(),
                    now,
                    int(receipt_id),
                ),
            )
            self._replace_items(conn, receipt_id, items)
            conn.commit()

    def mark_approved(
        self,
        receipt_id: int,
        *,
        firefly_withdrawal_id: str | None,
        firefly_transfer_id: str | None,
    ) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE receipts
                SET status = 'approved',
                    firefly_withdrawal_id = ?,
                    firefly_transfer_id = ?,
                    image_paths_json = '[]',
                    error_message = NULL,
                    approved_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (firefly_withdrawal_id, firefly_transfer_id, now, now, int(receipt_id)),
            )
            conn.commit()

    def mark_rejected(self, receipt_id: int) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE receipts
                SET status = 'rejected',
                    image_paths_json = '[]',
                    updated_at = ?
                WHERE id = ?
                """,
                (now, int(receipt_id)),
            )
            conn.commit()

    def clear_image_paths(self, receipt_id: int) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                "UPDATE receipts SET image_paths_json = '[]', updated_at = ? WHERE id = ?",
                (now, int(receipt_id)),
            )
            conn.commit()

    def mark_processing(self, receipt_id: int) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                "UPDATE receipts SET status = 'processing', error_message = NULL, updated_at = ? WHERE id = ?",
                (now, int(receipt_id)),
            )
            conn.commit()

    def list_receipts(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status and status != "all":
                rows = conn.execute(
                    """
                    SELECT r.*,
                           (SELECT COUNT(*) FROM receipt_items ri WHERE ri.receipt_id = r.id) AS item_count
                    FROM receipts r
                    WHERE r.status = ?
                    ORDER BY r.created_at DESC, r.id DESC
                    LIMIT ?
                    """,
                    (status, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT r.*,
                           (SELECT COUNT(*) FROM receipt_items ri WHERE ri.receipt_id = r.id) AS item_count
                    FROM receipts r
                    ORDER BY r.created_at DESC, r.id DESC
                    LIMIT ?
                    """,
                    (int(limit),),
                ).fetchall()
            return [self._row_to_summary(row) for row in rows]

    def get_receipt(self, receipt_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM receipts WHERE id = ?", (int(receipt_id),)).fetchone()
            if row is None:
                return None
            item_rows = conn.execute(
                "SELECT * FROM receipt_items WHERE receipt_id = ? ORDER BY position ASC, id ASC",
                (int(receipt_id),),
            ).fetchall()
            items: list[dict[str, Any]] = []
            for item_row in item_rows:
                share_rows = conn.execute(
                    "SELECT participant_key, weight FROM receipt_item_shares WHERE item_id = ? ORDER BY participant_key ASC",
                    (int(item_row["id"]),),
                ).fetchall()
                shares = [
                    {"key": str(s["participant_key"]), "weight": float(s["weight"])}
                    for s in share_rows
                ]
                items.append(
                    {
                        "id": int(item_row["id"]),
                        "name": str(item_row["name"]),
                        "unit_info": str(item_row["unit_info"]),
                        "quantity": float(item_row["quantity"]),
                        "unit_price_cents": (
                            int(item_row["unit_price_cents"])
                            if item_row["unit_price_cents"] is not None
                            else None
                        ),
                        "effective_price_cents": int(item_row["effective_price_cents"]),
                        "category": str(item_row["category"]),
                        "is_deposit_return": bool(item_row["is_deposit_return"]),
                        "shares": shares or [{"key": "owner", "weight": 1.0}],
                    }
                )
            data = self._row_to_summary(row)
            data["items"] = items
            data["image_paths"] = self._parse_image_paths(row["image_paths_json"])
            data["image_count"] = len(data["image_paths"])
            return data

    @staticmethod
    def _parse_image_paths(raw: str | None) -> list[str]:
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
        if not isinstance(parsed, list):
            return []
        return [str(p) for p in parsed]

    def _row_to_summary(self, row: sqlite3.Row) -> dict[str, Any]:
        image_paths = self._parse_image_paths(row["image_paths_json"])
        keys = set(row.keys())
        return {
            "id": int(row["id"]),
            "merchant": str(row["merchant"] or ""),
            "purchase_date": str(row["purchase_date"] or ""),
            "receipt_total_cents": int(row["receipt_total_cents"] or 0),
            "computed_total_cents": int(row["computed_total_cents"] or 0),
            "sum_mismatch": bool(row["sum_mismatch"]),
            "source_account": str(row["source_account"] or DEFAULT_SOURCE_ACCOUNT),
            "status": str(row["status"]),
            "firefly_withdrawal_id": row["firefly_withdrawal_id"],
            "firefly_transfer_id": row["firefly_transfer_id"],
            "error_message": row["error_message"],
            "image_count": len(image_paths),
            "item_count": int(row["item_count"]) if "item_count" in keys else 0,
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "approved_at": row["approved_at"],
        }
