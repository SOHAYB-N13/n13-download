"""Multi-Internet Boost: discovery, routing, engine integration and fallback.

All network tests use loopback source aliases (127.0.0.2 / 127.0.0.3) to
simulate two independent interfaces against a real local HTTP server.  The
Windows adapter parser, socket binding and route verification are also
covered, with synthetic injection points so no external network is required.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import socket
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from config.settings import AppConfig
from core.control import TaskControl
from core.download import DownloadController
from core.session import SessionManager
from core.task import TaskStatus, TransitionError
from core.migrations import SCHEMA_VERSION, table_columns
from core.multi_internet import (
    BoostRouter,
    NetworkPath,
    _PathRuntime,
    boost_availability,
    choose_path_family,
    clear_discovery_cache,
    create_boost_router,
    dedupe_paths,
    discover_paths,
    proxy_configured,
    select_boost_paths,
    verify_path,
)
import core.multi_internet as mi

DATA = os.urandom(2 * 1024 * 1024 + 3217)
BIG_DATA = os.urandom(6 * 1024 * 1024 + 111)
ETH1 = NetworkPath(
    id="eth1",
    name="Ethernet",
    description="Test adapter 1",
    ipv4="127.0.0.2",
    gateway="10.0.0.1",
    synthetic=True,
)
ETH2 = NetworkPath(
    id="eth2",
    name="Ethernet 2",
    description="Test adapter 2",
    ipv4="127.0.0.3",
    gateway="10.0.0.2",
    synthetic=True,
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _base_cfg(**overrides) -> AppConfig:
    cfg = AppConfig()
    cfg.block_private_urls = False
    cfg.connection_mode = "manual"
    cfg.num_threads = 4
    cfg.min_part_size = 256 * 1024
    cfg.verify_size = True
    cfg.max_retries = 6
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
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


# ---------------------------------------------------------------------------
# Local range server whose behavior can differ per source interface
# ---------------------------------------------------------------------------

class _BoostServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, data: bytes, **opts):
        super().__init__(("127.0.0.1", 0), _BoostHandler)
        self.data = data
        self.etag = opts.get("etag", '"boost-v1"')
        self.support_range = bool(opts.get("support_range", True))
        self.omit_head_length = bool(opts.get("omit_head_length", False))
        self.redirect_start = bool(opts.get("redirect_start", False))
        self.expiring_redirect = bool(opts.get("expiring_redirect", False))
        self.expire_after_final_requests = int(opts.get("expire_after_final_requests", 2))
        self.final_path = "/final?token=abc123"
        self.token_counter = 0
        self.current_token = ""
        self.token_expired = False
        self.final_requests = 0
        self.require_auth = bool(opts.get("require_auth", False))
        self.expected_auth = opts.get("expected_auth", "")
        self.expected_cookie = opts.get("expected_cookie", "")
        self.expected_ua = opts.get("expected_ua", "")
        self.fail_sources = dict(opts.get("fail_sources") or {})
        self.stall_sources = dict(opts.get("stall_sources") or {})
        self.throttle_sources = dict(opts.get("throttle_sources") or {})
        self.bad_cr_sources = set(opts.get("bad_cr_sources") or ())
        self.alternate_sources = set(opts.get("alternate_sources") or ())
        self.rotate_after = int(opts.get("rotate_after", 0))
        self.rotated = False
        self.range_get_count = 0
        self.fail_status_once = int(opts.get("fail_status_once", 0))
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.gets = []          # (source, path, range, headers)
        self.heads = []         # (source, path, headers)
        self.bytes_by_source: dict[str, int] = {}
        self.requests_by_source: dict[str, int] = {}
        self.active_range = 0
        self.peak_range = 0
        self.alt_data = (
            bytes(b ^ 0x5A for b in data)
            if (self.alternate_sources or self.rotate_after)
            else b""
        )

    def handle_error(self, request, client_address):
        # Aborted client sockets are expected in reset/stall/cancel tests.
        pass

    @property
    def url(self) -> str:
        port = self.server_address[1]
        return f"http://127.0.0.1:{port}/file.bin"

    @property
    def start_url(self) -> str:
        port = self.server_address[1]
        return f"http://127.0.0.1:{port}/start"

    def source_bytes(self) -> dict[str, int]:
        with self.lock:
            return dict(self.bytes_by_source)

    def range_sources(self) -> set[str]:
        with self.lock:
            return {
                src
                for src, _path, rng, _headers in self.gets
                if rng and src != "127.0.0.1"
            }


class _BoostHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # silence
        pass

    # -- helpers ---------------------------------------------------------

    def _headers_copy(self) -> dict:
        return {k.lower(): v for k, v in self.headers.items()}

    def _authorized(self) -> bool:
        srv = self.server
        if not srv.require_auth:
            return True
        ok = (
            self.headers.get("Authorization") == srv.expected_auth
            and (not srv.expected_cookie or srv.expected_cookie in self.headers.get("Cookie", ""))
            and (not srv.expected_ua or self.headers.get("User-Agent") == srv.expected_ua)
        )
        if not ok:
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
        return ok

    def _redirect_if_needed(self) -> bool:
        srv = self.server
        if srv.expiring_redirect and not self.path.startswith("/final"):
            with srv.lock:
                srv.token_counter += 1
                srv.current_token = f"t{srv.token_counter}"
                srv.token_expired = False
                srv.final_requests = 0
                loc = f"/final?token={srv.current_token}"
            self.send_response(302)
            self.send_header("Location", loc)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        if srv.redirect_start and not self.path.startswith("/final"):
            self.send_response(302)
            self.send_header("Location", srv.final_path)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        return False

    def _expired_token_rejected(self) -> bool:
        srv = self.server
        if not srv.expiring_redirect or not self.path.startswith("/final"):
            return False
        token = ""
        if "token=" in self.path:
            token = self.path.split("token=", 1)[1].split("&", 1)[0]
        with srv.lock:
            if token != srv.current_token or srv.token_expired:
                reject = True
            else:
                srv.final_requests += 1
                if srv.final_requests >= srv.expire_after_final_requests:
                    srv.token_expired = True
                reject = False
        if reject:
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        return False

    def _fail_reset(self, content_range: str, declared: int) -> None:
        self.send_response(206)
        self.send_header("Content-Range", content_range)
        self.send_header("Content-Length", str(declared))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        try:
            self.wfile.write(b"x" * min(16, declared))
            self.wfile.flush()
        except OSError:
            pass
        self.close_connection = True

    def _write_body(
        self,
        body: bytes,
        *,
        src: str,
        track_range: bool = False,
        stall_seconds: float = 0.0,
    ) -> None:
        srv = self.server
        delay = float(srv.throttle_sources.get(src, 0.0) or 0.0)
        started_active = False
        if track_range:
            with srv.lock:
                srv.active_range += 1
                started_active = True
                srv.peak_range = max(srv.peak_range, srv.active_range)
        try:
            if stall_seconds > 0:
                self.wfile.flush()
                srv.stop_event.wait(stall_seconds)
                return
            if delay <= 0:
                self.wfile.write(body)
                self.wfile.flush()
                with srv.lock:
                    srv.bytes_by_source[src] = srv.bytes_by_source.get(src, 0) + len(body)
                return
            sent = 0
            for offset in range(0, len(body), 64 * 1024):
                if srv.stop_event.is_set():
                    return
                piece = body[offset : offset + 64 * 1024]
                self.wfile.write(piece)
                self.wfile.flush()
                sent += len(piece)
                with srv.lock:
                    srv.bytes_by_source[src] = srv.bytes_by_source.get(src, 0) + len(piece)
                time.sleep(delay)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            if started_active:
                with srv.lock:
                    srv.active_range = max(0, srv.active_range - 1)

    # -- HTTP methods ----------------------------------------------------

    def do_HEAD(self):
        srv = self.server
        src = self.client_address[0]
        with srv.lock:
            srv.heads.append((src, self.path, self._headers_copy()))
        if self._redirect_if_needed():
            return
        if self._expired_token_rejected():
            return
        if not self._authorized():
            return
        self.send_response(200)
        if srv.support_range:
            self.send_header("Accept-Ranges", "bytes")
        if not srv.omit_head_length:
            self.send_header("Content-Length", str(len(srv.data)))
        self.send_header("Content-Type", "application/octet-stream")
        if srv.etag:
            self.send_header("ETag", srv.etag)
        self.end_headers()

    def do_GET(self):
        srv = self.server
        src = self.client_address[0]
        rng = self.headers.get("Range")
        with srv.lock:
            srv.gets.append((src, self.path, rng, self._headers_copy()))
            srv.requests_by_source[src] = srv.requests_by_source.get(src, 0) + 1
        if self._redirect_if_needed():
            return
        if self._expired_token_rejected():
            return
        if not self._authorized():
            return

        # Scripted failure for a particular source interface.
        failure = srv.fail_sources.get(src)
        if failure is not None:
            if callable(failure):
                if failure(self):
                    return
            elif failure == "reset":
                self._fail_reset(
                    *self._parse_range_for_failure(rng, src)
                )
                return
            elif isinstance(failure, int):
                if failure > 0:
                    self.send_response(failure)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

        with srv.lock:
            status_once = srv.fail_status_once
            if status_once > 0:
                srv.fail_status_once -= 1
        if status_once > 0:
            self.send_response(503)
            self.send_header("Retry-After", "0")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if srv.rotate_after:
            with srv.lock:
                srv.range_get_count += 1
                if srv.range_get_count > srv.rotate_after:
                    srv.rotated = True
        rotated = bool(srv.rotated)
        if rng and srv.support_range:
            span = self._parse_range(rng)
            if span is None:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(srv.data)}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = span
            alt = src in srv.alternate_sources or rotated
            if alt:
                body = srv.alt_data[start : end + 1]
            else:
                body = srv.data[start : end + 1]
            cr_start, cr_end = start, end
            if src in srv.bad_cr_sources:
                cr_start = 0
                cr_end = min(len(body) - 1, len(srv.data) - 1)
            self.send_response(206)
            self.send_header(
                "Content-Range", f"bytes {cr_start}-{cr_end}/{len(srv.data)}"
            )
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Type", "application/octet-stream")
            if srv.etag and not alt:
                self.send_header("ETag", srv.etag)
            elif alt:
                self.send_header("ETag", '"boost-alt"')
            self.end_headers()
            stall = float(srv.stall_sources.get(src, 0.0) or 0.0)
            self._write_body(
                body, src=src,
                track_range=(src not in ("127.0.0.1", "::1")),
                stall_seconds=stall,
            )
            return

        # Non-range / range-ignoring response.
        body = srv.alt_data if rotated else srv.data
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        if not srv.omit_head_length:
            self.send_header("Content-Length", str(len(body)))
        else:
            self.send_header("Connection", "close")
            self.close_connection = True
        if srv.support_range:
            self.send_header("Accept-Ranges", "bytes")
        if srv.etag:
            self.send_header("ETag", '"boost-alt"' if rotated else srv.etag)
        self.end_headers()
        stall = float(srv.stall_sources.get(src, 0.0) or 0.0)
        self._write_body(
            body, src=src,
            track_range=bool(rng) and src not in ("127.0.0.1", "::1"),
            stall_seconds=stall,
        )

    def _parse_range(self, rng: str):
        try:
            raw = rng.split("=", 1)[1]
            a, b = raw.split("-", 1)
            start = int(a)
            end = int(b) if b else len(self.server.data) - 1
            end = min(end, len(self.server.data) - 1)
            if start < 0 or start > end or start >= len(self.server.data):
                return None
            return start, end
        except Exception:
            return None

    def _parse_range_for_failure(self, rng, src):
        if rng and self.server.support_range:
            span = self._parse_range(rng)
            if span:
                start, end = span
                return f"bytes {start}-{end}/{len(self.server.data)}", end - start + 1
        return f"bytes 0-{len(self.server.data) - 1}/{len(self.server.data)}", len(self.server.data)


@contextlib.contextmanager
def boost_server(data: bytes = DATA, **opts):
    srv = _BoostServer(data, **opts)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.stop_event.set()
        srv.shutdown()
        srv.server_close()


@contextlib.contextmanager
def boost_env(paths=(ETH1, ETH2), *, proxy: bool = False):
    """Inject synthetic eligible paths and a deterministic proxy answer."""
    orig_discover = mi.discover_paths
    orig_proxy = mi.proxy_configured
    path_list = list(paths)

    def fake_discover(provider=None, metered_provider=None, enrich_metered=True):
        if provider is not None:
            return orig_discover(
                provider=provider,
                metered_provider=metered_provider,
                enrich_metered=enrich_metered,
            )
        return dedupe_paths(path_list)

    def fake_proxy(config=None):
        if proxy:
            return True
        try:
            getter = getattr(config, "get_proxy_dict", None)
            return bool(callable(getter) and getter())
        except Exception:
            return False

    mi.discover_paths = fake_discover
    mi.proxy_configured = fake_proxy
    try:
        yield
    finally:
        mi.discover_paths = orig_discover
        mi.proxy_configured = orig_proxy


def _download(
    url: str,
    directory: Path,
    *,
    cfg: AppConfig | None = None,
    boost_mode: str = "boost",
    paths=(ETH1, ETH2),
    proxy: bool = False,
    control=None,
    boost_callback=None,
    progress_callback=None,
    verify_checksum: bool = False,
    expected_hash: str | None = None,
    pre_analysis=None,
):
    cfg = cfg or _base_cfg()
    sm = SessionManager(cfg)
    events = []
    controller = DownloadController(cfg, sm, lambda *a, **k: None, show_progress=False)

    def _boost_cb(status):
        events.append(status)
        if boost_callback is not None:
            boost_callback(status)

    try:
        with boost_env(paths, proxy=proxy):
            ok = controller.download_file(
                url,
                directory,
                verify_checksum=verify_checksum,
                expected_hash=expected_hash,
                progress_callback=progress_callback or (lambda c, t: None),
                control=control,
                pre_analysis=pre_analysis,
                status_callback=None,
                path_callback=None,
                smart_callback=None,
                boost_mode=boost_mode,
                boost_callback=_boost_cb,
            )
    finally:
        sm.close()
    return ok, controller, events


def _write_cfg(**overrides) -> AppConfig:
    return _base_cfg(**overrides)


# ---------------------------------------------------------------------------
# Discovery / policy / routing primitives
# ---------------------------------------------------------------------------

class DiscoveryPolicyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="n13-boost-unit-"))
        clear_discovery_cache()

    def test_config_defaults_off_and_backward_compatible(self):
        cfg = AppConfig()
        self.assertFalse(cfg.boost_auto)
        self.assertFalse(cfg.boost_allow_metered)
        legacy = AppConfig.from_dict({"download_dir": str(self.tmp), "num_threads": 4})
        self.assertFalse(legacy.boost_auto)
        self.assertFalse(legacy.boost_allow_metered)
        self.assertIn("boost_auto", legacy.to_dict())
        enabled = AppConfig.from_dict({"boost_auto": True, "boost_allow_metered": 1})
        self.assertTrue(enabled.boost_auto)
        self.assertTrue(enabled.boost_allow_metered)

    def test_adapter_filter_virtual_loopback_disconnected_and_dedupe(self):
        rows = [
            {
                "friendly_name": "vEthernet (Default Switch)",
                "description": "Hyper-V Virtual Ethernet Adapter",
                "if_index": 10, "if_type": 6, "oper_status": 1, "luid": 10,
                "metric": 5, "guid": "{A}", "mac": "aa",
                "unicasts": [("v4:192.168.50.1", 24)], "gateways": ["v4:192.168.50.254"],
            },
            {
                "friendly_name": "Loopback Pseudo-Interface 1",
                "description": "Software Loopback Interface 1",
                "if_index": 1, "if_type": 24, "oper_status": 1, "luid": 1,
                "metric": 1, "guid": "{B}", "mac": "",
                "unicasts": [("v4:127.0.0.1", 8)], "gateways": [],
            },
            {
                "friendly_name": "Disconnected Ethernet",
                "description": "Realtek",
                "if_index": 3, "if_type": 6, "oper_status": 2, "luid": 3,
                "metric": 10, "guid": "{C}", "mac": "cc",
                "unicasts": [("v4:192.168.2.5", 24)], "gateways": ["v4:192.168.2.1"],
            },
            {
                "friendly_name": "Ethernet",
                "description": "Realtek PCIe GbE",
                "if_index": 2, "if_type": 6, "oper_status": 1, "luid": 2,
                "metric": 35, "guid": "{D}", "mac": "dd",
                "unicasts": [("v4:192.168.1.7", 24)], "gateways": ["v4:192.168.1.1"],
            },
            {
                "friendly_name": "Ethernet 2",
                "description": "Remote NDIS Compatible Device",
                "if_index": 20, "if_type": 6, "oper_status": 1, "luid": 20,
                "metric": 25, "guid": "{E}", "mac": "ee",
                "unicasts": [("v4:10.239.219.197", 24)], "gateways": ["v4:10.239.219.11"],
            },
            {
                "friendly_name": "Same Router Copy",
                "description": "Ethernet",
                "if_index": 21, "if_type": 6, "oper_status": 1, "luid": 21,
                "metric": 50, "guid": "{F}", "mac": "ff",
                "unicasts": [("v4:192.168.1.99", 24)], "gateways": ["v4:192.168.1.1"],
            },
        ]
        with patch.object(mi, "_windows_get_adapters", return_value=rows), patch.object(
            mi, "_windows_metered_map",
            return_value=(
                {
                    "d": {"cost": "Unrestricted", "connectivity": "InternetAccess"},
                    "e": {"cost": "Unrestricted", "connectivity": "InternetAccess"},
                },
                True,
            ),
        ):
            paths = discover_paths()
        by_name = {p.name: p for p in paths}
        self.assertFalse(by_name["vEthernet (Default Switch)"].eligible)
        self.assertEqual(by_name["vEthernet (Default Switch)"].reason, "virtual")
        self.assertFalse(by_name["Loopback Pseudo-Interface 1"].eligible)
        self.assertFalse(by_name["Disconnected Ethernet"].eligible)
        self.assertEqual(by_name["Disconnected Ethernet"].reason, "disconnected")
        self.assertTrue(by_name["Ethernet"].eligible)
        self.assertTrue(by_name["Ethernet 2"].eligible)
        self.assertFalse(by_name["Same Router Copy"].eligible)
        self.assertIn(by_name["Same Router Copy"].reason, ("same_uplink", "duplicate"))
        eligible = [p for p in paths if p.eligible]
        self.assertEqual([p.name for p in eligible], ["Ethernet 2", "Ethernet"])
        # USB RNDIS tethering is treated as potentially metered even when the
        # OS reports Unrestricted; ordinary Ethernet remains unmetered.
        self.assertTrue(eligible[0].metered)
        self.assertFalse(eligible[0].metered_known)
        self.assertEqual(eligible[0].kind, "mobile")
        self.assertFalse(eligible[1].metered)
        self.assertTrue(eligible[1].metered_known)

    def test_dedupe_duplicate_address_and_same_uplink(self):
        dup = replace(ETH1, id="eth-dup", ipv4=ETH1.ipv4, gateway="10.0.0.99")
        same_uplink = replace(ETH2, id="eth2b", ipv4="127.0.0.9", gateway=ETH1.gateway)
        paths = dedupe_paths([ETH1, dup, same_uplink])
        kept = [p for p in paths if p.eligible]
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].id, ETH1.id)
        reasons = {p.reason for p in paths if not p.eligible}
        self.assertTrue(reasons <= {"duplicate", "same_uplink"})
        self.assertIn("same_uplink", reasons)

    def test_metered_policy_auto_vs_manual(self):
        metered = replace(ETH2, id="eth2m", name="Mobile Hotspot", metered=True,
                          metered_known=True, kind="mobile")
        cfg = _write_cfg()
        with boost_env([ETH1, metered]):
            auto_paths, reasons = select_boost_paths(cfg, withhold_metered=True)
            manual_paths, _ = select_boost_paths(cfg, withhold_metered=False)
            info = boost_availability(cfg)
            self.assertEqual(len(auto_paths), 1)
            self.assertTrue(any("metered" in r for r in reasons))
            self.assertEqual(len(manual_paths), 2)
            self.assertTrue(info["available"])
            self.assertTrue(info["prompt"])
            self.assertTrue(info["metered_available"])
        cfg.boost_allow_metered = True
        with boost_env([ETH1, metered]):
            # Caller (engine/availability) withdraws metered paths only when
            # the setting disallows them: withhold_metered=False once allowed.
            auto_paths, _ = select_boost_paths(cfg, withhold_metered=False)
            self.assertEqual(len(auto_paths), 2)
            info = boost_availability(cfg)
            self.assertTrue(info["allow_metered"])
        cfg.boost_auto = True
        with boost_env([ETH1, metered]):
            info = boost_availability(cfg)
            self.assertTrue(info["auto"])
            self.assertFalse(info["prompt"])

    def test_usb_tethering_is_conservatively_metered_for_auto_boost(self):
        rows = [
            {
                "friendly_name": "Ethernet",
                "description": "Realtek PCIe GbE",
                "if_index": 2, "ipv6_if_index": 2, "if_type": 6,
                "oper_status": 1, "luid": 2, "metric": 35,
                "guid": "{D}", "mac": "dd",
                "unicasts": [("v4:192.168.1.7", 24)],
                "gateways": ["v4:192.168.1.1"],
            },
            {
                "friendly_name": "Ethernet 2",
                "description": "Remote NDIS Compatible Device",
                "if_index": 20, "ipv6_if_index": 0, "if_type": 6,
                "oper_status": 1, "luid": 20, "metric": 25,
                "guid": "{E}", "mac": "ee",
                "unicasts": [("v4:10.239.219.197", 24)],
                "gateways": ["v4:10.239.219.11"],
            },
        ]
        metered = (
            {
                "d": {"cost": "Unrestricted", "connectivity": "InternetAccess"},
                "e": {"cost": "Unrestricted", "connectivity": "InternetAccess"},
            },
            True,
        )
        cfg = _write_cfg()
        with patch.object(mi, "_windows_get_adapters", return_value=rows), patch.object(
            mi, "_windows_metered_map", return_value=metered
        ), patch.object(mi, "proxy_configured", return_value=False):
            paths = discover_paths()
            rndis = next(p for p in paths if p.name == "Ethernet 2")
            self.assertTrue(rndis.eligible)
            self.assertEqual(rndis.kind, "mobile")
            self.assertTrue(rndis.metered)
            self.assertFalse(rndis.metered_known)
            auto_paths, reasons = select_boost_paths(cfg, withhold_metered=True)
            self.assertEqual([p.name for p in auto_paths], ["Ethernet"])
            self.assertTrue(any("metered" in r for r in reasons))
            manual_paths, _ = select_boost_paths(cfg, withhold_metered=False)
            self.assertEqual(len(manual_paths), 2)
            info = boost_availability(cfg)
            self.assertTrue(info["metered_available"])
            self.assertTrue(info["metered_unknown"])

    def test_active_vpn_or_tunnel_disables_boost(self):
        rows = [
            {
                "friendly_name": "Ethernet",
                "description": "Realtek PCIe GbE",
                "if_index": 2, "ipv6_if_index": 2, "if_type": 6,
                "oper_status": 1, "luid": 2, "metric": 35,
                "guid": "{D}", "mac": "dd",
                "unicasts": [("v4:192.168.1.7", 24)],
                "gateways": ["v4:192.168.1.1"],
            },
            {
                "friendly_name": "Ethernet 2",
                "description": "Remote NDIS Compatible Device",
                "if_index": 20, "ipv6_if_index": 0, "if_type": 6,
                "oper_status": 1, "luid": 20, "metric": 25,
                "guid": "{E}", "mac": "ee",
                "unicasts": [("v4:10.239.219.197", 24)],
                "gateways": ["v4:10.239.219.11"],
            },
            {
                "friendly_name": "WireGuard Tunnel",
                "description": "WireGuard Tunnel",
                "if_index": 30, "ipv6_if_index": 30, "if_type": 6,
                "oper_status": 1, "luid": 30, "metric": 5,
                "guid": "{F}", "mac": "",
                "unicasts": [("v4:10.0.0.2", 24)],
                "gateways": ["v4:10.0.0.1"],
            },
        ]
        metered = (
            {
                "d": {"cost": "Unrestricted", "connectivity": "InternetAccess"},
                "e": {"cost": "Unrestricted", "connectivity": "InternetAccess"},
            },
            True,
        )
        cfg = _write_cfg()
        with patch.object(mi, "_windows_get_adapters", return_value=rows), patch.object(
            mi, "_windows_metered_map", return_value=metered
        ), patch.object(mi, "proxy_configured", return_value=False):
            paths = discover_paths()
            vpn = next(p for p in paths if p.name == "WireGuard Tunnel")
            self.assertFalse(vpn.eligible)
            self.assertEqual(vpn.reason, "vpn")
            selected, reasons = select_boost_paths(cfg)
            self.assertEqual(selected, [])
            self.assertIn("vpn", reasons)
            info = boost_availability(cfg)
            self.assertFalse(info["available"])
            self.assertFalse(info["prompt"])
            self.assertTrue(info["vpn"])
            self.assertEqual(info["reason"], "vpn")
            self.assertEqual(info["connections"], [])

        # Provider-supplied paths are normalized the same way, and the router
        # preparation fails closed instead of using the physical adapters.
        vpn_path = replace(
            ETH1, id="vpn", name="WireGuard Tunnel",
            description="WireGuard Tunnel",
        )
        with patch.object(mi, "proxy_configured", return_value=False):
            paths = discover_paths(provider=lambda: [ETH1, ETH2, vpn_path])
            self.assertEqual(
                next(p for p in paths if p.id == "vpn").reason, "vpn"
            )
            selected, reasons = select_boost_paths(
                cfg, provider=lambda: [ETH1, ETH2, vpn_path]
            )
            self.assertEqual(selected, [])
            self.assertIn("vpn", reasons)
            sm = SessionManager(cfg)
            try:
                with boost_server(DATA) as srv:
                    router = create_boost_router(
                        config=cfg,
                        session_manager=sm,
                        url=srv.url,
                        mode="boost",
                        provider=lambda: [ETH1, ETH2, vpn_path],
                    )
                    self.assertIsNone(router)
            finally:
                sm.close()

    def test_disconnected_vpn_adapter_does_not_disable_boost(self):
        rows = [
            {
                "friendly_name": "Ethernet",
                "description": "Realtek PCIe GbE",
                "if_index": 2, "ipv6_if_index": 2, "if_type": 6,
                "oper_status": 1, "luid": 2, "metric": 35,
                "guid": "{D}", "mac": "dd",
                "unicasts": [("v4:192.168.1.7", 24)],
                "gateways": ["v4:192.168.1.1"],
            },
            {
                "friendly_name": "Ethernet 2",
                "description": "Remote NDIS Compatible Device",
                "if_index": 20, "ipv6_if_index": 0, "if_type": 6,
                "oper_status": 1, "luid": 20, "metric": 25,
                "guid": "{E}", "mac": "ee",
                "unicasts": [("v4:10.239.219.197", 24)],
                "gateways": ["v4:10.239.219.11"],
            },
            {
                "friendly_name": "WireGuard Tunnel",
                "description": "WireGuard Tunnel",
                "if_index": 30, "ipv6_if_index": 30, "if_type": 6,
                "oper_status": 2, "luid": 30, "metric": 5,
                "guid": "{F}", "mac": "",
                "unicasts": [], "gateways": [],
            },
        ]
        metered = (
            {
                "d": {"cost": "Unrestricted", "connectivity": "InternetAccess"},
                "e": {"cost": "Unrestricted", "connectivity": "InternetAccess"},
            },
            True,
        )
        with patch.object(mi, "_windows_get_adapters", return_value=rows), patch.object(
            mi, "_windows_metered_map", return_value=metered
        ), patch.object(mi, "proxy_configured", return_value=False):
            paths = discover_paths()
            vpn = next(p for p in paths if p.name == "WireGuard Tunnel")
            self.assertFalse(vpn.eligible)
            self.assertNotEqual(vpn.reason, "vpn")
            selected, reasons = select_boost_paths(_write_cfg())
            self.assertEqual(len(selected), 2)
            self.assertNotIn("vpn", reasons)

    def test_path_session_cache_invalidates_on_config_change(self):
        cfg = _write_cfg()
        sm = SessionManager(cfg)
        try:
            first = sm.get_path_session(ETH1, socket.AF_INET)
            self.assertIsNotNone(first)
            self.assertEqual(len(sm._path_sessions), 1)
            sm.configure(_write_cfg(user_agent="N13-Test/2.0"))
            self.assertEqual(sm._path_sessions, {})
            second = sm.get_path_session(ETH1, socket.AF_INET)
            self.assertIsNotNone(second)
            self.assertIsNot(first, second)
        finally:
            sm.close()

    def test_router_concurrent_operations_are_thread_safe(self):
        runtimes = [
            _PathRuntime(ETH1, socket.AF_INET, "", object(), "127.0.0.2"),
            _PathRuntime(ETH2, socket.AF_INET, "", object(), "127.0.0.3"),
        ]
        router = BoostRouter(
            runtimes, on_status=lambda _s: None, status_interval=0.01
        )
        errors = []

        def worker():
            try:
                for i in range(150):
                    route = router.choose_route()
                    if route is not None:
                        router.record_bytes(route.path_id, 1024)
                        router.mark_success(route.path_id)
                        if i % 40 == 0:
                            router.mark_failure(route.path_id, "network")
                    router.snapshot()
                    router.emit_status()
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertFalse(any(t.is_alive() for t in threads), "router deadlock")
        self.assertEqual(errors, [])

    def test_router_status_counts_retrying_path_as_healthy(self):
        clock = [0.0]

        def now():
            return clock[0]

        runtimes = [
            _PathRuntime(ETH1, socket.AF_INET, "", object(), "127.0.0.2"),
            _PathRuntime(ETH2, socket.AF_INET, "", object(), "127.0.0.3"),
        ]
        router = BoostRouter(
            runtimes, clock=now, status_interval=0.01
        )
        router.mark_failure("eth1", "network")  # cooldown until 4.0
        clock[0] = 5.0
        router.mark_failure("eth2", "network")  # eth1 cooldown elapsed
        self.assertFalse(router.fallback_latched)
        snap = router.snapshot()
        self.assertEqual(snap["state"], "continuing_on_one")
        self.assertTrue(snap["active"])
        route = router.choose_route()
        self.assertIsNotNone(route)
        self.assertEqual(route.path_id, "eth1")

    def test_ipv6_bound_path_session_and_verify_reach_local_ipv6_server(self):
        class V6Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                body = b"hello-v6"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        class V6Server(ThreadingHTTPServer):
            address_family = socket.AF_INET6
            daemon_threads = True

        srv = V6Server(("::1", 0), V6Handler)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        url = f"http://[::1]:{srv.server_address[1]}/x"
        cfg = _write_cfg()
        sm = SessionManager(cfg)
        path = NetworkPath(
            id="v6", name="IPv6 Loopback", ipv6="::1", synthetic=True
        )
        try:
            info = verify_path(
                path, "::1", int(srv.server_address[1]), timeout=2.0
            )
            self.assertEqual(info["family"], socket.AF_INET6)
            sess = sm.get_path_session(path, socket.AF_INET6)
            self.assertIsNotNone(sess)
            resp = sess.get(url, timeout=5)
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.content, b"hello-v6")
        finally:
            sm.close()
            srv.shutdown()
            srv.server_close()

    def test_ipv6_uses_ipv6_interface_index(self):
        path = replace(
            ETH1,
            id="v6idx",
            ipv4="",
            ipv6="2001:db8::1",
            if_index=2,
            ipv6_if_index=22,
            synthetic=False,
        )
        self.assertEqual(path.interface_index_for(socket.AF_INET), 2)
        self.assertEqual(path.interface_index_for(socket.AF_INET6), 22)
        from core.session import SessionManager

        self.assertEqual(SessionManager._path_if_index(path, socket.AF_INET), 2)
        self.assertEqual(SessionManager._path_if_index(path, socket.AF_INET6), 22)
        captured = {}

        def fake_route(p, source_ip, dest_ip, *, if_index=None):
            captured["if_index"] = if_index
            return True, ""

        with patch.object(mi, "_windows_route_matches", side_effect=fake_route):
            info = verify_path(path, "2001:db8::2", 443, connect=False)
        self.assertEqual(info["family"], socket.AF_INET6)
        self.assertEqual(captured["if_index"], 22)

    def test_proxy_disables_boost(self):
        cfg = _write_cfg(proxy_url="http://127.0.0.1:9999")
        with boost_env([ETH1, ETH2]):
            paths, reasons = select_boost_paths(cfg, withhold_metered=False)
            self.assertEqual(paths, [])
            self.assertIn("proxy", reasons)
            info = boost_availability(cfg)
            self.assertFalse(info["available"])
            self.assertFalse(info["prompt"])
            self.assertEqual(info["reason"], "proxy")
        self.assertTrue(proxy_configured(cfg))
        with patch("urllib.request.getproxies", return_value={"https": "http://p:1"}):
            self.assertTrue(proxy_configured(_write_cfg()))
        with patch("urllib.request.getproxies", return_value={"no": "localhost"}):
            self.assertFalse(proxy_configured(_write_cfg()))

    def test_one_connection_never_prompts(self):
        cfg = _write_cfg()
        with boost_env([ETH1]):
            info = boost_availability(cfg)
            self.assertFalse(info["available"])
            self.assertFalse(info["prompt"])
            self.assertEqual(info["connection_count"], 1)
            self.assertEqual(info["reason"], "insufficient_connections")

    def test_ipv4_ipv6_family_selection_is_explicit(self):
        both = replace(ETH1, ipv6="::1")
        self.assertEqual(choose_path_family(both, "127.0.0.1", 80), socket.AF_INET)
        v6only = replace(
            ETH1, id="v6", ipv4="", ipv6="::1", synthetic=True
        )
        self.assertEqual(choose_path_family(v6only, "::1", 80), socket.AF_INET6)
        self.assertEqual(v6only.address_for(socket.AF_INET), "")
        self.assertEqual(v6only.address_for(socket.AF_INET6), "::1")
        # Real (non-synthetic) loopback-only paths are rejected by address rules.
        real_loopback = replace(ETH1, ipv4="127.0.0.2", synthetic=False)
        self.assertEqual(real_loopback.address_for(socket.AF_INET), "")

    def test_windows_route_check_matches_interface(self):
        # Read-only real route check against the machine's own adapters; only
        # runs when two physical eligible adapters exist.
        paths = [p for p in discover_paths() if p.eligible]
        if len(paths) < 2:
            self.skipTest("machine does not expose two physical adapters")
        for path in paths[:2]:
            ok, detail = mi._windows_route_matches(path, path.ipv4, "1.1.1.1")
            self.assertTrue(ok, detail)
            self.assertTrue(path.if_index > 0 and path.luid > 0)

    def test_router_adaptive_weights_and_failover_status(self):
        clock = [100.0]

        def now():
            return clock[0]

        sessions = {"eth1": object(), "eth2": object()}
        runtimes = [
            _PathRuntime(ETH1, socket.AF_INET, "", sessions["eth1"], "127.0.0.2"),
            _PathRuntime(ETH2, socket.AF_INET, "", sessions["eth2"], "127.0.0.3"),
        ]
        events = []
        router = BoostRouter(
            runtimes,
            on_status=events.append,
            clock=now,
            status_interval=0.01,
        )
        # Equal early phase: smooth weighted RR spreads work across both paths.
        picks = [router.choose_route().path_id for _ in range(6)]
        self.assertEqual(picks.count("eth1"), 3)
        self.assertEqual(picks.count("eth2"), 3)
        clock[0] += 3.0
        # Fast path sends 10x the bytes of the slow path in the recent window.
        for _ in range(10):
            router.record_bytes("eth1", 100_000)
        router.record_bytes("eth2", 10_000)
        clock[0] += 0.5
        router.emit_status(force=True)
        picks2 = [router.choose_route().path_id for _ in range(30)]
        self.assertGreater(picks2.count("eth1"), picks2.count("eth2") * 2)
        snap = router.snapshot()
        self.assertEqual(snap["state"], "active")
        self.assertTrue(snap["active"])
        self.assertGreater(snap["combined_speed_bps"], 0)
        names = {c["name"] for c in snap["connections"]}
        self.assertEqual(names, {"Ethernet", "Ethernet 2"})
        self.assertEqual({c["id"] for c in snap["connections"]}, {"eth1", "eth2"})

        # Fail one path: traffic continues on the other with a state event.
        router.mark_failure("eth2", "network")
        self.assertEqual(router.snapshot()["state"], "continuing_on_one")
        self.assertEqual(router.choose_route().path_id, "eth1")
        # Fail the second path: latches fallback to the standard connection.
        router.mark_failure("eth1", "network")
        self.assertIsNone(router.choose_route())
        self.assertTrue(router.fallback_latched)
        self.assertEqual(router.snapshot()["state"], "fallback")
        self.assertTrue(any(e.get("state") == "continuing_on_one" for e in events))
        self.assertTrue(any(e.get("state") == "fallback" for e in events))

    def test_create_router_requires_two_verified_sessions_and_no_proxy(self):
        cfg = _write_cfg()
        with boost_server(DATA) as srv, boost_env([ETH1, ETH2]):
            port = srv.server_address[1]
            sm = SessionManager(cfg)
            try:
                router = create_boost_router(
                    config=cfg, session_manager=sm, url=srv.url, mode="boost",
                    timeout=2.0,
                )
                self.assertIsNotNone(router)
                self.assertEqual(set(router.path_ids()), {"eth1", "eth2"})
                router.stop()
                with boost_env([ETH1, ETH2], proxy=True):
                    none_router = create_boost_router(
                        config=cfg, session_manager=sm, url=srv.url, mode="boost"
                    )
                    self.assertIsNone(none_router)
            finally:
                sm.close()


# ---------------------------------------------------------------------------
# Engine integration (real HTTP transfers over two loopback paths)
# ---------------------------------------------------------------------------

class EngineBoostTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="n13-boost-engine-"))

    def _assert_file(self, path: Path, data: bytes = DATA):
        self.assertTrue(path.exists(), f"missing {path}")
        self.assertEqual(path.stat().st_size, len(data))
        self.assertEqual(_sha(path.read_bytes()), _sha(data))

    def test_disabled_boost_never_discovers_or_touches_paths(self):
        cfg = _write_cfg()
        with boost_server(DATA) as srv:
            with patch.object(
                mi, "discover_paths",
                side_effect=AssertionError("Boost discovery must not run"),
            ):
                ok, _ctl, events = _download(
                    srv.url, self.tmp, cfg=cfg, boost_mode="normal",
                )
            self.assertTrue(ok)
            self.assertEqual(events, [])
            self.assertEqual(srv.range_sources(), set())
            self._assert_file(self.tmp / "file.bin")
        # Default task mode ("") with automatic off also stays normal.
        cfg2 = _write_cfg()
        with boost_server(DATA) as srv:
            with patch.object(
                mi, "discover_paths",
                side_effect=AssertionError("Boost discovery must not run"),
            ):
                ok, _ctl, events = _download(
                    srv.url, self.tmp / "default", cfg=cfg2, boost_mode="",
                )
            self.assertTrue(ok)
            self.assertEqual(events, [])
            self.assertEqual(srv.range_sources(), set())
            self._assert_file(self.tmp / "default" / "file.bin")

    def test_explicit_boost_uses_both_paths_and_reports_status(self):
        cfg = _write_cfg()
        with boost_server(DATA) as srv:
            ok, ctl, events = _download(srv.url, self.tmp, cfg=cfg, boost_mode="boost")
            self.assertTrue(ok, ctl.last_error)
            self.assertEqual(srv.range_sources(), {"127.0.0.2", "127.0.0.3"})
            self.assertLessEqual(srv.peak_range, 4)
            self._assert_file(self.tmp / "file.bin")
        self.assertTrue(events)
        final = events[-1]
        self.assertEqual(final["state"], "active")
        self.assertTrue(final["active"])
        self.assertEqual(final["combined_bytes"], len(DATA))
        names = {c["name"]: c for c in final["connections"]}
        self.assertEqual(set(names), {"Ethernet", "Ethernet 2"})
        self.assertGreater(names["Ethernet"]["bytes"], 0)
        self.assertGreater(names["Ethernet 2"]["bytes"], 0)
        self.assertEqual(
            names["Ethernet"]["bytes"] + names["Ethernet 2"]["bytes"], len(DATA)
        )
        self.assertGreater(final["combined_speed_bps"], 0)

    def test_automatic_mode_requires_setting_and_skips_prompt(self):
        cfg = _write_cfg(boost_auto=True)
        with boost_server(DATA) as srv:
            ok, ctl, events = _download(
                srv.url, self.tmp, cfg=cfg, boost_mode="auto",
            )
            self.assertTrue(ok, ctl.last_error)
            self.assertEqual(srv.range_sources(), {"127.0.0.2", "127.0.0.3"})
            self.assertTrue(events and events[-1]["state"] == "active")
        # Automatic off: explicit "auto" must not activate or pay discovery cost.
        cfg_off = _write_cfg(boost_auto=False)
        with boost_server(DATA) as srv:
            with patch.object(
                mi, "discover_paths",
                side_effect=AssertionError("discovery ran while auto is off"),
            ):
                ok, _ctl, events = _download(
                    srv.url, self.tmp / "off", cfg=cfg_off, boost_mode="auto",
                )
            self.assertTrue(ok)
            self.assertEqual(srv.range_sources(), set())
            self.assertEqual(events, [])
            self._assert_file(self.tmp / "off" / "file.bin")

    def test_metered_path_excluded_from_auto_but_allowed_manual_and_setting(self):
        metered = replace(
            ETH2, id="eth2m", name="Mobile Hotspot", metered=True,
            metered_known=True, kind="mobile",
        )
        cfg = _write_cfg(boost_auto=True, boost_allow_metered=False)
        with boost_server(DATA) as srv:
            ok, ctl, events = _download(
                srv.url, self.tmp / "auto", cfg=cfg, boost_mode="auto",
                paths=(ETH1, metered),
            )
            self.assertTrue(ok, ctl.last_error)
            # Only one non-metered path remains, so normal single-path transfer.
            self.assertEqual(srv.range_sources(), set())
            self.assertTrue(events and events[-1]["state"] == "fallback")
            self._assert_file(self.tmp / "auto" / "file.bin")
        cfg_manual = _write_cfg(boost_auto=False, boost_allow_metered=False)
        with boost_server(DATA) as srv:
            ok, ctl, events = _download(
                srv.url, self.tmp / "manual", cfg=cfg_manual, boost_mode="boost",
                paths=(ETH1, metered),
            )
            self.assertTrue(ok, ctl.last_error)
            # Explicit consent allows the metered path over 127.0.0.3.
            self.assertIn("127.0.0.3", srv.range_sources())
            self.assertIn("127.0.0.2", srv.range_sources())
            self._assert_file(self.tmp / "manual" / "file.bin")
        cfg_allow = _write_cfg(boost_auto=True, boost_allow_metered=True)
        with boost_server(DATA) as srv:
            ok, ctl, _events = _download(
                srv.url, self.tmp / "allow", cfg=cfg_allow, boost_mode="auto",
                paths=(ETH1, metered),
            )
            self.assertTrue(ok, ctl.last_error)
            self.assertEqual(srv.range_sources(), {"127.0.0.2", "127.0.0.3"})
            self._assert_file(self.tmp / "allow" / "file.bin")

    def test_one_path_failure_continues_on_other_and_reports_it(self):
        cfg = _write_cfg(num_threads=4)
        with boost_server(DATA, fail_sources={"127.0.0.3": "reset"}) as srv:
            ok, ctl, events = _download(srv.url, self.tmp, cfg=cfg)
            self.assertTrue(ok, ctl.last_error)
            self._assert_file(self.tmp / "file.bin")
            self.assertIn("127.0.0.2", srv.range_sources())
            # The failing path attempted at least once and then stopped being
            # used for the remainder because it entered failure cooldown.
            self.assertIn("127.0.0.3", srv.range_sources())
            self.assertGreater(
                srv.source_bytes().get("127.0.0.2", 0),
                srv.source_bytes().get("127.0.0.3", 0),
            )
        self.assertTrue(any(e.get("state") == "continuing_on_one" for e in events))
        last = events[-1]
        self.assertEqual(last["state"], "continuing_on_one")
        self.assertTrue(last["active"])

    def test_both_paths_fail_then_standard_connection_finishes(self):
        cfg = _write_cfg(num_threads=4, max_retries=8)
        with boost_server(
            DATA, fail_sources={"127.0.0.2": "reset", "127.0.0.3": "reset"}
        ) as srv:
            ok, ctl, events = _download(srv.url, self.tmp, cfg=cfg)
            self.assertTrue(ok, ctl.last_error)
            self._assert_file(self.tmp / "file.bin")
            self.assertIn("127.0.0.2", srv.range_sources())
            self.assertIn("127.0.0.3", srv.range_sources())
            # Normal fallback requests come from the default loopback source.
            normal_gets = [
                g for g in srv.gets
                if g[0] == "127.0.0.1" and g[2]
            ]
            self.assertTrue(normal_gets, "fallback did not use the normal session")
        self.assertTrue(any(e.get("state") == "fallback" for e in events))
        self.assertEqual(events[-1]["state"], "fallback")
        self.assertFalse(events[-1]["active"])

    def test_no_range_server_uses_unchanged_single_stream_path(self):
        cfg = _write_cfg()
        with boost_server(DATA, support_range=False) as srv:
            ok, ctl, events = _download(srv.url, self.tmp, cfg=cfg)
            self.assertTrue(ok, ctl.last_error)
            self._assert_file(self.tmp / "file.bin")
            self.assertEqual(srv.range_sources(), set())
            # No Boost path carried data when Range is unsupported.
            self.assertEqual(set(srv.source_bytes()), {"127.0.0.1"})
            self.assertTrue(events and events[-1]["state"] == "fallback")
            self.assertEqual(events[-1]["reason"], "range_unsupported")

    def test_unknown_length_falls_back_to_normal(self):
        cfg = _write_cfg()
        with boost_server(DATA, support_range=False, omit_head_length=True) as srv:
            ok, ctl, _events = _download(srv.url, self.tmp, cfg=cfg)
            self.assertTrue(ok, ctl.last_error)
            self._assert_file(self.tmp / "file.bin")
            self.assertEqual(srv.range_sources(), set())

    def test_inconsistent_content_range_falls_back_safely(self):
        cfg = _write_cfg()
        with boost_server(
            DATA, bad_cr_sources={"127.0.0.2", "127.0.0.3"}
        ) as srv:
            ok, ctl, events = _download(srv.url, self.tmp, cfg=cfg)
            self.assertTrue(ok, ctl.last_error)
            self._assert_file(self.tmp / "file.bin")
            # The bounded range paths rejected the wrong Content-Range and the
            # transfer restarted as one normal stream from 127.0.0.1.
            self.assertTrue(any(g[0] == "127.0.0.1" for g in srv.gets))
            self.assertTrue(events and events[-1]["state"] == "fallback")

    def test_entity_conflict_between_paths_falls_back_without_corruption(self):
        cfg = _write_cfg()
        with boost_server(DATA, alternate_sources={"127.0.0.3"}) as srv:
            ok, ctl, events = _download(srv.url, self.tmp, cfg=cfg)
            self.assertTrue(ok, ctl.last_error)
            self._assert_file(self.tmp / "file.bin")
            self.assertTrue(any(e.get("state") == "fallback" for e in events))

    def test_server_file_change_mid_transfer_never_mixes_versions(self):
        cfg = _write_cfg(num_threads=4)
        with boost_server(DATA, rotate_after=1) as srv:
            ok, ctl, events = _download(srv.url, self.tmp, cfg=cfg)
            self.assertTrue(ok, ctl.last_error)
            saved = [
                p for p in self.tmp.iterdir()
                if p.is_file() and not p.name.endswith((".dlstate", ".tmp"))
            ]
            self.assertEqual(len(saved), 1)
            alt = bytes(b ^ 0x5A for b in DATA)
            self.assertEqual(_sha(saved[0].read_bytes()), _sha(alt))
            self.assertTrue(any(e.get("state") == "fallback" for e in events))

    def test_cross_path_difference_without_validators_is_rejected(self):
        cfg = _write_cfg(num_threads=4, verify_size=True)
        with boost_server(
            DATA, etag="", alternate_sources={"127.0.0.3"}
        ) as srv:
            ok, ctl, _events = _download(srv.url, self.tmp, cfg=cfg)
            # Validators cannot prove identity and layout verification catches
            # the mixed bytes; the wrong file must never be left accepted.
            self.assertFalse(ok)
            self.assertTrue(ctl.last_error)
            self.assertFalse((self.tmp / "file.bin").exists())

    def test_range_ignored_by_server_falls_back_to_single_stream(self):
        cfg = _write_cfg()
        # A server that advertises ranges but answers GET with a full 200 body.
        class IgnoringServer(_BoostServer):
            pass

        # Build via handler behavior: fail range support after probe by serving
        # a 200 full body for range requests.  Use a small wrapper handler.
        with boost_server(DATA) as srv:
            orig_do_get = srv.RequestHandlerClass.do_GET
            # Simpler: use bad Content-Range test above; here test 416 generation
            # by temporarily making the range invalid on the wire.
            def do_get(handler):
                if handler.headers.get("Range") and handler.client_address[0] != "127.0.0.1":
                    handler.send_response(200)
                    handler.send_header("Content-Length", str(len(srv.data)))
                    handler.send_header("ETag", srv.etag)
                    handler.end_headers()
                    try:
                        handler.wfile.write(srv.data)
                    except OSError:
                        pass
                    return
                return orig_do_get(handler)
            srv.RequestHandlerClass.do_GET = do_get
            try:
                ok, ctl, events = _download(srv.url, self.tmp, cfg=cfg)
            finally:
                srv.RequestHandlerClass.do_GET = orig_do_get
            self.assertTrue(ok, ctl.last_error)
            self._assert_file(self.tmp / "file.bin")
            self.assertTrue(any(e.get("state") == "fallback" for e in events))

    def test_stalled_path_does_not_delay_completion(self):
        cfg = _write_cfg(num_threads=4, stall_timeout=5.0)
        with boost_server(DATA, stall_sources={"127.0.0.3": 8.0}) as srv:
            started = time.monotonic()
            ok, ctl, events = _download(srv.url, self.tmp, cfg=cfg)
            elapsed = time.monotonic() - started
            self.assertTrue(ok, ctl.last_error)
            self._assert_file(self.tmp / "file.bin")
            self.assertLess(elapsed, 4.5, "stalled path delayed completion")
            self.assertIn("127.0.0.2", srv.range_sources())
            self.assertIn("127.0.0.3", srv.range_sources())
        # The stalled path is cooled down and the status shows continuation.
        self.assertTrue(
            any(e.get("state") in ("continuing_on_one", "active") for e in events)
        )

    def test_slow_path_receives_less_work_than_fast_path(self):
        cfg = _write_cfg(num_threads=4, min_part_size=256 * 1024)
        with boost_server(
            BIG_DATA, throttle_sources={"127.0.0.3": 0.08}
        ) as srv:
            started = time.monotonic()
            ok, ctl, events = _download(srv.url, self.tmp, cfg=cfg)
            elapsed = time.monotonic() - started
            self.assertTrue(ok, ctl.last_error)
            self._assert_file(self.tmp / "file.bin", BIG_DATA)
            bytes_by = srv.source_bytes()
            self.assertIn("127.0.0.2", bytes_by)
            self.assertIn("127.0.0.3", bytes_by)
            self.assertGreater(bytes_by.get("127.0.0.2", 0), bytes_by.get("127.0.0.3", 0))
            self.assertLess(elapsed, 6.0)
            self.assertTrue(events)

    def test_connection_count_stays_within_existing_limit(self):
        cfg = _write_cfg(num_threads=3)
        with boost_server(
            DATA, throttle_sources={"127.0.0.2": 0.015, "127.0.0.3": 0.015}
        ) as srv:
            ok, ctl, _events = _download(srv.url, self.tmp, cfg=cfg)
            self.assertTrue(ok, ctl.last_error)
            self._assert_file(self.tmp / "file.bin")
            self.assertLessEqual(srv.peak_range, 3)
            self.assertGreaterEqual(srv.peak_range, 2)
        # Smart ceiling of 1 connection must disable Boost entirely.
        cfg1 = _write_cfg(
            connection_mode="auto", smart_max_connections=1, num_threads=8
        )
        with boost_server(DATA) as srv:
            ok, ctl, _events = _download(srv.url, self.tmp / "one", cfg=cfg1, boost_mode="auto")
            # Mode "auto" with boost_auto False stays normal; test explicit too.
            self.assertTrue(ok, ctl.last_error)
        cfg1.boost_auto = True
        with boost_server(DATA) as srv:
            ok, ctl, events = _download(
                srv.url, self.tmp / "one-explicit", cfg=cfg1, boost_mode="boost"
            )
            self.assertTrue(ok, ctl.last_error)
            self.assertEqual(srv.range_sources(), set())
            self.assertTrue(events and events[-1]["state"] == "fallback")

    def test_redirect_auth_headers_cookies_respected_on_both_paths(self):
        cfg = _write_cfg(
            http_bearer_token="secret-token",
            cookies="sid=boost-cookie",
            user_agent="N13BoostTest/1.0",
        )
        with boost_server(
            DATA,
            redirect_start=True,
            require_auth=True,
            expected_auth="Bearer secret-token",
            expected_cookie="sid=boost-cookie",
            expected_ua="N13BoostTest/1.0",
        ) as srv:
            ok, ctl, _events = _download(srv.url, self.tmp, cfg=cfg)
            self.assertTrue(ok, ctl.last_error)
            self._assert_file(self.tmp / "file.bin")
            self.assertEqual(srv.range_sources(), {"127.0.0.2", "127.0.0.3"})
            # Transfer uses the resolved final URL with its query token.
            final_gets = [g for g in srv.gets if g[1].startswith("/final")]
            self.assertTrue(final_gets)
            for src, path, rng, headers in final_gets:
                if src in ("127.0.0.2", "127.0.0.3"):
                    self.assertIn("token=abc123", path)
                    self.assertEqual(headers.get("authorization"), "Bearer secret-token")
                    self.assertIn("sid=boost-cookie", headers.get("cookie", ""))
                    self.assertEqual(headers.get("user-agent"), "N13BoostTest/1.0")
                # No bound path walked the redirect chain itself.
                if src in ("127.0.0.2", "127.0.0.3"):
                    self.assertNotEqual(path, "/start")
            start_gets = [g for g in srv.gets if g[1] == "/start"]
            self.assertEqual(len(start_gets), 0, "probe used HEAD; no GET /start")

    def test_expiring_redirect_url_is_refreshed_on_both_paths(self):
        cfg = _write_cfg(num_threads=4)
        with boost_server(
            DATA, expiring_redirect=True, expire_after_final_requests=3
        ) as srv:
            ok, ctl, events = _download(srv.start_url, self.tmp, cfg=cfg)
            self.assertTrue(ok, ctl.last_error)
            saved = [
                p for p in self.tmp.iterdir()
                if p.is_file() and not p.name.endswith((".dlstate", ".tmp"))
            ]
            self.assertEqual(len(saved), 1)
            self._assert_file(saved[0])
            # The probe got token 1; after it expired, boost re-resolved /start
            # to a fresh token and completed over both interfaces.
            start_reqs = [h for h in srv.heads if h[1].startswith("/start")]
            start_gets = [g for g in srv.gets if g[1].startswith("/start")]
            self.assertGreater(srv.token_counter, 1)
            self.assertTrue(start_reqs or start_gets)
            self.assertEqual(srv.range_sources(), {"127.0.0.2", "127.0.0.3"})
            self.assertTrue(events and events[-1]["active"])

    def test_rate_limit_and_server_errors_retry_then_succeed(self):
        cfg = _write_cfg(max_retries=8, retry_delay=0.01, retry_max_delay=0.05)
        with boost_server(DATA, fail_status_once=2) as srv:
            ok, ctl, events = _download(srv.url, self.tmp, cfg=cfg)
            self.assertTrue(ok, ctl.last_error)
            self._assert_file(self.tmp / "file.bin")
            self.assertEqual(srv.range_sources(), {"127.0.0.2", "127.0.0.3"})
            self.assertTrue(events and events[-1]["active"])

    def test_checksum_verification_pass_and_fail_with_boost(self):
        cfg = _write_cfg()
        digest = _sha(DATA)
        with boost_server(DATA) as srv:
            ok, ctl, _events = _download(
                srv.url, self.tmp / "good", cfg=cfg,
                verify_checksum=True, expected_hash=digest,
            )
            self.assertTrue(ok, ctl.last_error)
            self._assert_file(self.tmp / "good" / "file.bin")
        with boost_server(DATA) as srv:
            wrong = "0" * 64
            ok, ctl, _events = _download(
                srv.url, self.tmp / "bad", cfg=cfg,
                verify_checksum=True, expected_hash=wrong,
            )
            self.assertFalse(ok)
            self.assertTrue(ctl.last_error)
            self.assertFalse((self.tmp / "bad" / "file.bin").exists())

    def test_pause_resume_keeps_progress_and_integrity(self):
        cfg = _write_cfg(num_threads=4)
        control = TaskControl()
        progress = {"done": 0, "calls": 0}
        lock = threading.Lock()

        def on_progress(completed, total):
            with lock:
                progress["done"] = completed
                progress["calls"] += 1

        with boost_server(
            DATA, throttle_sources={"127.0.0.2": 0.02, "127.0.0.3": 0.02}
        ) as srv:
            result = {}

            def run():
                result["out"] = _download(
                    srv.url, self.tmp, cfg=cfg, control=control,
                    progress_callback=on_progress,
                )

            thread = threading.Thread(target=run)
            thread.start()
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and progress["done"] < 200_000:
                time.sleep(0.01)
            self.assertGreater(progress["done"], 0)
            control.pause()
            time.sleep(0.15)
            paused_at = progress["done"]
            time.sleep(0.45)
            self.assertLessEqual(abs(progress["done"] - paused_at), 300_000)
            control.resume()
            thread.join(timeout=15)
            self.assertFalse(thread.is_alive(), "paused download did not finish")
            ok, ctl, events = result["out"]
            self.assertTrue(ok, ctl.last_error)
            self._assert_file(self.tmp / "file.bin")
            self.assertEqual(srv.range_sources(), {"127.0.0.2", "127.0.0.3"})
            self.assertTrue(events and events[-1]["active"])

    def test_cancel_saves_state_and_resume_completes_without_reprompt(self):
        cfg = _write_cfg(num_threads=4)
        control = TaskControl()
        progress = {"done": 0}
        with boost_server(
            DATA, throttle_sources={"127.0.0.2": 0.03, "127.0.0.3": 0.03}
        ) as srv:
            worker = threading.Thread(
                target=lambda: _download(
                    srv.url, self.tmp, cfg=cfg, control=control,
                    progress_callback=lambda c, t: progress.__setitem__("done", c),
                ),
                daemon=True,
            )
            worker.start()
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and progress["done"] < 100_000:
                time.sleep(0.01)
            control.cancel()
            worker.join(timeout=10)
            self.assertFalse(worker.is_alive(), "cancelled download did not stop")
            state_path = self.tmp / ("file.bin" + cfg.state_extension)
            self.assertTrue(state_path.exists())
            # Resume the same download (same stored URL/task mode "boost").
            ok, ctl, events = _download(
                srv.url, self.tmp, cfg=cfg, boost_mode="boost"
            )
            self.assertTrue(ok, ctl.last_error)
            self._assert_file(self.tmp / "file.bin")
            self.assertTrue(events and events[-1]["active"])

    def test_boost_sessions_are_closed_with_session_manager(self):
        cfg = _write_cfg()
        sm = SessionManager(cfg)
        with boost_server(DATA) as srv, boost_env([ETH1, ETH2]):
            router = create_boost_router(
                config=cfg, session_manager=sm, url=srv.url, mode="boost",
                timeout=2.0,
            )
            self.assertIsNotNone(router)
            self.assertTrue(sm._path_sessions)
            sm.close()
            self.assertEqual(sm._path_sessions, {})
            self.assertIsNone(sm._session)
            self.assertIsNone(sm._probe_session)


# ---------------------------------------------------------------------------
# API / persistence / queue integration
# ---------------------------------------------------------------------------

class BoostPersistenceAndApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="n13-boost-api-"))
        self.snapshots = []

    def test_schema_migration_adds_boost_mode_to_legacy_db(self):
        from core.db import Database

        db_path = self.tmp / "legacy.db"
        db = Database(db_path)
        # Simulate an old v5 database with the required baseline columns.
        from core.migrations import _BASELINE_STATEMENTS, _migrate_to_2, _migrate_to_3, _migrate_to_4, _migrate_to_5
        conn = db._conn
        for stmt in _BASELINE_STATEMENTS:
            conn.execute(stmt)
        _migrate_to_2(conn)
        _migrate_to_3(conn)
        _migrate_to_4(conn)
        _migrate_to_5(conn)
        conn.execute("PRAGMA user_version=5")
        conn.commit()
        db.close()
        # Reopen through the ledger-driven migration path.
        from core.db import Database as Db2
        db2 = Db2(db_path)
        self.assertEqual(db2.schema_version(), SCHEMA_VERSION)
        self.assertIn("boost_mode", table_columns(db2._conn, "tasks"))
        db2.close()

    def test_task_manager_persists_boost_mode_and_restores_without_prompt(self):
        from ui.common import DownloadRequest, TaskManager

        class DummyRunner:
            last_error = ""

            def analyze(self, task_id, request, control):
                return None

            def download(self, task_id, request, analysis, progress, control,
                         status_callback=None, path_callback=None, smart_callback=None):
                return True

        manager = TaskManager(DummyRunner(), self.tmp, max_concurrent=2)
        tid = manager.add(
            DownloadRequest(
                url="https://example.test/file.bin",
                directory=str(self.tmp / "dl"),
                boost_mode="boost",
            ),
            autostart=False,
        )
        snap = manager.get(tid)
        self.assertEqual(snap.request.boost_mode, "boost")
        self.assertEqual(manager.store.load_task(tid)["boost_mode"], "boost")
        manager.close() if hasattr(manager, "close") else None
        manager2 = TaskManager(DummyRunner(), self.tmp, max_concurrent=2)
        snap2 = manager2.get(tid)
        self.assertIsNotNone(snap2)
        self.assertEqual(snap2.request.boost_mode, "boost")
        # Declining is persisted too, so automatic settings later do not
        # override this download's explicit "normal" choice.
        tid2 = manager2.add(
            DownloadRequest(
                url="https://example.test/file2.bin",
                directory=str(self.tmp / "dl"),
                boost_mode="normal",
            ),
            autostart=False,
        )
        self.assertEqual(manager2.get(tid2).request.boost_mode, "normal")

    def test_task_manager_emits_boost_status_only_for_boost_runners(self):
        from ui.common import DownloadRequest, TaskManager
        from types import SimpleNamespace

        class BoostRunner:
            last_error = ""

            def analyze(self, task_id, request, control):
                return SimpleNamespace(ok=True, total_size=10, supports_range=True,
                                       filename="f.bin", content_type="", server="",
                                       etag="", last_modified="")

            def download(self, task_id, request, analysis, progress, control,
                         status_callback=None, path_callback=None, smart_callback=None,
                         boost_callback=None):
                if boost_callback:
                    boost_callback({
                        "active": True, "state": "active",
                        "combined_speed_bps": 1234, "combined_bytes": 5,
                        "connections": [
                            {"id": "a", "name": "Ethernet", "speed_bps": 700, "state": "active"},
                            {"id": "b", "name": "Ethernet 2", "speed_bps": 534, "state": "active"},
                        ],
                        "failed": [],
                    })
                progress(10, 10)
                return True

        manager = TaskManager(BoostRunner(), self.tmp / "m1", max_concurrent=1)
        tid = manager.add(
            DownloadRequest(url="https://x.test/a.bin",
                            directory=str(self.tmp / "dl"),
                            boost_mode="boost"),
            autostart=True,
        )
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            snap = manager.get(tid)
            if snap.state == TaskStatus.COMPLETED:
                break
            time.sleep(0.02)
        snap = manager.get(tid)
        self.assertEqual(snap.state, TaskStatus.COMPLETED)
        self.assertEqual(snap.boost_status["state"], "active")
        payload = snap.to_dict()
        self.assertIn("boost_status", payload)
        self.assertEqual(payload["boost_status"]["combined_speed_bps"], 1234)

    def test_api_settings_availability_and_add_download_boost_mode(self):
        from ui.api import Api

        cfg = _base_cfg(
            auto_start_server=False,
            download_dir=str(self.tmp / "downloads"),
            download_rules_enabled=False,
        )
        api = Api(cfg, SessionManager(cfg))
        try:
            settings = api.get_settings()
            self.assertFalse(settings["boost_auto"])
            self.assertFalse(settings["boost_allow_metered"])
            self.assertTrue(api.update_settings({
                "boost_auto": True, "boost_allow_metered": True,
            }))
            self.assertTrue(cfg.boost_auto)
            self.assertTrue(cfg.boost_allow_metered)
            self.assertTrue(api.get_settings()["boost_auto"])
            api.update_settings({"boost_auto": False, "boost_allow_metered": False})
            with boost_env([ETH1, ETH2]):
                info = api.get_boost_availability("https://example.test/f.bin")
                self.assertTrue(info["available"])
                self.assertTrue(info["prompt"])
                self.assertFalse(info["auto"])
                self.assertEqual(info["connection_count"], 2)
            # Explicit accepted choice persists on the task.
            tid = api.add_download(
                "https://example.test/boost.bin",
                directory=str(self.tmp / "dl"),
                autostart=False,
                boost_mode="boost",
            )
            snap = api._manager.get(tid)
            self.assertEqual(snap.request.boost_mode, "boost")
            # Declined choice persists as normal.
            tid_n = api.add_download(
                "https://example.test/normal.bin",
                directory=str(self.tmp / "dl"),
                autostart=False,
                boost_mode="normal",
            )
            self.assertEqual(api._manager.get(tid_n).request.boost_mode, "normal")
            # Automatic on + no explicit choice resolves to auto.
            api.update_settings({"boost_auto": True})
            tid_a = api.add_download(
                "https://example.test/auto.bin",
                directory=str(self.tmp / "dl"),
                autostart=False,
            )
            self.assertEqual(api._manager.get(tid_a).request.boost_mode, "auto")
            with boost_env([ETH1, ETH2]):
                info = api.get_boost_availability("https://example.test/auto.bin")
                self.assertTrue(info["auto"])
                self.assertFalse(info["prompt"])
        finally:
            api.shutdown()

    def test_prompt_not_repeated_on_retry_request(self):
        from ui.common import DownloadRequest, TaskManager
        from types import SimpleNamespace

        attempts = {"n": 0}

        class FlakyRunner:
            last_error = ""

            def analyze(self, task_id, request, control):
                return SimpleNamespace(ok=True, total_size=10, supports_range=True,
                                       filename="f.bin", content_type="", server="",
                                       etag="", last_modified="")

            def download(self, task_id, request, analysis, progress, control,
                         status_callback=None, path_callback=None, smart_callback=None):
                attempts["n"] += 1
                return attempts["n"] > 1

        manager = TaskManager(FlakyRunner(), self.tmp / "retry", max_concurrent=1)
        tid = manager.add(
            DownloadRequest(url="https://x.test/retry.bin",
                            directory=str(self.tmp / "dl"),
                            boost_mode="boost"),
            autostart=True,
        )
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and manager.get(tid).state != TaskStatus.FAILED:
            time.sleep(0.02)
        self.assertEqual(manager.get(tid).state, TaskStatus.FAILED)
        manager.retry_task(tid)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and manager.get(tid).state != TaskStatus.COMPLETED:
            time.sleep(0.02)
        snap = manager.get(tid)
        self.assertEqual(snap.state, TaskStatus.COMPLETED)
        # The task's stored Boost consent survives the retry (no new request).
        self.assertEqual(snap.request.boost_mode, "boost")
        self.assertEqual(attempts["n"], 2)


if __name__ == "__main__":
    unittest.main()
