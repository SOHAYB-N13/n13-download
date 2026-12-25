"""Multi-Internet Boost: interface discovery and adaptive multi-path routing.

This module owns the platform-aware half of Multi-Internet Boost.  It never
changes routing tables, interface metrics, DNS or any other system setting: it
only *reads* adapter/route information, binds client sockets to a chosen
interface with standard socket options, verifies that a path really reaches the
target, and schedules byte ranges across the verified paths.

Public surface
--------------
* :class:`NetworkPath` - one eligible (or rejected) Windows network interface.
* :func:`discover_paths` - fast adapter discovery (``GetAdaptersAddresses`` on
  Windows) with optional metered/connectivity enrichment.
* :func:`select_boost_paths` - proxy check, metered policy, dedupe, and limit to
  two independent paths.
* :func:`boost_availability` - non-blocking summary used by the UI prompt and
  Settings page.
* :func:`verify_path` - per-interface DNS, route and TCP reachability check.
* :class:`BoostRouter` - thread-safe adaptive path allocator used by the
  download engine while transferring ranges.
* :func:`create_boost_router` - end-to-end preparation with safe fallback.

Tests can inject synthetic paths through the ``provider`` argument or by
replacing :func:`discover_paths`; no test needs real network adapters.
"""

from __future__ import annotations

import ctypes
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

_IS_WINDOWS = sys.platform == "win32"
_AF_INET = socket.AF_INET
_AF_INET6 = socket.AF_INET6
_IP_UNICAST_IF = 31  # Windows IP_UNICAST_IF / IPV6_UNICAST_IF

#: Maximum independent paths combined for one download.  The product offers a
#: two-connection boost, so keeping the plan at two also keeps status labels
#: and allocation weights simple and predictable.
MAX_BOOST_PATHS = 2

#: Adapter descriptions / names that are never real independent internet
#: uplinks.  GetAdaptersAddresses already omits most virtual adapters, but
#: TAP/WireGuard/Hyper-V style devices can still appear as Ethernet adapters on
#: some systems.
_VIRTUAL_PATTERNS = (
    "virtual",
    "vethernet",
    "hyper-v",
    "vmware",
    "virtualbox",
    "vbox",
    "tap-windows",
    "tap adapter",
    "tap-win",
    "wintun",
    "wireguard",
    "openvpn",
    "npcap",
    "loopback",
    "pseudo",
    "isatap",
    "teredo",
    "6to4",
    "bluetooth",
    "wsl",
    "docker",
    "zerotier",
    "tailscale",
    "hamachi",
    "radmin",
    "net-merge",
    "clash",
    "mihomo",
    "sing-box",
    "sangfor",
    "easyconnect",
    "vpn",
    "wi-fi direct",
    "wifi direct",
    "hosted network",
    "kernel debug",
    "wan miniport",
    "microsoft kernel debug",
    "remote ndis loopback",
)

#: Active adapters matching these names are VPN/tunnel interfaces.  Boost must
#: fail closed when one is active: binding physical interfaces could otherwise
#: bypass the user's VPN for the boosted download.
_VPN_PATTERNS = (
    "tap-windows",
    "tap adapter",
    "tap-win",
    "wintun",
    "wireguard",
    "openvpn",
    "vpn",
    "tailscale",
    "zerotier",
    "hamachi",
    "radmin",
    "sangfor",
    "easyconnect",
    "clash",
    "mihomo",
    "sing-box",
    "tunnel",
    "teredo",
    "isatap",
    "6to4",
)

# Allowed physical interface types (IANA ifType):
#   6   ethernetCsmacd (Ethernet / USB RNDIS / USB tethering)
#   71  ieee80211 (Wi-Fi)
#   243 wwanPP / 244 wwanPP2 (mobile broadband)
_ALLOWED_IF_TYPES = frozenset({6, 71, 243, 244})
_IF_TYPE_ETHERNET = 6
_IF_TYPE_IEEE80211 = 71
_IF_TYPE_LOOPBACK = 24
_IF_TYPE_TUNNEL = 131

_METERED_TTL = 30.0
_METERED_FAILURE_TTL = 5.0

# ---------------------------------------------------------------------------
# Optional Windows API declarations (only loaded on Windows)
# ---------------------------------------------------------------------------

if _IS_WINDOWS:
    _AF_UNSPEC = 0
    _GAA_FLAG_SKIP_ANYCAST = 0x0002
    _GAA_FLAG_SKIP_MULTICAST = 0x0004
    _GAA_FLAG_SKIP_DNS_SERVER = 0x0008
    _GAA_FLAG_INCLUDE_GATEWAYS = 0x0080
    _ERROR_BUFFER_OVERFLOW = 111

    class _SOCKADDR(ctypes.Structure):
        _fields_ = [("sa_family", ctypes.c_ushort), ("sa_data", ctypes.c_ubyte * 26)]

    class _SOCKET_ADDRESS(ctypes.Structure):
        _fields_ = [
            ("lpSockaddr", ctypes.POINTER(_SOCKADDR)),
            ("iSockaddrLength", ctypes.c_int),
        ]

    class _IP_ADAPTER_UNICAST_ADDRESS(ctypes.Structure):
        pass

    _IP_ADAPTER_UNICAST_ADDRESS._fields_ = [
        ("Length", ctypes.c_ulong),
        ("Flags", ctypes.c_uint32),
        ("Next", ctypes.POINTER(_IP_ADAPTER_UNICAST_ADDRESS)),
        ("Address", _SOCKET_ADDRESS),
        ("PrefixOrigin", ctypes.c_int),
        ("SuffixOrigin", ctypes.c_int),
        ("DadState", ctypes.c_int),
        ("ValidLifetime", ctypes.c_ulong),
        ("PreferredLifetime", ctypes.c_ulong),
        ("LeaseLifetime", ctypes.c_ulong),
        ("OnLinkPrefixLength", ctypes.c_ubyte),
    ]

    class _IP_ADAPTER_GATEWAY_ADDRESS(ctypes.Structure):
        pass

    _IP_ADAPTER_GATEWAY_ADDRESS._fields_ = [
        ("Length", ctypes.c_ulong),
        ("Reserved", ctypes.c_uint32),
        ("Next", ctypes.POINTER(_IP_ADAPTER_GATEWAY_ADDRESS)),
        ("Address", _SOCKET_ADDRESS),
    ]

    class _IP_ADAPTER_ADDRESSES(ctypes.Structure):
        pass

    _IP_ADAPTER_ADDRESSES._fields_ = [
        ("Length", ctypes.c_ulong),
        ("IfIndex", ctypes.c_uint32),
        ("Next", ctypes.POINTER(_IP_ADAPTER_ADDRESSES)),
        ("AdapterName", ctypes.c_char_p),
        ("FirstUnicastAddress", ctypes.POINTER(_IP_ADAPTER_UNICAST_ADDRESS)),
        ("FirstAnycastAddress", ctypes.c_void_p),
        ("FirstMulticastAddress", ctypes.c_void_p),
        ("FirstDnsServerAddress", ctypes.c_void_p),
        ("DnsSuffix", ctypes.c_wchar_p),
        ("Description", ctypes.c_wchar_p),
        ("FriendlyName", ctypes.c_wchar_p),
        ("PhysicalAddress", ctypes.c_ubyte * 8),
        ("PhysicalAddressLength", ctypes.c_ulong),
        ("Flags", ctypes.c_ulong),
        ("Mtu", ctypes.c_ulong),
        ("IfType", ctypes.c_ulong),
        ("OperStatus", ctypes.c_int),
        ("Ipv6IfIndex", ctypes.c_ulong),
        ("ZoneIndices", ctypes.c_ulong * 16),
        ("FirstPrefix", ctypes.c_void_p),
        ("TransmitLinkSpeed", ctypes.c_uint64),
        ("ReceiveLinkSpeed", ctypes.c_uint64),
        ("FirstWinsServerAddress", ctypes.c_void_p),
        ("FirstGatewayAddress", ctypes.POINTER(_IP_ADAPTER_GATEWAY_ADDRESS)),
        ("Ipv4Metric", ctypes.c_ulong),
        ("Ipv6Metric", ctypes.c_ulong),
        ("Luid", ctypes.c_uint64),
        ("Dhcpv4Server", _SOCKET_ADDRESS),
        ("CompartmentId", ctypes.c_uint32),
        ("NetworkGuid", ctypes.c_ubyte * 16),
        ("ConnectionType", ctypes.c_int),
        ("TunnelType", ctypes.c_int),
        ("Dhcpv6Server", _SOCKET_ADDRESS),
        ("Dhcpv6ClientDuid", ctypes.c_ubyte * 130),
        ("Dhcpv6ClientDuidLength", ctypes.c_ulong),
        ("Dhcpv6Iaid", ctypes.c_ulong),
    ]

    class _SOCKADDR_INET(ctypes.Union):
        _fields_ = [("raw", ctypes.c_ubyte * 28)]

    class _IP_ADDRESS_PREFIX(ctypes.Structure):
        _fields_ = [
            ("Prefix", _SOCKADDR_INET),
            ("PrefixLength", ctypes.c_ubyte),
        ]

    class _MIB_IPFORWARD_ROW2(ctypes.Structure):
        _fields_ = [
            ("InterfaceLuid", ctypes.c_uint64),
            ("InterfaceIndex", ctypes.c_uint32),
            ("DestinationPrefix", _IP_ADDRESS_PREFIX),
            ("NextHop", _SOCKADDR_INET),
            ("SitePrefixLength", ctypes.c_ubyte),
            ("ValidLifetime", ctypes.c_uint32),
            ("PreferredLifetime", ctypes.c_uint32),
            ("Metric", ctypes.c_uint32),
            ("Protocol", ctypes.c_int),
            ("Loopback", ctypes.c_ubyte),
            ("AutoconfigureAddress", ctypes.c_ubyte),
            ("Publish", ctypes.c_ubyte),
            ("Immortal", ctypes.c_ubyte),
            ("Age", ctypes.c_uint32),
            ("Origin", ctypes.c_int),
        ]

    _iphlpapi = None
    _iphlpapi_lock = threading.Lock()

    def _get_iphlpapi():
        global _iphlpapi
        if _iphlpapi is None:
            with _iphlpapi_lock:
                if _iphlpapi is None:
                    lib = ctypes.WinDLL("iphlpapi", use_last_error=True)
                    fn = lib.GetAdaptersAddresses
                    fn.argtypes = [
                        ctypes.c_ulong,
                        ctypes.c_ulong,
                        ctypes.c_void_p,
                        ctypes.POINTER(_IP_ADAPTER_ADDRESSES),
                        ctypes.POINTER(ctypes.c_ulong),
                    ]
                    fn.restype = ctypes.c_ulong
                    route_fn = lib.GetBestRoute2
                    route_fn.argtypes = [
                        ctypes.c_uint64,
                        ctypes.c_uint32,
                        ctypes.c_void_p,
                        ctypes.c_void_p,
                        ctypes.c_ulong,
                        ctypes.POINTER(_MIB_IPFORWARD_ROW2),
                        ctypes.c_void_p,
                    ]
                    route_fn.restype = ctypes.c_ulong
                    _iphlpapi = (lib, fn, route_fn)
        return _iphlpapi


