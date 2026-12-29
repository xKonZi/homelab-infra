from __future__ import annotations

import io
import json
from datetime import date, datetime, timezone
from pathlib import Path
import sys
import unittest
import urllib.error

sys.dont_write_bytecode = True

RECEIPTS_ROOT = Path(__file__).resolve().parent.parent / "stacks" / "firefly" / "receipts"
if str(RECEIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(RECEIPTS_ROOT))

from app import clients, config, db, domain  # noqa: E402


class FakeResponse:
    def __init__(self, status: int, body: str | bytes) -> None:
        self.status = status
        self._body = body if isinstance(body, bytes) else body.encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def make_http_error(url: str, status: int, body: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, status, f"HTTP {status}", hdrs={}, fp=io.BytesIO(body.encode("utf-8")))


class ReceiptsConfigTests(unittest.TestCase):
    def test_canonical_categories_count_is_14(self) -> None:
        self.assertEqual(len(config.CANONICAL_CATEGORIES), 14)
        self.assertIn("Jedzenie bazowe", config.CANONICAL_CATEGORIES)
        self.assertIn("Subskrypcje i usługi cyfrowe", config.CANONICAL_CATEGORIES)

    def test_parse_participants_variants_and_fallback(self) -> None:
        default_p = config.parse_participants("")
        self.assertEqual([p.key for p in default_p], ["owner", "p1", "p2"])
        self.assertEqual([p.label for p in default_p], ["Ja", "Współlokator 1", "Współlokator 2"])

        csv_p = config.parse_participants("Ja,Osoba A,Osoba B")
        self.assertEqual([p.label for p in csv_p], ["Ja", "Osoba A", "Osoba B"])

        keyed_p = config.parse_participants("p2:Z,owner:X,p1:Y")
        self.assertEqual([p.label for p in keyed_p], ["X", "Y", "Z"])

    def test_db_connect_kwargs_defaults_and_overrides(self) -> None:
        cfg = config.load_settings(
            {
                "FIREFLY_RECEIPTS_DB_HOST": "firefly-db",
                "FIREFLY_RECEIPTS_DB_PORT": "5433",
                "FIREFLY_RECEIPTS_DB_NAME": "custom_receipts",
                "FIREFLY_RECEIPTS_DB_USER": "custom_user",
                "FIREFLY_RECEIPTS_DB_PASSWORD": "secret-password",
            }
        )
        self.assertEqual(
            cfg.db_connect_kwargs(),
            {
                "host": "firefly-db",
                "port": 5433,
                "dbname": "custom_receipts",
                "user": "custom_user",
                "password": "secret-password",
                "connect_timeout": 10,
            },
        )

    def test_gemini_fallback_models_and_retry_seconds_parsing(self) -> None:
        default_cfg = config.load_settings({})
        self.assertEqual(default_cfg.gemini_model, "gemini-3.5-flash-lite")
        self.assertEqual(default_cfg.gemini_fallback_models, ("gemini-3.1-flash-lite", "gemini-flash-lite-latest"))
        self.assertEqual(default_cfg.gemini_retry_seconds, 60.0)

        disabled_cfg = config.load_settings({"GEMINI_FALLBACK_MODELS": "   ", "GEMINI_RETRY_SECONDS": "bad"})
        self.assertEqual(disabled_cfg.gemini_fallback_models, ())
        self.assertEqual(disabled_cfg.gemini_retry_seconds, 60.0)

        custom_cfg = config.load_settings(
            {
                "GEMINI_MODEL": "gemini-3.5-flash-lite",
                "GEMINI_FALLBACK_MODELS": "gemini-3.5-flash-lite, model-b, model-c, model-b",
                "GEMINI_RETRY_SECONDS": "45",
            }
        )
        self.assertEqual(custom_cfg.gemini_fallback_models, ("model-b", "model-c"))
        self.assertEqual(custom_cfg.gemini_retry_seconds, 45.0)


