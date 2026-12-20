"""CI wrapper: the panel's composed card (no browser, no network), and its two mirrors of server truth.

``dist/js/touch-composed-card.js`` re-checks every tree on the page (catalogue components and props only, the panel's
bounds, phrase-only buttons, same-origin images) and draws it with textContent only. The node harness pins that, the
estate's rules for a late card (same turn only, never wakes or navigates, an undrawable card leaves the text), and runs
its suite against deliberately broken copies of the module, the page and the executor, which must each go red.

Two mirrors would otherwise drift silently, so they are compared here:
* the page's catalogue against ``ui_catalog.CATALOG`` (names, props, enum values, number ranges, required, container);
* the page's bounds against ``panel_compose``'s.
Negative control run for both: a prop removed from the page's ``Stat`` and ``rows: 8`` changed to 9 each turn the
matching test red.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import panel_compose
import ui_catalog

pytestmark = pytest.mark.ci_safe

ROOT = Path(__file__).resolve().parents[2]
DIST = ROOT / "zoe-ui" / "dist"


def _node():
    node = shutil.which("node") or shutil.which("nodejs")
    if not node:
        if os.environ.get("CI"):    # a security harness (markup injection, image origin, panel targeting) must not read green
            pytest.fail("Node.js is not installed on this CI host, so the composed-card security harness cannot run.")
        pytest.skip("Node.js is not installed on this host")
    return node


def _page():
    script = ("const m=require(%s);process.stdout.write(JSON.stringify({catalog:m.catalog,bounds:m.bounds,glyphs:m.glyphs}))"
              % json.dumps(str(DIST / "js" / "touch-composed-card.js")))
    proc = subprocess.run([_node(), "-e", script], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_touch_composed_card_node_harness():
    proc = subprocess.run([_node(), str(DIST / "test_touch_composed_card.js")], capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, f"harness failed:\n{proc.stdout}\n{proc.stderr}"
    assert "checks passed" in proc.stdout and "negative controls went red" in proc.stdout


def _server_prop(spec):
    if "enum" in spec:
        return list(spec["enum"])
    if spec.get("action"):
        return {"t": "action"}
    if spec.get("src"):
        return {"t": "src"}
    out = {"t": spec["type"]}
    if "minimum" in spec:
        out["min"], out["max"] = spec["minimum"], spec["maximum"]
    return out


def test_the_page_catalogue_is_the_server_catalogue():
    page = _page()
    assert list(page["catalog"]) == list(ui_catalog.CATALOG)
    for name, spec in ui_catalog.CATALOG.items():
        mine = page["catalog"][name]
        assert bool(mine.get("c")) == bool(spec.get("container")), name
        assert sorted(mine.get("r") or []) == sorted(spec.get("required") or []), name
        assert mine["p"] == {k: _server_prop(v) for k, v in spec.get("props", {}).items()}, name
    assert page["glyphs"] == ui_catalog._GLYPHS


def test_the_page_bounds_are_the_server_bounds():
    b = _page()["bounds"]
    assert b == {"nodes": panel_compose.MAX_NODES, "depth": panel_compose.MAX_DEPTH, "rows": panel_compose.MAX_ROWS,
                 "options": panel_compose.MAX_OPTIONS, "stats": panel_compose.MAX_STATS,
                 "actions": panel_compose.MAX_ACTIONS, "field": panel_compose.MAX_FIELD_CHARS,
                 "body": panel_compose.MAX_BODY_CHARS, "total": panel_compose.MAX_TOTAL_CHARS,
                 "query": panel_compose.MAX_QUERY_CHARS, "label": 40}