# ---------------------------------------------------------------------------
# Public data model
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class NetworkPath:
    """One network interface considered (or rejected) for Multi-Internet Boost."""

    id: str
    name: str
    description: str = ""
    if_index: int = 0
    luid: int = 0
    guid: str = ""
    ipv4: str = ""
    ipv6: str = ""
    ipv4_prefix: int = 0
    gateway: str = ""
    gateway_v6: str = ""
    metric: int = 0
    if_type: int = _IF_TYPE_ETHERNET
    kind: str = "ethernet"          # ethernet | wifi | mobile
    metered: bool = False
    metered_known: bool = True
    link_speed_bps: int = 0
    mac: str = ""
    #: Set by the discovery layer (not by tests constructing a path directly).
    eligible: bool = True
    reason: str = ""
    #: When True, skip OS route-table checks during verification.  Synthetic
    #: loopback paths used by tests set this implicitly through if_index=0.
    synthetic: bool = False
    #: Windows IPv6 interface index (may differ from the IPv4 ``if_index``).
    ipv6_if_index: int = 0

    def interface_index_for(self, family: int) -> int:
        """Interface index for *family* (IPv6 has its own Windows index)."""
        if family == _AF_INET6 and int(self.ipv6_if_index or 0) > 0:
            return int(self.ipv6_if_index)
        return int(self.if_index or 0)

    def address_for(self, family: int) -> str:
        """Bind address for *family*, or ``""`` when unavailable."""
        if self.synthetic:
            if family == _AF_INET and self.ipv4:
                return self.ipv4
            if family == _AF_INET6 and self.ipv6:
                return self.ipv6
            return ""
        if family == _AF_INET:
            return self.ipv4 if _is_usable_ipv4(self.ipv4) else ""
        if family == _AF_INET6:
            return self.ipv6 if _is_usable_ipv6(self.ipv6) else ""
        return ""

    def summary(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "ipv4": self.ipv4,
            "ipv6": self.ipv6,
            "metered": bool(self.metered),
            "metered_known": bool(self.metered_known),
            "gateway": self.gateway or self.gateway_v6,
            "ipv6_if_index": int(self.ipv6_if_index or 0),
        }


@dataclass
class BoostRoute:
    """A thread-safe lease handed to one range request."""

    path_id: str
    name: str
    family: int
    session: Any
    bind_address: str
    metered: bool = False


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _normalize_guid(value: object) -> str:
    text = str(value or "").strip().strip("{}").lower()
    return text


def _normalize_ip(value: str) -> str:
    try:
        return str(ipaddress.ip_address(str(value or "").split("%")[0]))
    except ValueError:
        return str(value or "").strip().lower()


