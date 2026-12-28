"""Count SDK HTTP requests against offline objects throughout the eight-ETF pilot."""

from collections import Counter
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
import json
from urllib.parse import parse_qs, unquote, urlsplit

from google.auth.credentials import AnonymousCredentials
from google.cloud import storage
from google.cloud.storage import Client
import pytest
from quant_platform_kit.common.pilot_reservations import PilotReservationGuard
from requests import ConnectionError, Request, Response
from urllib3 import HTTPResponse

from interactive_brokers_platform.application import v2_pilot_status as status
from interactive_brokers_platform.application.v2_pilot_run_lease import PilotStore
from interactive_brokers_platform.application.v2_pilot_storage import PilotMarkers, storage_client, storage_scope
from interactive_brokers_platform.application.v2_pilot_wiring import PilotWiring
from tests.pilot_live_support import Harness, PilotRuntime
from tests.test_v2_pilot_month_start import PRICES, _fill, _month, _run
from tests.test_v2_pilot_requote import _tick, _working
from tests.test_v2_pilot_status import PERMIT, _text, _wiring


class _Storage:
    """Fake Client factory with the real SDK's one-page JSON and multipart wire formats."""

    is_mtls = False

    def __init__(self):
        self.projects = []
        self.objects = {}
        self.versions = Counter()
        self.requests = []
        self.delay = lambda: None

    def client(self, project=None):
        self.projects.append(project)
        return Client(project=project or "synthetic", credentials=AnonymousCredentials(), _http=self)

    def put(self, uri, data):
        self.objects[uri] = data
        self.versions[uri] += 1

    def request(self, method, url, data=None, **kwargs):
        parts = urlsplit(url)
        bucket, _, name = unquote(parts.path.split("/b/")[1]).partition("/o")
        root = f"gs://{bucket}/"
        query = parse_qs(parts.query)
        payload = None
        if method == "POST":
            boundary = data.split(b"\r\n", 1)[0]
            _, metadata, payload, _ = data.split(boundary)
            name = json.loads(metadata.split(b"\r\n\r\n", 1)[1])["name"]
            payload = payload.split(b"\r\n\r\n", 1)[1].removesuffix(b"\r\n")
            action = "upload"
        elif not name:
            name = query["prefix"][0]
            action = "list"
        else:
            name = name.removeprefix("/")
            action = "download" if query.get("alt") == ["media"] else "metadata"
        uri = root + name
        self.requests.append((uri, action))
        self.delay()
        response = Response()
        response.request = Request(method, url).prepare()
        response.status_code, content = self._reply(uri, name, query, action, payload)
        body = content if isinstance(content, bytes) else json.dumps(content).encode()
        response.raw = HTTPResponse(body=BytesIO(body), preload_content=False)
        response.headers["Content-Type"] = "application/json"
        response.headers["x-goog-generation"] = str(self.versions[uri])
        return response

    def _reply(self, uri, name, query, action, payload):
        if action == "list":
            return 200, {"items": [{"name": name + k[len(uri):]} for k in self.objects if k.startswith(uri)]}
        if action == "upload":
            if int(query["ifGenerationMatch"][0]) != self.versions[uri]:
                return 412, {}
            self.put(uri, payload)
        if uri not in self.objects:
            return 404, {}
        if action == "download":
            if "ifGenerationMatch" in query:
                assert int(query["ifGenerationMatch"][0]) == self.versions[uri]
            return 200, self.objects[uri]
        return 200, {"name": name, "generation": str(self.versions[uri])}


def test_project_scopes_and_nested_entry(monkeypatch):
    backend = _Storage()
    monkeypatch.setattr(storage, "Client", backend.client)
    markers = PilotMarkers(local_dir=None, project_id="explicit")
    with storage_scope():
        default = storage_client()
        with storage_scope():
            assert markers._object_store().client is storage_client("explicit")
            assert storage_client() is default
    with storage_scope():
        assert storage_client() is not default
    assert backend.projects == [None, "explicit", None]


