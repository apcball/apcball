import hashlib
import hmac
from datetime import datetime
from types import SimpleNamespace
from xml.etree import ElementTree
from unittest.mock import Mock, patch

from odoo.tests import TransactionCase

from ..controllers.main import LazadaWebhookController
from ..models.lazada_api import LazadaAPI, LazadaAPIError


def _lazada_sign(secret, path, params):
    filtered = {k: v for k, v in params.items() if k != "sign"}
    base = path + "".join(
        f"{key}{filtered[key]}" for key in sorted(filtered)
    )
    return hmac.new(
        secret.encode(), base.encode(), hashlib.sha256
    ).hexdigest().upper()


class TestLazadaSignature(TransactionCase):
    def setUp(self):
        super().setUp()
        self.api = LazadaAPI(
            app_key="1000001",
            app_secret="testkey",
            region="th",
            environment="production",
        )

    def test_public_signature_matches_spec(self):
        path = "/auth/token/create"
        params = {"app_key": "1000001", "code": "0_abc", "timestamp": 1700000000000}
        expected = _lazada_sign("testkey", path, params)
        sign = self.api._sign(path, dict(params, sign="ignored"))
        self.assertEqual(sign, expected)
        self.assertTrue(sign.isupper())

    def test_user_signature_includes_access_token(self):
        path = "/orders/get"
        params = {
            "app_key": "1000001",
            "access_token": "tok",
            "order_id": "123",
            "timestamp": 1700000000000,
        }
        expected = _lazada_sign("testkey", path, params)
        self.assertEqual(self.api._sign(path, params), expected)

    def test_signature_changes_with_params(self):
        path = "/orders/get"
        base = {"app_key": "1000001", "timestamp": 1700000000000}
        self.assertNotEqual(
            self.api._sign(path, base),
            self.api._sign(path, dict(base, offset=50)),
        )

    def test_authorization_url_encodes_redirect(self):
        url = self.api.get_authorization_url("https://mogdev.work/lazada/callback")
        self.assertIn(
            "redirect_uri=https%3A%2F%2Fmogdev.work%2Flazada%2Fcallback", url
        )
        self.assertIn("force_auth=true", url)
        self.assertIn("country=th", url)
        self.assertTrue(url.startswith("https://auth.lazada.com/oauth/authorize"))

    def test_region_selects_api_host(self):
        self.assertEqual(self.api.host, "https://api.lazada.co.th/rest")
        sandbox = LazadaAPI(
            app_key="1", app_secret="s", region="th", environment="sandbox"
        )
        self.assertEqual(sandbox.host, "https://api.lazada.co.th/rest")

    def test_webhook_signature_includes_app_key_and_raw_body(self):
        config = SimpleNamespace(
            app_key="1000001", app_secret="testkey", webhook_secret=False
        )
        raw_body = b'{"seller_id":"12345","message_type":0}'
        signature = hmac.new(
            b"testkey", b"1000001" + raw_body, hashlib.sha256
        ).hexdigest()

        self.assertTrue(
            LazadaWebhookController._signature_valid(
                config, raw_body, signature
            )
        )
        self.assertFalse(
            LazadaWebhookController._signature_valid(config, raw_body, None)
        )

    @patch("odoo.addons.lazada_connector.models.lazada_api.requests.request")
    def test_token_creation_uses_get_with_code_in_query(self, request_mock):
        response = Mock(status_code=200)
        response.json.return_value = {"code": "0", "access_token": "token"}
        request_mock.return_value = response

        result = self.api.get_access_token("one-time-code")
        self.assertEqual(result["access_token"], "token")

        self.assertEqual(request_mock.call_args.args[0], "GET")
        self.assertEqual(
            request_mock.call_args.kwargs["params"]["code"], "one-time-code"
        )

    @patch("odoo.addons.lazada_connector.models.lazada_api.requests.request")
    def test_refresh_preserves_top_level_tokens(self, request_mock):
        response = Mock(status_code=200)
        response.json.return_value = {
            "code": "0", "access_token": "renewed", "expires_in": 3600,
            "refresh_token": "next-refresh",
        }
        request_mock.return_value = response
        self.assertEqual(
            self.api.refresh_access_token("old-refresh"), response.json.return_value
        )

    @patch("odoo.addons.lazada_connector.models.lazada_api.requests.request")
    def test_business_response_and_log_field_names(self, request_mock):
        response = Mock(status_code=200)
        response.json.return_value = {"code": "0", "data": {"seller_id": "42"}}
        request_mock.return_value = response
        self.api.log_callback = Mock()
        self.assertEqual(self.api.get_seller_info("token"), {"seller_id": "42"})
        values = self.api.log_callback.call_args.kwargs
        self.assertEqual(values["http_method"], "GET")
        self.assertEqual(values["endpoint"], "/seller/get")
        self.assertNotIn("method", values)
        self.assertNotIn("path", values)

    @patch("odoo.addons.lazada_connector.models.lazada_api.requests.request")
    def test_post_sends_business_params_in_signed_body(self, request_mock):
        response = Mock(status_code=200)
        response.json.return_value = {"code": "0", "access_token": "renewed"}
        request_mock.return_value = response

        self.api.refresh_access_token("old-refresh")

        query = request_mock.call_args.kwargs["params"]
        body = request_mock.call_args.kwargs["data"]
        self.assertEqual(request_mock.call_args.args[0], "POST")
        self.assertEqual(body, {"refresh_token": "old-refresh"})
        self.assertNotIn("refresh_token", query)
        signed = {k: v for k, v in query.items() if k != "sign"}
        self.assertEqual(
            query["sign"],
            _lazada_sign("testkey", "/auth/token/refresh", dict(signed, **body)),
        )

    def test_get_orders_sends_iso8601_dates(self):
        with patch.object(LazadaAPI, "_get", return_value={}) as call:
            self.api.get_orders(
                "tok", datetime(2026, 1, 2, 3, 4, 5), created_before=1767323045,
            )
        params = call.call_args.args[2]
        self.assertEqual(params["created_after"], "2026-01-02T03:04:05+00:00")
        self.assertEqual(params["created_before"], "2026-01-02T03:04:05+00:00")

    def test_update_stock_sends_xml_payload(self):
        with patch.object(LazadaAPI, "_post", return_value={}) as call:
            self.api.update_stock("tok", "SKU-<1>", "900", 7.0, item_id="55")
        payload = call.call_args.kwargs["params"]["payload"]
        sku = ElementTree.fromstring(payload).find("./Product/Skus/Sku")
        self.assertEqual(sku.findtext("ItemId"), "55")
        self.assertEqual(sku.findtext("SkuId"), "900")
        self.assertEqual(sku.findtext("SellerSku"), "SKU-<1>")
        self.assertEqual(sku.findtext("Quantity"), "7")