class ReceiptsDomainTests(unittest.TestCase):
    def setUp(self) -> None:
        self.participants = config.parse_participants("Ja,Osoba A,Osoba B")

    def test_validate_receipt_math(self) -> None:
        items = [
            domain.ReceiptItemInput(name="Jajka", effective_price_cents=1299, category="Jedzenie bazowe"),
            domain.ReceiptItemInput(name="Zwrot butelki", effective_price_cents=-50, category="Jedzenie bazowe", is_deposit_return=True),
        ]
        ok = domain.validate_receipt_math(1249, items)
        self.assertFalse(ok.sum_mismatch)
        self.assertEqual(ok.diff_cents, 0)

        mismatch = domain.validate_receipt_math(1300, items)
        self.assertTrue(mismatch.sum_mismatch)
        self.assertEqual(mismatch.diff_cents, 51)

        zero_total = domain.validate_receipt_math(0, [])
        self.assertTrue(zero_total.sum_mismatch)

    def test_allocate_item_cents_three_way_remainder_goes_to_owner(self) -> None:
        alloc = domain.allocate_item_cents(1000, [("owner", 1.0), ("p1", 1.0), ("p2", 1.0)])
        self.assertEqual(alloc, {"owner": 334, "p1": 333, "p2": 333})
        self.assertEqual(sum(alloc.values()), 1000)

        neg_alloc = domain.allocate_item_cents(-100, [("owner", 1.0), ("p1", 1.0), ("p2", 1.0)])
        self.assertEqual(neg_alloc, {"owner": -34, "p1": -33, "p2": -33})
        self.assertEqual(sum(neg_alloc.values()), -100)

    def test_compute_split_accounting_mixed_with_deposit_return(self) -> None:
        items = [
            domain.ReceiptItemInput(
                name="Ryż",
                effective_price_cents=900,
                category="Jedzenie bazowe",
                shares=[("owner", 1.0), ("p1", 1.0), ("p2", 1.0)],
            ),
            domain.ReceiptItemInput(
                name="Ręcznik papierowy",
                effective_price_cents=1000,
                category="Dom, chemia i higiena",
                shares=[("owner", 1.0), ("p1", 1.0)],
            ),
            domain.ReceiptItemInput(
                name="Kaucja zwrot",
                effective_price_cents=-200,
                category="Jedzenie bazowe",
                is_deposit_return=True,
                shares=[("owner", 1.0)],
            ),
        ]
        plan = domain.compute_split_accounting(
            merchant="Biedronka",
            purchase_date="2026-12-29",
            source_account="Konto Pekao",
            items=items,
            participants=self.participants,
        )
        # Owner: 300 - 200 (kaucja) = 100 in Jedzenie bazowe + 500 in Dom, chemia i higiena = 600
        self.assertEqual(plan.owner_by_category_cents, {"Jedzenie bazowe": 100, "Dom, chemia i higiena": 500})
        self.assertEqual(plan.owner_total_cents, 600)
        # Roommates: p1 = 300 + 500 = 800, p2 = 300
        self.assertEqual(plan.roommate_totals_cents, {"p1": 800, "p2": 300})
        self.assertEqual(plan.roommates_total_cents, 1100)
        self.assertIsNotNone(plan.withdrawal_payload)
        self.assertIsNotNone(plan.transfer_payload)
        self.assertEqual(len(plan.withdrawal_payload["transactions"]), 2)
        self.assertEqual(plan.transfer_payload["transactions"][0]["destination_name"], config.SETTLE_UP_ACCOUNT)
        self.assertEqual(plan.transfer_payload["transactions"][0]["amount"], "11.00")
        self.assertIn("Osoba A: 8,00 zł", plan.settle_up_summary)
        self.assertIn("Osoba B: 3,00 zł", plan.settle_up_summary)

    def test_deposit_exceeding_base_food_rebalances_without_negative_split(self) -> None:
        items = [
            domain.ReceiptItemInput(
                name="Płyn do naczyń",
                effective_price_cents=1200,
                category="Dom, chemia i higiena",
                shares=[("owner", 1.0)],
            ),
            domain.ReceiptItemInput(
                name="Bon kaucyjny",
                effective_price_cents=-250,
                category="Jedzenie bazowe",
                is_deposit_return=True,
                shares=[("owner", 1.0)],
            ),
        ]
        plan = domain.compute_split_accounting(
            merchant="Lidl",
            purchase_date="2026-12-29",
            source_account="Konto Pekao",
            items=items,
            participants=self.participants,
        )
        self.assertEqual(plan.owner_by_category_cents, {"Dom, chemia i higiena": 950})
        self.assertEqual(plan.owner_total_cents, 950)

    def test_all_roommates_purchase_creates_transfer_only(self) -> None:
        items = [
            domain.ReceiptItemInput(
                name="Karma",
                effective_price_cents=2500,
                category="Dom, chemia i higiena",
                shares=[("p1", 1.0)],
            ),
        ]
        plan = domain.compute_split_accounting(
            merchant="Sklep",
            purchase_date="2026-12-29",
            source_account="Konto Pekao",
            items=items,
            participants=self.participants,
        )
        self.assertIsNone(plan.withdrawal_payload)
        self.assertIsNotNone(plan.transfer_payload)
        self.assertEqual(plan.transfer_payload["transactions"][0]["amount"], "25.00")

    def test_hmac_action_token_lifecycle(self) -> None:
        secret = "s" * 40
        tok = domain.sign_action_token(secret, "quick_approve:42", ttl_seconds=60, now=1000)
        self.assertTrue(domain.verify_action_token(secret, tok, "quick_approve:42", now=1050))
        self.assertFalse(domain.verify_action_token(secret, tok, "quick_approve:42", now=1061))
        self.assertFalse(domain.verify_action_token(secret, tok, "quick_approve:99", now=1010))
        self.assertFalse(domain.verify_action_token("other" * 10, tok, "quick_approve:42", now=1010))
        self.assertFalse(domain.verify_action_token(secret, tok + "x", "quick_approve:42", now=1010))


