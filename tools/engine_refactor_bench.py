"""Controlled local baseline-vs-refactored download engine benchmark.

Compares a pre-refactor ``core/download.py`` snapshot (loaded under a separate
module name) with the modular ``core.download`` facade.  All traffic is
loopback-only; no external network is used.

The benchmark alternates baseline/refactored runs to cancel machine drift and
reports both wall time and process CPU time.  Loopback wall time is inherently
noisy because the engine's main loop polls futures on a 0.15 s cadence; CPU
time and the median of alternating pairs are the useful regression signals.

Usage (from the repository root):

    .venv/Scripts/python.exe tools/engine_refactor_bench.py \
        --baseline path/to/pre-refactor-download.py \
        --out docs/engine-lab/data/audit-refactor-benchmark.json
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import core.download as refactored
import tools.engine_bench as eb
from config.settings import AppConfig
from core.analyzer import Analysis
from core.session import SessionManager


def load_baseline(path: Path):
    loader = importlib.machinery.SourceFileLoader("baseline_download", str(path))
    spec = importlib.util.spec_from_loader("baseline_download", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["baseline_download"] = mod
    loader.exec_module(mod)
    return mod


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class BenchHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    payload: bytes = b""
    support_range: bool = True

    def log_message(self, *args):
        pass

    def do_HEAD(self):
        self.send_response(200)
        if self.support_range:
            self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(self.payload)))
        self.send_header("ETag", '"refactor-bench"')
        self.end_headers()

    def do_GET(self):
        view = memoryview(self.payload)
        rng = self.headers.get("Range") if self.support_range else None
        if rng:
            spec = rng.split("=", 1)[1]
            first, _, last = spec.partition("-")
            start = int(first)
            end = int(last) if last else len(view) - 1
            end = min(end, len(view) - 1)
            body = view[start : end + 1]
            self.send_response(206)
            self.send_header(
                "Content-Range", f"bytes {start}-{end}/{len(view)}"
            )
        else:
            body = view
            self.send_response(200)
        if self.support_range:
            self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", '"refactor-bench"')
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


class BenchServer:
    def __init__(self, payload: bytes, support_range: bool):
        BenchHandler.payload = payload
        BenchHandler.support_range = support_range
        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), BenchHandler)
        self._srv.daemon_threads = True
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        self.url = f"http://127.0.0.1:{self._srv.server_address[1]}/bench.bin"
        return self

    def __exit__(self, *exc):
        self._srv.shutdown()
        self._srv.server_close()
        return False


def make_cfg(num_threads: int, min_part_size: int) -> AppConfig:
    cfg = AppConfig()
    cfg.block_private_urls = False
    cfg.connection_mode = "manual"
    cfg.num_threads = num_threads
    cfg.min_part_size = int(min_part_size)
    cfg.verify_size = True
    cfg.max_retries = 4
    cfg.retry_delay = 0.01
    cfg.retry_backoff = 1.0
    cfg.retry_max_delay = 0.05
    cfg.probe_connect_timeout = 2.0
    cfg.probe_read_timeout = 2.0
    cfg.probe_head_timeout = 0.5
    cfg.startup_connect_timeout = 2.0
    cfg.startup_read_timeout = 2.0
    cfg.startup_max_attempts = 3
    cfg.stall_timeout = 5.0
    cfg.pool_connections = 8
    cfg.pool_maxsize = 8
    return cfg


def _thread_sampler():
    stop = threading.Event()
    peak = [0]

    def run():
        while not stop.is_set():
            peak[0] = max(peak[0], threading.active_count())
            stop.wait(0.01)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return stop, peak, thread


def run_download(
    controller_cls,
    payload: bytes,
    *,
    supports_range: bool,
    num_threads: int,
    min_part_size: int,
) -> dict:
    directory = Path(tempfile.mkdtemp(prefix="n13-refactor-bench-"))
    cfg = make_cfg(num_threads, min_part_size)
    sm = SessionManager(cfg)
    ctrl = controller_cls(cfg, sm, lambda *a, **k: None, show_progress=False)
    stop, peak_threads, sampler = _thread_sampler()
    try:
        with BenchServer(payload, supports_range) as srv:
            analysis = Analysis(
                ok=True,
                total_size=len(payload),
                supports_range=supports_range,
                filename="bench.bin",
                final_url=srv.url,
                url=srv.url,
            )
            wall0 = time.perf_counter()
            cpu0 = time.process_time()
            ok = ctrl.download_file(srv.url, directory, pre_analysis=analysis)
            wall = time.perf_counter() - wall0
            cpu = time.process_time() - cpu0
        saved = directory / "bench.bin"
        digest_ok = (
            saved.exists()
            and sha256_file(saved) == hashlib.sha256(payload).hexdigest()
        )
        report = ctrl.last_report
        return {
            "ok": bool(ok and digest_ok),
            "wall_s": wall,
            "cpu_s": cpu,
            "mb_per_s": (len(payload) / (1024 * 1024)) / wall if wall > 0 else 0.0,
            "peak_threads": peak_threads[0],
            "path_sessions": len(getattr(sm, "_path_sessions", {}) or {}),
            "peak_connections": report.peak_connections if report is not None else 0,
            "requests": (
                report.counters.get("application_requests", 0)
                if report is not None
                else 0
            ),
        }
    finally:
        stop.set()
        sampler.join(timeout=1)
        try:
            sm.close()
        except Exception:
            pass
        shutil.rmtree(directory, ignore_errors=True)


def run_boost(controller_cls, payload: bytes, num_threads: int) -> dict:
    import tests.test_multi_internet_boost as tmod

    directory = Path(tempfile.mkdtemp(prefix="n13-refactor-boost-"))
    cfg = make_cfg(num_threads, 256 * 1024)
    sm = SessionManager(cfg)
    ctrl = controller_cls(cfg, sm, lambda *a, **k: None, show_progress=False)
    events: list[dict] = []
    stop, peak_threads, sampler = _thread_sampler()
    try:
        with tmod.boost_server(payload) as srv, tmod.boost_env():
            wall0 = time.perf_counter()
            cpu0 = time.process_time()
            ok = ctrl.download_file(
                srv.url,
                directory,
                progress_callback=lambda c, t: None,
                boost_mode="boost",
                boost_callback=events.append,
            )
            wall = time.perf_counter() - wall0
            cpu = time.process_time() - cpu0
        saved = directory / "file.bin"
        digest_ok = (
            saved.exists()
            and sha256_file(saved) == hashlib.sha256(payload).hexdigest()
        )
        return {
            "ok": bool(ok and digest_ok),
            "wall_s": wall,
            "cpu_s": cpu,
            "mb_per_s": (len(payload) / (1024 * 1024)) / wall if wall > 0 else 0.0,
            "peak_threads": peak_threads[0],
            "path_sessions": len(getattr(sm, "_path_sessions", {}) or {}),
            "boost_events": len(events),
            "boost_state": (events[-1].get("state") if events else ""),
            "peak_connections": (
                ctrl.last_report.peak_connections if ctrl.last_report else 0
            ),
        }
    finally:
        stop.set()
        sampler.join(timeout=1)
        try:
            sm.close()
        except Exception:
            pass
        shutil.rmtree(directory, ignore_errors=True)


def summarize(values: list[float]) -> dict:
    return {
        "median": statistics.median(values),
        "min": min(values),
        "max": max(values),
        "mean": statistics.mean(values),
        "n": len(values),
    }


def summarize_runs(runs: list[dict], key: str) -> dict:
    return summarize([float(r[key]) for r in runs])


def subprocess_metric(code: str) -> dict:
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", code],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        return {"error": proc.stderr.strip()[-1000:]}
    return json.loads(proc.stdout.strip().splitlines()[-1])


def import_metric(variant: str, baseline_path: Path) -> dict:
    common = r"""
