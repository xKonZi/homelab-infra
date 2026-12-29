from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tempfile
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


class ReceiptsDatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.repo = db.ReceiptRepository(Path(self.tmpdir.name) / "receipts.db")
        self.repo.init_db()

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_full_receipt_lifecycle(self) -> None:
        rid = self.repo.create_pending_receipt(image_paths=["/data/pending/1/page-1.jpg"], source_account="Konto Pekao")
        items = [
            domain.ReceiptItemInput(
                name="Skyr",
                unit_info="150 g",
                quantity=2,
                unit_price_cents=350,
                effective_price_cents=700,
                category="Jedzenie bazowe",
                shares=[("owner", 1.0), ("p1", 1.0)],
            )
        ]
        self.repo.save_ocr_result(
            rid,
            merchant="Biedronka",
            purchase_date="2026-12-29",
            receipt_total_cents=700,
            computed_total_cents=700,
            sum_mismatch=False,
            items=items,
            raw_ocr_json='{"ok":true}',
        )
        rec = self.repo.get_receipt(rid)
        assert rec is not None
        self.assertEqual(rec["status"], "pending")
        self.assertEqual(rec["image_count"], 1)
        self.assertEqual(len(rec["items"]), 1)
        self.assertEqual(len(rec["items"][0]["shares"]), 2)

        self.repo.mark_approved(rid, firefly_withdrawal_id="101", firefly_transfer_id="102")
        approved = self.repo.get_receipt(rid)
        assert approved is not None
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["image_count"], 0)
        self.assertEqual(approved["firefly_withdrawal_id"], "101")
        self.assertEqual(approved["firefly_transfer_id"], "102")

        listed = self.repo.list_receipts(status="approved")
        self.assertEqual(len(listed), 1)

        rid2 = self.repo.create_pending_receipt(image_paths=["/data/pending/2/page-1.jpg"])
        self.repo.mark_error(rid2, "timeout")
        self.assertEqual(self.repo.get_receipt(rid2)["status"], "error")
        self.repo.mark_rejected(rid2)
        rejected = self.repo.get_receipt(rid2)
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["image_count"], 0)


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

        client = clients.GeminiClient(api_key="SECRET_GEMINI_KEY", model="gemini-2.5-flash", opener=fake_open)
        parsed = client.parse_receipt([b"img1", b"img2"])
        self.assertNotIn("SECRET_GEMINI_KEY", str(captured["url"]))
        self.assertEqual(captured["headers"]["x-goog-api-key"], "SECRET_GEMINI_KEY")
        parts = captured["body"]["contents"][0]["parts"]
        self.assertEqual(len(parts), 3)  # prompt + 2 images
        self.assertEqual(parsed.receipt_total_cents, 1050)
        self.assertEqual(parsed.items[0].category, "Jedzenie bazowe")
        self.assertEqual(parsed.items[1].effective_price_cents, -50)
        self.assertEqual(parsed.items[1].category, "Jedzenie bazowe")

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
