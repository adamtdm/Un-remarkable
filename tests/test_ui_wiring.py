"""Static regression tests for web UI DOM wiring so dead buttons never ship again."""

import re
from pathlib import Path

WEB_STATIC = Path(__file__).resolve().parents[1] / "src" / "rmcompanion" / "web" / "static"
INDEX_HTML = WEB_STATIC / "index.html"
APP_JS = WEB_STATIC / "app.js"

# Zero missing DOM IDs allowed in app.js.
KNOWN_LEGACY_MISSING_IDS: set[str] = set()


def _collect_dom_ids() -> tuple[set[str], dict[str, str], str]:
    html = INDEX_HTML.read_text(encoding="utf-8")
    js = APP_JS.read_text(encoding="utf-8")
    html_ids = set(re.findall(r'\bid="([^"]+)"', html))
    js_created_ids = {
        match
        for tup in re.findall(r'\.id\s*=\s*["\']([^"\']+)["\']|\bid="([^"]+)"', js)
        for match in tup
        if match
    }
    el_map = dict(re.findall(r'(\w+):\s*document\.getElementById\("([^"]+)"\)', js))
    return html_ids | js_created_ids, el_map, js


def test_no_dead_click_dispatch_in_app_js():
    """Every `el.<name>.click()` call must target an element that actually exists in index.html."""
    valid_ids, el_map, js = _collect_dom_ids()
    dead_clicks: list[str] = []
    for key in set(re.findall(r"\bel\.(\w+)\.click\(", js)):
        dom_id = el_map.get(key)
        if not dom_id or dom_id not in valid_ids:
            dead_clicks.append(f"el.{key} -> #{dom_id}")
    assert dead_clicks == [], f"Dead .click() targets found in app.js: {dead_clicks}"


def test_no_new_missing_el_ids_in_app_js():
    """Guard against introducing new el.<key> lookups for nonexistent DOM IDs."""
    valid_ids, el_map, _ = _collect_dom_ids()
    unexpected_missing = sorted(
        f"el.{key} -> #{dom_id}"
        for key, dom_id in el_map.items()
        if dom_id not in valid_ids and dom_id not in KNOWN_LEGACY_MISSING_IDS
    )
    assert unexpected_missing == [], f"Missing DOM IDs referenced by app.js: {unexpected_missing}"


def test_folder_and_move_controls_present_in_index_html():
    """Critical folder creation and bulk movement controls must stay wired in index.html."""
    valid_ids, _, _ = _collect_dom_ids()
    required = {
        "menu-new-folder",
        "menu-folder-new-subfolder",
        "menu-folder-move",
        "new-folder-modal",
        "form-new-folder",
        "input-new-folder-name",
        "select-new-folder-parent",
        "move-folder-modal",
        "form-quick-new-folder",
        "btn-select-mode",
        "bulk-action-bar",
        "bulk-select-all",
        "btn-bulk-move",
        "btn-reader-move",
        "tray-btn-new-subfolder",
        "tray-btn-move",
        "tray-btn-select",
        "tray-reader-move",
    }
    missing = sorted(required - valid_ids)
    assert missing == [], f"Required movement/folder UI IDs missing from index.html: {missing}"


def _js_function_body(js: str, signature: str) -> str:
    """Source of a top-level JS function, from its signature to the first closing brace at column 0."""
    start = js.index(signature)
    return js[start:js.index("\n}\n", start) + 2]


def test_page_svg_cache_is_bounded_lru_and_cleared_on_close():
    """Runs the real fetchPageSvg from app.js in node: max 20 entries, LRU eviction, hits skip fetch."""
    import json
    import shutil
    import subprocess

    import pytest

    if not shutil.which("node"):
        pytest.skip("node not installed")
    js = APP_JS.read_text(encoding="utf-8")
    start = js.index("const MAX_PAGE_SVG_CACHE")
    snippet = js[start:js.index("\n}\n", js.index("async function fetchPageSvg", start)) + 2]
    script = snippet + """
let calls = 0;
globalThis.fetch = async (url) => { calls++; return { ok: true, text: async () => `svg:${url}` }; };
(async () => {
  for (let i = 0; i < 20; i++) await fetchPageSvg("doc", i, false);
  await fetchPageSvg("doc", 0, false);           // hit: refreshes page 0
  const callsAfterHit = calls;
  await fetchPageSvg("doc", 20, false);          // evicts the least recently used (page 1)
  console.log(JSON.stringify({ size: pageSvgCache.size, has0: pageSvgCache.has("doc_0_false"),
    has1: pageSvgCache.has("doc_1_false"), callsAfterHit, calls }));
})();
"""
    out = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, timeout=30, check=True)
    res = json.loads(out.stdout)
    assert res == {"size": 20, "has0": True, "has1": False, "callsAfterHit": 20, "calls": 21}

    assert "pageSvgCache.clear()" in _js_function_body(js, "function closeReader(")


def test_audited_frontend_fetches_use_safe_methods_and_live_endpoints():
    js = APP_JS.read_text(encoding="utf-8")
    # SSRF-prone / key-bearing endpoints are POST-only on the server: the UI must POST JSON bodies.
    for endpoint in ("/api/delivery/rss/discover", "/api/settings/vision/models", "/api/settings/vision/test"):
        calls = re.findall(rf'fetch\(\s*[`"\']{re.escape(endpoint)}([^`"\']*)[`"\']\s*(,\s*\{{[^}}]*)?', js)
        assert calls, f"{endpoint} no longer called"
        for query, opts in calls:
            assert not query, f"{endpoint} must not carry parameters in the URL"
            assert 'method: "POST"' in opts, f"{endpoint} must be fetched with POST"

    # Routing override picker lists folders and notebooks from *all* folders, not just the root.
    loader = _js_function_body(js, "async function loadTaskSyncLibraryOptions(")
    assert 'fetch("/api/documents?file_type=notebook&all=true")' in loader
    assert 'fetch("/api/folders")' in loader

    # New Note parent picker is filled from the folder tree and preselects the current folder.
    modal = _js_function_body(js, "async function openNewNotebookModal(")
    assert 'fetch("/api/folders")' in modal and "state.currentFolder" in modal

    # Puzzle toast counts the field the server actually returns.
    assert "data.delivered_files" in js