import json, time, psutil
p = psutil.Process()
rss0 = p.memory_info().rss
t0 = time.perf_counter()
%s
elapsed = time.perf_counter() - t0
rss1 = p.memory_info().rss
print(json.dumps({
    "import_s": elapsed,
    "rss_delta_mb": (rss1 - rss0) / 1048576,
    "rss_mb": rss1 / 1048576,
    "peak_wset_mb": getattr(p.memory_info(), "peak_wset", 0) / 1048576,
}))
"""
    if variant == "refactored":
        body = "import core.download"
    else:
        body = (
            "import importlib.machinery, importlib.util, sys\n"
            f"loader = importlib.machinery.SourceFileLoader('baseline_download', r'{baseline_path}')\n"
            "spec = importlib.util.spec_from_loader('baseline_download', loader)\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "sys.modules['baseline_download'] = mod\n"
            "loader.exec_module(mod)"
        )
    return subprocess_metric(common % body)


def construct_bench(controller_cls, iterations: int = 100) -> dict:
    times = []
    for _ in range(iterations):
        cfg = make_cfg(4, 16 * 1024 * 1024)
        sm = SessionManager(cfg)
        t0 = time.perf_counter()
        controller_cls(cfg, sm, lambda *a, **k: None, show_progress=False)
        times.append(time.perf_counter() - t0)
        sm.close()
    return summarize(times)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline", required=True)
    ap.add_argument("--out", default="")
    ap.add_argument("--size-mb", type=float, default=64.0)
    ap.add_argument("--boost-size-mb", type=float, default=16.0)
    ap.add_argument("--min-part-mb", type=float, default=16.0)
    ap.add_argument("--repeat", type=int, default=7)
    args = ap.parse_args()

    baseline_path = Path(args.baseline)
    baseline = load_baseline(baseline_path)
    payload = eb._payload(int(args.size_mb * 1024 * 1024))
    boost_payload = eb._payload(int(args.boost_size_mb * 1024 * 1024))
    min_part_size = int(args.min_part_mb * 1024 * 1024)

    variants = {
        "baseline": baseline.DownloadController,
        "refactored": refactored.DownloadController,
    }
    results = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "python": sys.version,
        "platform": platform.platform(),
        "cpu_count": os.cpu_count(),
        "baseline_path": str(baseline_path),
        "baseline_sha256": hashlib.sha256(baseline_path.read_bytes()).hexdigest(),
        "refactored_sha256": hashlib.sha256(
            (ROOT / "core" / "download.py").read_bytes()
        ).hexdigest(),
        "size_mb": args.size_mb,
        "boost_size_mb": args.boost_size_mb,
        "min_part_mb": args.min_part_mb,
        "repeat": args.repeat,
        "scenarios": {},
    }

    scenario_specs = {
        "single_stream": {
            "supports_range": False,
            "num_threads": 1,
        },
        "multi_range": {
            "supports_range": True,
            "num_threads": 4,
        },
    }
    for scenario, spec in scenario_specs.items():
        runs = {"baseline": [], "refactored": []}
        for i in range(args.repeat):
            order = ["baseline", "refactored"]
            if i % 2:
                order.reverse()
            for label in order:
                runs[label].append(
                    run_download(
                        variants[label],
                        payload,
                        supports_range=spec["supports_range"],
                        num_threads=spec["num_threads"],
                        min_part_size=min_part_size,
                    )
                )
        results["scenarios"][scenario] = {
            "runs": runs,
            "summary": {
                label: {
                    "wall_s": summarize_runs(runs[label], "wall_s"),
                    "cpu_s": summarize_runs(runs[label], "cpu_s"),
                    "mb_per_s": summarize_runs(runs[label], "mb_per_s"),
                    "peak_threads": sorted(
                        {r["peak_threads"] for r in runs[label]}
                    ),
                    "path_sessions": sorted(
                        {r["path_sessions"] for r in runs[label]}
                    ),
                    "peak_connections": sorted(
                        {r["peak_connections"] for r in runs[label]}
                    ),
                    "requests": sorted({r["requests"] for r in runs[label]}),
                    "all_ok": all(r["ok"] for r in runs[label]),
                }
                for label in ("baseline", "refactored")
            },
        }

    boost_runs = {"baseline": [], "refactored": []}
    for i in range(args.repeat):
        order = ["baseline", "refactored"]
        if i % 2:
            order.reverse()
        for label in order:
            boost_runs[label].append(
                run_boost(variants[label], boost_payload, num_threads=4)
            )
    results["scenarios"]["boost"] = {
        "runs": boost_runs,
        "summary": {
            label: {
                "wall_s": summarize_runs(boost_runs[label], "wall_s"),
                "cpu_s": summarize_runs(boost_runs[label], "cpu_s"),
                "mb_per_s": summarize_runs(boost_runs[label], "mb_per_s"),
                "peak_threads": sorted(
                    {r["peak_threads"] for r in boost_runs[label]}
                ),
                "path_sessions": sorted(
                    {r["path_sessions"] for r in boost_runs[label]}
                ),
                "peak_connections": sorted(
                    {r["peak_connections"] for r in boost_runs[label]}
                ),
                "boost_states": sorted(
                    {r["boost_state"] for r in boost_runs[label]}
                ),
                "all_ok": all(r["ok"] for r in boost_runs[label]),
            }
            for label in ("baseline", "refactored")
        },
    }

    import_runs = {"baseline": [], "refactored": []}
    for i in range(5):
        order = ["baseline", "refactored"]
        if i % 2:
            order.reverse()
        for label in order:
            import_runs[label].append(import_metric(label, baseline_path))
    results["import_startup"] = {
        "runs": import_runs,
        "summary": {
            label: {
                "import_s": summarize(
                    [r["import_s"] for r in import_runs[label] if "import_s" in r]
                ),
                "rss_delta_mb": summarize(
                    [
                        r["rss_delta_mb"]
                        for r in import_runs[label]
                        if "rss_delta_mb" in r
                    ]
                ),
                "rss_mb": summarize(
                    [r["rss_mb"] for r in import_runs[label] if "rss_mb" in r]
                ),
                "peak_wset_mb": summarize(
                    [
                        r["peak_wset_mb"]
                        for r in import_runs[label]
                        if "peak_wset_mb" in r
                    ]
                ),
            }
            for label in ("baseline", "refactored")
        },
    }

    results["controller_construct"] = {
        "baseline": construct_bench(baseline.DownloadController),
        "refactored": construct_bench(refactored.DownloadController),
    }

    # Compact deltas for quick reading.
    deltas = {}
    for scenario in ("single_stream", "multi_range", "boost"):
        summary = results["scenarios"][scenario]["summary"]
        b = summary["baseline"]
        r = summary["refactored"]
        deltas[scenario] = {
            "wall_median_pct": (
                (r["wall_s"]["median"] - b["wall_s"]["median"])
                / b["wall_s"]["median"]
                * 100.0
                if b["wall_s"]["median"]
                else 0.0
            ),
            "cpu_median_pct": (
                (r["cpu_s"]["median"] - b["cpu_s"]["median"])
                / b["cpu_s"]["median"]
                * 100.0
                if b["cpu_s"]["median"]
                else 0.0
            ),
        }
    results["deltas_pct"] = deltas

    text = json.dumps(results, indent=2, sort_keys=True)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