@pytest.mark.parametrize("state", [False, True], ids=["authority", "state"])
def test_one_media_response_binds_text_and_version_even_during_overwrite(monkeypatch, state):
    backend = _Storage()
    monkeypatch.setattr(storage, "Client", backend.client)
    uri = "gs://example-bucket/record"
    objects = PilotMarkers(local_dir=None)._object_store()
    store = PilotStore(uri)
    read = store.load if state else lambda: objects.read_text_versioned(uri)
    write = store.compare_and_set if state else lambda text, version: objects.write_text_if_version(uri, text, version)
    if state:
        assert read() == (None, 0)
    else:
        with pytest.raises(FileNotFoundError) as error:
            read()
        assert error.value.args == (uri,)
    backend.put(uri, b"first")
    request = backend.request

    def overwrite(*args, **kwargs):
        response = request(*args, **kwargs)
        # The reply is already on the wire when another writer replaces the object.
        backend.put(uri, b"second")
        return response

    with monkeypatch.context() as patch:
        patch.setattr(backend, "request", overwrite)
        first, version = read()
    assert (first, version) == ("first", 1 if state else "1")
    second, current = read()
    assert (second, current) == ("second", 2 if state else "2")
    assert backend.requests == [(uri, "download")] * 3
    assert not write("stale", version)
    assert write("third", current)
    assert read() == ("third", 3 if state else "3")


@pytest.mark.parametrize("generation", [None, "0", "-1"])
def test_media_read_requires_positive_response_generation(monkeypatch, generation):
    backend = _Storage()
    uri = "gs://example-bucket/record"
    backend.put(uri, b"record")
    request = backend.request

    def invalid(*args, **kwargs):
        response = request(*args, **kwargs)
        if generation is None:
            del response.headers["x-goog-generation"]
        else:
            response.headers["x-goog-generation"] = generation
        return response

    monkeypatch.setattr(backend, "request", invalid)
    monkeypatch.setattr(storage, "Client", backend.client)
    with pytest.raises(ValueError):
        PilotStore(uri).load()
    with pytest.raises(ValueError):
        PilotMarkers(local_dir=None)._object_store().read_text_versioned(uri)
    assert backend.requests == [(uri, "download")] * 2


def test_versioned_reads_propagate_storage_failure(monkeypatch):
    backend = _Storage()
    monkeypatch.setattr(storage, "Client", backend.client)
    uri = "gs://example-bucket/record"

    def unavailable():
        raise RuntimeError("unavailable")

    backend.delay = unavailable
    with pytest.raises(RuntimeError, match="unavailable"):
        PilotStore(uri).load()
    with pytest.raises(RuntimeError, match="unavailable"):
        PilotMarkers(local_dir=None)._object_store().read_text_versioned(uri)


def _pilot(monkeypatch, paper, backend):
    monkeypatch.setattr(storage, "Client", backend.client)
    monkeypatch.setattr(Harness, "_mock_storage", lambda *_: None)
    monkeypatch.setattr(status, "_STOPS", {})
    monkeypatch.setattr(status, "_SOURCES", {})
    p = _month(monkeypatch, paper, PRICES | dict(SPYM=79.59, QNDX=22.70))
    d = _wiring(p, MAX_OBSERVATION_GAP_SECONDS="420").deployment
    wiring = PilotWiring(d)
    for name, text in p.docs.items():
        backend.put(d.approval_prefix + name, text.encode())
    if paper:
        backend.put(PERMIT, _text().encode())
    else:
        backend.put(d.namespace.stop_object, _text().replace("paper", "live").encode())
    p.runtime = replace(p.runtime, read_document=wiring.read_document, read_halt=wiring.read_halt,
                        fuse=status.fuse_source(wiring, p.runtime.approved().limits, p.ib.now.date()),
                        paper_permit=status.paper_permit_reader(d, p.runtime.now) if paper else None,
                        live_permit=status.permit_reader(d, p.runtime.now) if not paper else None)
    return p, d


def _measure(monkeypatch, p, backend, milliseconds):
    captures, bounds, writes = [], [], []
    opened, bound = PilotRuntime.open_quotes, PilotReservationGuard.require_bound
    place, control = p.ib.placeOrder, p.open

    def delay():
        p.ib.now += timedelta(milliseconds=milliseconds)

    def capture(*args):
        # All eight books arrive on the next whole-second tick, then stay frozen.
        tick = p.ib.now.replace(microsecond=0) + timedelta(seconds=1)
        p.ib.now = tick
        p.quote = replace(p.quote, event_time=tick)
        result = opened(*args)
        captures.append(len(backend.requests))
        return result

    def require(*args, **kwargs):
        result = bound(*args, **kwargs)
        bounds.append(len(backend.requests))
        return result

    def send(*args):
        writes.append((len(backend.requests), p.ib.now - p.quote.event_time))
        return place(*args)

    def read_control(*args, **kwargs):
        backend.requests.append(("control", "get"))
        delay()
        return control(*args, **kwargs)

    backend.delay = delay
    # IB server time is integer seconds. The market guard adds its one-second upper bound.
    monkeypatch.setattr(p.ib, "reqCurrentTime", lambda: p.ib.now.replace(microsecond=0))
    monkeypatch.setattr(PilotRuntime, "open_quotes", capture)
    monkeypatch.setattr(PilotReservationGuard, "require_bound", require)
    monkeypatch.setattr(p.ib, "placeOrder", send)
    monkeypatch.setattr(p, "open", read_control)
    return captures, bounds, writes


