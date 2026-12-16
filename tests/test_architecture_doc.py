"""docs/architecture.html draws the graph from a JSON spec; these tests keep it true to the code.

The diagram is how the owner follows the architecture and reviews design choices, so its spec
must not drift: the nodes and named routes are the graph's, every state field and setting is
listed, each node's reads match the code and its writes cover what the code returns, and every
file it names exists. The drawing itself is for reading at a glance (the owner, 2026-12-16): a node
marked ``hidden`` isn't drawn, nor its routes, and a shortcut is drawn across it. A shortcut must
stand for real routes.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import re
from pathlib import Path

import pytest

from t2pbi.graph import build_graph
from t2pbi.graph.state import MigrationContext, MigrationState

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "architecture.html"
NODES_PY = ROOT / "src" / "t2pbi" / "graph" / "nodes.py"


@pytest.fixture(scope="module")
def spec() -> dict:
    html = DOC.read_text(encoding="utf-8")
    found = re.search(r'<script type="application/json" id="graph-spec">(.*?)</script>', html, re.DOTALL)
    assert found, "docs/architecture.html has no graph-spec block"
    return json.loads(found.group(1))


def test_the_diagram_has_the_graphs_nodes_and_routes(spec):
    graph = build_graph().get_graph()
    assert {n["id"] for n in spec["nodes"]} == set(graph.nodes)
    drawn = {(e["from"], e["to"], e.get("route")) for e in spec["edges"]}
    real = {(e.source, e.target, e.data if e.conditional else None) for e in graph.edges}
    assert drawn == real, f"missing from the diagram: {real - drawn}; not in the graph: {drawn - real}"


def test_a_shortcut_stands_for_the_routes_across_a_node_left_out(spec):
    nodes = {n["id"]: n for n in spec["nodes"]}
    routes = {(e["from"], e["to"], e.get("route")) for e in spec["edges"]}
    for cut in spec.get("shortcuts", []):
        via = cut["via"]
        assert nodes[via].get("hidden"), f"{cut}: {via} is drawn"
        assert not nodes[cut["from"]].get("hidden") and not nodes[cut["to"]].get("hidden"), cut
        assert any(a == cut["from"] and b == via and r == cut.get("route") for a, b, r in routes), cut
        assert any(a == via and b == cut["to"] for a, b, _r in routes), cut


def test_every_state_field_and_setting_is_described(spec):
    assert set(spec["state"]) == set(MigrationState.model_fields)
    assert set(spec["context"]) == {f.name for f in dataclasses.fields(MigrationContext)}
    for node in spec["nodes"]:
        assert set(node["reads"]) | set(node["writes"]) <= set(spec["state"]), node["id"]
        assert set(node["context"]) <= set(spec["context"]), node["id"]
        assert {tool for tool, _why in node["tools"]} <= set(spec["tools"]), node["id"]
    for edge in spec["edges"]:
        assert set(edge.get("ctx", [])) <= set(spec["context"]), edge


def _state_use(functions: dict[str, ast.FunctionDef], name: str, seen: frozenset = frozenset()):
    """``state.<field>`` reads (following the module's own helpers) and returned dict keys."""

    reads, writes = set(), set()
    for node in ast.walk(functions[name]):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "state":
            reads.add(node.attr)
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Dict):
            writes |= {k.value for k in node.value.keys if isinstance(k, ast.Constant)}
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in functions
                and node.func.id not in seen | {name}):
            reads |= _state_use(functions, node.func.id, seen | {name})[0]
    return reads, writes


def test_each_nodes_inputs_and_outputs_match_its_code(spec):
    tree = ast.parse(NODES_PY.read_text(encoding="utf-8"))
    functions = {f.name: f for f in tree.body if isinstance(f, ast.FunctionDef)}
    for node in spec["nodes"]:
        if node["id"].startswith("__"):
            continue
        reads, writes = _state_use(functions, node["id"])
        assert set(node["reads"]) == reads, f"{node['id']} reads {sorted(reads)}"
        # A node may also return keys through a spread dict (**desktop), which this can't see.
        assert writes <= set(node["writes"]), f"{node['id']} returns {sorted(writes - set(node['writes']))} too"


def test_every_file_the_diagram_names_exists(spec):
    for node in spec["nodes"]:
        for ref in node["code"]:
            path = ref.split(" ")[0]
            where = ROOT / path if path.startswith("tools/") else ROOT / "src" / "t2pbi" / path
            assert where.exists(), f"{node['id']}: {ref}"
