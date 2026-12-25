#!/usr/bin/env python3
"""Manual real-network smoke test for Multi-Internet Boost.

Runs one normal download and one explicitly Boosted download of the same public,
range-capable URL, verifies both files have identical SHA-256, and reports the
per-adapter byte deltas from Windows Get-NetAdapterStatistics.  It only uses a
temporary directory and never edits settings, routing tables, metrics or DNS.

Usage (from the repository root):

    .venv/Scripts/python.exe tools/multi_internet_boost_smoke.py
    .venv/Scripts/python.exe tools/multi_internet_boost_smoke.py --url URL
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config.settings import AppConfig
from core.download import DownloadController
from core.multi_internet import discover_paths
from core.session import SessionManager

DEFAULT_URL = (
    "https://www.python.org/ftp/python/3.12.5/python-3.12.5-embed-amd64.zip"
)


def adapter_stats() -> dict[str, dict[str, int]]:
    script = (
        "Get-NetAdapterStatistics | "
        "Select-Object Name,ReceivedBytes,SentBytes | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        data = json.loads((proc.stdout or "").strip() or "[]")
        if isinstance(data, dict):
            data = [data]
        return {
            str(row.get("Name") or ""): {
                "received": int(row.get("ReceivedBytes") or 0),
                "sent": int(row.get("SentBytes") or 0),
            }
            for row in data
            if isinstance(row, dict) and row.get("Name")
        }
    except Exception as exc:
        print(f"warning: adapter statistics unavailable: {exc}", file=sys.stderr)
        return {}


def _delta(before: dict, after: dict) -> dict[str, dict[str, int]]:
    out = {}
    for name in sorted(set(before) | set(after)):
        b = before.get(name, {"received": 0, "sent": 0})
        a = after.get(name, {"received": 0, "sent": 0})
        out[name] = {
            "received": a.get("received", 0) - b.get("received", 0),
            "sent": a.get("sent", 0) - b.get("sent", 0),
        }
    return out


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _run_one(url: str, directory: Path, boost_mode: str) -> dict:
    cfg = AppConfig()
    cfg.block_private_urls = False
    cfg.verify_size = True
    cfg.connection_mode = "manual"
    cfg.num_threads = 8
    cfg.max_retries = 4
    cfg.retry_delay = 0.5
    cfg.retry_max_delay = 5.0
    sm = SessionManager(cfg)
    events = []
    controller = DownloadController(cfg, sm, lambda *a, **k: None, show_progress=False)
    stats_before = adapter_stats()
    started = time.monotonic()
    try:
        ok = controller.download_file(
            url,
            directory,
            progress_callback=lambda c, t: None,
            boost_mode=boost_mode,
            boost_callback=lambda status: events.append(status),
        )
    finally:
        sm.close()
    elapsed = time.monotonic() - started
    stats_after = adapter_stats()
    files = [
        p for p in directory.iterdir()
        if p.is_file() and not p.name.endswith((".dlstate", ".tmp"))
    ]
    saved = files[0] if files else None
    return {
        "mode": boost_mode,
        "ok": bool(ok),
        "error": controller.last_error,
        "elapsed_seconds": round(elapsed, 3),
        "bytes": saved.stat().st_size if saved and saved.exists() else 0,
        "sha256": _sha256(saved) if saved and saved.exists() else "",
        "file": str(saved) if saved else "",
        "adapter_delta": _delta(stats_before, stats_after),
        "boost_status": events[-1] if events else None,
        "boost_events": len(events),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--json-out", default="")
    args = parser.parse_args(argv)

    paths = [p for p in discover_paths() if p.eligible]
    print("Eligible paths:")
    for path in paths:
        print(
            f"  {path.name}: {path.ipv4 or path.ipv6} gateway={path.gateway or path.gateway_v6} "
            f"if={path.if_index} metered={path.metered} known={path.metered_known}"
        )
    if len(paths) < 2:
        print("Need two eligible independent connections; skipping smoke test.")
        return 2

    with tempfile.TemporaryDirectory(prefix="n13-boost-real-") as tmp:
        root = Path(tmp)
        normal = _run_one(args.url, root / "normal", "normal")
        boost = _run_one(args.url, root / "boost", "boost")
        summary = {
            "url": args.url,
            "paths": [p.summary() for p in paths[:2]],
            "normal": normal,
            "boost": boost,
            "hashes_match": bool(
                normal["sha256"]
                and normal["sha256"] == boost["sha256"]
                and normal["bytes"] == boost["bytes"]
                and boost["bytes"] > 0
            ),
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        if args.json_out:
            Path(args.json_out).write_text(
                json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        # Remove temporary paths from the report noise (already deleted after).
        summary["normal"] = {**normal, "file": Path(normal["file"]).name if normal["file"] else ""}
        summary["boost"] = {**boost, "file": Path(boost["file"]).name if boost["file"] else ""}
        if not (normal["ok"] and boost["ok"] and summary["hashes_match"]):
            return 1
        # Require both physical adapters to show received-byte growth in Boost.
        deltas = boost["adapter_delta"]
        used = [
            name for name, d in deltas.items()
            if name in {p.name for p in paths[:2]} and d.get("received", 0) > 0
        ]
        if len(used) < 2:
            print(f"Boost did not show traffic on both adapters: {used}", file=sys.stderr)
            return 1
        print(f"PASS: both adapters carried data in Boost: {used}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