class TestLazadaTransientRetry(TransactionCase):
    def setUp(self):
        super().setUp()
        self.api = LazadaAPI(app_key="1000001", app_secret="testkey")

    @staticmethod
    def _resp(payload):
        return Mock(status_code=200, json=Mock(return_value=payload), text="")

    def _call(self, responses, method="GET"):
        target = "odoo.addons.lazada_connector.models.lazada_api"
        with patch(f"{target}.requests.request", side_effect=responses) as req, \
                patch(f"{target}.time.sleep"):
            if method == "GET":
                result = self.api._request("GET", "/products/get", "tok", {})
            else:
                result = self.api._request("POST", "/product/update", "tok", {})
        return result, req

    def test_get_retries_e506_then_succeeds(self):
        e506 = {"code": "506", "message": "E506: Get product failed",
                "request_id": "r1"}
        ok = {"code": "0", "data": {"products": [{"item_id": 1}]}}
        result, req = self._call([self._resp(e506), self._resp(ok)])
        self.assertEqual(req.call_count, 2)
        self.assertEqual(result, {"products": [{"item_id": 1}]})

    def test_get_raises_e506_after_all_retries(self):
        e506 = {"code": "506", "message": "E506: Get product failed"}
        with self.assertRaises(LazadaAPIError) as ctx:
            self._call([self._resp(e506)] * 3)
        self.assertEqual(ctx.exception.error, "506")

    def test_post_does_not_retry_e506(self):
        e506 = {"code": "506", "message": "E506"}
        with self.assertRaises(LazadaAPIError):
            self._call([self._resp(e506), AssertionError("retried")],
                       method="POST")

    def test_other_business_error_not_retried(self):
        err = {"code": "IllegalAccessToken", "message": "bad token"}
        with self.assertRaises(LazadaAPIError):
            self._call([self._resp(err), AssertionError("retried")])
