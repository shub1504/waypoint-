"""Tests for configurable PayPal APP_BASE_URL redirect URLs and sandbox guarantee."""
from unittest.mock import MagicMock

from app import config, paypal_client


def _mock_post(captured: list):
    def _post(url, json=None, headers=None, timeout=15):
        captured.append({"url": url, "json": json, "headers": headers})
        resp = MagicMock()
        resp.ok = True
        resp.status_code = 201
        resp.json.return_value = {"id": "PP-TEST-1", "links": []}
        return resp

    return _post


def test_paypal_redirect_urls_default_localhost(monkeypatch):
    captured = []
    monkeypatch.setattr(config, "APP_BASE_URL", "http://localhost:5173")
    monkeypatch.setattr(paypal_client, "_get_token", lambda: "tok-test")
    monkeypatch.setattr(paypal_client.requests, "post", _mock_post(captured))

    paypal_client.create_order(1000, "Order test")
    paypal_client.create_vault_order(1000, "Vault order test")
    paypal_client.create_setup_token()

    assert len(captured) == 3
    for call in captured:
        assert "sandbox" in call["url"]

    order_ctx = captured[0]["json"]["payment_source"]["paypal"]["experience_context"]
    assert order_ctx["return_url"] == "http://localhost:5173/payment/success"
    assert order_ctx["cancel_url"] == "http://localhost:5173/payment/cancel"

    vault_ctx = captured[1]["json"]["payment_source"]["paypal"]["experience_context"]
    assert vault_ctx["return_url"] == "http://localhost:5173/payment/success"
    assert vault_ctx["cancel_url"] == "http://localhost:5173/payment/cancel"

    setup_ctx = captured[2]["json"]["payment_source"]["paypal"]["experience_context"]
    assert setup_ctx["return_url"] == "http://localhost:5173/payment/vault-success"
    assert setup_ctx["cancel_url"] == "http://localhost:5173/payment/vault-cancel"


def test_paypal_redirect_urls_use_app_base_url_and_strip_trailing_slash(monkeypatch):
    captured = []
    monkeypatch.setattr(config, "APP_BASE_URL", "https://waypoint-demo.onrender.com/")
    monkeypatch.setattr(paypal_client, "_get_token", lambda: "tok-test")
    monkeypatch.setattr(paypal_client.requests, "post", _mock_post(captured))

    paypal_client.create_order(1500, "Order test")
    paypal_client.create_vault_order(1500, "Vault order test")
    paypal_client.create_setup_token()

    assert len(captured) == 3
    for call in captured:
        assert "sandbox" in call["url"]

    order_ctx = captured[0]["json"]["payment_source"]["paypal"]["experience_context"]
    assert order_ctx["return_url"] == "https://waypoint-demo.onrender.com/payment/success"
    assert order_ctx["cancel_url"] == "https://waypoint-demo.onrender.com/payment/cancel"

    vault_ctx = captured[1]["json"]["payment_source"]["paypal"]["experience_context"]
    assert vault_ctx["return_url"] == "https://waypoint-demo.onrender.com/payment/success"
    assert vault_ctx["cancel_url"] == "https://waypoint-demo.onrender.com/payment/cancel"

    setup_ctx = captured[2]["json"]["payment_source"]["paypal"]["experience_context"]
    assert setup_ctx["return_url"] == "https://waypoint-demo.onrender.com/payment/vault-success"
    assert setup_ctx["cancel_url"] == "https://waypoint-demo.onrender.com/payment/vault-cancel"
