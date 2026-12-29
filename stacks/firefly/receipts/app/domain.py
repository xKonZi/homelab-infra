"""Pure domain logic for receipt math, splitting, Firefly payloads, and HMAC tokens."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import hmac
import json
import time
from typing import Any, Sequence

from .config import (
    CANONICAL_CATEGORIES,
    DEFAULT_CATEGORY,
    DEPOSIT_RETURN_CATEGORY,
    PARTICIPANT_KEYS,
    Participant,
    SETTLE_UP_ACCOUNT,
)

QUICK_APPROVE_TTL_SECONDS = 7 * 24 * 3600
UI_TOKEN_TTL_SECONDS = 12 * 3600


def to_cents(value: int | float | str | Decimal) -> int:
    """Convert a PLN amount (number or string with '.' or ',') to integer grosze."""
    if isinstance(value, bool):
        raise ValueError("Boolean is not a valid monetary amount")
    if isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, Decimal):
        dec = value
    else:
        raw = str(value).strip().replace("\u00a0", "").replace(" ", "")
        raw = raw.replace("zł", "").replace("PLN", "").strip()
        if not raw:
            raise ValueError("Empty monetary amount")
        if "," in raw and "." not in raw:
            raw = raw.replace(",", ".")
        elif "," in raw and "." in raw:
            if raw.rfind(",") > raw.rfind("."):
                raw = raw.replace(".", "").replace(",", ".")
            else:
                raw = raw.replace(",", "")
        try:
            dec = Decimal(raw)
        except InvalidOperation as exc:
            raise ValueError(f"Invalid monetary amount: {value!r}") from exc
    return int((dec * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def format_pln(cents: int) -> str:
    """Format integer grosze as Polish currency string, e.g. '12,34 zł'."""
    sign = "-" if cents < 0 else ""
    abs_cents = abs(int(cents))
    whole, frac = divmod(abs_cents, 100)
    return f"{sign}{whole},{frac:02d} zł"


def cents_to_api_amount(cents: int) -> str:
    """Format integer grosze for Firefly III JSON API, e.g. '12.34'."""
    sign = "-" if cents < 0 else ""
    abs_cents = abs(int(cents))
    whole, frac = divmod(abs_cents, 100)
    return f"{sign}{whole}.{frac:02d}"


def normalize_category(category: str | None) -> str:
    """Map category string to one of the 14 canonical categories."""
    cleaned = (category or "").strip()
    if cleaned in CANONICAL_CATEGORIES:
        return cleaned
    lowered = cleaned.lower()
    for canonical in CANONICAL_CATEGORIES:
        if canonical.lower() == lowered:
            return canonical
    return DEFAULT_CATEGORY


@dataclass(frozen=True)
class ReceiptItemInput:
    name: str
    effective_price_cents: int
    category: str = DEFAULT_CATEGORY
    unit_info: str = ""
    quantity: float = 1.0
    unit_price_cents: int | None = None
    is_deposit_return: bool = False
    shares: list[tuple[str, float]] = field(default_factory=list)


@dataclass(frozen=True)
class MathValidation:
    receipt_total_cents: int
    computed_total_cents: int
    diff_cents: int
    sum_mismatch: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_total_cents": self.receipt_total_cents,
            "receipt_total_pln": format_pln(self.receipt_total_cents),
            "computed_total_cents": self.computed_total_cents,
            "computed_total_pln": format_pln(self.computed_total_cents),
            "diff_cents": self.diff_cents,
            "diff_pln": format_pln(self.diff_cents),
            "sum_mismatch": self.sum_mismatch,
        }


def validate_receipt_math(receipt_total_cents: int, items: Sequence[ReceiptItemInput]) -> MathValidation:
    """Independently sum item effective prices and compare against receipt total."""
    computed = sum(int(item.effective_price_cents) for item in items)
    diff = int(receipt_total_cents) - computed
    mismatch = (diff != 0) or (int(receipt_total_cents) <= 0)
    return MathValidation(
        receipt_total_cents=int(receipt_total_cents),
        computed_total_cents=computed,
        diff_cents=diff,
        sum_mismatch=mismatch,
    )


def _normalize_shares(shares: Sequence[tuple[str, float]]) -> list[tuple[str, float]]:
    merged: dict[str, float] = {}
    for key, weight in shares:
        norm_key = str(key).strip()
        if norm_key not in PARTICIPANT_KEYS:
            continue
        w = float(weight)
        if w <= 0:
            continue
        merged[norm_key] = merged.get(norm_key, 0.0) + w
    if not merged:
        return [("owner", 1.0)]
    order = {k: idx for idx, k in enumerate(PARTICIPANT_KEYS)}
    return sorted(merged.items(), key=lambda pair: order[pair[0]])


def allocate_item_cents(amount_cents: int, shares: Sequence[tuple[str, float]]) -> dict[str, int]:
    """Deterministically allocate amount_cents (positive or negative) with 1-grosz precision.

    Uses the largest-remainder method; ties prefer 'owner', then PARTICIPANT_KEYS order.
    Guarantees sum(result.values()) == amount_cents.
    """
    normalized = _normalize_shares(shares)
    if len(normalized) == 1:
        return {normalized[0][0]: int(amount_cents)}

    sign = -1 if amount_cents < 0 else 1
    abs_total = abs(int(amount_cents))
    total_weight = sum(weight for _, weight in normalized)
    order = {k: idx for idx, k in enumerate(PARTICIPANT_KEYS)}

    exact_shares: list[tuple[str, int, float, int]] = []
    floor_sum = 0
    for key, weight in normalized:
        raw = abs_total * (weight / total_weight)
        floored = int(raw)
        remainder = raw - floored
        floor_sum += floored
        exact_shares.append((key, floored, remainder, order[key]))

    leftover = abs_total - floor_sum
    # Largest remainder first; on tie prefer owner (lower order index).
    ranked = sorted(exact_shares, key=lambda entry: (-round(entry[2], 12), entry[3]))
    allocations: dict[str, int] = {key: floored for key, floored, _, _ in exact_shares}
    for idx in range(leftover):
        allocations[ranked[idx][0]] += 1

    return {key: sign * allocations[key] for key, _, _, _ in exact_shares}


def _rebalance_owner_categories(category_cents: dict[str, int]) -> dict[str, int]:
    """Ensure no negative category remains after subtracting deposit returns."""
    working = dict(category_cents)
    while True:
        negatives = [cat for cat, val in working.items() if val < 0]
        if not negatives:
            break
        neg_cat = negatives[0]
        deficit = -working.pop(neg_cat)
        positives = sorted(
            ((cat, val) for cat, val in working.items() if val > 0),
            key=lambda pair: (-pair[1], pair[0]),
        )
        if not positives:
            break
        for pos_cat, pos_val in positives:
            if deficit <= 0:
                break
            take = min(pos_val, deficit)
            working[pos_cat] = pos_val - take
            deficit -= take
    return {cat: val for cat, val in working.items() if val > 0}


@dataclass(frozen=True)
class AccountingPlan:
    total_cents: int
    owner_total_cents: int
    owner_by_category_cents: dict[str, int]
    roommate_totals_cents: dict[str, int]
    roommates_total_cents: int
    withdrawal_payload: dict[str, Any] | None
    transfer_payload: dict[str, Any] | None
    settle_up_summary: str

    def to_dict(self, participants: Sequence[Participant]) -> dict[str, Any]:
        label_map = {p.key: p.label for p in participants}
        return {
            "total_cents": self.total_cents,
            "total_pln": format_pln(self.total_cents),
            "owner_total_cents": self.owner_total_cents,
            "owner_total_pln": format_pln(self.owner_total_cents),
            "owner_by_category": [
                {
                    "category": cat,
                    "amount_cents": amount,
                    "amount_pln": format_pln(amount),
                }
                for cat, amount in self.owner_by_category_cents.items()
            ],
            "roommate_totals": [
                {
                    "key": p.key,
                    "label": label_map.get(p.key, p.label),
                    "amount_cents": self.roommate_totals_cents.get(p.key, 0),
                    "amount_pln": format_pln(self.roommate_totals_cents.get(p.key, 0)),
                }
                for p in participants
                if not p.is_owner
            ],
            "roommates_total_cents": self.roommates_total_cents,
            "roommates_total_pln": format_pln(self.roommates_total_cents),
            "has_withdrawal": self.withdrawal_payload is not None,
            "has_transfer": self.transfer_payload is not None,
            "settle_up_summary": self.settle_up_summary,
        }


def compute_split_accounting(
    *,
    merchant: str,
    purchase_date: str,
    source_account: str,
    items: Sequence[ReceiptItemInput],
    participants: Sequence[Participant],
    settle_up_account: str = SETTLE_UP_ACCOUNT,
) -> AccountingPlan:
    """Compute owner withdrawal splits, roommate Settle Up transfer, and copyable summary."""
    clean_merchant = (merchant or "Paragon").strip() or "Paragon"
    clean_date = (purchase_date or "").strip()[:10]
    label_map = {p.key: p.label for p in participants}

    owner_raw_cats: dict[str, int] = {}
    roommate_totals: dict[str, int] = {p.key: 0 for p in participants if not p.is_owner}
    owner_lines: list[str] = []
    shared_lines: list[str] = []
    total_cents = 0

    for item in items:
        item_cents = int(item.effective_price_cents)
        total_cents += item_cents
        cat = DEPOSIT_RETURN_CATEGORY if item.is_deposit_return else normalize_category(item.category)
        alloc = allocate_item_cents(item_cents, item.shares)

        owner_part = alloc.get("owner", 0)
        if owner_part != 0:
            owner_raw_cats[cat] = owner_raw_cats.get(cat, 0) + owner_part
            suffix = " (kaucja)" if item.is_deposit_return else ""
            unit = f" [{item.unit_info}]" if item.unit_info else ""
            owner_lines.append(f"- {item.name}{unit}{suffix}: {format_pln(owner_part)} [{cat}]")

        shared_parts_labels: list[str] = []
        for key, part in alloc.items():
            if key == "owner" or part == 0:
                continue
            roommate_totals[key] = roommate_totals.get(key, 0) + part
            shared_parts_labels.append(f"{label_map.get(key, key)}: {format_pln(part)}")
        if shared_parts_labels:
            shared_lines.append(f"- {item.name} ({', '.join(shared_parts_labels)})")

    owner_by_category = _rebalance_owner_categories(owner_raw_cats)
    owner_total = sum(owner_by_category.values())
    roommates_total = sum(roommate_totals.values())
    if roommates_total < 0:
        roommates_total = 0

    withdrawal_payload: dict[str, Any] | None = None
    if owner_total > 0:
        notes_header = [f"Paragon: {clean_merchant} ({clean_date})", f"Suma paragonu: {format_pln(total_cents)}"]
        if roommates_total > 0:
            notes_header.append(f"Udział własny: {format_pln(owner_total)} | Współlokatorzy: {format_pln(roommates_total)}")
        notes_text = "\n".join(notes_header + ["", "Pozycje (udział własny):"] + owner_lines)

        ordered_cats = sorted(owner_by_category.items(), key=lambda pair: (-pair[1], pair[0]))
        transactions: list[dict[str, Any]] = []
        for cat, amount in ordered_cats:
            tx_desc = f"{clean_merchant} — {cat}" if len(ordered_cats) > 1 else clean_merchant
            transactions.append(
                {
                    "type": "withdrawal",
                    "date": clean_date,
                    "amount": cents_to_api_amount(amount),
                    "currency_code": "PLN",
                    "description": tx_desc,
                    "source_name": source_account,
                    "destination_name": clean_merchant,
                    "category_name": cat,
                    "notes": notes_text,
                }
            )
        withdrawal_payload = {
            "error_if_duplicate_hash": False,
            "apply_rules": True,
            "fire_webhooks": True,
            "group_title": f"{clean_merchant} ({clean_date})" if len(transactions) > 1 else None,
            "transactions": transactions,
        }
        if withdrawal_payload["group_title"] is None:
            del withdrawal_payload["group_title"]

    transfer_payload: dict[str, Any] | None = None
    summary_parts = [f"{clean_merchant} ({clean_date}) — Suma: {format_pln(total_cents)}"]
    for p in participants:
        if p.is_owner:
            continue
        amt = roommate_totals.get(p.key, 0)
        if amt > 0:
            summary_parts.append(f"{p.label}: {format_pln(amt)}")
    settle_up_summary = " | ".join(summary_parts)

    if roommates_total > 0:
        transfer_notes_lines = [settle_up_summary]
        if shared_lines:
            transfer_notes_lines.extend(["", "Podzielone pozycje:"] + shared_lines)
        transfer_payload = {
            "error_if_duplicate_hash": False,
            "apply_rules": False,
            "fire_webhooks": True,
            "transactions": [
                {
                    "type": "transfer",
                    "date": clean_date,
                    "amount": cents_to_api_amount(roommates_total),
                    "currency_code": "PLN",
                    "description": f"{clean_merchant} — udział współlokatorów",
                    "source_name": source_account,
                    "destination_name": settle_up_account,
                    "notes": "\n".join(transfer_notes_lines),
                }
            ],
        }

    return AccountingPlan(
        total_cents=total_cents,
        owner_total_cents=owner_total,
        owner_by_category_cents=owner_by_category,
        roommate_totals_cents=roommate_totals,
        roommates_total_cents=roommates_total,
        withdrawal_payload=withdrawal_payload,
        transfer_payload=transfer_payload,
        settle_up_summary=settle_up_summary,
    )


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(encoded: str) -> bytes:
    padding = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + padding)


def sign_action_token(
    secret: str,
    scope: str,
    *,
    ttl_seconds: int = QUICK_APPROVE_TTL_SECONDS,
    now: int | None = None,
) -> str:
    """Create a URL-safe HMAC-SHA256 token scoped to an action and expiration."""
    if not secret:
        raise ValueError("action_secret must not be empty")
    issued_at = int(time.time()) if now is None else int(now)
    payload = {"scope": scope, "exp": issued_at + int(ttl_seconds)}
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    payload_b64 = _b64url_encode(payload_bytes)
    sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"{payload_b64}.{_b64url_encode(sig)}"


def verify_action_token(
    secret: str,
    token: str | None,
    expected_scope: str,
    *,
    now: int | None = None,
) -> bool:
    """Verify HMAC signature, scope, and expiration of an action token."""
    if not secret or not token or "." not in token:
        return False
    parts = token.strip().split(".", 1)
    if len(parts) != 2:
        return False
    payload_b64, sig_b64 = parts
    expected_sig = _b64url_encode(
        hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    )
    if not hmac.compare_digest(sig_b64, expected_sig):
        return False
    try:
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    if payload.get("scope") != expected_scope:
        return False
    exp = payload.get("exp")
    if not isinstance(exp, int):
        return False
    current = int(time.time()) if now is None else int(now)
    return exp >= current
