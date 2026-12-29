"""PostgreSQL 17 persistence layer for firefly-receipts (lazy psycopg import)."""

from __future__ import annotations

from datetime import date, datetime, timezone
import json
import time
from typing import Any, Callable, Sequence

from .config import DEFAULT_SOURCE_ACCOUNT, Settings
from .domain import ReceiptItemInput, normalize_category

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS receipts (
    id BIGSERIAL PRIMARY KEY,
    merchant TEXT NOT NULL DEFAULT '',
    purchase_date DATE NOT NULL,
    receipt_total_cents INTEGER NOT NULL DEFAULT 0,
    computed_total_cents INTEGER NOT NULL DEFAULT 0,
    sum_mismatch BOOLEAN NOT NULL DEFAULT FALSE,
    source_account TEXT NOT NULL DEFAULT 'Konto Pekao',
    status TEXT NOT NULL DEFAULT 'processing',
    firefly_withdrawal_id TEXT,
    firefly_transfer_id TEXT,
    raw_ocr_json JSONB,
    image_paths_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    error_message TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    approved_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS receipt_items (
    id BIGSERIAL PRIMARY KEY,
    receipt_id BIGINT NOT NULL REFERENCES receipts(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL,
    unit_info TEXT NOT NULL DEFAULT '',
    quantity DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    unit_price_cents INTEGER,
    effective_price_cents INTEGER NOT NULL,
    category TEXT NOT NULL,
    is_deposit_return BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE TABLE IF NOT EXISTS receipt_item_shares (
    item_id BIGINT NOT NULL REFERENCES receipt_items(id) ON DELETE CASCADE,
    participant_key TEXT NOT NULL,
    weight DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    PRIMARY KEY (item_id, participant_key)
);

CREATE INDEX IF NOT EXISTS idx_receipts_status_created ON receipts(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_receipt_items_receipt ON receipt_items(receipt_id, position);
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _sanitize_iso_date(raw: str | None) -> str:
    """Validate YYYY-MM-DD for PostgreSQL DATE column, falling back to today UTC."""
    candidate = (raw or "").strip()[:10]
    try:
        return date.fromisoformat(candidate).isoformat()
    except ValueError:
        return datetime.now(timezone.utc).date().isoformat()


def _format_temporal(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _normalize_raw_ocr_json(raw: str | None) -> str | None:
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return json.dumps({"raw_text": stripped}, ensure_ascii=False)
    return json.dumps(parsed, ensure_ascii=False)


class ReceiptRepository:
    """PostgreSQL 17 repository with lazy psycopg import for stdlib host testability."""

    def __init__(
        self,
        settings: Settings,
        *,
        connector: Callable[[], Any] | None = None,
    ) -> None:
        self.settings = settings
        self._connector = connector

    def _connect(self) -> Any:
        if self._connector is not None:
            return self._connector()
        import psycopg  # Lazy import so pure-stdlib unit tests run on g580 without psycopg.
        from psycopg.rows import dict_row

        return psycopg.connect(**self.settings.db_connect_kwargs(), row_factory=dict_row)

    def init_db(self, *, retries: int = 5, delay_seconds: float = 2.0) -> None:
        last_exc: Exception | None = None
        for attempt in range(1, max(1, retries) + 1):
            try:
                with self._connect() as conn:
                    with conn.cursor() as cur:
                        cur.execute(SCHEMA_SQL)
                    conn.commit()
                return
            except Exception as exc:
                last_exc = exc
                if attempt < retries:
                    time.sleep(delay_seconds)
        if last_exc is not None:
            raise last_exc

    def create_pending_receipt(
        self,
        *,
        image_paths: Sequence[str],
        source_account: str = DEFAULT_SOURCE_ACCOUNT,
        purchase_date: str = "",
    ) -> int:
        now = _utc_now_iso()
        default_date = _sanitize_iso_date(purchase_date)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO receipts (
                        merchant, purchase_date, receipt_total_cents, computed_total_cents,
                        sum_mismatch, source_account, status, image_paths_json, created_at, updated_at
                    ) VALUES (%s, %s, 0, 0, FALSE, %s, 'processing', %s::jsonb, %s, %s)
                    RETURNING id
                    """,
                    ("", default_date, source_account, json.dumps(list(image_paths)), now, now),
                )
                row = cur.fetchone()
            conn.commit()
            return int(row["id"])

    def set_image_paths(self, receipt_id: int, image_paths: Sequence[str]) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE receipts
                    SET image_paths_json = %s::jsonb, updated_at = %s
                    WHERE id = %s
                    """,
                    (json.dumps(list(image_paths)), now, int(receipt_id)),
                )
            conn.commit()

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
        clean_date = _sanitize_iso_date(purchase_date)
        clean_raw_json = _normalize_raw_ocr_json(raw_ocr_json)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE receipts
                    SET merchant = %s,
                        purchase_date = %s,
                        receipt_total_cents = %s,
                        computed_total_cents = %s,
                        sum_mismatch = %s,
                        status = 'pending',
                        raw_ocr_json = %s::jsonb,
                        error_message = NULL,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (
                        merchant.strip(),
                        clean_date,
                        int(receipt_total_cents),
                        int(computed_total_cents),
                        bool(sum_mismatch),
                        clean_raw_json,
                        now,
                        int(receipt_id),
                    ),
                )
                self._replace_items(cur, receipt_id, items)
            conn.commit()

    def _replace_items(
        self,
        cur: Any,
        receipt_id: int,
        items: Sequence[ReceiptItemInput],
    ) -> None:
        cur.execute("DELETE FROM receipt_items WHERE receipt_id = %s", (int(receipt_id),))
        for idx, item in enumerate(items):
            cur.execute(
                """
                INSERT INTO receipt_items (
                    receipt_id, position, name, unit_info, quantity,
                    unit_price_cents, effective_price_cents, category, is_deposit_return
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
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
                    bool(item.is_deposit_return),
                ),
            )
            item_id = int(cur.fetchone()["id"])
            shares = item.shares if item.shares else [("owner", 1.0)]
            for key, weight in shares:
                cur.execute(
                    """
                    INSERT INTO receipt_item_shares (item_id, participant_key, weight)
                    VALUES (%s, %s, %s)
                    """,
                    (item_id, str(key), float(weight)),
                )

    def mark_error(self, receipt_id: int, message: str) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE receipts
                    SET status = 'error', error_message = %s, updated_at = %s
                    WHERE id = %s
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
        clean_date = _sanitize_iso_date(purchase_date)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE receipts
                    SET merchant = %s,
                        purchase_date = %s,
                        receipt_total_cents = %s,
                        computed_total_cents = %s,
                        sum_mismatch = %s,
                        source_account = %s,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (
                        merchant.strip(),
                        clean_date,
                        int(receipt_total_cents),
                        int(computed_total_cents),
                        bool(sum_mismatch),
                        source_account.strip(),
                        now,
                        int(receipt_id),
                    ),
                )
                self._replace_items(cur, receipt_id, items)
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
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE receipts
                    SET status = 'approved',
                        firefly_withdrawal_id = %s,
                        firefly_transfer_id = %s,
                        image_paths_json = '[]'::jsonb,
                        error_message = NULL,
                        approved_at = %s,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (firefly_withdrawal_id, firefly_transfer_id, now, now, int(receipt_id)),
                )
            conn.commit()

    def mark_rejected(self, receipt_id: int) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE receipts
                    SET status = 'rejected',
                        image_paths_json = '[]'::jsonb,
                        updated_at = %s
                    WHERE id = %s
                    """,
                    (now, int(receipt_id)),
                )
            conn.commit()

    def clear_image_paths(self, receipt_id: int) -> None:
        self.set_image_paths(receipt_id, [])

    def mark_processing(self, receipt_id: int) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE receipts
                    SET status = 'processing', error_message = NULL, updated_at = %s
                    WHERE id = %s
                    """,
                    (now, int(receipt_id)),
                )
            conn.commit()

    def list_receipts(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                if status and status != "all":
                    cur.execute(
                        """
                        SELECT r.*,
                               (SELECT COUNT(*) FROM receipt_items ri WHERE ri.receipt_id = r.id) AS item_count
                        FROM receipts r
                        WHERE r.status = %s
                        ORDER BY r.created_at DESC, r.id DESC
                        LIMIT %s
                        """,
                        (status, int(limit)),
                    )
                else:
                    cur.execute(
                        """
                        SELECT r.*,
                               (SELECT COUNT(*) FROM receipt_items ri WHERE ri.receipt_id = r.id) AS item_count
                        FROM receipts r
                        ORDER BY r.created_at DESC, r.id DESC
                        LIMIT %s
                        """,
                        (int(limit),),
                    )
                rows = cur.fetchall()
            return [self._row_to_summary(row) for row in rows]

    def get_receipt(self, receipt_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM receipts WHERE id = %s", (int(receipt_id),))
                row = cur.fetchone()
                if row is None:
                    return None
                cur.execute(
                    "SELECT * FROM receipt_items WHERE receipt_id = %s ORDER BY position ASC, id ASC",
                    (int(receipt_id),),
                )
                item_rows = cur.fetchall()
                items: list[dict[str, Any]] = []
                for item_row in item_rows:
                    cur.execute(
                        """
                        SELECT participant_key, weight
                        FROM receipt_item_shares
                        WHERE item_id = %s
                        ORDER BY participant_key ASC
                        """,
                        (int(item_row["id"]),),
                    )
                    share_rows = cur.fetchall()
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
            data["image_paths"] = self._parse_image_paths(row.get("image_paths_json"))
            data["image_count"] = len(data["image_paths"])
            return data

    @staticmethod
    def _parse_image_paths(raw: Any) -> list[str]:
        if raw is None:
            return []
        if isinstance(raw, list):
            return [str(p) for p in raw]
        if isinstance(raw, str):
            if not raw.strip():
                return []
            try:
                parsed = json.loads(raw)
            except ValueError:
                return []
            if isinstance(parsed, list):
                return [str(p) for p in parsed]
        return []

    def _row_to_summary(self, row: dict[str, Any]) -> dict[str, Any]:
        image_paths = self._parse_image_paths(row.get("image_paths_json"))
        return {
            "id": int(row["id"]),
            "merchant": str(row.get("merchant") or ""),
            "purchase_date": _format_temporal(row.get("purchase_date")) or "",
            "receipt_total_cents": int(row.get("receipt_total_cents") or 0),
            "computed_total_cents": int(row.get("computed_total_cents") or 0),
            "sum_mismatch": bool(row.get("sum_mismatch")),
            "source_account": str(row.get("source_account") or DEFAULT_SOURCE_ACCOUNT),
            "status": str(row.get("status")),
            "firefly_withdrawal_id": row.get("firefly_withdrawal_id"),
            "firefly_transfer_id": row.get("firefly_transfer_id"),
            "error_message": row.get("error_message"),
            "image_count": len(image_paths),
            "item_count": int(row.get("item_count") or 0),
            "created_at": _format_temporal(row.get("created_at")) or "",
            "updated_at": _format_temporal(row.get("updated_at")) or "",
            "approved_at": _format_temporal(row.get("approved_at")),
        }
