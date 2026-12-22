"""Share only GCS clients across the synchronous pilot entry and its lease."""

from contextlib import contextmanager
from contextvars import ContextVar
import json
from typing import Any

from quant_platform_kit.cloud.gcp_provider import GcpObjectStore
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import _is_not_found, _positive_generation
from quant_platform_kit.common.execution_state import ExecutionMarkerStore


_CLIENTS: ContextVar[dict[str | None, Any] | None] = ContextVar("pilot_storage_clients", default=None)


@contextmanager
def storage_scope():
    # Direct entries start here too. The scheduler also covers assembly and both receipts.
    if _CLIENTS.get() is not None:
        yield
        return
    token = _CLIENTS.set({})
    try:
        yield
    finally:
        _CLIENTS.reset(token)


def storage_client(project_id: str | None = None, *, factory=None):
    clients = _CLIENTS.get()
    if clients is not None and project_id in clients:
        return clients[project_id]
    if factory is None:
        from google.cloud import storage
        factory = storage.Client
    client = factory(project=project_id) if project_id else factory()
    if clients is not None:
        clients[project_id] = client
    return client


def download_versioned(blob) -> tuple[str | None, int]:
    # A fresh, unpinned Blob takes its generation from this media response.
    try:
        text = blob.download_as_text(encoding="utf-8")
    except Exception as exc:
        if _is_not_found(exc):
            return None, 0
        raise
    return text, _positive_generation(blob)


def claim_opportunity(store: ExecutionMarkerStore, key: str, metadata: dict[str, object]) -> bool:
    """Under the account lease, a retry after a lost acknowledgement can see our own claim."""
    if store.claim_marker(key, metadata=metadata):
        return True
    marker = store.read_marker(key)
    # Compare JSON types too. In Python, True and 1 compare equal.
    return marker is not None and json.dumps(marker["metadata"], sort_keys=True) == json.dumps(metadata, sort_keys=True)


class _PilotObjects:
    def __init__(self, objects: GcpObjectStore):
        self.objects = objects

    def __getattr__(self, name):
        return getattr(self.objects, name)

    def read_text_versioned(self, uri: str) -> tuple[str, str]:
        bucket, name = self.objects._parse_uri(uri)
        text, generation = download_versioned(self.objects.client.bucket(bucket).blob(name))
        if text is None:
            raise FileNotFoundError(uri)
        return text, str(generation)


class PilotMarkers(ExecutionMarkerStore):
    def _object_store(self):
        objects = super()._object_store()
        if type(objects) is not GcpObjectStore:
            return objects
        # QPK's GCP adapter has a lazy client slot but no client factory.
        if _CLIENTS.get() is not None and objects._client is None:
            objects._client = storage_client(self.project_id)
        return _PilotObjects(objects)