def _advance(p, deployment, backend, seconds):
    _tick(p, seconds)
    backend.put(deployment.halt_marker_uri, json.dumps(p.halt).encode())
    backend.put(deployment.fuse_uri, json.dumps(p.fuse).encode())


@pytest.mark.parametrize("paper", [True, False])
@pytest.mark.parametrize("marker", ["account", "symbol", "child"])
def test_lost_create_ack_reads_back_exact_opportunity_once(monkeypatch, paper, marker):
    backend = _Storage()
    p, d = _pilot(monkeypatch, paper, backend)
    _advance(p, d, backend, 0)
    if marker == "child":
        assert _run(p).evidence.smoke
        _fill(p)
        _advance(p, d, backend, 300)
    suffix = dict(account=f"/smoke/{p.risk.session.account_root}.json", symbol="/gldm/smoke.json", child="/gldm/1.json")
    reply = backend._reply
    lost_acks = []

    def lost(uri, name, query, action, payload):
        response = reply(uri, name, query, action, payload)
        if action == "upload" and uri.endswith(suffix[marker]) and not lost_acks:
            assert response[0] == 200
            lost_acks.append(uri)
            assert json.loads(payload)["metadata"]["intent_id"]
            raise ConnectionError("lost create acknowledgement")
        return response

    monkeypatch.setattr(backend, "_reply", lost)
    result = _run(p)
    [key] = lost_acks
    assert backend.requests.count((key, "upload")) == 2
    assert backend.versions[key] == 1 and backend.requests.count((key, "download")) == 1
    assert result.status == "completed" and result.evidence.submitted == 1
    assert result.evidence.smoke == (marker != "child")
    assert len(p.ib.writes) == len(p.risk.session.read_state()["attempts"]) == 1 + int(marker == "child")
    [pending] = p.risk.read_state().pending
    assert pending.attempt_id == p.ib.writes[-1][1].orderRef


@pytest.mark.parametrize("paper", [True, False], ids=["paper", "live"])
@pytest.mark.parametrize("milliseconds", [30, 45, 60])
def test_storage_http_budget(monkeypatch, paper, milliseconds):
    backend = _Storage()
    p, d = _pilot(monkeypatch, paper, backend)
    captures, bounds, writes = _measure(monkeypatch, p, backend, milliseconds)
    totals = []
    for step in range(8):
        _advance(p, d, backend, 240 if step else 0)
        for log in (captures, bounds, writes, backend.requests, backend.projects):
            log.clear()
        receipt = _run(p)
        assert receipt.status == "completed" and receipt.evidence.submitted == 1, receipt.reasons
        assert receipt.evidence.smoke == (step == 0)
        assert backend.projects == [None]
        _, start = captures
        first, second = bounds
        [(end, age)] = writes
        assert start < first < second < end
        assert age == timedelta(milliseconds=milliseconds * (end - start)) <= timedelta(seconds=10)
        ages = receipt.evidence.decision.final.quote_age_seconds
        assert len(ages) == 8 and all(c.result == "passed" and Decimal(c.value) <= 10 for c in ages.values())
        assert backend.requests[end - 1] == (d.namespace.stop_object, "download")
        if not paper:
            assert backend.requests[end - 3:end - 1] == [("control", "get"), (d.namespace.stop_object, "metadata")]
        assert any("/smoke/" in uri and action == "metadata" for uri, action in backend.requests[:start])
        assert not any("/smoke/" in uri and action != "upload" for uri, action in backend.requests[start:end])
        for stop, writer, lease in ((first, 29, 21), (end, 37, 27)):
            reads = [uri for uri, action in backend.requests[start:stop] if action == "download"]
            assert sum("/account_writer_ownership/" in uri for uri in reads) == writer
            assert reads.count(p.runtime.lease_state) == lease
        totals.append(len(backend.requests))
        extra = 0 if paper else 2  # Generation-pinned metadata and media reads for the LIVE permit.
        assert (first - start, end - start) == ((92, 125 + extra) if step == 0 else (93, 126 + extra))
        print(d.mode, milliseconds, step, totals[-1], first - start, end - start, age)
        _fill(p)
    assert totals[-1] > totals[1] > totals[0]
