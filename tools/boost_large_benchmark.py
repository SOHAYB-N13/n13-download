#!/usr/bin/env python3
"""Large-file real-network benchmark for Multi-Internet Boost.

Runs three configurations against the exact same public release asset:
  A = ADSL Ethernet only (Boost disabled; traffic bound to Ethernet)
  B = USB mobile tethering only (Boost disabled; traffic bound to Ethernet 2)
  C = Both connections via Multi-Internet Boost

All trials are sequential, alternate order (A,B,C / B,C,A / C,A,B), capture
per-adapter byte counters immediately before/after each download, verify exact
size + SHA-256 + ZIP CRC integrity, and enforce an explicit mobile-data cap.

The benchmark isolates N13's %LOCALAPPDATA% into its temporary directory and
does not change routing tables, metrics, DNS or any system network setting.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_URL = (
    "https://github.com/rigaz29/Ascension-R/releases/download/v0.4.5/"
    "Ascension-R-0.4.5-kit-win64.zip"
)
DEFAULT_OUT = ROOT / "docs" / "engine-lab" / "data" / "boost-large-benchmark.json"
BASE_ORDER = ["A", "B", "C", "B", "C", "A", "C", "A", "B"]
LABELS = {
    "A": "ADSL only (Ethernet)",
    "B": "USB mobile only (Ethernet 2)",
    "C": "Both connections (Multi-Internet Boost)",
}
EXPECTED_ADAPTER = {"A": "Ethernet", "B": "Ethernet 2"}
MIB = 1024 * 1024


def clean_url(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url)
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path, "", "")
        )
    except Exception:
        return ""


def adapter_stats() -> dict[str, dict[str, int]]:
    script = (
        "Get-NetAdapterStatistics | "
        "Select-Object Name,ReceivedBytes,SentBytes | ConvertTo-Json -Compress"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        timeout=20,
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


def adapter_delta(before: dict, after: dict) -> dict[str, dict[str, int]]:
    out = {}
    for name in sorted(set(before) | set(after)):
        b = before.get(name, {"received": 0, "sent": 0})
        a = after.get(name, {"received": 0, "sent": 0})
        out[name] = {
            "received": int(a.get("received", 0) - b.get("received", 0)),
            "sent": int(a.get("sent", 0) - b.get("sent", 0)),
        }
    return out


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def zip_integrity(path: Path) -> dict:
    started = time.monotonic()
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
            bad = zf.testzip()
            comment = zf.comment.decode("utf-8", "replace")[:200]
        return {
            "ok": bad is None,
            "bad_entry": bad,
            "entries": len(names),
            "comment": comment,
            "seconds": round(time.monotonic() - started, 3),
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "seconds": round(time.monotonic() - started, 3),
        }


def preflight(url: str, out_path: Path, mobile_cap_bytes: int) -> dict:
    import requests

    from config.settings import AppConfig
    from core.multi_internet import discover_paths, verify_path

    session = requests.Session()
    session.trust_env = False
    cfg = AppConfig()
    headers = {
        "User-Agent": cfg.user_agent,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    started = time.monotonic()
    head = session.head(url, headers=headers, allow_redirects=True, timeout=(10, 30))
    final_url = clean_url(head.url)
    final_host = urllib.parse.urlsplit(head.url).hostname or ""
    probe = session.get(
        url,
        headers={**headers, "Range": "bytes=0-0"},
        stream=True,
        timeout=(10, 30),
        allow_redirects=True,
    )
    content_range = probe.headers.get("Content-Range", "")
    probe_bytes = len(probe.raw.read(64))
    probe.close()
    total_size = 0
    if "/" in content_range:
        try:
            total_size = int(content_range.rsplit("/", 1)[1])
        except ValueError:
            total_size = 0
    if not total_size:
        try:
            total_size = int(head.headers.get("Content-Length") or 0)
        except ValueError:
            total_size = 0
    paths = discover_paths()
    verified = {}
    for path in paths:
        if not path.eligible:
            continue
        try:
            info = verify_path(path, final_host, 443, timeout=5.0, connect=True)
            verified[path.id] = {
                "ok": True,
                "dest_ip": info["dest_ip"],
                "bind_ip": info["bind_ip"],
                "family": int(info["family"]),
            }
        except Exception as exc:
            verified[path.id] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    usage = shutil.disk_usage(Path(tempfile.gettempdir()))
    return {
        "url": url,
        "final_url_sanitized": final_url,
        "final_host": final_host,
        "http_status": head.status_code,
        "range_status": probe.status_code,
        "range_probe_bytes": probe_bytes,
        "file_size_bytes": total_size,
        "file_size_mib": round(total_size / MIB, 3),
        "accept_ranges": head.headers.get("Accept-Ranges"),
        "content_range_sample": content_range,
        "content_type": head.headers.get("Content-Type"),
        "etag": head.headers.get("ETag"),
        "last_modified": head.headers.get("Last-Modified"),
        "preflight_seconds": round(time.monotonic() - started, 3),
        "disk_temp_free_bytes": int(usage.free),
        "disk_temp_total_bytes": int(usage.total),
        "paths": [p.__dict__ for p in paths],
        "verified_paths": verified,
        "metered": {
            p.name: {"metered": p.metered, "known": p.metered_known}
            for p in paths
            if p.eligible
        },
        "mobile_data_cap_bytes": mobile_cap_bytes,
        "mobile_data_cap_mib": round(mobile_cap_bytes / MIB, 1),
    }


def _select_paths(paths, adapter_names):
    by_name = {p.name: p for p in paths if p.eligible}
    for name in adapter_names:
        if name not in by_name:
            raise RuntimeError(f"required adapter {name!r} not eligible; got {list(by_name)}")
    return by_name


def run_trial(
    *,
    trial_id: int,
    kind: str,
    url: str,
    expected_size: int,
    root: Path,
    paths_by_name: dict,
    baseline_hash: str,
    mobile_cap_bytes: int,
    adapter_initial: dict,
    mobile_used_so_far: int,
) -> dict:
    from config.settings import AppConfig
    from core.download import DownloadController
    from core.session import SessionManager
    import core.multi_internet as mi

    label = LABELS[kind]
    directory = root / f"trial_{trial_id:02d}_{kind}"
    directory.mkdir(parents=True, exist_ok=True)
    cfg = AppConfig()
    cfg.boost_auto = False
    cfg.boost_allow_metered = False
    gmode = "boost" if kind == "C" else "normal"
    forced_adapter = EXPECTED_ADAPTER.get(kind, "")
    if kind == "A":
        forced_path = paths_by_name["Ethernet"]
    elif kind == "B":
        forced_path = paths_by_name["Ethernet 2"]
    else:
        forced_path = None

    boost_metrics = {
        "create_calls": 0,
        "create_seconds": 0.0,
        "discover_seconds": 0.0,
        "verify_seconds": 0.0,
    }
    metric_lock = threading.Lock()
    orig_create = mi.create_boost_router
    orig_discover = mi.discover_paths
    orig_verify = mi.verify_path

    def wrapped_create(**kwargs):
        t0 = time.perf_counter()
        try:
            return orig_create(**kwargs)
        finally:
            with metric_lock:
                boost_metrics["create_calls"] += 1
                boost_metrics["create_seconds"] += time.perf_counter() - t0

    def wrapped_discover(*args, **kwargs):
        t0 = time.perf_counter()
        try:
            return orig_discover(*args, **kwargs)
        finally:
            with metric_lock:
                boost_metrics["discover_seconds"] += time.perf_counter() - t0

    def wrapped_verify(*args, **kwargs):
        t0 = time.perf_counter()
        try:
            return orig_verify(*args, **kwargs)
        finally:
            with metric_lock:
                boost_metrics["verify_seconds"] += time.perf_counter() - t0

    sm = SessionManager(cfg)
    events = []
    progress = {"completed": 0, "total": 0}
    # Construct first: DownloadController configures/rebuilds the session
    # manager, so the forced path binding must be installed afterwards.
    controller = DownloadController(cfg, sm, lambda *a, **k: None, show_progress=False)
    if forced_path is not None:
        bound = sm.get_path_session(forced_path, socket.AF_INET)
        if bound is None:
            raise RuntimeError(f"could not build bound session for {forced_path.name}")
        # Both the probe/session and transfer session use this single bound
        # interface; Boost is disabled for A/B.
        sm._session = bound
        sm._probe_session = bound
    adapter_before = adapter_stats()
    t_start = time.monotonic()
    ok = False
    error = ""
    mi.create_boost_router = wrapped_create
    mi.discover_paths = wrapped_discover
    mi.verify_path = wrapped_verify
    try:
        ok = bool(
            controller.download_file(
                url,
                directory,
                progress_callback=lambda c, t: progress.update(
                    completed=int(c), total=int(t)
                ),
                boost_mode=gmode,
                boost_callback=(events.append if kind == "C" else None),
            )
        )
        if not ok:
            error = controller.last_error
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        mi.create_boost_router = orig_create
        mi.discover_paths = orig_discover
        mi.verify_path = orig_verify
        elapsed = time.monotonic() - t_start
        adapter_after = adapter_stats()
        adapter_diff = adapter_delta(adapter_before, adapter_after)
        try:
            sm.close()
        except Exception:
            pass

    report = None
    if getattr(controller, "last_report", None) is not None:
        report = controller.last_report.to_dict()
    files = [
        p for p in directory.iterdir()
        if p.is_file() and not p.name.endswith((".dlstate", ".tmp"))
    ]
    saved = files[0] if len(files) == 1 else None
    file_size = saved.stat().st_size if saved else 0
    digest = sha256_file(saved) if saved else ""
    zip_result = zip_integrity(saved) if saved else {"ok": False, "error": "missing file"}
    total = expected_size
    zip_ok = bool(zip_result.get("ok"))
    baseline_match = bool(
        baseline_hash and digest and digest == baseline_hash
    ) if baseline_hash else bool(digest)
    expected_name = "Ascension-R-0.4.5-kit-win64.zip"

    adsl_delta = adapter_diff.get("Ethernet", {}).get("received", 0)
    usb_delta = adapter_diff.get("Ethernet 2", {}).get("received", 0)
    if kind == "A":
        routing_ok = bool(
            adsl_delta >= expected_size * 0.9
            and usb_delta < max(4 * MIB, expected_size * 0.05)
        )
    elif kind == "B":
        routing_ok = bool(
            usb_delta >= expected_size * 0.9
            and adsl_delta < max(4 * MIB, expected_size * 0.05)
        )
    else:
        final_status = events[-1] if events else {}
        conns = final_status.get("connections") or []
        per_path = {c.get("name", ""): int(c.get("bytes", 0)) for c in conns}
        min_path_delta = max(1 * MIB, int(expected_size * 0.02))
        routing_ok = bool(
            adsl_delta >= min_path_delta
            and usb_delta >= min_path_delta
            and per_path.get("Ethernet", 0) > 0
            and per_path.get("Ethernet 2", 0) > 0
            and (adsl_delta + usb_delta) >= expected_size * 0.95
            and sum(per_path.values()) >= expected_size * 0.98
        )

    final_boost = events[-1] if events else None
    per_path_bytes = {}
    if final_boost:
        for conn in final_boost.get("connections") or []:
            per_path_bytes[str(conn.get("name") or "")] = int(conn.get("bytes") or 0)
    n13_total = sum(per_path_bytes.values())
    per_path_share = {
        name: round((value / expected_size), 4) if expected_size else 0.0
        for name, value in per_path_bytes.items()
    }
    dominant_path = ""
    if per_path_share:
        top = max(per_path_share.items(), key=lambda kv: kv[1])
        if top[1] >= 0.9:
            dominant_path = top[0]
    state_changes = []
    for ev in events:
        st = str(ev.get("state") or "")
        failed = ev.get("failed") or []
        item = {"state": st, "failed": failed}
        if not state_changes or state_changes[-1] != item:
            state_changes.append(item)

    counter_keys = [
        "application_requests", "range_requests", "range_retries",
        "connection_failures", "timeouts", "stall_resumes", "watchdog_aborts",
        "slow_sheds", "suffix_splits", "http_status_retries",
        "rate_limit_responses", "origin_cooldowns", "redirect_hops",
    ]
    counters = (report or {}).get("counters") or {}
    picked_counters = {k: counters.get(k, 0) for k in counter_keys}
    mobile_after_total = mobile_used_so_far + usb_delta

    valid = bool(
        ok
        and file_size == expected_size
        and zip_ok
        and baseline_match
        and routing_ok
        and (saved is not None and saved.name == expected_name)
    )
    return {
        "trial": trial_id,
        "kind": kind,
        "label": label,
        "boost_mode": gmode,
        "forced_adapter": forced_adapter,
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "ok": ok,
        "valid": valid,
        "error": error,
        "elapsed_seconds": round(elapsed, 3),
        "throughput_bytes_per_sec": round(total / elapsed, 1) if elapsed > 0 else 0,
        "throughput_mib_per_sec": round((total / MIB) / elapsed, 3) if elapsed > 0 else 0,
        "progress_completed": progress.get("completed"),
        "progress_total": progress.get("total"),
        "file_size_bytes": file_size,
        "expected_size_bytes": expected_size,
        "sha256": digest,
        "baseline_hash_match": baseline_match,
        "zip": zip_result,
        "adapter_before": adapter_before,
        "adapter_after": adapter_after,
        "adapter_delta": adapter_diff,
        "adsl_received_delta": adsl_delta,
        "usb_received_delta": usb_delta,
        "routing_ok": routing_ok,
        "mobile_used_before_bytes": mobile_used_so_far,
        "mobile_cumulative_received_after": mobile_after_total,
        "mobile_cap_remaining_after": mobile_cap_bytes - mobile_after_total,
        "boost_init_seconds": round(boost_metrics["create_seconds"], 4),
        "boost_create_calls": boost_metrics["create_calls"],
        "boost_discover_seconds": round(boost_metrics["discover_seconds"], 4),
        "boost_verify_seconds_cumulative": round(boost_metrics["verify_seconds"], 4),
        "boost_events": len(events),
        "boost_state_changes": state_changes,
        "boost_final_status": final_boost,
        "boost_per_path_bytes": per_path_bytes,
        "boost_per_path_share": per_path_share,
        "boost_n13_total_bytes": n13_total,
        "boost_dominant_path": dominant_path,
        "report": {
            "strategy": (report or {}).get("strategy"),
            "range_supported": (report or {}).get("range_supported"),
            "expected_length": (report or {}).get("expected_length"),
            "bytes_written": (report or {}).get("bytes_written"),
            "peak_connections": (report or {}).get("peak_connections"),
            "duration": (report or {}).get("duration"),
            "ttfb": (report or {}).get("ttfb"),
            "integrity": (report or {}).get("integrity"),
            "validation": (report or {}).get("validation"),
            "verification_scope": (report or {}).get("verification_scope"),
            "failure_reason": (report or {}).get("failure_reason"),
            "timeline": (report or {}).get("timeline") or {},
            "counters": picked_counters,
            "parts_count": len((report or {}).get("segments") or []),
        },
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--mobile-cap-mib", type=float, default=1024.0)
    parser.add_argument(
        "--mobile-already-used-bytes", type=int, default=0,
        help="Mobile adapter received bytes already spent earlier in this benchmark session",
    )
    parser.add_argument(
        "--resume-from", default="",
        help="Read valid/failed trials from an earlier evidence JSON and continue missing trials in a new --out file",
    )
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args(argv)

    out_path = Path(args.out)
    if out_path.exists():
        print(f"refusing to overwrite existing evidence: {out_path}", file=sys.stderr)
        return 2
    out_path.parent.mkdir(parents=True, exist_ok=True)
    previous = None
    if args.resume_from:
        previous = json.loads(Path(args.resume_from).read_text(encoding="utf-8"))
        if previous.get("url") != args.url:
            print("resume evidence URL does not match --url", file=sys.stderr)
            return 2

    temp_root = Path(tempfile.mkdtemp(prefix="n13-boost-large-bench-"))
    # Isolate N13's user-data directory (server profiles/logs) into this temp
    # directory; the real user profile is never modified.
    profile_dir = temp_root / "localappdata"
    profile_dir.mkdir(parents=True, exist_ok=True)
    os.environ["LOCALAPPDATA"] = str(profile_dir)

    order = []
    base_round = ["A", "B", "C"]
    for r in range(max(1, int(args.rounds))):
        rot = base_round[r % 3 :] + base_round[: r % 3]
        order.extend(rot)

    valid_indices = set()
    carried_trials = []
    carried_failed = []
    resume_mobile_offset = None
    if previous is not None:
        prev_trials = list(previous.get("trials") or [])
        carried_trials = sorted(
            (t for t in prev_trials if t.get("valid")),
            key=lambda t: int(t.get("trial", 0)),
        )
        carried_failed = list(previous.get("failed_attempts") or [])
        carried_failed.extend(t for t in prev_trials if not t.get("valid"))
        valid_indices = {int(t["trial"]) for t in carried_trials}
        if prev_trials:
            last = prev_trials[-1]
            last_after = (
                (last.get("adapter_after") or {}).get("Ethernet 2", {}).get("received", 0)
            )
            now_mobile = adapter_stats().get("Ethernet 2", {}).get("received", 0)
            tracked_after = int(last.get("mobile_cumulative_received_after") or 0)
            resume_mobile_offset = tracked_after + max(0, now_mobile - int(last_after))
        if not args.mobile_already_used_bytes:
            args.mobile_already_used_bytes = int(resume_mobile_offset or 0)

    evidence = {
        "schema": 1,
        "url": args.url,
        "started_at": (
            previous.get("started_at")
            if previous is not None else datetime.now().isoformat(timespec="seconds")
        ),
        "host": socket.gethostname(),
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "mobile_cap_mib": args.mobile_cap_mib,
        "mobile_already_used_bytes": int(args.mobile_already_used_bytes),
        "trial_order": order,
        "resumed_from": args.resume_from or "",
        "preflight": previous.get("preflight") if previous is not None else None,
        "trials": carried_trials,
        "failed_attempts": carried_failed,
        "completed": False,
        "stopped_reason": "",
    }

    def save():
        out_path.write_text(
            json.dumps(evidence, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    exit_code = 0
    try:
        cap_bytes = int(args.mobile_cap_mib * MIB)
        pre = preflight(args.url, out_path, cap_bytes)
        evidence["preflight"] = pre
        save()
        print("PREFLIGHT:")
        print(json.dumps({
            k: pre[k] for k in (
                "url", "final_url_sanitized", "file_size_bytes", "file_size_mib",
                "accept_ranges", "range_status", "content_range_sample", "etag",
                "last_modified", "disk_temp_free_bytes", "mobile_data_cap_mib",
            )
        }, indent=2))
        for p in pre["paths"]:
            if p.get("eligible"):
                print(
                    f"PATH {p['name']}: ipv4={p['ipv4']} ifIndex={p['if_index']} "
                    f"metric={p['metric']} link_bps={p['link_speed_bps']} "
                    f"metered={p['metered']} known={p['metered_known']} "
                    f"verify={pre['verified_paths'].get(p['id'])}"
                )
        expected_size = int(pre["file_size_bytes"])
        if expected_size <= 0:
            raise RuntimeError("could not determine file size")
        if pre["disk_temp_free_bytes"] < expected_size * 2 + 256 * MIB:
            raise RuntimeError("insufficient free disk space for benchmark downloads")
        # Build NetworkPath objects again via the preflight loader.
        from core.multi_internet import discover_paths

        path_objs = [p for p in discover_paths() if p.eligible]
        paths_by_name = _select_paths(path_objs, ["Ethernet", "Ethernet 2"])
        adapter_initial = adapter_stats()
        evidence["adapter_initial"] = adapter_initial

        baseline_hash = ""
        for carried in evidence["trials"]:
            if carried.get("sha256"):
                baseline_hash = carried["sha256"]
                break
        mobile_used = 0
        mobile_offset = int(args.mobile_already_used_bytes)
        for index, kind in enumerate(order, start=1):
            if index in valid_indices:
                continue
            mobile_delta_so_far = max(
                0, adapter_stats().get("Ethernet 2", {}).get("received", 0)
                - adapter_initial.get("Ethernet 2", {}).get("received", 0),
            )
            mobile_used = mobile_offset + mobile_delta_so_far
            if kind in ("B", "C") and (
                mobile_used + expected_size + 16 * MIB > cap_bytes
            ):
                evidence["stopped_reason"] = (
                    f"mobile data cap guard: used={mobile_used} + "
                    f"expected={expected_size} + margin exceeds cap={cap_bytes}"
                )
                break
            print(
                f"\nTRIAL {index}/{len(order)} {kind} ({LABELS[kind]}): starting "
                f"mobile_used_before={mobile_used}",
                flush=True,
            )
            trial = run_trial(
                trial_id=index,
                kind=kind,
                url=args.url,
                expected_size=expected_size,
                root=temp_root / "downloads",
                paths_by_name=paths_by_name,
                baseline_hash=baseline_hash,
                mobile_cap_bytes=cap_bytes,
                adapter_initial=adapter_initial,
                mobile_used_so_far=mobile_used,
            )
            if not baseline_hash and trial.get("sha256"):
                baseline_hash = trial["sha256"]
                trial["baseline_hash_match"] = bool(trial.get("ok"))
            print(
                f"TRIAL {index} {kind} done: ok={trial['ok']} valid={trial['valid']} "
                f"elapsed={trial['elapsed_seconds']}s "
                f"speed={trial['throughput_mib_per_sec']} MiB/s "
                f"adsl_delta={trial['adsl_received_delta']} usb_delta={trial['usb_received_delta']} "
                f"boost_init={trial['boost_init_seconds']}s "
                f"per_path={trial['boost_per_path_bytes']} "
                f"sha={trial['sha256'][:16]} zip_ok={trial['zip'].get('ok')} "
                f"routing_ok={trial['routing_ok']} valid={trial['valid']}",
                flush=True,
            )
            if not trial["ok"] or not trial["valid"]:
                failed_record = {**trial, "attempt_for_trial": index}
                evidence["failed_attempts"].append(failed_record)
                evidence["stopped_reason"] = (
                    f"trial {index} {kind} invalid: error={trial['error']!r} "
                    f"routing_ok={trial['routing_ok']} zip_ok={trial['zip'].get('ok')}"
                )
                save()
                exit_code = 1
                break
            evidence["trials"].append(trial)
            evidence["trials"].sort(key=lambda t: int(t["trial"]))
            valid_indices.add(index)
            save()
            if trial["mobile_cumulative_received_after"] > cap_bytes:
                evidence["stopped_reason"] = "mobile data cap exceeded"
                exit_code = 1
                break
        else:
            if len(evidence["trials"]) == len(order):
                evidence["completed"] = True
                evidence["stopped_reason"] = ""
            else:
                evidence["completed"] = False
        save()
        print(f"\nEvidence saved: {out_path}")
        print(f"completed={evidence['completed']} trials={len(evidence['trials'])} "
              f"failed_attempts={len(evidence['failed_attempts'])} "
              f"stopped_reason={evidence['stopped_reason']!r}")
    except Exception as exc:
        evidence["stopped_reason"] = f"exception: {type(exc).__name__}: {exc}"
        try:
            save()
        except Exception:
            pass
        print(f"BENCHMARK ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        exit_code = 1
    finally:
        # Clean up only the temporary directory created by this benchmark.
        try:
            shutil.rmtree(temp_root, ignore_errors=True)
        except Exception:
            pass
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