class FakePgCursor:
    def __init__(self, conn: "FakePgConnection") -> None:
        self.conn = conn
        self._last_one: dict[str, object] | None = None
        self._last_all: list[dict[str, object]] = []

    def __enter__(self) -> "FakePgCursor":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def execute(self, sql: str, params: tuple[object, ...] | None = None) -> None:
        normalized = " ".join(sql.split())
        self.conn.executed.append((normalized, params))
        self._last_one = None
        self._last_all = []
        if self.conn.scripted_results:
            result = self.conn.scripted_results.pop(0)
            if isinstance(result, list):
                self._last_all = result
            else:
                self._last_one = result

    def fetchone(self) -> dict[str, object] | None:
        return self._last_one

    def fetchall(self) -> list[dict[str, object]]:
        return self._last_all


class FakePgConnection:
    def __init__(self, scripted_results: list[object] | None = None) -> None:
        self.scripted_results = list(scripted_results or [])
        self.executed: list[tuple[str, tuple[object, ...] | None]] = []
        self.commits = 0

    def __enter__(self) -> "FakePgConnection":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def cursor(self) -> FakePgCursor:
        return FakePgCursor(self)

    def commit(self) -> None:
        self.commits += 1


class ReceiptsDatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = config.load_settings({"FIREFLY_RECEIPTS_DB_PASSWORD": "test-password"})

    def test_sanitize_iso_date_and_raw_json_normalization(self) -> None:
        self.assertEqual(db._sanitize_iso_date("2026-12-29"), "2026-12-29")
        today_iso = datetime.now(timezone.utc).date().isoformat()
        self.assertEqual(db._sanitize_iso_date("nieprawidłowa"), today_iso)
        self.assertEqual(db._normalize_raw_ocr_json('{"ok": true}'), '{"ok": true}')
        self.assertEqual(db._normalize_raw_ocr_json("plain text"), '{"raw_text": "plain text"}')
        self.assertIsNone(db._normalize_raw_ocr_json("   "))

    def test_init_db_retries_and_executes_pg_schema(self) -> None:
        conn = FakePgConnection()
        attempts = 0

        def connector():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("db warming up")
            return conn

        repo = db.ReceiptRepository(self.cfg, connector=connector)
        repo.init_db(retries=3, delay_seconds=0.0)
        self.assertEqual(attempts, 2)
        self.assertEqual(conn.commits, 1)
        self.assertIn("BIGSERIAL PRIMARY KEY", conn.executed[0][0])
        self.assertIn("JSONB", conn.executed[0][0])

    def test_create_save_get_and_set_image_paths_postgresql(self) -> None:
        create_conn = FakePgConnection(scripted_results=[{"id": 11}])
        repo_create = db.ReceiptRepository(self.cfg, connector=lambda: create_conn)
        rid = repo_create.create_pending_receipt(
            image_paths=["/data/pending/11/page-1.jpg"],
            source_account="Konto Pekao",
            purchase_date="bad-date",
        )
        self.assertEqual(rid, 11)
        self.assertEqual(create_conn.commits, 1)
        self.assertIn("RETURNING id", create_conn.executed[0][0])

        paths_conn = FakePgConnection()
        repo_paths = db.ReceiptRepository(self.cfg, connector=lambda: paths_conn)
        repo_paths.set_image_paths(11, ["/data/pending/11/page-1.jpg", "/data/pending/11/page-2.jpg"])
        self.assertEqual(paths_conn.commits, 1)
        self.assertIn("image_paths_json = %s::jsonb", paths_conn.executed[0][0])

        save_conn = FakePgConnection(scripted_results=[None, None, {"id": 201}, None, None])
        repo_save = db.ReceiptRepository(self.cfg, connector=lambda: save_conn)
        repo_save.save_ocr_result(
            11,
            merchant="Biedronka",
            purchase_date="2026-12-29",
            receipt_total_cents=700,
            computed_total_cents=700,
            sum_mismatch=False,
            items=[
                domain.ReceiptItemInput(
                    name="Skyr",
                    unit_info="150 g",
                    quantity=2,
                    unit_price_cents=350,
                    effective_price_cents=700,
                    category="Jedzenie bazowe",
                    shares=[("owner", 1.0), ("p1", 1.0)],
                )
            ],
            raw_ocr_json='{"ok":true}',
        )
        self.assertEqual(save_conn.commits, 1)
        self.assertEqual(save_conn.executed[0][1][0], "Biedronka")
        self.assertEqual(save_conn.executed[0][1][4], False)

        created_dt = datetime(2026, 12, 29, 9, 0, tzinfo=timezone.utc)
        get_conn = FakePgConnection(
            scripted_results=[
                {
                    "id": 11,
                    "merchant": "Biedronka",
                    "purchase_date": date(2026, 12, 29),
                    "receipt_total_cents": 700,
                    "computed_total_cents": 700,
                    "sum_mismatch": False,
                    "source_account": "Konto Pekao",
                    "status": "pending",
                    "firefly_withdrawal_id": None,
                    "firefly_transfer_id": None,
                    "error_message": None,
                    "image_paths_json": ["/data/pending/11/page-1.jpg"],
                    "created_at": created_dt,
                    "updated_at": created_dt,
                    "approved_at": None,
                },
                [
                    {
                        "id": 201,
                        "name": "Skyr",
                        "unit_info": "150 g",
                        "quantity": 2.0,
                        "unit_price_cents": 350,
                        "effective_price_cents": 700,
                        "category": "Jedzenie bazowe",
                        "is_deposit_return": False,
                    }
                ],
                [
                    {"participant_key": "owner", "weight": 1.0},
                    {"participant_key": "p1", "weight": 1.0},
                ],
            ]
        )
        repo_get = db.ReceiptRepository(self.cfg, connector=lambda: get_conn)
        rec = repo_get.get_receipt(11)
        assert rec is not None
        self.assertEqual(rec["purchase_date"], "2026-12-29")
        self.assertEqual(rec["created_at"], created_dt.isoformat())
        self.assertEqual(rec["image_count"], 1)
        self.assertEqual(len(rec["items"]), 1)
        self.assertEqual(len(rec["items"][0]["shares"]), 2)


