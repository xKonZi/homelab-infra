"""FastAPI web and REST application for firefly-receipts (Model Live, Stage 2)."""

from __future__ import annotations

from contextlib import asynccontextmanager
import hmac
import logging
from pathlib import Path
import shutil
from typing import Any

from fastapi import BackgroundTasks, FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from .clients import ClientError, FireflyClient, GeminiClient, NtfyClient
from .config import (
    CANONICAL_CATEGORIES,
    DEFAULT_SOURCE_ACCOUNT,
    MAX_IMAGES_PER_RECEIPT,
    MAX_IMAGE_BYTES,
    SETTLE_UP_ACCOUNT,
    SOURCE_ACCOUNTS,
    Settings,
    load_settings,
)
from .db import ReceiptRepository
from .domain import (
    QUICK_APPROVE_TTL_SECONDS,
    ReceiptItemInput,
    UI_TOKEN_TTL_SECONDS,
    compute_split_accounting,
    format_pln,
    normalize_category,
    sign_action_token,
    validate_receipt_math,
    verify_action_token,
)
from .images import compress_for_attachment, prepare_for_ocr

logger = logging.getLogger("firefly_receipts")

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"


class SharePayload(BaseModel):
    key: str
    weight: float = 1.0


class ItemUpdatePayload(BaseModel):
    name: str
    unit_info: str = ""
    quantity: float = 1.0
    unit_price_cents: int | None = None
    effective_price_cents: int
    category: str
    is_deposit_return: bool = False
    shares: list[SharePayload] = Field(default_factory=list)


class ReceiptUpdatePayload(BaseModel):
    merchant: str = ""
    purchase_date: str = ""
    receipt_total_cents: int = 0
    source_account: str = DEFAULT_SOURCE_ACCOUNT
    items: list[ItemUpdatePayload] = Field(default_factory=list)


def _to_item_inputs(raw_items: list[dict[str, Any]]) -> list[ReceiptItemInput]:
    result: list[ReceiptItemInput] = []
    for item in raw_items:
        shares_raw = item.get("shares") or []
        shares = [(str(s["key"]), float(s.get("weight", 1.0))) for s in shares_raw]
        result.append(
            ReceiptItemInput(
                name=str(item.get("name") or "Pozycja"),
                unit_info=str(item.get("unit_info") or ""),
                quantity=float(item.get("quantity") or 1.0),
                unit_price_cents=item.get("unit_price_cents"),
                effective_price_cents=int(item.get("effective_price_cents") or 0),
                category=normalize_category(str(item.get("category") or "")),
                is_deposit_return=bool(item.get("is_deposit_return", False)),
                shares=shares,
            )
        )
    return result


