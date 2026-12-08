"""Unit tests for fail-closed Console runtime control-plane client."""

from __future__ import annotations

import json
import unittest
import urllib.error

from interactive_brokers_platform.application.runtime_control_client import (
    CONTROL_ENDPOINT_ENV,
    CONTROL_TOKEN_ENV,
    EXPECTED_SCHEMA,
    fetch_runtime_control_config,
)

ENDPOINT = "https://console.example/api/internal/runtime-control-config"
TOKEN = "synthetic_runtime_control_client_token_0001"


class _FakeResp:
    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit: int = -1) -> bytes:
        return self._body


class _FakeOpener:
    def __init__(self, *, status: int = 200, payload: dict | None = None, error: Exception | None = None):
        self.status = status
        self.payload = payload
        self.error = error
        self.requests: list = []

    def open(self, req, timeout=10.0):
        self.requests.append((req, timeout))
        if self.error is not None:
            raise self.error
        body = json.dumps(self.payload).encode("utf-8") if self.payload is not None else b"not-json"
        return _FakeResp(self.status, body)


class RuntimeControlClientTests(unittest.TestCase):
    def test_unconfigured_returns_passthrough(self):
        res = fetch_runtime_control_config(platform="ibkr", account="example-acct", env={})
        self.assertFalse(res.configured)
        self.assertTrue(res.trading_enabled)

    def test_active_live_control_enables_trading(self):
        opener = _FakeOpener(
            payload={
                "ok": True,
                "schema_version": EXPECTED_SCHEMA,
                "control": {
                    "found": True,
                    "observation_role": "active",
                    "execution_mode": "live",
                    "strategy_profile": "core_portfolio",
                    "trading_enabled": True,
                    "risk_tier": "GROWTH_COMPOUNDING",
                    "revision": 5,
                },
            }
        )
        res = fetch_runtime_control_config(
            platform="ibkr",
            account="example-acct",
            env={CONTROL_ENDPOINT_ENV: ENDPOINT, CONTROL_TOKEN_ENV: TOKEN},
            opener=opener,
        )
        self.assertTrue(res.configured)
        self.assertTrue(res.ok)
        self.assertTrue(res.trading_enabled)
        self.assertEqual(res.strategy_profile, "core_portfolio")
        self.assertEqual(res.risk_tier, "GROWTH_COMPOUNDING")
        self.assertEqual(res.revision, 5)
        self.assertEqual(opener.requests[0][0].headers["Authorization"], f"Bearer {TOKEN}")

    def test_paused_and_snapshot_only_disable_trading(self):
        for role, mode, profile in (
            ("paused", "paused", "core_portfolio"),
            ("snapshot_only", "snapshot_only", "snapshot_only"),
        ):
            with self.subTest(role=role):
                opener = _FakeOpener(
                    payload={
                        "ok": True,
                        "schema_version": EXPECTED_SCHEMA,
                        "control": {
                            "found": True,
                            "observation_role": role,
                            "execution_mode": mode,
                            "strategy_profile": profile,
                            "trading_enabled": False,
                            "risk_tier": None,
                            "revision": 6,
                        },
                    }
                )
                res = fetch_runtime_control_config(
                    platform="ibkr",
                    account="example-acct",
                    env={CONTROL_ENDPOINT_ENV: ENDPOINT, CONTROL_TOKEN_ENV: TOKEN},
                    opener=opener,
                )
                self.assertTrue(res.configured)
                self.assertTrue(res.ok)
                self.assertFalse(res.trading_enabled)

    def test_failures_and_missing_token_fail_closed(self):
        missing_tok = fetch_runtime_control_config(
            platform="ibkr",
            account="example-acct",
            env={CONTROL_ENDPOINT_ENV: ENDPOINT},
        )
        self.assertFalse(missing_tok.trading_enabled)
        self.assertEqual(missing_tok.reason, "missing_control_token")

        http_err = fetch_runtime_control_config(
            platform="ibkr",
            account="example-acct",
            env={CONTROL_ENDPOINT_ENV: ENDPOINT, CONTROL_TOKEN_ENV: TOKEN},
            opener=_FakeOpener(error=urllib.error.HTTPError(ENDPOINT, 503, "down", {}, None)),
        )
        self.assertFalse(http_err.trading_enabled)
        self.assertEqual(http_err.reason, "control_http_503")

        net_err = fetch_runtime_control_config(
            platform="ibkr",
            account="example-acct",
            env={CONTROL_ENDPOINT_ENV: ENDPOINT, CONTROL_TOKEN_ENV: TOKEN},
            opener=_FakeOpener(error=OSError("timeout")),
        )
        self.assertFalse(net_err.trading_enabled)
        self.assertEqual(net_err.reason, "control_plane_unreachable")

        bad_json = fetch_runtime_control_config(
            platform="ibkr",
            account="example-acct",
            env={CONTROL_ENDPOINT_ENV: ENDPOINT, CONTROL_TOKEN_ENV: TOKEN},
            opener=_FakeOpener(payload=None),
        )
        self.assertFalse(bad_json.trading_enabled)
        self.assertEqual(bad_json.reason, "invalid_control_json")

        bad_scheme = fetch_runtime_control_config(
            platform="ibkr",
            account="example-acct",
            env={CONTROL_ENDPOINT_ENV: "http://evil.example/control", CONTROL_TOKEN_ENV: TOKEN},
        )
        self.assertFalse(bad_scheme.trading_enabled)
        self.assertEqual(bad_scheme.reason, "invalid_control_endpoint")

        not_found = fetch_runtime_control_config(
            platform="ibkr",
            account="example-acct",
            env={CONTROL_ENDPOINT_ENV: ENDPOINT, CONTROL_TOKEN_ENV: TOKEN},
            opener=_FakeOpener(
                payload={
                    "ok": True,
                    "schema_version": EXPECTED_SCHEMA,
                    "control": {"found": False, "observation_role": "paused", "execution_mode": "paused", "trading_enabled": False},
                }
            ),
        )
        self.assertFalse(not_found.trading_enabled)
        self.assertEqual(not_found.reason, "account_not_found_in_control_plane")

        paper_mode = fetch_runtime_control_config(
            platform="ibkr",
            account="example-acct",
            env={CONTROL_ENDPOINT_ENV: ENDPOINT, CONTROL_TOKEN_ENV: TOKEN},
            opener=_FakeOpener(
                payload={
                    "ok": True,
                    "schema_version": EXPECTED_SCHEMA,
                    "control": {
                        "found": True,
                        "observation_role": "active",
                        "execution_mode": "paper",
                        "strategy_profile": "core_portfolio",
                        "trading_enabled": True,
                    },
                }
            ),
        )
        self.assertFalse(paper_mode.trading_enabled)

        upper_snapshot = fetch_runtime_control_config(
            platform="ibkr",
            account="example-acct",
            env={CONTROL_ENDPOINT_ENV: ENDPOINT, CONTROL_TOKEN_ENV: TOKEN},
            opener=_FakeOpener(
                payload={
                    "ok": True,
                    "schema_version": EXPECTED_SCHEMA,
                    "control": {
                        "found": True,
                        "observation_role": "active",
                        "execution_mode": "live",
                        "strategy_profile": "SNAPSHOT_ONLY",
                        "trading_enabled": True,
                    },
                }
            ),
        )
        self.assertFalse(upper_snapshot.trading_enabled)

    def test_no_redirect_handler_refuses_redirects(self):
        import urllib.request
        from interactive_brokers_platform.application.runtime_control_client import _NoRedirect

        handler = _NoRedirect()
        req = urllib.request.Request(ENDPOINT)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")
        self.assertEqual(ctx.exception.code, 302)


if __name__ == "__main__":
    unittest.main()
