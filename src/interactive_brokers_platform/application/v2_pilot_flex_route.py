"""Reach IBKR Flex through a TCP relay on the Gateway host.

IBKR answers HTTP 403 to the Cloud Run address range. The relay forwards bytes
to one fixed destination. TLS still ends at IBKR and its certificate is checked
against the real host name, so the relay never sees the token or a report.
"""

from __future__ import annotations

from collections.abc import Mapping
import ipaddress
import re
from typing import Any

import requests
from requests.adapters import HTTPAdapter

from .v2_pilot_wiring_config import PilotWiringError

ENDPOINT = "IBKR_FLEX_TLS_RELAY"
FLEX_HOST = "ndcdyn.interactivebrokers.com"


class _RelayAdapter(HTTPAdapter):
    def __init__(self, host: str, port: int):
        self._relay = host, port
        super().__init__(max_retries=0)

    def get_connection_with_tls_context(self, request: Any, verify: Any, proxies: Any = None, cert: Any = None) -> Any:
        host, port = self._relay
        _, tls = self.build_connection_pool_key_attributes(request, verify, cert)
        tls.update(server_hostname=FLEX_HOST, assert_hostname=FLEX_HOST)
        return self.poolmanager.connection_from_host(host, port, "https", pool_kwargs=tls)

    def add_headers(self, request: Any, **_kwargs: Any) -> None:
        request.headers.update({"Host": FLEX_HOST, "Connection": "close"})


def flex_session(env: Mapping[str, str]) -> requests.Session | None:
    """Without the setting, keep the direct connection. A malformed setting is refused."""
    relay = env.get(ENDPOINT)
    if relay is None:
        return None
    match = re.fullmatch(r"([0-9.]+):([1-9][0-9]{0,4})", relay)
    try:
        if match is None or not ipaddress.IPv4Address(match[1]).is_private or int(match[2]) > 65535:
            raise ValueError
    except ValueError:
        raise PilotWiringError("flex_configuration_invalid", ENDPOINT) from None
    session = requests.Session()
    session.trust_env = False
    session.mount(f"https://{FLEX_HOST}/", _RelayAdapter(match[1], int(match[2])))
    return session
