"""Operations job for an explicitly renewable, expiring V2 paper halt marker."""

from datetime import datetime, timezone
import json
import os

from quant_platform_kit.risk.central_halt import evaluate_central_halt

from interactive_brokers_platform.application.v2_paper_state_store import parse_gcs_uri


def heartbeat(blob, now):
    blob.reload()
    generation = blob.generation
    raw = blob.download_as_bytes(if_generation_match=generation)
    if evaluate_central_halt(raw, now=now).halted:
        raise ValueError("halted or invalid marker")
    marker = json.loads(raw)
    if marker.get("actor") != "owner-v2-paper-schedule" or not marker.get("expires_at"):
        raise ValueError("no expiring paper authorization")
    marker["updated_at"] = now.isoformat()
    blob.upload_from_string(json.dumps(marker), if_generation_match=generation, content_type="application/json")


if __name__ == "__main__":
    from google.cloud import storage

    try:
        bucket, name = parse_gcs_uri(os.environ["IBKR_V2_PAPER_HALT_MARKER_GCS_URI"])
        heartbeat(storage.Client().bucket(bucket).blob(name), datetime.now(timezone.utc))
    except Exception as exc:
        raise SystemExit(f"Paper marker heartbeat failed ({type(exc).__name__})") from None
