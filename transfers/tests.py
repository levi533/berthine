import json
import uuid

from django.test import TestCase, override_settings

from accounts.models import User

from .models import Transfer


class FakeTransferProvider:
    calls = []

    def send_transfer(self, transfer, idempotency_key):
        self.calls.append((transfer.pk, idempotency_key))
        return {
            "status": Transfer.Status.COMPLETED,
            "provider_reference": "provider-123",
        }


class TransferAPITests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            phone="+242061234567",
            password="SecureStrongPass!927",
        )
        self.client.force_login(self.user)
        self.idempotency_key = str(uuid.uuid4())
        FakeTransferProvider.calls = []
        self.payload = {
            "source_currency": "EUR",
            "destination_currency": "XAF",
            "amount": "100",
            "recipient_name": "Awa Client",
            "recipient_phone": "+242061234568",
            "idempotency_key": self.idempotency_key,
        }

    def post_json(self, path, data):
        return self.client.post(
            path,
            data=json.dumps(data),
            content_type="application/json",
        )

    def test_quote_returns_indicative_amounts(self):
        response = self.client.get(
            "/api/transfers/quote/",
            {"source": "EUR", "destination": "XAF", "amount": "100"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["indicative"])
        self.assertEqual(response.json()["fee"], "1.50")

    @override_settings(TRANSFER_PROVIDER_CLASS="")
    def test_no_provider_never_creates_or_claims_a_transfer(self):
        response = self.post_json("/api/transfers/", self.payload)

        self.assertEqual(response.status_code, 503)
        self.assertIn("Aucun argent n'a été envoyé", response.json()["error"])
        self.assertEqual(Transfer.objects.count(), 0)

    @override_settings(TRANSFER_PROVIDER_CLASS="transfers.tests.FakeTransferProvider")
    def test_transfer_creation_is_idempotent(self):
        first_response = self.post_json("/api/transfers/", self.payload)
        second_response = self.post_json("/api/transfers/", self.payload)

        self.assertEqual(first_response.status_code, 201)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(
            first_response.json()["transfer"]["id"],
            second_response.json()["transfer"]["id"],
        )
        self.assertEqual(Transfer.objects.count(), 1)
        self.assertEqual(len(FakeTransferProvider.calls), 1)
        history = self.client.get("/api/transfers/history/").json()["transfers"]
        self.assertTrue(history[0]["can_review"])

    @override_settings(TRANSFER_PROVIDER_CLASS="transfers.tests.FakeTransferProvider")
    def test_idempotency_key_cannot_be_reused_for_different_transfer(self):
        self.post_json("/api/transfers/", self.payload)
        changed_payload = {**self.payload, "recipient_name": "Different Recipient"}

        response = self.post_json("/api/transfers/", changed_payload)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(Transfer.objects.count(), 1)
        self.assertEqual(len(FakeTransferProvider.calls), 1)

    def test_history_is_private(self):
        self.assertEqual(self.client.get("/api/transfers/history/").status_code, 200)
        self.client.logout()
        response = self.client.get("/api/transfers/history/")
        self.assertEqual(response.status_code, 401)


class CurrencyRateTests(TestCase):
    def test_quote_uses_reference_rate_when_available(self):
        from unittest.mock import patch
        from decimal import Decimal
        from .rates import quote

        reference = {
            "rates": {"EUR": Decimal("1"), "CDF": Decimal("3100")},
            "source": "open.er-api.com",
            "updated_at": "Tue, 01 Jan 2026 00:00:01 +0000",
        }
        with patch("transfers.rates.fetch_rates", return_value=reference):
            result = quote("EUR", "CDF", Decimal("100"))

        self.assertEqual(result["exchange_rate"], Decimal("3100.000000"))
        self.assertEqual(result["rate_source"], "open.er-api.com")
        self.assertEqual(result["receive_amount"], Decimal("305350"))

    def test_quote_marks_fallback_when_reference_service_is_unavailable(self):
        from unittest.mock import patch
        from decimal import Decimal
        from .rates import quote

        with patch("transfers.rates.fetch_rates", return_value=None):
            result = quote("EUR", "CDF", Decimal("100"))

        self.assertEqual(result["rate_source"], "fallback_indicatif")
        self.assertIsNone(result["rate_updated_at"])
        self.assertTrue(result["indicative"])


    def test_fetch_rates_rejects_malformed_payloads(self):
        from io import BytesIO
        from unittest.mock import patch
        from .rates import fetch_rates

        for body in (
            b'[]',
            b'{"result":"success","base_code":"EUR","rates":[]}',
            b'{"result":"success","base_code":"EUR","rates":{"CDF":"invalid"}}',
            b'{"result":"success","base_code":"EUR","rates":{"CDF":"NaN"}}',
        ):
            with self.subTest(body=body), patch("transfers.rates.cache.get", return_value=None), \
                    patch("transfers.rates.urlopen", return_value=BytesIO(body)):
                self.assertIsNone(fetch_rates("EUR"))
