"""Headless-browser verification of the Multi-Internet Boost UI.

Loads the real ``index.html`` with a stubbed pywebview bridge, drives the
Settings page, Downloads row status, the one-time Boost prompt, and the
add-download argument forwarding, then asserts on the rendered DOM and bridge
calls.  Skipped automatically when Chrome/Edge is unavailable.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "ui" / "frontend"
CHROME_CANDIDATES = [
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
]
CHROME = next((p for p in CHROME_CANDIDATES if p.exists()), None)
pytestmark = pytest.mark.skipif(CHROME is None, reason="no Chrome/Edge available")

BOOST_TASK = {
    "id": "boost-task",
    "state": "Downloading",
    "filename": "Boosted.iso",
    "url": "https://cdn.example.com/Boosted.iso",
    "total": 100_000_000,
    "completed": 40_000_000,
    "speed_bps": 5_000_000,
    "eta_seconds": 12,
    "connections": 4,
    "queue_index": 0,
    "queue_position": -1,
    "priority": 5,
    "category": "General",
    "created_at": 1_760_000_000,
    "started_at": 1_760_000_050,
    "finished_at": None,
    "average_speed": 4_500_000,
    "supports_range": True,
    "server": "nginx",
    "content_type": "application/octet-stream",
    "directory": r"C:\Downloads",
    "retry_count": 0,
    "connection_mode": "manual",
    "num_threads": 4,
    "checksum": "",
    "speed_limit_bps": 0,
    "error": "",
    "smart_status": "",
    "boost_status": {
        "active": True,
        "state": "active",
        "combined_speed_bps": 5_000_000,
        "combined_bytes": 40_000_000,
        "connections": [
            {"id": "a", "name": "Ethernet", "speed_bps": 3_000_000, "state": "active"},
            {"id": "b", "name": "Ethernet 2", "speed_bps": 2_000_000, "state": "active"},
        ],
        "failed": [],
    },
}
NORMAL_TASK = {
    **{k: v for k, v in BOOST_TASK.items() if k != "boost_status"},
    "id": "normal-task",
    "filename": "Normal.bin",
    "url": "https://cdn.example.com/Normal.bin",
    "queue_index": 1,
}

STUB = """
<script>
(function () {
  var DOWNLOADS = __DOWNLOADS__;
  var BOOST_INFO = __BOOST_INFO__;
  var SETTINGS = {
    max_concurrent: 3, max_speed_bps: 0, scheduler_enabled: false,
    schedule_days: [], schedule_start_time: "00:00", schedule_stop_time: "00:00",
    language: "en-US", num_threads: 4, connection_mode: "manual",
    download_dir: "C:/Downloads", boost_auto: false, boost_allow_metered: false,
    shutdown_when_done: false, duplicate_policy: "ask"
  };
  var calls = [];
  var addCalls = [];
  window.__calls = calls;
  window.__addCalls = addCalls;
  window.__consoleErrors = [];
  var origErr = console.error;
  console.error = function () {
    window.__consoleErrors.push(Array.from(arguments).join(" "));
    origErr.apply(console, arguments);
  };
  window.onerror = function (msg, src, line, col) {
    window.__consoleErrors.push("onerror: " + msg + " @" + line + ":" + col + " " + src);
  };
  function fn(name, value) {
    return function () {
      calls.push(name);
      return Promise.resolve(typeof value === "function" ? value.apply(null, arguments) : value);
    };
  }
  function addDownload() {
    addCalls.push(Array.prototype.slice.call(arguments));
    return Promise.resolve("tid-new");
  }
  window.pywebview = { api: {
    poll_events: fn("poll_events", []),
    get_downloads: fn("get_downloads", DOWNLOADS),
    get_download: fn("get_download", null),
    get_history: fn("get_history", []),
    get_settings: fn("get_settings", SETTINGS),
    get_theme_config: fn("get_theme_config", {}),
    get_version: fn("get_version", "1.0.0"),
    get_stats: fn("get_stats", {}),
    get_system_stats: fn("get_system_stats", {}),
    get_analytics: fn("get_analytics", {}),
    get_update_settings: fn("get_update_settings", {}),
    get_update_state: fn("get_update_state", {}),
    scheduler_status: fn("scheduler_status", {}),
    live_server_status: fn("live_server_status", { running: false }),
    clipboard_status: fn("clipboard_status", {}),
    queue_plan: fn("queue_plan", []),
    get_queue_status: fn("get_queue_status", { paused: false, scheduler_gate: false, max_concurrent: 3 }),
    get_projects: fn("get_projects", [{ id: "default", name: "Default", is_default: true }]),
    get_project_gates: fn("get_project_gates", {}),
    list_scheduled: fn("list_scheduled", []),
    get_rules: fn("get_rules", []),
    get_boost_availability: fn("get_boost_availability", BOOST_INFO),
    check_duplicate: fn("check_duplicate", null),
    add_download: addDownload,
    update_settings: fn("update_settings", true),
    log_js: fn("log_js", null),
    check_for_updates: fn("check_for_updates", null),
    get_auto_shutdown_status: fn("get_auto_shutdown_status", {
      enabled: false, state: "Disabled", supported: true, pending: false,
      countdown_seconds: 0, seconds_remaining: null, deadline: null, reason: "",
      cancel_reason: "", blocked_reason: "", last_error: "", policy: {}, session: {}
    })
  } };
})();
</script>
"""

DRIVER = """
<script>
(function () {
  var out = { errors: [], consoleErrors: [] };
  window.addEventListener("error", function (e) { out.errors.push(String(e.message)); });
  window.addEventListener("unhandledrejection", function (e) {
    out.errors.push("rejection: " + String(e.reason && e.reason.stack || e.reason));
  });
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function finish() {
    out.consoleErrors = window.__consoleErrors || [];
    document.title = "BR" + "ESULT" + JSON.stringify(out) + "END" + "B";
  }
  async function run() {
    try {
      await sleep(1300);

      App.navigate("settings");
      await sleep(900);
      var panel = document.querySelector(".boost-panel");
      out.settings = {
        hasPanel: !!panel,
        pageText: document.body.innerText,
        text: panel ? panel.innerText : "",
        meteredChips: document.querySelectorAll(".boost-chip.is-metered").length,
        alert: !!document.querySelector(".boost-alert"),
        alertRole: (document.querySelector(".boost-alert") || {}).getAttribute
          ? document.querySelector(".boost-alert").getAttribute("role") : null
      };

      App.navigate("downloads");
      await sleep(600);
      var badges = Array.prototype.slice.call(document.querySelectorAll(".dl-boost")).map(function (e) {
        var txt = e.querySelector(".dl-boost-text");
        var cs = getComputedStyle(txt || e);
        return {
          text: e.innerText,
          state: e.getAttribute("data-state"),
          title: e.getAttribute("title"),
          aria: e.getAttribute("aria-label"),
          overflow: cs.overflow,
          textOverflow: cs.textOverflow
        };
      });
      out.downloads = {
        badgeCount: badges.length,
        badges: badges,
        hasNormalBadge: !!document.querySelector("#normal-task .dl-boost")
      };

      var p1 = Components.boostPrompt({ meteredAvailable: true });
      await sleep(150);
      var body = document.getElementById("modal");
      out.promptMetered = {
        text: body ? body.innerText : "",
        both: !!document.querySelector("#bpBoth"),
        normal: !!document.querySelector("#bpNormal")
      };
      var both = document.querySelector("#bpBoth");
      if (both) both.click();
      out.promptBoostChoice = await p1;

      var p2 = Components.boostPrompt({ meteredAvailable: false });
      await sleep(150);
      out.promptNormalText = document.getElementById("modal")
        ? document.getElementById("modal").innerText : "";
      var normal = document.querySelector("#bpNormal");
      if (normal) normal.click();
      out.promptNormalChoice = await p2;

      var addPromise = AddDownload.resolveConflict(
        App, "https://x.test/file.bin", "C:/Downloads", "file.bin", "",
        true, "", { start: "", end: "" }, false, 0, ""
      );
      await sleep(250);
      var addBoth = document.querySelector("#bpBoth");
      if (addBoth) addBoth.click();
      var added = await addPromise;
      out.addResult = added;
      out.addCall = (window.__addCalls || [])[0] || null;
      out.done = true;
    } catch (e) {
      out.errors.push("driver: " + String(e && e.stack || e));
    }
    finish();
  }
  setTimeout(run, 100);
})();
</script>
"""


def build_page() -> str:
    html = (FRONTEND / "index.html").read_text(encoding="utf-8")
    stub = (
        STUB.replace("__DOWNLOADS__", json.dumps([BOOST_TASK, NORMAL_TASK]))
        .replace(
            "__BOOST_INFO__",
            json.dumps(
                {
                    "available": True,
                    "auto": False,
                    "prompt": True,
                    "allow_metered": False,
                    "proxy": False,
                    "vpn": False,
                    "verified": False,
                    "connections": [
                        {"id": "if-2", "name": "Ethernet", "kind": "ethernet",
                         "metered": False, "metered_known": True},
                        {"id": "if-20", "name": "Ethernet 2", "kind": "mobile",
                         "metered": True, "metered_known": False},
                    ],
                    "connection_count": 2,
                    "metered_available": True,
                    "metered_unknown": True,
                    "reason": "",
                    "excluded": [],
                }
            ),
        )
    )
    anchor = '<script src="js/utils.js"></script>'
    assert anchor in html
    html = html.replace(anchor, stub + anchor, 1)
    assert "</body>" in html
    html = html.replace("</body>", DRIVER + "</body>", 1)
    return html


def _write_preview(html: str) -> Path:
    base = FRONTEND.as_uri()
    html = re.sub(
        r'\b(src|href)="(js|css)/',
        lambda m: '%s="%s/%s/' % (m.group(1), base, m.group(2)),
        html,
    )
    out = Path(tempfile.mkdtemp(prefix="n13-boost-preview-")) / "preview.html"
    out.write_text(html, encoding="utf-8")
    return out


def render() -> dict:
    page = _write_preview(build_page())
    profile = Path(tempfile.mkdtemp(prefix="n13-boost-chrome-"))
    try:
        proc = subprocess.run(
            [
                str(CHROME), "--headless=new", "--disable-gpu", "--no-sandbox",
                "--allow-file-access-from-files", "--virtual-time-budget=20000",
                "--user-data-dir=" + str(profile), "--dump-dom",
                page.as_uri(),
            ],
            capture_output=True, encoding="utf-8", errors="replace", timeout=180,
        )
    finally:
        try:
            page.unlink(missing_ok=True)
        except OSError:
            pass
    m = re.search(r"BRESULT(.*?)ENDB", proc.stdout, re.S)
    if not m:
        pytest.fail(
            "Boost UI page never reported a result.\n"
            f"--- stdout ---\n{proc.stdout[:4000]}\n--- stderr ---\n{proc.stderr[:2000]}"
        )
    return json.loads(m.group(1))


@pytest.fixture(scope="module")
def dom() -> dict:
    return render()


def test_boost_settings_panel_and_metered_warning(dom: dict):
    assert dom["errors"] == []
    assert dom["consoleErrors"] == []
    settings = dom["settings"]
    assert settings["hasPanel"]
    assert "Multi-Internet Boost" in settings["pageText"]
    assert "Mobile data warning" in settings["pageText"]
    assert "Ethernet 2" in settings["text"]
    assert "May use mobile data" in settings["text"]
    assert settings["meteredChips"] == 1
    assert settings["alert"]
    assert settings["alertRole"] == "note"


def test_boost_download_row_status_is_clear_and_normal_row_unchanged(dom: dict):
    downloads = dom["downloads"]
    assert downloads["badgeCount"] == 1
    badge = downloads["badges"][0]
    assert badge["state"] == "active"
    assert "Boost" in badge["text"]
    assert "Ethernet:" in badge["title"]
    assert "Ethernet 2:" in badge["title"]
    assert "MB/s" in badge["title"]
    assert badge["title"] == badge["aria"]
    assert badge["overflow"] == "hidden"
    assert badge["textOverflow"] == "ellipsis"
    assert not downloads["hasNormalBadge"]


def test_boost_prompt_and_add_download_choice(dom: dict):
    p1 = dom["promptMetered"]
    assert "Two internet connections are available" in p1["text"]
    assert "One of these connections may use mobile data or be metered." in p1["text"]
    assert p1["both"] and p1["normal"]
    assert dom["promptBoostChoice"] == "boost"
    assert "mobile data" not in dom["promptNormalText"].lower()
    assert dom["promptNormalChoice"] == "normal"
    assert dom["addResult"] == "tid-new"
    # The 15th positional argument (index 14) is the resolved Boost mode.
    assert dom["addCall"][14] == "boost"
