"""Stage A pilot modules may only build the strict reservation-chain port."""

import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1] / "src" / "interactive_brokers_platform"
_GUARD = "V2PreSubmitGuardedExecutionPort"
_LEGACY_NAMES = {
    "PilotCapGuardedExecutionPort",
    "PilotLiveGuardWiring",
    "build_pilot_cap_state_store",
    "build_v2_guarded_execution_port",
}
_DYNAMIC_IMPORTS = {"import_module", "__import__", "importlib"}
_PILOT_WIRING_POSITION = 5  # zero-based index of ``pilot_wiring`` in the guard constructor


def _stage_a_modules() -> list[Path]:
    paths = sorted((_ROOT / "application").glob("v2_pilot_*.py"))
    return [*paths, *sorted((_ROOT / "entrypoints").glob("v2_pilot_*.py"))]


def _tree(path: Path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8"))


def _aliases(tree: ast.AST, original: str) -> set[str]:
    names = {original}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(a.asname or a.name for a in node.names if a.name == original)
    return names


def _call_name(node: ast.Call) -> str:
    func = node.func
    return func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")


def _identifiers(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.Attribute):
        return {node.attr}
    if isinstance(node, ast.alias):
        return {node.name.split(".")[-1]}
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {name for name in _LEGACY_NAMES | _DYNAMIC_IMPORTS if name in node.value}
    return set()


def test_stage_a_modules_are_discovered():
    names = {path.name for path in _stage_a_modules()}
    assert {"v2_pilot_live_factory.py", "v2_pilot_rehearsal.py", "v2_pilot_live.py"} <= names


def test_stage_a_modules_never_reference_legacy_or_dynamic_imports():
    banned = _LEGACY_NAMES | _DYNAMIC_IMPORTS
    for path in _stage_a_modules():
        for node in ast.walk(_tree(path)):
            assert not _identifiers(node) & banned, f"{path.name}: {_identifiers(node) & banned}"


def test_stage_a_guard_construction_binds_strict_wiring_by_keyword():
    built = 0
    for path in _stage_a_modules():
        tree = _tree(path)
        guard_names, wiring_names = _aliases(tree, _GUARD), _aliases(tree, "StrictPilotWiring")
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and _call_name(node) in guard_names):
                continue
            keywords = {kw.arg: kw.value for kw in node.keywords}
            strict = keywords.get("strict_pilot")
            assert isinstance(strict, ast.Call) and _call_name(strict) in wiring_names, path.name
            assert "pilot_wiring" not in keywords and None not in keywords, path.name
            assert len(node.args) <= _PILOT_WIRING_POSITION, path.name
            assert not any(isinstance(arg, ast.Starred) for arg in node.args), path.name
            built += 1
    assert built == 1


def test_stage_a_guard_class_is_only_used_as_a_direct_call_or_import():
    for path in _stage_a_modules():
        tree = _tree(path)
        guard_names = _aliases(tree, _GUARD)
        direct = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in guard_names:
                assert id(node) in direct, f"{path.name}:{node.lineno}"
            if isinstance(node, ast.Attribute) and node.attr == _GUARD:
                assert id(node) in direct, f"{path.name}:{node.lineno}"
            if isinstance(node, ast.Call) and _call_name(node) == "getattr":
                assert not any(_GUARD in ast.dump(arg) for arg in node.args), path.name


def test_guard_is_only_built_in_the_pilot_factory_or_paper_service():
    allowed = {"v2_pilot_live_factory.py", "v2_pre_submit_guard.py", "v2_paper_service.py"}
    for path in sorted(_ROOT.rglob("*.py")):
        tree = _tree(path)
        if path.name not in allowed:
            assert not any(
                isinstance(node, ast.Call) and _call_name(node) == _GUARD for node in ast.walk(tree)
            ), path.name
        imported = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
        if path.name not in {"v2_pre_submit_guard.py", "v2_pre_submit_pilot_wiring.py", "v2_paper_service.py"}:
            assert "PilotCapGuardedExecutionPort" not in imported, path.name