class ReceiptsClientsTests(unittest.TestCase):
    def test_gemini_client_uses_header_key_and_normalizes_category(self) -> None:
        captured: dict[str, object] = {}

        def fake_open(req, timeout=90):
            captured["url"] = req.full_url
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            captured["body"] = json.loads(req.data.decode("utf-8"))
            gemini_json = {
                "merchant": "Lidl",
                "purchase_date": "2026-12-29",
                "total_pln": 10.50,
                "items": [
                    {"name": "Mleko", "effective_price_pln": 11.0, "category": "Nieistniejąca", "is_deposit_return": False},
                    {"name": "Kaucja", "effective_price_pln": 0.5, "category": "Alkohol", "is_deposit_return": True},
                ],
            }
            payload = {"candidates": [{"content": {"parts": [{"text": json.dumps(gemini_json)}]}}]}
            return FakeResponse(200, json.dumps(payload))

        client = clients.GeminiClient(api_key="SECRET_GEMINI_KEY", model="gemini-3.5-flash-lite", opener=fake_open)
        parsed = client.parse_receipt([b"img1", b"img2"])
        self.assertNotIn("SECRET_GEMINI_KEY", str(captured["url"]))
        self.assertEqual(captured["headers"]["x-goog-api-key"], "SECRET_GEMINI_KEY")
        parts = captured["body"]["contents"][0]["parts"]
        self.assertEqual(len(parts), 3)  # prompt + 2 images
        self.assertEqual(parsed.receipt_total_cents, 1050)
        self.assertEqual(parsed.items[0].category, "Jedzenie bazowe")
        self.assertEqual(parsed.items[1].effective_price_cents, -50)
        self.assertEqual(parsed.items[1].category, "Jedzenie bazowe")

    def test_gemini_client_keeps_charged_deposit_positive_when_total_matches(self) -> None:
        def fake_open(req, timeout=30):
            gemini_json = {
                "merchant": "Społem",
                "purchase_date": "2026-12-21",
                "total_pln": 7.98,
                "items": [
                    {
                        "name": "NAPÓJ ENERG. BLACK MOJTO",
                        "effective_price_pln": 3.49,
                        "category": "Energetyki i napoje słodzone",
                        "is_deposit_return": False,
                    },
                    {
                        "name": "BATON KIT KAT",
                        "effective_price_pln": 3.99,
                        "category": "Przekąski, słodycze i gotowce",
                        "is_deposit_return": False,
                    },
                    {
                        "name": "Opakowanie zwr.",
                        "effective_price_pln": 0.50,
                        "category": "Energetyki i napoje słodzone",
                        "is_deposit_return": True,
                    },
                ],
            }
            payload = {"candidates": [{"content": {"parts": [{"text": json.dumps(gemini_json)}]}}]}
            return FakeResponse(200, json.dumps(payload))

        client = clients.GeminiClient(api_key="SECRET_GEMINI_KEY", model="gemini-3.5-flash-lite", opener=fake_open)
        parsed = client.parse_receipt([b"img1"])
        deposit_item = parsed.items[2]
        self.assertEqual(deposit_item.effective_price_cents, 50)
        self.assertFalse(deposit_item.is_deposit_return)
        self.assertEqual(deposit_item.category, "Energetyki i napoje słodzone")
        self.assertEqual(sum(item.effective_price_cents for item in parsed.items), 798)
        self.assertIn("kategorią 'Jedzenie bazowe'", clients.build_gemini_prompt())

    def test_gemini_client_falls_back_immediately_on_503_without_sleeping(self) -> None:
        calls: list[str] = []
        sleeps: list[float] = []

        def fake_open(req, timeout=30):
            calls.append(req.full_url)
            if "gemini-3.5-flash-lite:" in req.full_url:
                raise make_http_error(req.full_url, 503, '{"error":{"code":503,"message":"high demand"}}')
            gemini_json = {
                "merchant": "Lidl",
                "purchase_date": "2026-12-29",
                "total_pln": 5.00,
                "items": [
                    {"name": "Chleb", "effective_price_pln": 5.00, "category": "Jedzenie bazowe", "is_deposit_return": False}
                ],
            }
            payload = {"candidates": [{"content": {"parts": [{"text": json.dumps(gemini_json)}]}}]}
            return FakeResponse(200, json.dumps(payload))

        client = clients.GeminiClient(
            api_key="SECRET_KEY",
            model="gemini-3.5-flash-lite",
            fallback_models=("gemini-3.1-flash-lite",),
            opener=fake_open,
            sleep_fn=sleeps.append,
        )
        parsed = client.parse_receipt([b"img1"])
        self.assertEqual(parsed.merchant, "Lidl")
        self.assertEqual(len(calls), 2)
        self.assertIn("gemini-3.5-flash-lite:", calls[0])
        self.assertIn("gemini-3.1-flash-lite:", calls[1])
        self.assertEqual(sleeps, [])

    def test_gemini_client_retries_for_60s_budget_then_raises(self) -> None:
        now = 0.0
        sleeps: list[float] = []
        calls: list[str] = []

        def fake_monotonic() -> float:
            return now

        def fake_sleep(seconds: float) -> None:
            nonlocal now
            sleeps.append(seconds)
            now += seconds

        def fake_open(req, timeout=30):
            calls.append(req.full_url)
            raise make_http_error(req.full_url, 503, "busy")

        client = clients.GeminiClient(
            api_key="SECRET_KEY",
            model="gemini-3.5-flash-lite",
            fallback_models=("gemini-3.1-flash-lite",),
            max_retry_seconds=60.0,
            retry_delays=(2.0, 5.0, 10.0, 15.0, 20.0),
            opener=fake_open,
            sleep_fn=fake_sleep,
            monotonic_fn=fake_monotonic,
        )
        with self.assertRaises(clients.ClientError) as ctx:
            client.parse_receipt([b"img1"])
        self.assertIn("HTTP 503", str(ctx.exception))
        self.assertAlmostEqual(sum(sleeps), 60.0)
        self.assertEqual(sleeps, [2.0, 5.0, 10.0, 15.0, 20.0, 8.0])
        # 7 rounds * 2 models = 14 attempts
        self.assertEqual(len(calls), 14)

    def test_gemini_client_fails_fast_on_401_and_skips_404(self) -> None:
        calls_401: list[str] = []
        sleeps_401: list[float] = []

        def fake_401(req, timeout=30):
            calls_401.append(req.full_url)
            raise make_http_error(req.full_url, 401, "invalid key")

        c401 = clients.GeminiClient(
            api_key="BAD_KEY",
            model="gemini-3.5-flash-lite",
            fallback_models=("gemini-3.1-flash-lite",),
            opener=fake_401,
            sleep_fn=sleeps_401.append,
        )
        with self.assertRaises(clients.ClientError) as ctx:
            c401.parse_receipt([b"img1"])
        self.assertIn("HTTP 401", str(ctx.exception))
        self.assertEqual(len(calls_401), 1)
        self.assertEqual(sleeps_401, [])

        calls_404: list[str] = []
        sleeps_404: list[float] = []

        def fake_404_then_ok(req, timeout=30):
            calls_404.append(req.full_url)
            if "old-model:" in req.full_url:
                raise make_http_error(req.full_url, 404, "not found")
            gemini_json = {
                "merchant": "Biedronka",
                "purchase_date": "2026-12-29",
                "total_pln": 2.70,
                "items": [
                    {"name": "Bułka", "effective_price_pln": 2.70, "category": "Jedzenie bazowe", "is_deposit_return": False}
                ],
            }
            payload = {"candidates": [{"content": {"parts": [{"text": json.dumps(gemini_json)}]}}]}
            return FakeResponse(200, json.dumps(payload))

        c404 = clients.GeminiClient(
            api_key="KEY",
            model="old-model",
            fallback_models=("gemini-3.1-flash-lite",),
            opener=fake_404_then_ok,
            sleep_fn=sleeps_404.append,
        )
        parsed = c404.parse_receipt([b"img1"])
        self.assertEqual(parsed.merchant, "Biedronka")
        self.assertEqual(len(calls_404), 2)
        self.assertEqual(sleeps_404, [])

    def test_gemini_client_retries_on_network_error(self) -> None:
        attempts = 0
        sleeps: list[float] = []
        now = 0.0

        def fake_sleep(seconds: float) -> None:
            nonlocal now
            sleeps.append(seconds)
            now += seconds

        def fake_open(req, timeout=30):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise urllib.error.URLError("temporary dns glitch")
            gemini_json = {
                "merchant": "Żabka",
                "purchase_date": "2026-12-29",
                "total_pln": 4.99,
                "items": [
                    {"name": "Woda", "effective_price_pln": 4.99, "category": "Jedzenie bazowe", "is_deposit_return": False}
                ],
            }
            payload = {"candidates": [{"content": {"parts": [{"text": json.dumps(gemini_json)}]}}]}
            return FakeResponse(200, json.dumps(payload))

        client = clients.GeminiClient(
            api_key="KEY",
            model="gemini-3.5-flash-lite",
            max_retry_seconds=30.0,
            retry_delays=(2.0, 5.0),
            opener=fake_open,
            sleep_fn=fake_sleep,
            monotonic_fn=lambda: now,
        )
        parsed = client.parse_receipt([b"img1"])
        self.assertEqual(parsed.merchant, "Żabka")
        self.assertEqual(attempts, 2)
        self.assertEqual(sleeps, [2.0])

    def test_firefly_client_two_step_attachment_upload(self) -> None:
        requests_seen: list[tuple[str, str, str]] = []

        def fake_open(req, timeout=30):
            ct = req.get_header("Content-type") or ""
            requests_seen.append((req.get_method(), req.full_url, ct))
            if req.full_url.endswith("/api/v1/transactions"):
                return FakeResponse(
                    200,
                    json.dumps({
                        "data": {
                            "id": "55",
                            "attributes": {"transactions": [{"transaction_journal_id": "777"}]},
                        }
                    }),
                )
            if req.full_url.endswith("/api/v1/attachments"):
                return FakeResponse(200, json.dumps({"data": {"id": "88"}}))
            if req.full_url.endswith("/api/v1/attachments/88/upload"):
                return FakeResponse(204, b"")
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        ff = clients.FireflyClient(base_url="http://firefly:8080", token="PAT_TOKEN", opener=fake_open)
        group_id, journal_id = ff.create_transaction({"transactions": []})
        self.assertEqual((group_id, journal_id), ("55", "777"))
        att_id = ff.upload_attachment(journal_id=journal_id, filename="r.jpg", title="Paragon", jpeg_bytes=b"JPEGDATA")
        self.assertEqual(att_id, "88")
        self.assertEqual(requests_seen[2], ("POST", "http://firefly:8080/api/v1/attachments/88/upload", "application/octet-stream"))

    def test_ntfy_client_actions_for_ok_vs_mismatch_and_error(self) -> None:
        sent: list[dict[str, object]] = []

        def fake_open(req, timeout=15):
            sent.append(json.loads(req.data.decode("utf-8")))
            return FakeResponse(200, "{}")

        ntfy = clients.NtfyClient(
            base_url="http://ntfy:8080",
            token="NTFY_TOK",
            topic="jobs",
            alerts_topic="alerts",
            public_base_url="https://receipts.home.konzi.dev",
            opener=fake_open,
        )
        ntfy.send_receipt_ready(
            receipt_id=7,
            merchant="Biedronka",
            receipt_total_cents=2500,
            computed_total_cents=2500,
            sum_mismatch=False,
            category_summary="Jedzenie bazowe: 25,00 zł",
            quick_approve_token="TOK123",
        )
        ntfy.send_receipt_ready(
            receipt_id=8,
            merchant="Lidl",
            receipt_total_cents=2500,
            computed_total_cents=2400,
            sum_mismatch=True,
            category_summary="Jedzenie bazowe: 24,00 zł",
            quick_approve_token="IGNORED",
        )
        ntfy.send_ocr_error(receipt_id=9, reason="Quota exceeded")

        self.assertEqual(len(sent[0]["actions"]), 2)
        self.assertEqual(sent[0]["actions"][0]["headers"]["X-Action-Token"], "TOK123")
        self.assertEqual(len(sent[1]["actions"]), 1)
        self.assertEqual(sent[1]["actions"][0]["action"], "view")
        self.assertEqual(sent[1]["priority"], 4)
        self.assertEqual(sent[2]["topic"], "alerts")


if __name__ == "__main__":
    unittest.main()