def _summarize_categories(items: list[ReceiptItemInput]) -> str:
    totals: dict[str, int] = {}
    for item in items:
        cat = "Jedzenie bazowe" if item.is_deposit_return else normalize_category(item.category)
        totals[cat] = totals.get(cat, 0) + int(item.effective_price_cents)
    ordered = sorted(((c, v) for c, v in totals.items() if v != 0), key=lambda pair: -pair[1])
    return " · ".join(f"{cat}: {format_pln(val)}" for cat, val in ordered[:4])


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or load_settings()
    repo = ReceiptRepository(cfg)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        cfg.pending_dir.mkdir(parents=True, exist_ok=True)
        repo.init_db()
        yield

    app = FastAPI(title="firefly-receipts", version="1.0.0", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    def _bearer_valid(authorization: str | None) -> bool:
        if not cfg.api_token or not authorization:
            return False
        parts = authorization.strip().split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return False
        return hmac.compare_digest(parts[1].strip(), cfg.api_token)

    def _ui_token_valid(x_ui_token: str | None) -> bool:
        return verify_action_token(cfg.action_secret, x_ui_token, "ui")

    def _require_api_bearer(authorization: str | None) -> None:
        if not _bearer_valid(authorization):
            raise HTTPException(status_code=401, detail="Invalid or missing Bearer token.")

    def _require_api_or_ui(authorization: str | None, x_ui_token: str | None) -> None:
        if _bearer_valid(authorization) or _ui_token_valid(x_ui_token):
            return
        raise HTTPException(status_code=401, detail="Missing valid Bearer or UI token.")

    def _build_ntfy_client() -> NtfyClient:
        return NtfyClient(
            base_url=cfg.ntfy_internal_url,
            token=cfg.ntfy_token,
            topic=cfg.ntfy_topic,
            alerts_topic=cfg.ntfy_alerts_topic,
            public_base_url=cfg.public_base_url,
        )

    def _cleanup_pending_files(receipt_id: int) -> None:
        folder = cfg.pending_dir / str(receipt_id)
        if folder.exists():
            shutil.rmtree(folder, ignore_errors=True)

    def _enrich_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
        item_inputs = _to_item_inputs(receipt.get("items") or [])
        math = validate_receipt_math(int(receipt["receipt_total_cents"]), item_inputs)
        plan = compute_split_accounting(
            merchant=receipt["merchant"],
            purchase_date=receipt["purchase_date"],
            source_account=receipt["source_account"],
            items=item_inputs,
            participants=cfg.participants,
            settle_up_account=SETTLE_UP_ACCOUNT,
        )
        enriched = dict(receipt)
        enriched.pop("image_paths", None)
        enriched["validation"] = math.to_dict()
        enriched["accounting"] = plan.to_dict(cfg.participants)
        enriched["firefly_url"] = cfg.firefly_public_url
        return enriched

    def _process_receipt_ocr(receipt_id: int) -> None:
        receipt = repo.get_receipt(receipt_id)
        if receipt is None:
            return
        image_paths = receipt.get("image_paths") or []
        if not image_paths:
            repo.mark_error(receipt_id, "Brak plików zdjęć do przetworzenia OCR.")
            return

        if not cfg.gemini_configured:
            msg = "GEMINI_API_KEY nie jest skonfigurowany w SOPS / ENV. Uzupełnij klucz i kliknij Ponów OCR."
            repo.mark_error(receipt_id, msg)
            if cfg.ntfy_configured:
                try:
                    _build_ntfy_client().send_ocr_error(receipt_id=receipt_id, reason=msg)
                except ClientError as exc:
                    logger.warning("Failed to send ntfy OCR error alert: %s", exc)
            return

        try:
            jpeg_bytes_list = [Path(p).read_bytes() for p in image_paths if Path(p).is_file()]
            if not jpeg_bytes_list:
                raise ClientError("Nie znaleziono tymczasowych plików zdjęć na dysku.")

            gemini = GeminiClient(
                api_key=cfg.gemini_api_key,
                model=cfg.gemini_model,
                fallback_models=cfg.gemini_fallback_models,
                max_retry_seconds=cfg.gemini_retry_seconds,
            )
            parsed = gemini.parse_receipt(jpeg_bytes_list)
            math = validate_receipt_math(parsed.receipt_total_cents, parsed.items)
            purchase_date = parsed.purchase_date or receipt["purchase_date"]

            repo.save_ocr_result(
                receipt_id,
                merchant=parsed.merchant,
                purchase_date=purchase_date,
                receipt_total_cents=parsed.receipt_total_cents,
                computed_total_cents=math.computed_total_cents,
                sum_mismatch=math.sum_mismatch,
                items=parsed.items,
                raw_ocr_json=parsed.raw_json,
            )

            if cfg.ntfy_configured:
                quick_token = None
                if not math.sum_mismatch and cfg.action_secret:
                    quick_token = sign_action_token(
                        cfg.action_secret,
                        f"quick_approve:{receipt_id}",
                        ttl_seconds=QUICK_APPROVE_TTL_SECONDS,
                    )
                _build_ntfy_client().send_receipt_ready(
                    receipt_id=receipt_id,
                    merchant=parsed.merchant,
                    receipt_total_cents=parsed.receipt_total_cents,
                    computed_total_cents=math.computed_total_cents,
                    sum_mismatch=math.sum_mismatch,
                    category_summary=_summarize_categories(parsed.items),
                    quick_approve_token=quick_token,
                )
        except Exception as exc:
            logger.exception("OCR failed for receipt %s", receipt_id)
            err_msg = str(exc) or exc.__class__.__name__
            repo.mark_error(receipt_id, err_msg)
            if cfg.ntfy_configured:
                try:
                    _build_ntfy_client().send_ocr_error(receipt_id=receipt_id, reason=err_msg)
                except ClientError as ntfy_exc:
                    logger.warning("Failed to send ntfy OCR error alert: %s", ntfy_exc)

    def _approve_receipt_workflow(receipt_id: int) -> dict[str, Any]:
        receipt = repo.get_receipt(receipt_id)
        if receipt is None:
            raise HTTPException(status_code=404, detail="Receipt not found.")
        if receipt["status"] == "approved":
            raise HTTPException(status_code=409, detail="Receipt is already approved.")
        if receipt["status"] == "rejected":
            raise HTTPException(status_code=409, detail="Rejected receipt cannot be approved.")
        if not cfg.firefly_configured:
            raise HTTPException(
                status_code=503,
                detail="FIREFLY_RECEIPTS_FIREFLY_TOKEN is not configured yet.",
            )

        item_inputs = _to_item_inputs(receipt.get("items") or [])
        plan = compute_split_accounting(
            merchant=receipt["merchant"],
            purchase_date=receipt["purchase_date"],
            source_account=receipt["source_account"],
            items=item_inputs,
            participants=cfg.participants,
            settle_up_account=SETTLE_UP_ACCOUNT,
        )
        if plan.withdrawal_payload is None and plan.transfer_payload is None:
            raise HTTPException(status_code=400, detail="Brak dodatnich kwot do zaksięgowania w Firefly III.")

        ff = FireflyClient(base_url=cfg.firefly_internal_url, token=cfg.firefly_token)
        withdrawal_group_id: str | None = None
        transfer_group_id: str | None = None
        attach_journal_id: str | None = None

        try:
            if plan.withdrawal_payload is not None:
                withdrawal_group_id, attach_journal_id = ff.create_transaction(plan.withdrawal_payload)
            if plan.transfer_payload is not None:
                transfer_group_id, transfer_journal_id = ff.create_transaction(plan.transfer_payload)
                if attach_journal_id is None:
                    attach_journal_id = transfer_journal_id

            if attach_journal_id:
                image_paths = [Path(p) for p in (receipt.get("image_paths") or []) if Path(p).is_file()]
                for idx, path in enumerate(image_paths, start=1):
                    compressed = compress_for_attachment(path.read_bytes())
                    suffix = f"-{idx}" if len(image_paths) > 1 else ""
                    ff.upload_attachment(
                        journal_id=attach_journal_id,
                        filename=f"receipt-{receipt_id}{suffix}.jpg",
                        title=f"Paragon {receipt['merchant'] or receipt_id}{suffix}",
                        jpeg_bytes=compressed,
                    )
        except ClientError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        repo.mark_approved(
            receipt_id,
            firefly_withdrawal_id=withdrawal_group_id,
            firefly_transfer_id=transfer_group_id,
        )
        _cleanup_pending_files(receipt_id)
        updated = repo.get_receipt(receipt_id)
        assert updated is not None
        return _enrich_receipt(updated)

    async def _save_uploads(
        files: list[UploadFile],
        source_account: str,
    ) -> int:
        if not files:
            raise HTTPException(status_code=400, detail="Wymagane co najmniej 1 zdjęcie paragonu.")
        if len(files) > MAX_IMAGES_PER_RECEIPT:
            raise HTTPException(
                status_code=400,
                detail=f"Maksymalnie {MAX_IMAGES_PER_RECEIPT} zdjęcia na jeden paragon.",
            )
        chosen_account = source_account if source_account in SOURCE_ACCOUNTS else DEFAULT_SOURCE_ACCOUNT

        prepared_images: list[bytes] = []
        for upload in files:
            raw = await upload.read(MAX_IMAGE_BYTES + 1)
            if len(raw) > MAX_IMAGE_BYTES:
                raise HTTPException(status_code=413, detail="Plik przekracza limit 15 MB.")
            if not raw:
                raise HTTPException(status_code=400, detail="Przesłano pusty plik.")
            try:
                prepared_images.append(prepare_for_ocr(raw))
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Nieprawidłowy plik obrazu: {exc}") from exc

        receipt_id = repo.create_pending_receipt(image_paths=[], source_account=chosen_account)
        folder = cfg.pending_dir / str(receipt_id)
        folder.mkdir(parents=True, exist_ok=True)
        saved_paths: list[str] = []
        for idx, jpeg_bytes in enumerate(prepared_images, start=1):
            dest = folder / f"page-{idx}.jpg"
            dest.write_bytes(jpeg_bytes)
            saved_paths.append(str(dest))

        repo.set_image_paths(receipt_id, saved_paths)
        return receipt_id

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "db_backend": "postgresql",
            "firefly_configured": cfg.firefly_configured,
            "gemini_configured": cfg.gemini_configured,
            "gemini_model": cfg.gemini_model,
            "gemini_fallback_models": list(cfg.gemini_fallback_models),
            "gemini_retry_seconds": cfg.gemini_retry_seconds,
            "ntfy_configured": cfg.ntfy_configured,
        }

    @app.get("/api/config")
    def api_config() -> dict[str, Any]:
        return {
            "categories": list(CANONICAL_CATEGORIES),
            "source_accounts": list(SOURCE_ACCOUNTS),
            "default_source_account": DEFAULT_SOURCE_ACCOUNT,
            "settle_up_account": SETTLE_UP_ACCOUNT,
            "participants": [p.to_dict() for p in cfg.participants],
            "firefly_url": cfg.firefly_public_url,
            "max_images": MAX_IMAGES_PER_RECEIPT,
        }

    @app.get("/api/receipts")
    def list_receipts(status: str | None = Query(default=None)) -> dict[str, Any]:
        items = repo.list_receipts(status=status)
        return {"receipts": items}

    @app.post("/api/receipts")
    async def upload_receipt_api(
        background_tasks: BackgroundTasks,
        files: list[UploadFile] | None = File(default=None),
        file: UploadFile | None = File(default=None),
        source_account: str = DEFAULT_SOURCE_ACCOUNT,
        wait: bool = Query(default=False),
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        _require_api_bearer(authorization)
        incoming: list[UploadFile] = []
        if files:
            incoming.extend(files)
        if file is not None:
            incoming.append(file)
        receipt_id = await _save_uploads(incoming, source_account)
        if wait:
            _process_receipt_ocr(receipt_id)
            rec = repo.get_receipt(receipt_id)
            assert rec is not None
            return JSONResponse(status_code=201, content=_enrich_receipt(rec))
        background_tasks.add_task(_process_receipt_ocr, receipt_id)
        return JSONResponse(
            status_code=202,
            content={"id": receipt_id, "status": "processing", "url": f"{cfg.public_base_url}/receipts/{receipt_id}"},
        )

    @app.post("/ui/upload")
    async def upload_receipt_ui(
        files: list[UploadFile] = File(...),
        source_account: str = DEFAULT_SOURCE_ACCOUNT,
        x_ui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        if not _ui_token_valid(x_ui_token):
            raise HTTPException(status_code=401, detail="Invalid or expired UI token.")
        receipt_id = await _save_uploads(files, source_account)
        _process_receipt_ocr(receipt_id)
        rec = repo.get_receipt(receipt_id)
        assert rec is not None
        return _enrich_receipt(rec)

    @app.get("/api/receipts/{receipt_id}")
    def get_receipt_api(receipt_id: int) -> dict[str, Any]:
        rec = repo.get_receipt(receipt_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="Receipt not found.")
        return _enrich_receipt(rec)

    @app.put("/api/receipts/{receipt_id}")
    def update_receipt_api(
        receipt_id: int,
        payload: ReceiptUpdatePayload,
        authorization: str | None = Header(default=None),
        x_ui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_api_or_ui(authorization, x_ui_token)
        rec = repo.get_receipt(receipt_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="Receipt not found.")
        if rec["status"] == "approved":
            raise HTTPException(status_code=409, detail="Approved receipt cannot be edited.")

        source_account = payload.source_account if payload.source_account in SOURCE_ACCOUNTS else DEFAULT_SOURCE_ACCOUNT
        item_inputs = [
            ReceiptItemInput(
                name=item.name,
                unit_info=item.unit_info,
                quantity=item.quantity,
                unit_price_cents=item.unit_price_cents,
                effective_price_cents=item.effective_price_cents,
                category=normalize_category(item.category),
                is_deposit_return=item.is_deposit_return,
                shares=[(s.key, s.weight) for s in item.shares],
            )
            for item in payload.items
        ]
        math = validate_receipt_math(payload.receipt_total_cents, item_inputs)
        repo.update_receipt_details(
            receipt_id,
            merchant=payload.merchant,
            purchase_date=payload.purchase_date or rec["purchase_date"],
            receipt_total_cents=payload.receipt_total_cents,
            computed_total_cents=math.computed_total_cents,
            sum_mismatch=math.sum_mismatch,
            source_account=source_account,
            items=item_inputs,
        )
        updated = repo.get_receipt(receipt_id)
        assert updated is not None
        return _enrich_receipt(updated)

    @app.post("/api/receipts/{receipt_id}/approve")
    def approve_receipt_api(
        receipt_id: int,
        authorization: str | None = Header(default=None),
        x_ui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_api_or_ui(authorization, x_ui_token)
        return _approve_receipt_workflow(receipt_id)

    @app.post("/api/receipts/{receipt_id}/quick-approve")
    def quick_approve_receipt_api(
        receipt_id: int,
        token: str | None = Query(default=None),
        x_action_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        provided = x_action_token or token
        if not verify_action_token(cfg.action_secret, provided, f"quick_approve:{receipt_id}"):
            raise HTTPException(status_code=401, detail="Invalid or expired quick-approve token.")
        rec = repo.get_receipt(receipt_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="Receipt not found.")
        if rec["status"] != "pending":
            raise HTTPException(status_code=409, detail=f"Receipt is in status '{rec['status']}'.")
        if rec["sum_mismatch"]:
            raise HTTPException(status_code=409, detail="Quick-approve blocked due to sum mismatch.")
        return _approve_receipt_workflow(receipt_id)

    @app.post("/api/receipts/{receipt_id}/reject")
    def reject_receipt_api(
        receipt_id: int,
        authorization: str | None = Header(default=None),
        x_ui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_api_or_ui(authorization, x_ui_token)
        rec = repo.get_receipt(receipt_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="Receipt not found.")
        if rec["status"] == "approved":
            raise HTTPException(status_code=409, detail="Approved receipt cannot be rejected.")
        repo.mark_rejected(receipt_id)
        _cleanup_pending_files(receipt_id)
        updated = repo.get_receipt(receipt_id)
        assert updated is not None
        return _enrich_receipt(updated)

    @app.post("/api/receipts/{receipt_id}/retry")
    def retry_receipt_ocr_api(
        receipt_id: int,
        authorization: str | None = Header(default=None),
        x_ui_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_api_or_ui(authorization, x_ui_token)
        rec = repo.get_receipt(receipt_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="Receipt not found.")
        if rec["status"] == "approved":
            raise HTTPException(status_code=409, detail="Approved receipt cannot be reprocessed.")
        repo.mark_processing(receipt_id)
        _process_receipt_ocr(receipt_id)
        updated = repo.get_receipt(receipt_id)
        assert updated is not None
        return _enrich_receipt(updated)

    @app.get("/api/receipts/{receipt_id}/images/{index}")
    def get_receipt_image(receipt_id: int, index: int) -> FileResponse:
        rec = repo.get_receipt(receipt_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="Receipt not found.")
        paths = rec.get("image_paths") or []
        if index < 0 or index >= len(paths):
            raise HTTPException(status_code=404, detail="Image not found.")
        img_path = Path(paths[index]).resolve()
        pending_root = cfg.pending_dir.resolve()
        if pending_root not in img_path.parents or not img_path.is_file():
            raise HTTPException(status_code=404, detail="Image file unavailable.")
        return FileResponse(path=str(img_path), media_type="image/jpeg")

    @app.get("/", response_class=HTMLResponse)
    def ui_index(request: Request) -> HTMLResponse:
        ui_token = sign_action_token(cfg.action_secret, "ui", ttl_seconds=UI_TOKEN_TTL_SECONDS) if cfg.action_secret else ""
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "ui_token": ui_token,
                "firefly_url": cfg.firefly_public_url,
                "gemini_configured": cfg.gemini_configured,
                "firefly_configured": cfg.firefly_configured,
                "source_accounts": SOURCE_ACCOUNTS,
                "default_source_account": DEFAULT_SOURCE_ACCOUNT,
            },
        )

    @app.get("/receipts/{receipt_id}", response_class=HTMLResponse)
    def ui_receipt(request: Request, receipt_id: int) -> HTMLResponse:
        rec = repo.get_receipt(receipt_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="Receipt not found.")
        ui_token = sign_action_token(cfg.action_secret, "ui", ttl_seconds=UI_TOKEN_TTL_SECONDS) if cfg.action_secret else ""
        return templates.TemplateResponse(
            request=request,
            name="receipt.html",
            context={
                "receipt_id": receipt_id,
                "ui_token": ui_token,
                "firefly_url": cfg.firefly_public_url,
                "categories": CANONICAL_CATEGORIES,
                "source_accounts": SOURCE_ACCOUNTS,
                "settle_up_account": SETTLE_UP_ACCOUNT,
                "participants": [p.to_dict() for p in cfg.participants],
            },
        )

    return app


app = create_app()
