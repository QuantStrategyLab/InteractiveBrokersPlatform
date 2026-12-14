"""PAPER/LIVE isolation compares storage-normalised resources, not raw strings."""

from dataclasses import replace
from unittest.mock import Mock

import pytest
from quant_platform_kit.cloud.gcs_pilot_cap_state_store import GcsPilotCapStateStore

from interactive_brokers_platform.application.v2_pilot_rehearsal import PilotRehearsalRuntime
from tests.pilot_rehearsal_support import APPROVAL, CONFIG, LIVE, PAPER, FakeIB

_LIVE_MARKER = "gs://example-live-bucket/markers"


def _live(**overrides: str):
    return replace(LIVE, execution_marker=_LIVE_MARKER, **overrides)


def _paper(marker: str):
    return replace(PAPER, execution_marker=marker)


def test_distinct_resources_are_isolated():
    assert _paper("gs://example-paper-bucket/markers").isolated_from(_live())


@pytest.mark.parametrize("marker", [
    _LIVE_MARKER,
    _LIVE_MARKER + "/",
    _LIVE_MARKER + "///",
    "gs://example-live-bucket//markers",
    "gs://example-live-bucket/markers//",
    "GS://Example-Live-Bucket/Markers",
    "gs://example-live-bucket/markers/paper",
    "gs://example-live-bucket",
    "gs://example-live-bucket/",
])
def test_overlapping_marker_after_normalisation_is_rejected(marker):
    assert not _paper(marker).isolated_from(_live())


@pytest.mark.parametrize("field", ["capital_state", "stop_object"])
def test_trailing_slash_variant_in_any_uri_field_is_rejected(field):
    live = replace(LIVE, **{field: "gs://example-live-bucket/" + field})
    paper = replace(PAPER, **{field: "gs://example-live-bucket/" + field + "/"})
    assert not paper.isolated_from(live)


def test_sibling_prefix_is_not_containment():
    assert _paper("gs://example-live-bucket/markers-paper").isolated_from(_live())


def test_paper_resources_colliding_after_normalisation_are_rejected():
    paper = replace(PAPER, execution_marker="gs://example-paper-bucket/x", capital_state="gs://example-paper-bucket/x/")
    assert not paper.isolated_from(_live())


def _runtime(approved, observed, live=None):
    identity = replace(FakeIB().identity, namespace=observed)
    return PilotRehearsalRuntime(
        CONFIG, replace(APPROVAL, namespace=approved), live or _live(),
        Mock(read_identity=Mock(return_value=identity)),
    )


def test_storage_equivalent_markers_compare_equal_but_object_case_is_kept():
    assert _paper("gs://example-paper-bucket/markers/") == _paper("gs://example-paper-bucket/markers")
    assert _paper("gs://example-paper-bucket/Markers") != _paper("gs://example-paper-bucket/markers")


def test_approval_and_observation_with_trailing_slash_variants_bind():
    base = _paper("gs://example-paper-bucket/markers")
    assert _runtime(base, base).paper_errors() == ()
    assert _runtime(_paper("gs://example-paper-bucket/markers/"), base).paper_errors() == ()
    assert _runtime(base, _paper("gs://example-paper-bucket/markers/")).paper_errors() == ()


def test_observed_different_marker_still_fails_binding():
    base = _paper("gs://example-paper-bucket/markers")
    assert _runtime(base, _paper("gs://example-paper-bucket/other")).paper_errors() == ("PILOT_PAPER_REQUIRED",)


def test_live_marker_differing_by_trailing_slash_is_still_rejected():
    base = _paper("gs://example-live-bucket/markers/")
    assert _runtime(base, base).paper_errors() == ("PILOT_APPROVAL_INVALID",)


@pytest.mark.parametrize("field", ["capital_state", "stop_object"])
def test_non_marker_uri_fields_keep_exact_identity(field):
    exact = replace(PAPER, **{field: "gs://example-paper-bucket/obj"})
    assert replace(PAPER, **{field: "gs://example-paper-bucket/obj/"}) != exact
    assert getattr(replace(PAPER, **{field: "gs://example-paper-bucket/obj/"}), field) == "gs://example-paper-bucket/obj/"


@pytest.mark.parametrize("field", ["capital_state", "stop_object"])
def test_paper_observed_cap_or_stop_trailing_slash_is_not_bound(field):
    base = replace(_paper("gs://example-paper-bucket/markers"), **{field: "gs://example-paper-bucket/obj"})
    variant = replace(base, **{field: "gs://example-paper-bucket/obj/"})
    assert _runtime(base, variant).paper_errors() == ("PILOT_PAPER_REQUIRED",)
    assert _runtime(variant, base).paper_errors() == ("PILOT_PAPER_REQUIRED",)


@pytest.mark.parametrize("uri", ["gs://example-synthetic/cap/", "gs://example-synthetic//cap"])
def test_cap_store_contract_still_rejects_noncanonical_capital_state(uri):
    namespace = replace(PAPER, capital_state=uri)
    assert namespace.capital_state == uri
    with pytest.raises(ValueError):
        GcsPilotCapStateStore(namespace.capital_state)
