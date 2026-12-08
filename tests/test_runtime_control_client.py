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

    def test_malformed_ipv6_endpoint_fails_closed(self):
        res = fetch_runtime_control_config(
            platform="ibkr",
            account="example-acct",
            env={CONTROL_ENDPOINT_ENV: "https://[::1", CONTROL_TOKEN_ENV: TOKEN},
        )
        self.assertFalse(res.trading_enabled)
        self.assertEqual(res.reason, "invalid_control_endpoint")

    def test_route_gate_enforces_pause_and_explicit_dry_run_precedence(self):
        from interactive_brokers_platform.application.runtime_control_client import (
            RuntimeControlDecision,
            apply_runtime_control_gate,
        )

        paused = RuntimeControlDecision(True, True, True, "paused", "paused", "core_portfolio", False, None, 3, "control_plane_paused")
        active = RuntimeControlDecision(True, True, True, "active", "live", "core_portfolio", True, "GROWTH_COMPOUNDING", 4, "control_plane_active")
        unconfigured = RuntimeControlDecision(False, True, False, "unconfigured", "unconfigured", None, True, None, None, "control_plane_not_configured")

        # Paused clamps both None and explicit False to dry-run True
        override, decision = apply_runtime_control_gate(None, platform="ibkr", account="example-acct", fetcher=lambda **_kw: paused)
        self.assertIs(override, True)
        self.assertEqual(decision.to_diagnostics()["reason"], "control_plane_paused")

        override, _ = apply_runtime_control_gate(False, platform="ibkr", account="example-acct", fetcher=lambda **_kw: paused)
        self.assertIs(override, True)

        # Explicit dry-run True skips network fetch entirely
        called = []
        override, decision = apply_runtime_control_gate(True, platform="ibkr", account="example-acct", fetcher=lambda **kw: called.append(kw))
        self.assertIs(override, True)
        self.assertIsNone(decision)
        self.assertEqual(called, [])

        # Active and unconfigured preserve None / False
        override, decision = apply_runtime_control_gate(None, platform="ibkr", account="example-acct", fetcher=lambda **_kw: active)
        self.assertIsNone(override)
        self.assertTrue(decision.trading_enabled)

        override, decision = apply_runtime_control_gate(False, platform="ibkr", account="example-acct", fetcher=lambda **_kw: unconfigured)
        self.assertIs(override, False)
        self.assertFalse(decision.configured)


if __name__ == "__main__":
    unittest.main()
