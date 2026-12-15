
import json

import httpx
from django.test import SimpleTestCase, override_settings

from apps.payments.providers import (
    InvalidProviderResponseError,
    ProviderGatewayTimeoutError,
    ProviderOutcomeUnknownError,
    ProviderPayoutNotFoundError,
    ProviderRejectedError,
    ProviderRetryableError,
    ProviderStatus,
    ProviderTimeoutError,
    ProviderUnavailableError,
    get_payout_status,
    initiate_payout,
)


@override_settings(PROVIDER_API_BASE_URL="http://provider.test")
class ProviderClientTests(SimpleTestCase):

    def setUp(self):
        self.provider_reference = "SIM-WD-test123"

    def test_initiate_payout_returns_success(self):
        def mock_provider(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/payouts")

            payload = json.loads(request.content)

            self.assertEqual(
                payload,
                {
                    "provider_reference": self.provider_reference,
                    "amount": 5000,
                    "currency": "NGN",
                },
            )

            return httpx.Response(
                200,
                json={
                    "provider_reference": self.provider_reference,
                    "amount": 5000,
                    "currency": "NGN",
                    "status": "SUCCESS",
                },
            )

        transport = httpx.MockTransport(mock_provider)

        result = initiate_payout(
            provider_reference=self.provider_reference,
            amount=5000,
            currency="NGN",
            transport=transport,
        )

        self.assertEqual(result.status, ProviderStatus.SUCCESS)
        self.assertEqual(
            result.provider_reference,
            self.provider_reference,
        )

    def test_get_payout_status_returns_success(self):
        def mock_provider(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(
                request.url.path,
                f"/payouts/{self.provider_reference}",
            )

            return httpx.Response(
                200,
                json={
                    "provider_reference": self.provider_reference,
                    "amount": 5000,
                    "currency": "NGN",
                    "status": "SUCCESS",
                },
            )

        transport = httpx.MockTransport(mock_provider)

        result = get_payout_status(
            provider_reference=self.provider_reference,
            transport=transport,
        )

        self.assertEqual(result.status, ProviderStatus.SUCCESS)
        self.assertEqual(
            result.provider_reference,
            self.provider_reference,
        )
        
    
    def test_initiate_payout_handles_server_error(self):
        def mock_provider(request):
            return httpx.Response(503, json={"detail": "Provider unavailable"})

        with self.assertRaises(ProviderRetryableError):
            initiate_payout(
                provider_reference=self.provider_reference,
                amount=5000,
                currency="NGN",
                transport=httpx.MockTransport(mock_provider),
            )

    def test_initiate_payout_handles_gateway_timeout(self):
        def mock_provider(request):
            return httpx.Response(
                504,
                json={"detail": "Gateway timeout"},
            )

        with self.assertRaises(ProviderGatewayTimeoutError):
            initiate_payout(
                provider_reference=self.provider_reference,
                amount=5000,
                currency="NGN",
                transport=httpx.MockTransport(mock_provider),
            )

    def test_initiate_payout_handles_actual_timeout(self):
        def mock_provider(request):
            raise httpx.ReadTimeout(
                "Provider did not respond.",
                request=request,
            )

        with self.assertRaises(ProviderTimeoutError):
            initiate_payout(
                provider_reference=self.provider_reference,
                amount=5000,
                currency="NGN",
                transport=httpx.MockTransport(mock_provider),
            )

    def test_get_payout_status_handles_not_found(self):
        def mock_provider(request):
            return httpx.Response(404, json={"detail": "Payout not found"})

        with self.assertRaises(ProviderPayoutNotFoundError):
            get_payout_status(
                provider_reference=self.provider_reference,
                transport=httpx.MockTransport(mock_provider),
            )

    def test_provider_rejects_conflicting_payout(self):
        def mock_provider(request):
            return httpx.Response(409, json={"detail": "Reference conflict"})

        with self.assertRaises(ProviderRejectedError):
            initiate_payout(
                provider_reference=self.provider_reference,
                amount=5000,
                currency="NGN",
                transport=httpx.MockTransport(mock_provider),
            )

    def test_provider_returns_invalid_status(self):
        def mock_provider(request):
            return httpx.Response(
                200,
                json={
                    "provider_reference": self.provider_reference,
                    "status": "PROCESSING",
                },
            )

        with self.assertRaises(InvalidProviderResponseError):
            initiate_payout(
                provider_reference=self.provider_reference,
                amount=5000,
                currency="NGN",
                transport=httpx.MockTransport(mock_provider),
            )
    
    def test_initiate_payout_handles_connection_error(self):
        transport = httpx.MockTransport(
            lambda request: (_ for _ in ()).throw(
                httpx.ConnectError("Connection refused")
            )
        )

        with self.assertRaises(ProviderUnavailableError):
            initiate_payout(
                provider_reference=self.provider_reference,
                amount=5000,
                currency="NGN",
                transport=transport,
            )


    def test_initiate_payout_handles_read_error(self):
        transport = httpx.MockTransport(
            lambda request: (_ for _ in ()).throw(
                httpx.ReadError("Connection interrupted")
            )
        )

        with self.assertRaises(ProviderOutcomeUnknownError):
            initiate_payout(
                provider_reference=self.provider_reference,
                amount=5000,
                currency="NGN",
                transport=transport,
            )