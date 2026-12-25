"""The relay carries TLS bytes only. Real sockets and certificates, no outside network."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import socket
import ssl
import subprocess
from threading import Thread

import pytest

from interactive_brokers_platform.application import ibkr_flex_source as flex
from interactive_brokers_platform.application import v2_pilot_flex_route as route
from interactive_brokers_platform.application.v2_pilot_flex import flex_readers
from interactive_brokers_platform.application.v2_pilot_wiring_config import PilotWiringError
from tests.test_ibkr_flex_source import SEND
from tests.test_v2_pilot_config import ACCOUNT
from tests.test_v2_pilot_facts import report
from tests.test_v2_pilot_flex import SECRETS


def _certificate(tmp_path, name):
    key, cert = tmp_path / "key.pem", tmp_path / "cert.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", f"/CN={name}",
                    "-addext", f"subjectAltName=DNS:{name}", "-keyout", key, "-out", cert],
                   check=True, capture_output=True)
    return key, cert


def _pump(source, target, seen):
    try:
        while data := source.recv(65536):
            seen.append(data)
            target.sendall(data)
    except OSError:
        pass
    finally:
        for sock in (source, target):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


@pytest.fixture
def ibkr(tmp_path, monkeypatch, request):
    """A fake IBKR with a certificate, behind a plain TCP relay."""
    hosts, seen = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hosts.append(self.headers["Host"])
            body = SEND if "/SendRequest?" in self.path else report().content
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    key, cert = _certificate(tmp_path, getattr(request, "param", route.FLEX_HOST))
    server = HTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    # A failed client handshake is one of the cases below.
    monkeypatch.setattr(server, "handle_error", lambda *_args: None)
    Thread(target=server.serve_forever, daemon=True).start()
    relay = socket.create_server(("127.0.0.1", 0))

    def accept():
        while True:
            try:
                client, _ = relay.accept()
            except OSError:
                return
            upstream = socket.create_connection(server.server_address)
            Thread(target=_pump, args=(client, upstream, seen), daemon=True).start()
            Thread(target=_pump, args=(upstream, client, seen), daemon=True).start()

    Thread(target=accept, daemon=True).start()
    monkeypatch.setattr("requests.sessions.DEFAULT_CA_BUNDLE_PATH", str(cert), raising=False)
    monkeypatch.setattr("requests.adapters.DEFAULT_CA_BUNDLE_PATH", str(cert))
    yield f"127.0.0.1:{relay.getsockname()[1]}", hosts, seen
    relay.close()
    server.shutdown()
    server.server_close()


def test_activity_through_the_relay_stays_encrypted(ibkr):
    relay, hosts, seen = ibkr
    activity, _ = flex_readers(ACCOUNT, SECRETS | {route.ENDPOINT: relay})
    assert activity().content == report().content
    assert hosts == [route.FLEX_HOST] * 2
    carried = b"".join(seen)
    assert carried and SECRETS["IBKR_FLEX_TOKEN"].encode() not in carried and ACCOUNT.encode() not in carried


@pytest.mark.parametrize("ibkr", ["other.example"], indirect=True)
def test_a_certificate_for_another_host_is_refused(ibkr):
    relay, hosts, _ = ibkr
    with pytest.raises(flex.FlexSourceError) as caught:
        flex_readers(ACCOUNT, SECRETS | {route.ENDPOINT: relay})[0]()
    assert caught.value.safe_diagnostic["source_failure_kind"] == "transport" and not hosts


@pytest.mark.parametrize("relay", ["", " ", "10.0.0.1", "10.0.0.1:0", "10.0.0.1:70000", "10.0.0.1:8443 ", ".".join("8888") + ":8443",
                                   "host.example:8443", "https://10.0.0.1:8443", "10.0.0.999:8443"])
def test_a_malformed_or_public_relay_is_refused(relay):
    with pytest.raises(PilotWiringError) as caught:
        flex_readers(ACCOUNT, SECRETS | {route.ENDPOINT: relay})
    assert caught.value.field == route.ENDPOINT


def test_without_the_setting_the_connection_stays_direct():
    assert route.flex_session({}) is None
