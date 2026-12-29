"""HTTP clients for Gemini API, Firefly III, and ntfy (stdlib only)."""

from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import logging
import time
from typing import Any, Callable, Sequence
import urllib.error
import urllib.request

from .config import CANONICAL_CATEGORIES, DEPOSIT_RETURN_CATEGORY
from .domain import ReceiptItemInput, format_pln, normalize_category, to_cents

logger = logging.getLogger("firefly_receipts.clients")

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
RETRYABLE_GEMINI_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})
DEFAULT_GEMINI_RETRY_DELAYS: tuple[float, ...] = (2.0, 5.0, 10.0, 15.0, 20.0)


class ClientError(RuntimeError):
    """Raised on upstream API errors with concise, secret-safe message."""


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body_bytes: bytes | None = None,
    timeout: float = 45.0,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> tuple[int, str]:
    req = urllib.request.Request(url, data=body_bytes, method=method, headers=headers or {})
    try:
        with opener(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            raw = resp.read()
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
            return status, text
    except urllib.error.HTTPError as exc:
        raw = exc.read() if hasattr(exc, "read") else b""
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
        return int(exc.code), text


@dataclass(frozen=True)
class ParsedReceipt:
    merchant: str
    purchase_date: str
    receipt_total_cents: int
    items: list[ReceiptItemInput]
    raw_json: str


def build_gemini_prompt() -> str:
    """Build Polish structured OCR prompt enforcing categories, discounts, deduplication, and deposits."""
    categories_text = "\n".join(f"- {cat}" for cat in CANONICAL_CATEGORIES)
    return (
        "Jesteś precyzyjnym parserem polskich paragonów fiskalnych. "
        "Przeanalizuj wszystkie załączone zdjęcia tego samego paragonu (1-4 zdjęcia). "
        "Zasady obowiązkowe:\n"
        "1. Jeśli jest wiele zdjęć długiego paragonu, wykonaj deduplikację linii nachodzących na siebie na krawędziach.\n"
        "2. Zwróć poprawną nazwę sklepu (merchant), datę zakupu w formacie YYYY-MM-DD (purchase_date) oraz końcową kwotę SUMA PLN z paragonu (total_pln).\n"
        "3. Dla każdej pozycji podaj czytelną nazwę produktu (name), gramaturę lub objętość jeśli widoczna (unit_info), ilość (quantity), cenę jednostkową (unit_price_pln) i cenę efektywną po rabatach (effective_price_pln).\n"
        "4. Rabaty / opusty / promocje przypisz bezpośrednio do właściwego produktu (obniż effective_price_pln).\n"
        "5. Rozróżnij kaucję pobraną przy zakupie od zwrotu kaucji:\n"
        "   - Kaucja pobrana przy zakupie (np. 'Opakowanie zwr.', 'Opak. zwrotne', 'Kaucja' bez znaku minus, powiększająca kwotę do zapłaty): zwróć jako normalną pozycję z DODATNIĄ kwotą effective_price_pln, flagą is_deposit_return=false oraz kategorią 'Jedzenie bazowe' (aby kaucje pobrane i zwrócone zerowały się w jednej kategorii).\n"
        "   - Zwrot kaucji / bon kaucyjny (np. 'Zwrot butelki', 'Zwrot opakowań', 'Bon kaucyjny', pozycja ze znakiem minus lub pomniejszająca kwotę do zapłaty): zwróć jako osobną pozycję z UJEMNĄ kwotą effective_price_pln, flagą is_deposit_return=true oraz kategorią 'Jedzenie bazowe'.\n"
        "6. Każdą pozycję przypisz dokładnie do jednej z poniższych 14 kategorii:\n"
        f"{categories_text}\n"
        "7. Nie wymyślaj brakujących pozycji — suma effective_price_pln powinna odpowiadać końcowej kwocie SUMA PLN."
    )


def build_gemini_response_schema() -> dict[str, Any]:
    return {
        "type": "OBJECT",
        "properties": {
            "merchant": {"type": "STRING"},
            "purchase_date": {"type": "STRING"},
            "total_pln": {"type": "NUMBER"},
            "items": {
                "type": "ARRAY",
                "items": {
                    "type": "OBJECT",
                    "properties": {
                        "name": {"type": "STRING"},
                        "unit_info": {"type": "STRING"},
                        "quantity": {"type": "NUMBER"},
                        "unit_price_pln": {"type": "NUMBER"},
                        "effective_price_pln": {"type": "NUMBER"},
                        "category": {"type": "STRING", "enum": list(CANONICAL_CATEGORIES)},
                        "is_deposit_return": {"type": "BOOLEAN"},
                    },
                    "required": ["name", "effective_price_pln", "category", "is_deposit_return"],
                },
            },
        },
        "required": ["merchant", "purchase_date", "total_pln", "items"],
    }


class GeminiClient:
    """Client for Gemini API generateContent using x-goog-api-key header (never in URL)."""

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-3.5-flash-lite",
        opener: Callable[..., Any] = urllib.request.urlopen,
        *,
        fallback_models: Sequence[str] = (),
        max_retry_seconds: float = 60.0,
        retry_delays: Sequence[float] = DEFAULT_GEMINI_RETRY_DELAYS,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.api_key = api_key.strip()
        self.model = model.strip() or "gemini-3.5-flash-lite"
        self.opener = opener
        self.max_retry_seconds = max(0.0, float(max_retry_seconds))
        self.retry_delays = tuple(float(d) for d in retry_delays)
        self.sleep_fn = sleep_fn
        self.monotonic_fn = monotonic_fn

        candidates: list[str] = []
        seen: set[str] = set()
        for candidate in (self.model, *fallback_models):
            cleaned = str(candidate).strip()
            if not cleaned or cleaned in seen:
                continue
            seen.add(cleaned)
            candidates.append(cleaned)
        self.candidate_models: tuple[str, ...] = tuple(candidates)

    def _call_generate_content(self, body_bytes: bytes) -> str:
        deadline = self.monotonic_fn() + self.max_retry_seconds
        active_models = list(self.candidate_models)
        round_idx = 0
        attempts = 0
        last_error = "No Gemini models available."

        while active_models:
            had_retryable = False
            for model in list(active_models):
                attempts += 1
                url = f"{GEMINI_API_BASE}/{model}:generateContent"
                try:
                    status, body = _http_json(
                        url,
                        method="POST",
                        headers={
                            "Content-Type": "application/json; charset=utf-8",
                            "x-goog-api-key": self.api_key,
                        },
                        body_bytes=body_bytes,
                        timeout=30.0,
                        opener=self.opener,
                    )
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    last_error = f"Gemini API network/timeout error ({model}): {exc}"
                    had_retryable = True
                    logger.warning("Gemini OCR retryable error on %s (attempt %s): %s", model, attempts, exc)
                    continue

                if 200 <= status < 300:
                    return body
                if status == 404:
                    last_error = f"Gemini API HTTP 404 ({model}): {body[:240]}"
                    if model in active_models:
                        active_models.remove(model)
                    logger.warning("Gemini OCR model unavailable (404), skipping %s", model)
                    continue
                if status in RETRYABLE_GEMINI_HTTP_STATUSES:
                    last_error = f"Gemini API HTTP {status} ({model}): {body[:240]}"
                    had_retryable = True
                    logger.warning("Gemini OCR retryable HTTP %s on %s (attempt %s)", status, model, attempts)
                    continue
                raise ClientError(f"Gemini API HTTP {status} ({model}): {body[:240]}")

            if not active_models or not had_retryable:
                raise ClientError(last_error)

            remaining = deadline - self.monotonic_fn()
            if remaining <= 0:
                raise ClientError(f"{last_error} (after {attempts} attempts)")

            delay = self.retry_delays[min(round_idx, len(self.retry_delays) - 1)] if self.retry_delays else 0.0
            wait_s = min(delay, remaining)
            if wait_s > 0:
                self.sleep_fn(wait_s)
            round_idx += 1

        raise ClientError(last_error)

    def parse_receipt(self, jpeg_images: Sequence[bytes]) -> ParsedReceipt:
        if not self.api_key:
            raise ClientError("GEMINI_API_KEY is not configured.")
        if not jpeg_images:
            raise ClientError("At least one receipt image is required.")

        parts: list[dict[str, Any]] = [{"text": build_gemini_prompt()}]
        for image_bytes in jpeg_images:
            parts.append(
                {
                    "inline_data": {
                        "mime_type": "image/jpeg",
                        "data": base64.b64encode(image_bytes).decode("ascii"),
                    }
                }
            )

        request_payload = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
                "responseSchema": build_gemini_response_schema(),
            },
        }
        body_bytes = json.dumps(request_payload, ensure_ascii=False).encode("utf-8")
        body = self._call_generate_content(body_bytes)

        try:
            outer = json.loads(body)
            candidate_text = outer["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(candidate_text)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ClientError(f"Unexpected Gemini API response structure: {exc}") from exc

        merchant = str(parsed.get("merchant") or "Nieznany sklep").strip()
        purchase_date = str(parsed.get("purchase_date") or "").strip()[:10]
        try:
            total_cents = to_cents(parsed.get("total_pln", 0))
        except ValueError as exc:
            raise ClientError(f"Invalid total_pln from Gemini: {exc}") from exc

        raw_items: list[dict[str, Any]] = []
        for raw_item in parsed.get("items") or []:
            if not isinstance(raw_item, dict):
                continue
            is_deposit = bool(raw_item.get("is_deposit_return", False))
            eff_cents = to_cents(raw_item.get("effective_price_pln", 0))
            raw_unit = raw_item.get("unit_price_pln")
            unit_cents = to_cents(raw_unit) if raw_unit is not None else None
            qty_raw = raw_item.get("quantity", 1.0)
            try:
                qty = float(qty_raw) if qty_raw is not None else 1.0
            except (TypeError, ValueError):
                qty = 1.0
            raw_items.append(
                {
                    "name": str(raw_item.get("name") or "Pozycja").strip(),
                    "unit_info": str(raw_item.get("unit_info") or "").strip(),
                    "quantity": qty,
                    "unit_price_cents": unit_cents,
                    "effective_price_cents": eff_cents,
                    "raw_category": raw_item.get("category"),
                    "is_deposit_return": is_deposit,
                }
            )

        current_sum = sum(entry["effective_price_cents"] for entry in raw_items)
        for entry in raw_items:
            if entry["is_deposit_return"] and entry["effective_price_cents"] > 0:
                amt = entry["effective_price_cents"]
                diff_keep = abs(total_cents - current_sum)
                diff_flip = abs(total_cents - (current_sum - 2 * amt))
                if total_cents > 0 and diff_flip < diff_keep:
                    entry["effective_price_cents"] = -amt
                    current_sum -= 2 * amt
                else:
                    entry["is_deposit_return"] = False

        items: list[ReceiptItemInput] = []
        for entry in raw_items:
            is_deposit = bool(entry["is_deposit_return"])
            cat = DEPOSIT_RETURN_CATEGORY if is_deposit else normalize_category(entry["raw_category"])
            items.append(
                ReceiptItemInput(
                    name=entry["name"],
                    unit_info=entry["unit_info"],
                    quantity=entry["quantity"],
                    unit_price_cents=entry["unit_price_cents"],
                    effective_price_cents=entry["effective_price_cents"],
                    category=cat,
                    is_deposit_return=is_deposit,
                    shares=[("owner", 1.0)],
                )
            )

        return ParsedReceipt(
            merchant=merchant,
            purchase_date=purchase_date,
            receipt_total_cents=total_cents,
            items=items,
            raw_json=candidate_text,
        )


class FireflyClient:
    """Client for Firefly III REST API (transactions and 2-step JPEG attachments)."""

    def __init__(
        self,
        base_url: str,
        token: str,
        opener: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token.strip()
        self.opener = opener

    def _auth_headers(self, content_type: str = "application/json") -> dict[str, str]:
        if not self.token:
            raise ClientError("FIREFLY_RECEIPTS_FIREFLY_TOKEN is not configured.")
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.api+json",
            "Content-Type": content_type,
        }

    def create_transaction(self, payload: dict[str, Any]) -> tuple[str, str]:
        """Create a transaction group and return (group_id, first_transaction_journal_id)."""
        status, body = _http_json(
            f"{self.base_url}/api/v1/transactions",
            method="POST",
            headers=self._auth_headers(),
            body_bytes=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            timeout=30.0,
            opener=self.opener,
        )
        if status < 200 or status >= 300:
            raise ClientError(f"Firefly III transaction HTTP {status}: {body[:240]}")

        try:
            parsed = json.loads(body)
            data = parsed["data"]
            group_id = str(data["id"])
            txs = data.get("attributes", {}).get("transactions") or []
            journal_id = str(txs[0]["transaction_journal_id"]) if txs and txs[0].get("transaction_journal_id") else group_id
            return group_id, journal_id
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ClientError(f"Unexpected Firefly III transaction response: {exc}") from exc

    def upload_attachment(
        self,
        *,
        journal_id: str,
        filename: str,
        title: str,
        jpeg_bytes: bytes,
    ) -> str:
        """Upload a receipt JPEG attachment using Firefly III's 2-step Attachment API."""
        meta_payload = {
            "filename": filename,
            "attachable_type": "TransactionJournal",
            "attachable_id": str(journal_id),
            "title": title,
        }
        status, body = _http_json(
            f"{self.base_url}/api/v1/attachments",
            method="POST",
            headers=self._auth_headers(),
            body_bytes=json.dumps(meta_payload, ensure_ascii=False).encode("utf-8"),
            timeout=30.0,
            opener=self.opener,
        )
        if status < 200 or status >= 300:
            raise ClientError(f"Firefly III attachment metadata HTTP {status}: {body[:240]}")
        try:
            attachment_id = str(json.loads(body)["data"]["id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ClientError(f"Unexpected Firefly III attachment response: {exc}") from exc

        upload_status, upload_body = _http_json(
            f"{self.base_url}/api/v1/attachments/{attachment_id}/upload",
            method="POST",
            headers=self._auth_headers("application/octet-stream"),
            body_bytes=jpeg_bytes,
            timeout=45.0,
            opener=self.opener,
        )
        if upload_status < 200 or upload_status >= 300:
            raise ClientError(f"Firefly III attachment upload HTTP {upload_status}: {upload_body[:240]}")
        return attachment_id


class NtfyClient:
    """Client for self-hosted ntfy push notifications with 1-click action buttons."""

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        topic: str,
        alerts_topic: str,
        public_base_url: str,
        opener: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token.strip()
        self.topic = topic.strip() or "jobs"
        self.alerts_topic = alerts_topic.strip() or "alerts"
        self.public_base_url = public_base_url.rstrip("/")
        self.opener = opener

    def _publish(self, payload: dict[str, Any]) -> None:
        if not self.token:
            raise ClientError("NTFY_TOKEN is not configured.")
        status, body = _http_json(
            f"{self.base_url}/",
            method="POST",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json; charset=utf-8",
            },
            body_bytes=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            timeout=15.0,
            opener=self.opener,
        )
        if status < 200 or status >= 300:
            raise ClientError(f"ntfy HTTP {status}: {body[:200]}")

    def send_receipt_ready(
        self,
        *,
        receipt_id: int,
        merchant: str,
        receipt_total_cents: int,
        computed_total_cents: int,
        sum_mismatch: bool,
        category_summary: str,
        quick_approve_token: str | None = None,
    ) -> None:
        receipt_url = f"{self.public_base_url}/receipts/{receipt_id}"
        label_merchant = merchant.strip() or f"Paragon #{receipt_id}"
        if sum_mismatch:
            title = f"⚠️ Rozbieżność sumy: {label_merchant}"
            message = (
                f"Paragon: {format_pln(receipt_total_cents)} | "
                f"Pozycje: {format_pln(computed_total_cents)}\n"
                f"{category_summary}"
            ).strip()
            actions: list[dict[str, Any]] = [
                {
                    "action": "view",
                    "label": "Popraw w UI",
                    "url": receipt_url,
                    "clear": True,
                }
            ]
            priority = 4
            tags = ["warning", "receipt"]
        else:
            title = f"{label_merchant} — {format_pln(receipt_total_cents)}"
            message = category_summary.strip() or "Gotowy do zatwierdzenia solo lub podziału."
            actions = []
            if quick_approve_token:
                actions.append(
                    {
                        "action": "http",
                        "label": "Zatwierdź",
                        "url": f"{self.public_base_url}/api/receipts/{receipt_id}/quick-approve",
                        "method": "POST",
                        "headers": {"X-Action-Token": quick_approve_token},
                        "clear": True,
                    }
                )
            actions.append(
                {
                    "action": "view",
                    "label": "Podziel / Popraw",
                    "url": receipt_url,
                    "clear": True,
                }
            )
            priority = 3
            tags = ["receipt", "money_with_wings"]

        self._publish(
            {
                "topic": self.topic,
                "title": title,
                "message": message,
                "priority": priority,
                "tags": tags,
                "click": receipt_url,
                "actions": actions,
            }
        )

    def send_ocr_error(self, *, receipt_id: int, reason: str) -> None:
        receipt_url = f"{self.public_base_url}/receipts/{receipt_id}"
        self._publish(
            {
                "topic": self.alerts_topic,
                "title": f"firefly-receipts: błąd OCR (#{receipt_id})",
                "message": reason[:300],
                "priority": 4,
                "tags": ["rotating_light", "receipt"],
                "click": receipt_url,
                "actions": [
                    {
                        "action": "view",
                        "label": "Otwórz / Ponów",
                        "url": receipt_url,
                    }
                ],
            }
        )
