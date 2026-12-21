"""Structure: one function releases pilot reservations and one place requests a grant."""

import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "src" / "interactive_brokers_platform" / "application"
RELEASE_CALLS = {"reconcile_submission", "recover", "observe_pilot_risk", "settle_pending"}
GRANT_CALLS = {"reserve", "reserve_order", "submit_order"}


def _visit(node, function, module, found):
    for child in ast.iter_child_nodes(node):
        inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
        if isinstance(child, ast.Call):
            name = child.func.attr if isinstance(child.func, ast.Attribute) else getattr(child.func, "id", None)
            found.append((module, function, name, child))
        _visit(child, inner, module, found)


def _calls():
    """Every call in the pilot modules with its nearest enclosing function."""
    found = []
    for path in sorted(APP.glob("v2_pilot*.py")):
        _visit(ast.parse(path.read_text()), None, path.name, found)
    return found


def _where(names):
    return [(module, function, name) for module, function, name, node in _calls() if name in names
            and (name != "observe_pilot_risk" or any(k.arg == "resolution" for k in node.keywords))]


DAY_RECOVERY = ("v2_pilot_day_roll.py", "_recover_day", "recover")
OWNER_RECOVERY = ("v2_pilot_reauthorization.py", "_recover", "recover")


def test_only_the_settlement_executor_calls_the_qpk_settlement_and_release_apis():
    calls = _where(RELEASE_CALLS)
    for recovery in (DAY_RECOVERY, OWNER_RECOVERY):
        assert calls.count(recovery) == 1
        calls.remove(recovery)
    assert {(m, f) for m, f, _ in calls} == {("v2_pilot_settlement.py", "_run")}


def test_day_recovery_cannot_supply_reservation_release_ids():
    [proof] = [node for m, f, name, node in _calls() if (m, f, name) == (*DAY_RECOVERY[:2], "PilotRecovery")]
    assert len(proof.args) == 3
    assert {k.arg for k in proof.keywords} == {
        "previous_close_nav_usd", "day_opened_on", "day_opened_at", "gap_reconciled",
        "previous_review_version", "previous_stop_sequence", "reviewed_at", "daily_loss_recovery",
    }


def test_owner_recovery_cannot_supply_reservation_release_ids():
    [proof] = [node for m, f, name, node in _calls() if (m, f, name) == (*OWNER_RECOVERY[:2], "PilotRecovery")]
    assert len(proof.args) == 3
    assert {k.arg for k in proof.keywords} == {"max_loss_reapproval", "predecessor_json"}
    [call] = [node for m, f, name, node in _calls() if (m, f, name) == OWNER_RECOVERY]
    assert not call.args and {k.arg for k in call.keywords} == {"facts", "recovery"}
    recovery = next(k.value for k in call.keywords if k.arg == "recovery")
    assert isinstance(recovery, ast.Name) and recovery.id == "proof"


def test_the_executor_is_called_only_from_the_choke_point():
    assert {(m, f) for m, f, _ in _where({"_run"})} == {("v2_pilot_settlement.py", "_settle_cycle")}


def test_only_the_gated_dispatch_site_requests_a_grant():
    # The guard override forwards the sole reservation to QPK before claiming the opportunity.
    forwarded = ("v2_pilot_bound_guard.py", "reserve_order", "reserve_order")
    [delegate] = [node for m, f, name, node in _calls() if (m, f, name) == forwarded]
    assert ast.unparse(delegate) == "super().reserve_order(order, facts=facts)"
    assert _where(GRANT_CALLS) == [forwarded, ("v2_pilot_live_factory.py", "_dispatch", "submit_order")]
    factory = (APP / "v2_pilot_live_factory.py").read_text()
    dispatch = factory[factory.index("    def _dispatch("):factory.index("    def _refused(")]
    assert dispatch.index("_grant_gate(") < dispatch.index(".submit_order(")


def test_every_settlement_call_passes_the_literal_strict_true():
    names = RELEASE_CALLS - {"settle_pending"}
    calls = [node for m, f, name, node in _calls() if (m, f, name) not in (DAY_RECOVERY, OWNER_RECOVERY)
             and name in names and (
        name != "observe_pilot_risk" or any(k.arg == "resolution" for k in node.keywords))]
    assert len(calls) == 3
    for node in calls:
        strict = [k for k in node.keywords if k.arg == "strict"]
        assert len(strict) == 1 and isinstance(strict[0].value, ast.Constant) and strict[0].value.value is True