def _is_usable_ipv4(value: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(str(value or "").split("%")[0])
    except ValueError:
        return False
    return bool(
        not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_unspecified
        and not addr.is_multicast
    )


def _is_usable_ipv6(value: str) -> bool:
    try:
        addr = ipaddress.IPv6Address(str(value or "").split("%")[0])
    except ValueError:
        return False
    return bool(
        not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_unspecified
        and not addr.is_multicast
    )


def _is_virtual_adapter(name: str, description: str, if_type: int) -> bool:
    if if_type in (_IF_TYPE_LOOPBACK, _IF_TYPE_TUNNEL):
        return True
    if if_type not in _ALLOWED_IF_TYPES:
        return True
    haystack = f"{name or ''} {description or ''}".lower()
    return any(pattern in haystack for pattern in _VIRTUAL_PATTERNS)


def _is_vpn_adapter(name: str, description: str, if_type: int) -> bool:
    """True for VPN/tunnel adapters that must disable Boost when active."""
    if if_type == _IF_TYPE_TUNNEL:
        return True
    haystack = f"{name or ''} {description or ''}".lower()
    return any(pattern in haystack for pattern in _VPN_PATTERNS)


_MOBILE_RE = re.compile(
    r"(?:\b(?:cellular|mobile\s+broadband|wwan|lte|5g|4g|3g)\b|"
    r"wireless\s+wan|\brndis\b|remote\s+ndis|usb\s+tether(?:ing)?|"
    r"\btethering\b|\bandroid\b|\biphone\b)"
)
_WIFI_RE = re.compile(r"(?:wi-?fi|wireless|wlan|802\.11)")


def _kind_for(if_type: int, name: str, description: str) -> str:
    haystack = f"{name or ''} {description or ''}".lower()
    if if_type in (243, 244) or _MOBILE_RE.search(haystack):
        return "mobile"
    if if_type == _IF_TYPE_IEEE80211 or _WIFI_RE.search(haystack):
        return "wifi"
    return "ethernet"


# ---------------------------------------------------------------------------
# Proxy detection
# ---------------------------------------------------------------------------

def proxy_configured(config: Any = None) -> bool:
    """True when a configured or environment/system proxy is in effect.

    A proxy multiplexes all traffic through one upstream socket, so per-interface
    path splitting cannot be proven safe or useful.  Boost falls back to the
    unchanged normal download path in this case.
    """
    try:
        getter = getattr(config, "get_proxy_dict", None)
        if callable(getter) and getter():
            return True
    except Exception:
        pass
    try:
        proxies = urllib.request.getproxies() or {}
    except Exception:
        proxies = {}
    # Any configured proxy scheme (http/https/all/socks/ftp/etc.) disables
    # Boost.  ``no`` is a bypass list, not a proxy.
    for key, value in proxies.items():
        if str(key or "").strip().lower() == "no":
            continue
        if str(value or "").strip():
            return True
    return False


# ---------------------------------------------------------------------------
# Windows adapter discovery
# ---------------------------------------------------------------------------

def _sockaddr_to_text(sa: Any) -> str:
    """Parse one SOCKET_ADDRESS into ``v4:<ip>`` / ``v6:<ip>`` or ``""``."""
    try:
        if not sa.lpSockaddr or int(sa.iSockaddrLength) <= 0:
            return ""
        raw = ctypes.string_at(sa.lpSockaddr, int(sa.iSockaddrLength))
        fam = int.from_bytes(raw[:2], "little")
        if fam == _AF_INET and len(raw) >= 8:
            return "v4:" + socket.inet_ntop(_AF_INET, raw[4:8])
        if fam == _AF_INET6 and len(raw) >= 28:
            ip = socket.inet_ntop(_AF_INET6, raw[8:24])
            scope = int.from_bytes(raw[24:28], "little")
            return f"v6:{ip}%{scope}" if scope else f"v6:{ip}"
    except Exception:
        return ""
    return ""


def _windows_get_adapters() -> List[Dict[str, Any]]:
    """Fast GetAdaptersAddresses call returning plain adapter dictionaries."""
    if not _IS_WINDOWS:
        return []
    try:
        _lib, fn, _route_fn = _get_iphlpapi()
        flags = (
            _GAA_FLAG_INCLUDE_GATEWAYS
            | _GAA_FLAG_SKIP_ANYCAST
            | _GAA_FLAG_SKIP_MULTICAST
            | _GAA_FLAG_SKIP_DNS_SERVER
        )
        size = ctypes.c_ulong(32768)
        buf = (ctypes.c_ubyte * size.value)()
        ret = fn(
            _AF_UNSPEC,
            flags,
            None,
            ctypes.cast(buf, ctypes.POINTER(_IP_ADAPTER_ADDRESSES)),
            ctypes.byref(size),
        )
        if ret == _ERROR_BUFFER_OVERFLOW:
            buf = (ctypes.c_ubyte * max(32768, int(size.value)))()
            ret = fn(
                _AF_UNSPEC,
                flags,
                None,
                ctypes.cast(buf, ctypes.POINTER(_IP_ADAPTER_ADDRESSES)),
                ctypes.byref(size),
            )
        if ret != 0:
            return []
        rows: List[Dict[str, Any]] = []
        ptr = ctypes.cast(buf, ctypes.POINTER(_IP_ADAPTER_ADDRESSES))
        while ptr:
            a = ptr.contents
            unicasts: List[Tuple[str, int]] = []
            u = a.FirstUnicastAddress
            while u:
                text = _sockaddr_to_text(u.contents.Address)
                if text:
                    unicasts.append((text, int(u.contents.OnLinkPrefixLength)))
                u = u.contents.Next
            gateways: List[str] = []
            g = a.FirstGatewayAddress
            while g:
                text = _sockaddr_to_text(g.contents.Address)
                if text:
                    gateways.append(text)
                g = g.contents.Next
            guid = ""
            try:
                guid = (a.AdapterName or b"").decode("ascii", "ignore")
            except Exception:
                guid = ""
            mac = ""
            try:
                mac = bytes(a.PhysicalAddress[: int(a.PhysicalAddressLength)]).hex()
            except Exception:
                mac = ""
            rows.append(
                {
                    "friendly_name": str(a.FriendlyName or ""),
                    "description": str(a.Description or ""),
                    "if_index": int(a.IfIndex or 0),
                    "ipv6_if_index": int(a.Ipv6IfIndex or 0),
                    "if_type": int(a.IfType or 0),
                    "oper_status": int(a.OperStatus or 0),
                    "luid": int(a.Luid or 0),
                    "metric": int(a.Ipv4Metric or a.Ipv6Metric or 0),
                    "ipv4_metric": int(a.Ipv4Metric or 0),
                    "ipv6_metric": int(a.Ipv6Metric or 0),
                    "guid": guid,
                    "mac": mac,
                    "link_speed_bps": int(max(a.ReceiveLinkSpeed or 0, a.TransmitLinkSpeed or 0)),
                    "unicasts": unicasts,
                    "gateways": gateways,
                }
            )
            ptr = a.Next
        return rows
    except Exception:
        return []


# PowerShell 5.1 can call the WinRT connectivity API; PowerShell 7 cannot load
# the WinRT projection reliably.  The query is cached and only started when at
# least two physical adapters are present, so single-connection downloads pay
# no process-spawn cost.
_METERED_SCRIPT = r"""
$ErrorActionPreference = "Stop"
[Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType=WindowsRuntime] > $null
$out = @()
$profiles = [Windows.Networking.Connectivity.NetworkInformation]::GetConnectionProfiles()
foreach ($p in $profiles) {
  $a = $p.NetworkAdapter
  $c = $p.GetConnectionCost()
  $out += [pscustomobject]@{
    adapter = if ($a) { $a.NetworkAdapterId.Guid } else { "" }
    cost = [string]$c.NetworkCostType
    connectivity = [string]$p.GetNetworkConnectivityLevel()
    roaming = [bool]$c.Roaming
    over = [bool]$c.OverDataLimit
    approaching = [bool]$c.ApproachingDataLimit
  }
}
ConvertTo-Json -InputObject ([object[]]$out) -Compress
"""

_metered_lock = threading.Lock()
# Single-flight guard: concurrent cold callers wait for one PowerShell query
# instead of each spawning their own process.
_metered_query_lock = threading.Lock()
_metered_cache: Dict[str, Any] = {
    "at": 0.0, "ok": False, "map": {}, "signature": None,
}


def _powershell_exe() -> str:
    root = os.environ.get("SystemRoot", r"C:\Windows")
    candidate = os.path.join(
        root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
    )
    return candidate


def _run_windows_metered_probe() -> Tuple[Dict[str, Dict[str, Any]], bool]:
    """Run the cached PowerShell 5.1 WinRT connectivity probe once."""
    mapping: Dict[str, Dict[str, Any]] = {}
    ok = False
    if _IS_WINDOWS:
        try:
            script = _METERED_SCRIPT
            encoded = __import__("base64").b64encode(script.encode("utf-16-le")).decode("ascii")
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.run(
                [
                    _powershell_exe(),
                    "-NoProfile",
                    "-NonInteractive",
                    "-OutputFormat",
                    "Text",
                    "-EncodedCommand",
                    encoded,
                ],
                capture_output=True,
                text=True,
                timeout=4.0,
                creationflags=creationflags,
            )
            payload = None
            for line in reversed((proc.stdout or "").splitlines()):
                text = line.strip()
                if text.startswith("[") or text.startswith("{"):
                    try:
                        payload = json.loads(text)
                        break
                    except ValueError:
                        continue
            if payload is None:
                stdout = proc.stdout or ""
                start = stdout.find("[")
                end = stdout.rfind("]")
                if start >= 0 and end > start:
                    try:
                        payload = json.loads(stdout[start : end + 1])
                    except ValueError:
                        payload = None
            if payload is not None:
                entries = payload if isinstance(payload, list) else [payload]
                for entry in entries:
                    if not isinstance(entry, dict) or entry.get("error"):
                        continue
                    key = _normalize_guid(entry.get("adapter"))
                    if not key:
                        continue
                    mapping[key] = entry
                ok = True
        except Exception:
            ok = False
    return mapping, ok


def _windows_metered_map(
    force: bool = False,
    adapter_signature: Optional[Tuple[Tuple[str, int, int, int], ...]] = None,
) -> Tuple[Optional[Dict[str, Dict[str, Any]]], bool]:
    """Return ``(map, ok)`` for adapter GUID -> connection cost metadata.

    ``ok`` is False when the probe could not run; callers then treat metered
    state as unknown (and therefore exclude paths from *automatic* boost unless
    the user explicitly allowed metered connections).  A changed adapter
    signature invalidates the cache immediately (network configuration change)
    instead of waiting for the TTL.
    """
    def _cache_valid() -> bool:
        now = time.monotonic()
        age = now - float(_metered_cache.get("at", 0.0) or 0.0)
        ttl = _METERED_TTL if _metered_cache.get("ok") else _METERED_FAILURE_TTL
        if not _metered_cache.get("at") or age >= ttl:
            return False
        if adapter_signature is not None:
            return _metered_cache.get("signature") == adapter_signature
        return True

    if not force:
        with _metered_lock:
            if _cache_valid():
                return dict(_metered_cache.get("map") or {}), bool(_metered_cache.get("ok"))
    with _metered_query_lock:
        if not force:
            with _metered_lock:
                if _cache_valid():
                    return dict(_metered_cache.get("map") or {}), bool(_metered_cache.get("ok"))
        mapping, ok = _run_windows_metered_probe()
        with _metered_lock:
            _metered_cache["at"] = time.monotonic()
            _metered_cache["ok"] = ok
            _metered_cache["map"] = mapping
            _metered_cache["signature"] = adapter_signature
    return dict(mapping), ok


def clear_discovery_cache() -> None:
    """Forget cached metered metadata (used by tests and manual refresh)."""
    with _metered_query_lock:
        with _metered_lock:
            _metered_cache["at"] = 0.0
            _metered_cache["ok"] = False
            _metered_cache["map"] = {}
            _metered_cache["signature"] = None


def _metered_fields(info: Optional[Dict[str, Any]], map_ok: bool) -> Tuple[bool, bool]:
    """Return ``(metered, known)`` for one adapter profile."""
    if not map_ok or info is None:
        return True, False
    cost = str(info.get("cost") or "").strip().lower()
    if not cost:
        # Missing cost metadata is unknown, never silently "unrestricted".
        return True, False
    over = bool(info.get("over"))
    roaming = bool(info.get("roaming"))
    approaching = bool(info.get("approaching"))
    cost_metered = cost != "unrestricted"
    return bool(cost_metered or over or roaming or approaching), True


def _adapter_row_to_path(row: Dict[str, Any], metered_info: Optional[Dict[str, Any]], map_ok: bool) -> NetworkPath:
    name = str(row.get("friendly_name") or row.get("description") or "Interface").strip()
    desc = str(row.get("description") or "").strip()
    if_type = int(row.get("if_type") or 0)
    if_index = int(row.get("if_index") or 0)
    guid = str(row.get("guid") or "").strip()
    mac = str(row.get("mac") or "").strip()

    ipv4 = ""
    ipv4_prefix = 0
    ipv6 = ""
    for text, prefix in row.get("unicasts") or []:
        if text.startswith("v4:"):
            candidate = text[3:]
            if not ipv4 and _is_usable_ipv4(candidate):
                ipv4 = candidate
                ipv4_prefix = int(prefix or 0)
        elif text.startswith("v6:"):
            candidate = text[3:].split("%")[0]
            if not ipv6 and _is_usable_ipv6(candidate):
                ipv6 = candidate

    gateway_v4 = ""
    gateway_v6 = ""
    for text in row.get("gateways") or []:
        if text.startswith("v4:") and not gateway_v4:
            gateway_v4 = text[3:]
        elif text.startswith("v6:") and not gateway_v6:
            gateway_v6 = text[3:]

    kind = _kind_for(if_type, name, desc)
    metered, known = _metered_fields(metered_info, map_ok)
    if kind == "mobile" and not metered:
        # USB tethering / WWAN adapters are mobile data even when Windows
        # reports the connection cost as Unrestricted.  Treat that as unknown
        # (conservative) so automatic Boost withholds it unless the user
        # explicitly allows metered connections or chooses Boost manually.
        metered, known = True, False
    connectivity = str((metered_info or {}).get("connectivity") or "").strip().lower()

    oper_status = int(row.get("oper_status") or 0)
    reason = ""
    if oper_status == 1 and _is_vpn_adapter(name, desc, if_type):
        # An active VPN/tunnel must disable Boost entirely, not merely be
        # filtered out: otherwise the remaining physical adapters could carry
        # the boosted download outside the VPN.
        reason = "vpn"
    elif _is_virtual_adapter(name, desc, if_type):
        reason = "virtual"
    elif oper_status != 1:
        reason = "disconnected"
    elif not ipv4 and not ipv6:
        reason = "no_address"
    elif not gateway_v4 and not gateway_v6:
        reason = "no_gateway"
    elif metered_info is not None and connectivity and connectivity not in ("internetaccess",):
        reason = "no_internet"
    elif map_ok and metered_info is not None and connectivity not in ("internetaccess",):
        reason = "no_internet"

    return NetworkPath(
        id=f"if-{if_index}" if if_index else f"guid-{_normalize_guid(guid)}",
        name=name,
        description=desc,
        if_index=if_index,
        ipv6_if_index=int(row.get("ipv6_if_index") or 0),
        luid=int(row.get("luid") or 0),
        guid=guid,
        ipv4=ipv4,
        ipv6=ipv6,
        ipv4_prefix=ipv4_prefix,
        gateway=gateway_v4,
        gateway_v6=gateway_v6,
        metric=int(row.get("metric") or 0),
        if_type=if_type,
        kind=kind,
        metered=metered,
        metered_known=known,
        link_speed_bps=int(row.get("link_speed_bps") or 0),
        mac=mac,
        eligible=not bool(reason),
        reason=reason,
    )


# ---------------------------------------------------------------------------
# Dedupe / selection
# ---------------------------------------------------------------------------

def _subnet_key(path: NetworkPath) -> str:
    if not path.ipv4 or not path.ipv4_prefix:
        return ""
    try:
        net = ipaddress.IPv4Interface(f"{path.ipv4}/{int(path.ipv4_prefix)}").network
        return str(net)
    except ValueError:
        return ""


def dedupe_paths(paths: Sequence[NetworkPath]) -> List[NetworkPath]:
    """Mark duplicate interfaces / same-uplink adapters as ineligible.

    Two adapters are considered the same uplink when they expose the same
    adapter identity/address/MAC, the same IPv4 gateway, or the same IPv4
    subnet.  The best candidate (lowest route metric, then highest link speed)
    is kept; duplicates stay in the returned list with ``eligible=False`` and a
    reason so diagnostics and the Settings API can explain them.
    """
    ordered = sorted(
        paths,
        key=lambda p: (
            0 if p.eligible else 1,
            int(p.metric or 10**9),
            -int(p.link_speed_bps or 0),
            p.name.lower(),
        ),
    )
    result: List[NetworkPath] = []
    seen_ids: set = set()
    seen_guid: set = set()
    seen_addr: set = set()
    seen_mac: set = set()
    seen_gateway: set = set()
    seen_gateway6: set = set()
    seen_subnet: set = set()
    for path in ordered:
        if not path.eligible:
            result.append(path)
            continue
        dup_reason = ""
        guid_key = _normalize_guid(path.guid)
        addr_keys = {
            _normalize_ip(a) for a in (path.ipv4, path.ipv6) if str(a or "").strip()
        }
        mac_key = str(path.mac or "").strip().lower()
        gw_key = _normalize_ip(path.gateway) if path.gateway else ""
        gw6_key = _normalize_ip(path.gateway_v6) if path.gateway_v6 else ""
        subnet_key = _subnet_key(path)
        if (
            path.id in seen_ids
            or (guid_key and guid_key in seen_guid)
            or (addr_keys and addr_keys & seen_addr)
            or (mac_key and mac_key in seen_mac)
        ):
            dup_reason = "duplicate"
        elif gw_key and gw_key in seen_gateway:
            dup_reason = "same_uplink"
        elif gw6_key and gw6_key in seen_gateway6:
            dup_reason = "same_uplink"
        elif subnet_key and subnet_key in seen_subnet:
            dup_reason = "same_uplink"
        if dup_reason:
            result.append(
                NetworkPath(
                    **{
                        **path.__dict__,
                        "eligible": False,
                        "reason": dup_reason,
                    }
                )
            )
            continue
        result.append(path)
        seen_ids.add(path.id)
        if guid_key:
            seen_guid.add(guid_key)
        seen_addr.update(addr_keys)
        if mac_key:
            seen_mac.add(mac_key)
        if gw_key:
            seen_gateway.add(gw_key)
        if gw6_key:
            seen_gateway6.add(gw6_key)
        if subnet_key:
            seen_subnet.add(subnet_key)
    return result


def _path_from_provider_item(item: Any) -> NetworkPath:
    if isinstance(item, NetworkPath):
        return item
    if isinstance(item, dict):
        return NetworkPath(**item)
    raise TypeError(f"Unsupported network path item: {type(item)!r}")


def _mark_vpn_path(path: NetworkPath) -> NetworkPath:
    """Mark an eligible provider-supplied VPN/tunnel path as fail-closed."""
    if path.eligible and _is_vpn_adapter(path.name, path.description, path.if_type):
        return NetworkPath(
            **{
                **path.__dict__,
                "eligible": False,
                "reason": "vpn",
            }
        )
    return path


def _adapter_signature(
    rows: Sequence[Dict[str, Any]],
) -> Tuple[Tuple[str, int, int, int], ...]:
    """Identity/state of the adapter set used to invalidate metered cache."""
    return tuple(
        sorted(
            (
                _normalize_guid(row.get("guid")),
                int(row.get("if_index") or 0),
                int(row.get("ipv6_if_index") or 0),
                int(row.get("oper_status") or 0),
            )
            for row in rows
        )
    )


def discover_paths(
    provider: Optional[Callable[[], Iterable[Any]]] = None,
    *,
    metered_provider: Optional[Callable[[], Tuple[Optional[Dict[str, Dict[str, Any]]], bool]]] = None,
    enrich_metered: bool = True,
) -> List[NetworkPath]:
    """Discover candidate interfaces and dedupe them.

    With an injected *provider* the returned ``NetworkPath`` objects are used
    as-is (then deduped).  Without one, Windows adapter discovery runs.  The
    slower metered/connectivity query only runs when at least two physical
    candidates exist, keeping single-connection checks effectively free.
    """
    if provider is not None:
        try:
            items = list(provider() or [])
        except Exception:
            items = []
        paths = [_mark_vpn_path(_path_from_provider_item(item)) for item in items]
        return dedupe_paths(paths)

    if not _IS_WINDOWS:
        return []

    rows = _windows_get_adapters()
    raw_paths = [_adapter_row_to_path(row, None, False) for row in rows]
    # Phase 1: physical/disconnected filtering has already happened; skip the
    # metered process-spawn unless there are at least two candidates left.
    physical = [
        p
        for p in raw_paths
        if p.reason in ("", "no_internet")
    ]
    if enrich_metered and len(physical) >= 2:
        if metered_provider is not None:
            mmap, map_ok = metered_provider()
        else:
            mmap, map_ok = _windows_metered_map(
                adapter_signature=_adapter_signature(rows)
            )
        metered_map = mmap or {}
        enriched: List[NetworkPath] = []
        for row in rows:
            info = metered_map.get(_normalize_guid(row.get("guid")))
            # Only replace metered/connectivity fields; keep other checks.
            new_path = _adapter_row_to_path(row, info, map_ok)
            enriched.append(new_path)
        return dedupe_paths(enriched)
    return dedupe_paths(raw_paths)


def select_boost_paths(
    config: Any,
    *,
    withhold_metered: bool = False,
    provider: Optional[Callable[[], Iterable[Any]]] = None,
    metered_provider: Optional[Callable[[], Tuple[Optional[Dict[str, Dict[str, Any]]], bool]]] = None,
) -> Tuple[List[NetworkPath], List[str]]:
    """Return up to two eligible independent paths for Boost, plus reasons.

    ``withhold_metered`` excludes paths that are (or may be) metered.  Manual
    per-download consent passes ``False`` because the user explicitly opted in;
    automatic Boost passes ``True`` unless ``boost_allow_metered`` is enabled.
    """
    if proxy_configured(config):
        return [], ["proxy"]
    paths = discover_paths(provider=provider, metered_provider=metered_provider)
    if any(path.reason == "vpn" for path in paths):
        return [], ["vpn"]
    reasons: List[str] = []
    selected: List[NetworkPath] = []
    for path in paths:
        if not path.eligible:
            reasons.append(f"{path.name}:{path.reason or 'ineligible'}")
            continue
        if withhold_metered and path.metered:
            reasons.append(f"{path.name}:metered")
            continue
        selected.append(path)
    selected.sort(
        key=lambda p: (
            int(p.metric or 10**9),
            -int(p.link_speed_bps or 0),
            p.name.lower(),
        )
    )
    if len(selected) > MAX_BOOST_PATHS:
        for extra in selected[MAX_BOOST_PATHS:]:
            reasons.append(f"{extra.name}:extra")
        selected = selected[:MAX_BOOST_PATHS]
    return selected, reasons


def boost_availability(
    config: Any,
    *,
    provider: Optional[Callable[[], Iterable[Any]]] = None,
    url: str = "",
) -> Dict[str, Any]:
    """Return the availability/prompt summary consumed by the UI API."""
    proxy = proxy_configured(config)
    paths = discover_paths(provider=provider)
    vpn = any(path.reason == "vpn" for path in paths)
    manual: List[NetworkPath] = []
    excluded: List[str] = []
    if proxy:
        excluded.append("proxy")
    if vpn:
        excluded.append("vpn")
    for path in paths:
        if not path.eligible:
            excluded.append(f"{path.name}:{path.reason or 'ineligible'}")
            continue
        manual.append(path)
    manual.sort(
        key=lambda p: (
            int(p.metric or 10**9),
            -int(p.link_speed_bps or 0),
            p.name.lower(),
        )
    )
    if len(manual) > MAX_BOOST_PATHS:
        excluded.extend(f"{p.name}:extra" for p in manual[MAX_BOOST_PATHS:])
        manual = manual[:MAX_BOOST_PATHS]
    if proxy or vpn:
        # Boost is disabled entirely; do not present physical adapters as
        # usable Boost connections in the settings/prompt summary.
        manual = []
    auto = bool(getattr(config, "boost_auto", False))
    allow_metered = bool(getattr(config, "boost_allow_metered", False))
    available = bool(not proxy and not vpn and len(manual) >= 2)
    metered_paths = [p for p in manual if p.metered]
    return {
        "available": available,
        "auto": auto,
        "prompt": bool(available and not auto),
        "allow_metered": allow_metered,
        "proxy": proxy,
        "vpn": vpn,
        # Availability is interface-level; create_boost_router verifies route
        # and TCP reachability to the actual target before using any path.
        "verified": False,
        "connections": [p.summary() for p in manual],
        "connection_count": len(manual),
        "metered_available": bool(available and metered_paths),
        "metered_unknown": bool(any(not p.metered_known for p in manual)),
        "reason": (
            "proxy"
            if proxy
            else (
                "vpn"
                if vpn
                else ("insufficient_connections" if len(manual) < 2 else "")
            )
        ),
        "excluded": excluded,
    }


# ---------------------------------------------------------------------------
# Route binding / verification
# ---------------------------------------------------------------------------

class BoostPathError(RuntimeError):
    """A path could not be verified or used safely."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail or reason


def _sockaddr_bytes(ip: str, port: int = 0) -> bytes:
    raw = bytearray(28)
    if ":" in ip:
        raw[0:2] = _AF_INET6.to_bytes(2, "little")
        raw[2:4] = socket.htons(port).to_bytes(2, "little")
        raw[8:24] = socket.inet_pton(_AF_INET6, ip.split("%")[0])
    else:
        raw[0:2] = _AF_INET.to_bytes(2, "little")
        raw[2:4] = socket.htons(port).to_bytes(2, "little")
        raw[4:8] = socket.inet_pton(_AF_INET, ip)
    return bytes(raw)


def _windows_route_matches(
    path: NetworkPath,
    source_ip: str,
    dest_ip: str,
    *,
    if_index: Optional[int] = None,
) -> Tuple[bool, str]:
    """Verify Windows' route lookup for *source_ip* -> *dest_ip* uses *path*."""
    route_if_index = int(
        if_index if if_index is not None else path.if_index or 0
    )
    if not _IS_WINDOWS or path.synthetic or route_if_index <= 0:
        return True, ""
    try:
        _lib, _fn, route_fn = _get_iphlpapi()
        dest_sa = _sockaddr_bytes(dest_ip)
        src_sa = _sockaddr_bytes(source_ip)
        dest_buf = (ctypes.c_ubyte * 28).from_buffer_copy(dest_sa)
        src_buf = (ctypes.c_ubyte * 28).from_buffer_copy(src_sa)
        best = (ctypes.c_ubyte * 28)()
        row = _MIB_IPFORWARD_ROW2()
        # Use InterfaceIndex with InterfaceLuid=0: passing a non-zero LUID
        # together with a source sockaddr crashed inside GetBestRoute2 on some
        # Windows builds, whereas the documented index-based lookup is stable.
        ret = route_fn(
            0,
            route_if_index,
            ctypes.cast(src_buf, ctypes.c_void_p),
            ctypes.cast(dest_buf, ctypes.c_void_p),
            0,
            ctypes.byref(row),
            ctypes.cast(best, ctypes.c_void_p),
        )
        if ret != 0:
            return False, f"route lookup failed ({ret})"
        if int(row.InterfaceIndex) != route_if_index:
            return False, (
                f"route uses interface {int(row.InterfaceIndex)}, "
                f"expected {route_if_index}"
            )
        return True, ""
    except Exception as exc:
        return False, f"route check error: {exc}"


def _resolve_destination(host: str, port: int, family: int) -> List[Tuple[Any, ...]]:
    host = str(host or "").strip().strip("[]")
    if not host:
        raise BoostPathError("dns", "empty host")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if (literal.version == 4 and family != _AF_INET) or (
            literal.version == 6 and family != _AF_INET6
        ):
            return []
    try:
        infos = socket.getaddrinfo(host, int(port), family, socket.SOCK_STREAM)
        return list(infos or [])
    except (OSError, ValueError) as exc:
        raise BoostPathError("dns", str(exc)) from exc


def choose_path_family(path: NetworkPath, host: str, port: int) -> int:
    """Pick IPv4 or IPv6 for one path explicitly based on addresses + DNS."""
    candidates: List[int] = []
    if path.ipv4 and (path.synthetic or _is_usable_ipv4(path.ipv4)):
        candidates.append(_AF_INET)
    if path.ipv6 and (path.synthetic or _is_usable_ipv6(path.ipv6)):
        candidates.append(_AF_INET6)
    for family in candidates:
        try:
            if _resolve_destination(host, port, family):
                return family
        except BoostPathError:
            continue
    raise BoostPathError("dns", f"no {host} address for {path.name}")


def verify_path(
    path: NetworkPath,
    host: str,
    port: int,
    *,
    timeout: float = 4.0,
    connect: bool = True,
) -> Dict[str, Any]:
    """Verify DNS, per-interface route and TCP reachability for one path."""
    if not path.eligible:
        raise BoostPathError(path.reason or "ineligible")
    family = choose_path_family(path, host, port)
    bind_ip = path.address_for(family)
    if not bind_ip:
        raise BoostPathError("no_address")
    infos = _resolve_destination(host, port, family)
    if not infos:
        raise BoostPathError("dns")
    # Prefer the first destination address from the family-specific resolver.
    _af, socktype, proto, _canon, sa = infos[0]
    dest_ip = str(sa[0])
    if_index = path.interface_index_for(family)
    route_ok, route_detail = _windows_route_matches(
        path, bind_ip, dest_ip, if_index=if_index
    )
    if not route_ok:
        raise BoostPathError("route", route_detail)
    if not connect:
        return {"family": family, "dest_ip": dest_ip, "bind_ip": bind_ip}
    sock = None
    try:
        sock = socket.socket(family, socktype or socket.SOCK_STREAM, proto or socket.IPPROTO_TCP)
        sock.settimeout(max(0.2, float(timeout or 4.0)))
        if if_index and not path.synthetic and _IS_WINDOWS:
            if family == _AF_INET:
                # Windows IP_UNICAST_IF expects network byte order for IPv4.
                sock.setsockopt(socket.IPPROTO_IP, _IP_UNICAST_IF, socket.htonl(int(if_index)))
            else:
                # IPV6_UNICAST_IF takes the interface index in host byte order.
                sock.setsockopt(socket.IPPROTO_IPV6, _IP_UNICAST_IF, int(if_index))
        if family == _AF_INET6:
            sock.bind((bind_ip, 0, 0, 0))
        else:
            sock.bind((bind_ip, 0))
        sock.connect(sa)
        local = sock.getsockname()
        if _normalize_ip(str(local[0])) != _normalize_ip(bind_ip):
            raise BoostPathError(
                "route",
                f"bound socket reported local address {local[0]}, expected {bind_ip}",
            )
        return {"family": family, "dest_ip": dest_ip, "bind_ip": bind_ip}
    except BoostPathError:
        raise
    except socket.timeout as exc:
        raise BoostPathError("timeout", f"{path.name}: connect timed out") from exc
    except OSError as exc:
        raise BoostPathError("connect", f"{path.name}: {exc}") from exc
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Adaptive multi-path router
# ---------------------------------------------------------------------------

class _PathRuntime:
    __slots__ = (
        "path",
        "family",
        "dest_ip",
        "session",
        "bind_ip",
        "state",
        "failures",
        "consecutive_failures",
        "cooldown_until",
        "last_error",
        "bytes_total",
        "events",
        "requests",
        "successes",
        "current_weight",
    )

    def __init__(
        self,
        path: NetworkPath,
        family: int,
        dest_ip: str,
        session: Any,
        bind_ip: str,
    ) -> None:
        self.path = path
        self.family = family
        self.dest_ip = dest_ip
        self.session = session
        self.bind_ip = bind_ip
        self.state = "active"
        self.failures = 0
        self.consecutive_failures = 0
        self.cooldown_until = 0.0
        self.last_error = ""
        self.bytes_total = 0
        self.events: Deque[Tuple[float, int]] = deque(maxlen=4096)
        self.requests = 0
        self.successes = 0
        self.current_weight = 0.0

    @property
    def id(self) -> str:
        return self.path.id

    @property
    def name(self) -> str:
        return self.path.name

    def recent_speed(self, now: float, started_at: float) -> float:
        cutoff = now - 2.0
        while self.events and self.events[0][0] < cutoff:
            self.events.popleft()
        total = sum(n for _t, n in self.events if _t >= cutoff)
        if total <= 0:
            return 0.0
        window_start = max(started_at, cutoff)
        elapsed = max(0.05, min(2.0, now - window_start))
        return float(total) / elapsed


class BoostRouter:
    """Thread-safe adaptive allocator over verified network paths.

    Workers ask :meth:`choose_route` before every range request.  Allocation
    weights follow recently measured per-path throughput with a conservative
    floor so one path can be probed again, while a stalled/slow/failed path is
    cooled down and stops receiving new work.  The existing range scheduler's
    tail-stealing/watchdog logic remains active on top of this.
    """

    def __init__(
        self,
        runtimes: List[_PathRuntime],
        *,
        on_status: Optional[Callable[[Dict[str, Any]], None]] = None,
        log: Optional[Callable[..., None]] = None,
        clock: Callable[[], float] = time.monotonic,
        status_interval: float = 0.35,
    ) -> None:
        self._runtimes = list(runtimes)
        self._lock = threading.RLock()
        self._clock = clock
        self._started_at = clock()
        self._fallback_latched = False
        self._on_status = on_status
        self._log = log or (lambda *a, **k: None)
        self._status_interval = max(0.05, float(status_interval))
        self._last_status_at = -1e9
        self._last_status_state = ""
        self._closed = False
        with self._lock:
            initial_status = self._prepare_status_locked(force=True)
        self._deliver_status(initial_status)

    # -- introspection ---------------------------------------------------

    @property
    def active(self) -> bool:
        with self._lock:
            return not self._fallback_latched

    @property
    def fallback_latched(self) -> bool:
        with self._lock:
            return self._fallback_latched

    def path_ids(self) -> List[str]:
        return [rt.id for rt in self._runtimes]

    def _healthy_locked(self, now: float) -> List[_PathRuntime]:
        out: List[_PathRuntime] = []
        for rt in self._runtimes:
            if rt.state == "failed":
                if now < rt.cooldown_until:
                    continue
                # Cooldown elapsed: allow one probe request; a failure again
                # increases the next cooldown because consecutive_failures is
                # only cleared by a success.
                rt.state = "active"
            out.append(rt)
        return out

    def _weights_locked(self, available: List[_PathRuntime], now: float) -> List[float]:
        n = len(available)
        if n <= 1:
            return [1.0] * n
        elapsed = now - self._started_at
        if elapsed < 1.5:
            return [1.0] * n
        speeds = [rt.recent_speed(now, self._started_at) for rt in available]
        total = sum(speeds)
        weights: List[float] = []
        if total <= 0.0:
            return [1.0] * n
        for rt, speed in zip(available, speeds):
            if rt.requests <= 0:
                share = 0.5
            elif speed <= 0.0:
                share = 0.04
            else:
                share = speed / total
                # Conservative bounds: a slow path still gets a small probe
                # share, but a much faster path receives most new ranges.
                share = max(0.08, min(0.92, share))
            weights.append(max(0.01, float(share)))
        s = sum(weights) or float(n)
        return [max(0.01, w / s * n) for w in weights]

    def choose_route(self) -> Optional[BoostRoute]:
        """Select a path for the next range request (weighted round-robin)."""
        fallback_message = None
        status = None
        route = None
        with self._lock:
            if self._fallback_latched:
                return None
            now = self._clock()
            available = self._healthy_locked(now)
            if not available:
                fallback_message = self._latch_fallback_locked("all_paths_failed")
                status = self._prepare_status_locked(force=True)
            else:
                if len(available) == 1:
                    chosen = available[0]
                else:
                    weights = self._weights_locked(available, now)
                    for rt, w in zip(available, weights):
                        rt.current_weight += w
                    chosen = max(available, key=lambda rt: rt.current_weight)
                    chosen.current_weight -= sum(weights)
                    if chosen.current_weight < -100.0:
                        chosen.current_weight = -100.0
                chosen.requests += 1
                route = BoostRoute(
                    path_id=chosen.id,
                    name=chosen.name,
                    family=chosen.family,
                    session=chosen.session,
                    bind_address=chosen.bind_ip,
                    metered=bool(chosen.path.metered),
                )
        if fallback_message is not None:
            self._log_fallback(fallback_message)
        self._deliver_status(status)
        return route

    def record_bytes(self, path_id: str, amount: int) -> None:
        if amount <= 0:
            return
        with self._lock:
            rt = self._runtime(path_id)
            if rt is None:
                return
            now = self._clock()
            rt.bytes_total += int(amount)
            rt.events.append((now, int(amount)))

    def mark_success(self, path_id: str) -> None:
        state_changed = False
        status = None
        with self._lock:
            rt = self._runtime(path_id)
            if rt is None:
                return
            rt.successes += 1
            rt.consecutive_failures = 0
            rt.last_error = ""
            if rt.state != "active":
                rt.state = "active"
                state_changed = True
            rt.current_weight = 0.0
            status = self._prepare_status_locked(force=state_changed)
        self._deliver_status(status)

    def mark_failure(self, path_id: str, reason: str = "network") -> None:
        fallback_message = None
        status = None
        with self._lock:
            rt = self._runtime(path_id)
            if rt is None or self._fallback_latched:
                return
            now = self._clock()
            rt.failures += 1
            rt.consecutive_failures += 1
            rt.last_error = str(reason or "network")
            rt.state = "failed"
            base = 2.0 if reason in ("stall", "slow") else 4.0
            cooldown = min(30.0, base * (2 ** min(rt.consecutive_failures - 1, 3)))
            rt.cooldown_until = now + cooldown
            remaining = [other for other in self._runtimes if other is not rt]
            any_other = any(
                other.state != "failed" or now >= other.cooldown_until
                for other in remaining
            )
            if not any_other:
                fallback_message = self._latch_fallback_locked("all_paths_failed")
                status = self._prepare_status_locked(force=True)
            else:
                status = self._prepare_status_locked(force=True)
        if fallback_message is not None:
            self._log_fallback(fallback_message)
        self._deliver_status(status)

    def _latch_fallback_locked(self, reason: str) -> Optional[str]:
        """Latch fallback under the lock and return a log message to emit outside."""
        if self._fallback_latched:
            return None
        self._fallback_latched = True
        names = ", ".join(f"{rt.name}({rt.last_error or reason})" for rt in self._runtimes)
        return (
            "[yellow]Multi-Internet Boost fell back to the standard connection "
            f"({names}).[/yellow]"
        )

    def _log_fallback(self, message: str) -> None:
        try:
            self._log(message)
        except Exception:
            pass

    def _runtime(self, path_id: str) -> Optional[_PathRuntime]:
        for rt in self._runtimes:
            if rt.id == path_id:
                return rt
        return None

    # -- status ----------------------------------------------------------

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> Dict[str, Any]:
        now = self._clock()
        paths: List[Dict[str, Any]] = []
        combined = 0.0
        failed_names: List[str] = []
        for rt in self._runtimes:
            speed = rt.recent_speed(now, self._started_at)
            combined += speed
            state = rt.state
            if state == "failed" and now >= rt.cooldown_until:
                state = "retrying"
            if state == "failed":
                failed_names.append(rt.name)
            paths.append(
                {
                    "id": rt.id,
                    "name": rt.name,
                    "kind": rt.path.kind,
                    "metered": bool(rt.path.metered),
                    "state": state,
                    "speed_bps": int(round(max(0.0, speed))),
                    "bytes": int(rt.bytes_total),
                    "failures": int(rt.failures),
                    "error": rt.last_error,
                }
            )
        # A failed path whose cooldown has elapsed is "retrying" and is
        # eligible for the next request (see _healthy_locked).  Count it as
        # healthy here too, otherwise the status claims "fallback" while the
        # router is still active and will route on that path.
        healthy = [
            rt for rt in self._runtimes
            if rt.state != "failed" or now >= rt.cooldown_until
        ]
        if self._fallback_latched:
            state = "fallback"
            active = False
        elif len(healthy) >= 2:
            state = "active"
            active = True
        elif len(healthy) == 1:
            state = "continuing_on_one"
            active = True
        else:
            state = "fallback"
            active = False
        return {
            "active": bool(active),
            "state": state,
            "combined_speed_bps": int(round(max(0.0, combined))),
            "combined_bytes": int(sum(rt.bytes_total for rt in self._runtimes)),
            "connections": paths,
            "failed": failed_names,
        }

    def _prepare_status_locked(self, force: bool = False) -> Optional[Dict[str, Any]]:
        """Build a status snapshot under the lock if it is due to be emitted."""
        if self._closed or self._on_status is None:
            return None
        now = self._clock()
        snap = self._snapshot_locked()
        changed = snap.get("state") != self._last_status_state
        if not force and not changed and (now - self._last_status_at) < self._status_interval:
            return None
        self._last_status_at = now
        self._last_status_state = str(snap.get("state") or "")
        return snap

    def _deliver_status(self, snap: Optional[Dict[str, Any]]) -> None:
        """Invoke the status callback outside the router lock."""
        if snap is None:
            return
        cb = self._on_status
        if cb is None:
            return
        try:
            cb(snap)
        except Exception:
            pass

    def emit_status(self, force: bool = False) -> Dict[str, Any]:
        with self._lock:
            snap = self._prepare_status_locked(force=force)
            current = snap if snap is not None else self._snapshot_locked()
        self._deliver_status(snap)
        return current

    def latch_fallback(self, reason: str = "fallback") -> None:
        """Stop using Boost paths for this download and report normal fallback."""
        fallback_message = None
        status = None
        with self._lock:
            if self._fallback_latched:
                return
            fallback_message = self._latch_fallback_locked(str(reason or "fallback"))
            status = self._prepare_status_locked(force=True)
        if fallback_message is not None:
            self._log_fallback(fallback_message)
        self._deliver_status(status)

    def stop(self) -> None:
        with self._lock:
            self._closed = True


# ---------------------------------------------------------------------------
# Preparation
# ---------------------------------------------------------------------------

def create_boost_router(
    *,
    config: Any,
    session_manager: Any,
    url: str,
    mode: str = "auto",
    host: Optional[str] = None,
    port: Optional[int] = None,
    provider: Optional[Callable[[], Iterable[Any]]] = None,
    metered_provider: Optional[Callable[[], Tuple[Optional[Dict[str, Dict[str, Any]]], bool]]] = None,
    session_factory: Optional[Callable[[NetworkPath, int], Any]] = None,
    verify: bool = True,
    connect: bool = True,
    timeout: Optional[float] = None,
    on_status: Optional[Callable[[Dict[str, Any]], None]] = None,
    log: Optional[Callable[..., None]] = None,
) -> Optional[BoostRouter]:
    """Discover, filter and verify paths, returning a ready router or None.

    ``mode`` is ``"auto"`` (automatic Boost; metered paths withdrawn unless the
    setting allows them) or ``"boost"`` (explicit per-download consent; metered
    paths allowed).  Any proxy, missing interface, failed route or failed
    connectivity check returns ``None`` so the caller runs the normal path.
    """
    log_fn = log or (lambda *a, **k: None)
    mode_key = str(mode or "auto").strip().lower()
    withhold_metered = bool(
        mode_key != "boost" and not bool(getattr(config, "boost_allow_metered", False))
    )
    paths, reasons = select_boost_paths(
        config,
        withhold_metered=withhold_metered,
        provider=provider,
        metered_provider=metered_provider,
    )
    if len(paths) < 2:
        if reasons:
            log_fn(
                "[dim]Multi-Internet Boost unavailable (%s).[/dim]"
                % ", ".join(reasons[:4])
            )
        return None

    parsed = urlparse(str(url or ""))
    host = host or parsed.hostname or ""
    if port is None:
        port = int(parsed.port or (443 if parsed.scheme == "https" else 80))
    if not host:
        return None
    try:
        verify_timeout = float(
            timeout
            if timeout is not None
            else getattr(config, "probe_connect_timeout", 4.0) or 4.0
        )
    except (TypeError, ValueError):
        verify_timeout = 4.0

    # Resolve/verify/auth sessions in parallel so two paths cost one timeout
    # window rather than two.  Each path gets its own session/pool.
    results: List[Tuple[NetworkPath, Optional[Dict[str, Any]], str]] = []
    if verify:
        def _probe(path: NetworkPath):
            try:
                info = verify_path(
                    path, host, int(port), timeout=verify_timeout, connect=connect
                )
                return path, info, ""
            except BoostPathError as exc:
                return path, None, f"{exc.reason}: {exc.detail}"
            except Exception as exc:  # pragma: no cover - defensive
                return path, None, f"verify: {exc}"

        with ThreadPoolExecutor(max_workers=max(1, len(paths))) as pool:
            for item in pool.map(_probe, paths):
                results.append(item)
    else:
        for path in paths:
            try:
                family = choose_path_family(path, host, int(port))
                bind_ip = path.address_for(family)
                infos = _resolve_destination(host, int(port), family)
                dest_ip = str(infos[0][4][0]) if infos else ""
                results.append(
                    (path, {"family": family, "dest_ip": dest_ip, "bind_ip": bind_ip}, "")
                )
            except BoostPathError as exc:
                results.append((path, None, f"{exc.reason}: {exc.detail}"))

    runtimes: List[_PathRuntime] = []
    failed_messages: List[str] = []
    for path, info, err in results:
        if err or not info:
            failed_messages.append(f"{path.name}: {err or 'unverified'}")
            continue
        family = int(info["family"])
        bind_ip = str(info.get("bind_ip") or path.address_for(family))
        try:
            if session_factory is not None:
                session = session_factory(path, family)
            else:
                session = session_manager.get_path_session(path, family)
        except Exception as exc:
            failed_messages.append(f"{path.name}: session: {exc}")
            continue
        if session is None:
            failed_messages.append(f"{path.name}: session unavailable")
            continue
        runtimes.append(
            _PathRuntime(
                path=path,
                family=family,
                dest_ip=str(info.get("dest_ip") or ""),
                session=session,
                bind_ip=bind_ip,
            )
        )
    if len(runtimes) < 2:
        if failed_messages:
            log_fn(
                "[dim]Multi-Internet Boost unavailable (%s).[/dim]"
                % "; ".join(failed_messages[:3])
            )
        return None
    router = BoostRouter(runtimes, on_status=on_status, log=log_fn)
    log_fn(
        "[cyan]Multi-Internet Boost active: %s[/cyan]"
        % " + ".join(f"{rt.name} ({rt.path.ipv4 or rt.path.ipv6})" for rt in runtimes)
    )
    return router
