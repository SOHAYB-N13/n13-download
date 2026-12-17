"""HTTP session management.

Builds a single shared :class:`requests.Session` configured from the
application config: realistic browser-like defaults, a sized connection
pool, optional proxy, HTTP authentication (basic + bearer), and cookies.

Two transports exist:

* :attr:`SessionManager.session` — the download transport.  Retry ownership
  belongs to the engine: the urllib3 adapter is configured with no hidden
  transport retries (``total=connect=read=status=0``) so every attempt is
  explicit, bounded, observable and counted by the download controller.
* :attr:`SessionManager.probe_session` — the metadata/probe transport.  It also
  has no hidden transport retries; the probe's own HEAD -> ranged-GET fallback
  is explicit and bounded, so a dead-but-accepting server can never multiply a
  read timeout into a multi-minute gate before a download starts.

A short-TTL DNS cache (60 s) avoids re-resolving the same host for every new
connection while never pinning changing CDN addresses for long.

Both transports are :class:`_GuardedSession` instances, which re-check the
SSRF policy on **every redirect hop** rather than only on the URL the user
supplied — see that class for why the initial URL is exempt.
"""

from __future__ import annotations

import platform
import socket
import threading
import time
from typing import Optional
from urllib.parse import urlparse

import requests
from requests.auth import HTTPBasicAuth

from config.settings import AppConfig
from core.cookies import cookie_header_from_config, resolve_cookie_jar
from core.errors import BlockedURLError
from core.security import check_redirect_target

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# ---------------------------------------------------------------------------
# DNS short-TTL cache — lightweight, thread-safe, never pins addresses long.
# ---------------------------------------------------------------------------

_DNS_TTL = 60.0
_DNS_CACHE: dict = {}
_DNS_LOCK = threading.Lock()
_real_getaddrinfo = socket.getaddrinfo


def _cached_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    """getaddrinfo with a 60-second per-host cache (successes only)."""
    key = (host, port, family, type, proto, flags)
    now = time.monotonic()
    with _DNS_LOCK:
        hit = _DNS_CACHE.get(key)
        if hit is not None and now - hit[0] < _DNS_TTL:
            return hit[1]
    result = _real_getaddrinfo(host, port, family, type, proto, flags)
    with _DNS_LOCK:
        if len(_DNS_CACHE) > 1024:
            _DNS_CACHE.clear()
        _DNS_CACHE[key] = (now, result)
    return result


if not getattr(socket, "_n13_dns_cache_installed", False):
    socket.getaddrinfo = _cached_getaddrinfo
    socket._n13_dns_cache_installed = True  # type: ignore[attr-defined]

# Socket buffer sizes - critical for high-BDP connections.
# Default SO_RCVBUF on most platforms is ~64-256 KB, far too small
# for high-latency/high-bandwidth links.  We set a 4 MB receive buffer
# and 512 KB send buffer (kernel doubles the set value on most systems).
# Applied via socket_options which are set *before* connect().
# These defaults can be overridden via AppConfig.socket_buffer_size.
_SO_RCVBUF_DEFAULT = 4 * 1024 * 1024  # 4 MB
_SO_SNDBUF = 512 * 1024               # 512 KB (send is less critical)
_IS_WINDOWS = platform.system() == "Windows"


def _no_transport_retry():
    """Return the explicit zero-retry policy used by both transports.

    ``requests`` exposes connection pooling and redirects; retrying transient
    failures is owned by the download controller/probe so it can release
    governor and budget slots between attempts, honour Retry-After/origin
    cooldowns, and expose accurate attempt/error counters.  Letting urllib3
    retry internally multiplied a stalled read into 3x the timeout on a real
    throttled server and made the failure unobservable to the controller.
    """
    from urllib3.util.retry import Retry

    return Retry(
        total=0,
        connect=0,
        read=0,
        redirect=0,
        status=0,
        other=0,
        raise_on_status=False,
        allowed_methods=frozenset({"GET", "HEAD"}),
    )


# ---------------------------------------------------------------------------
# Custom adapter — TCP optimisations at the adapter level
# ---------------------------------------------------------------------------

class _OptimisedAdapter(requests.adapters.HTTPAdapter):
    """HTTPAdapter that tunes TCP stack on every connection.

    Sets socket options at the pool-manager level so they apply to every
    connection created by the pool.  This is the correct place: using an
    adapter subclass avoids the previous approach of mutating
    ``HTTPConnectionPool.default_socket_options`` at the *class* level, which
    was a permanent global mutation that affected every requests.Session in the
    process and accumulated duplicate entries on each ``_build_session()`` call.
    """

    def __init__(self, so_rcvbuf: int = 0, **kwargs):
        self._so_rcvbuf = so_rcvbuf
        super().__init__(**kwargs)

    def send(self, *args, **kwargs):  # type: ignore[override]
        return super().send(*args, **kwargs)

    def _build_socket_options(self) -> list:
        import socket as _socket
        rcvbuf = self._so_rcvbuf if self._so_rcvbuf > 0 else _SO_RCVBUF_DEFAULT
        opts = [
            (_socket.IPPROTO_TCP, _socket.TCP_NODELAY, 1),
            (_socket.SOL_SOCKET, _socket.SO_RCVBUF, rcvbuf),
            (_socket.SOL_SOCKET, _socket.SO_SNDBUF, _SO_SNDBUF),
        ]
        if not _IS_WINDOWS:
            opts.append((_socket.IPPROTO_TCP, getattr(_socket, "TCP_QUICKACK", 14), 1))
        return opts

    def init_poolmanager(self, *args, **kwargs):  # type: ignore[override]
        kwargs.setdefault("socket_options", self._build_socket_options())
        super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, proxy, **proxy_kwargs):  # type: ignore[override]
        proxy_kwargs.setdefault("socket_options", self._build_socket_options())
        return super().proxy_manager_for(proxy, **proxy_kwargs)


class _GuardedSession(requests.Session):
    """A session that re-checks the SSRF policy on every redirect hop.

    ``requests`` follows redirects internally, so validating only the URL the
    user supplied leaves the classic bypass wide open: a public link that
    302s to ``http://127.0.0.1:6868/…`` or ``http://169.254.169.254/`` would be
    fetched without any further inspection.

    The guard hooks :meth:`send`, which ``requests`` also uses for each hop
    inside :meth:`resolve_redirects` — so a single override covers the whole
    chain.  The URL the *caller* asked for is deliberately exempt (the probe
    and the transfer layer already validate it, and re-resolving it per part
    would add a DNS lookup to the hot path); only a hop that moves the request
    somewhere else is checked.
    """

    def __init__(self, block_private: bool = True, **kwargs) -> None:
        self._block_private = bool(block_private)
        # Per-thread, because concurrent downloads redirect independently.
        self._entry_url = threading.local()
        super().__init__(**kwargs)

    def request(self, method, url, **kwargs):  # type: ignore[override]
        token = getattr(self._entry_url, "value", None)
        self._entry_url.value = str(url)
        try:
            return super().request(method, url, **kwargs)
        finally:
            self._entry_url.value = token

    def send(self, request, **kwargs):  # type: ignore[override]
        entry = getattr(self._entry_url, "value", None)
        if request.url != entry:
            if self._block_private:
                allowed, reason = check_redirect_target(
                    request.url, block_private=True
                )
                if not allowed:
                    raise BlockedURLError(reason, request.url)
            # A redirect must not bypass origin rate-limit protection on the
            # final destination.  If the hop target is still cooling down,
            # refuse to send it and carry the remaining wait so the controller
            # can honour it instead of retrying in a tight loop.
            try:
                from core.rate_limit import (
                    OriginCooldownError,
                    get_origin_rate_limiter,
                )

                wait = get_origin_rate_limiter().claim_probe(request.url)
                if wait > 0.0:
                    raise OriginCooldownError(request.url, wait)
            except requests.RequestException:
                raise
            except Exception:
                pass
        return super().send(request, **kwargs)


class SessionManager:
    """Lazy, reconfigurable wrapper around :class:`requests.Session`."""

    def __init__(self, config: Optional[AppConfig] = None) -> None:
        self._config = config
        self._session: Optional[requests.Session] = None
        self._probe_session: Optional[requests.Session] = None
        self._fingerprint: Optional[tuple] = None
        # Hosts that answered 401/403 to a request carrying a Referer.  Kept for
        # the life of the manager so every later part and probe for that host
        # skips the doomed attempt.  Per host, not global: a hotlink-gated CDN
        # in the same queue still gets its Referer.
        self._no_referer_hosts: set[str] = set()
        self._no_referer_lock = threading.Lock()

    # -- per-host Referer policy -------------------------------------------

    @staticmethod
    def _host_of(url: str) -> str:
        try:
            return (urlparse(url).hostname or "").lower()
        except (ValueError, TypeError):
            return ""

    def should_omit_referer(self, url: str) -> bool:
        """True when this host has already rejected a Referer-bearing request."""
        host = self._host_of(url)
        if not host:
            return False
        with self._no_referer_lock:
            return host in self._no_referer_hosts

    def mark_no_referer(self, url: str) -> bool:
        """Record that *url*'s host refuses Referer.  True if it was new.

        Called only after a 401/403 on an attempt that actually sent a Referer,
        so a server that gates on authentication is not mistaken for one that
        gates on headers.
        """
        host = self._host_of(url)
        if not host:
            return False
        with self._no_referer_lock:
            if host in self._no_referer_hosts:
                return False
            self._no_referer_hosts.add(host)
            return True

    @staticmethod
    def _fingerprint_of(config: Optional[AppConfig]) -> tuple:
        """The configuration that actually shapes a built session.

        Anything not in here (timeouts, retries, thread counts, scheduling) is
        applied per request and must **not** force a pool rebuild.  Cookies are
        fingerprinted by their *sources* — the resolved ``CookieJar`` is built
        from these fields, and resolving it reads files, which is far too
        expensive to do on every download.
        """
        if config is None:
            return ()
        proxy = config.get_proxy_dict() or {}
        return (
            getattr(config, "user_agent", ""),
            getattr(config, "pool_connections", 0),
            getattr(config, "pool_maxsize", 0),
            getattr(config, "socket_buffer_size", 0),
            tuple(sorted(proxy.items())),
            getattr(config, "http_bearer_token", ""),
            getattr(config, "http_username", ""),
            getattr(config, "http_password", ""),
            getattr(config, "cookie_file", ""),
            getattr(config, "browser_cookies", ""),
            getattr(config, "cookies", ""),
            bool(getattr(config, "block_private_urls", True)),
        )

    def configure(self, config: AppConfig) -> None:
        """Bind (or rebind) a configuration.

        The connection pool is rebuilt **only when a setting that shapes the
        session actually changed**.  It used to be torn down unconditionally,
        which meant every download — and every task starting while another was
        mid-transfer — discarded a warm pool and paid a fresh TCP + TLS
        handshake for its first request.
        """
        fingerprint = self._fingerprint_of(config)
        self._config = config
        if fingerprint == self._fingerprint and (
            self._session is not None or self._probe_session is not None
        ):
            return
        self._fingerprint = fingerprint
        self.close()

    @property
    def session(self) -> requests.Session:
        if self._session is None:
            self._session = self._build_session()
        return self._session

    @property
    def probe_session(self) -> requests.Session:
        """Metadata/probe transport with explicit, engine-owned retry policy."""
        if self._probe_session is None:
            self._probe_session = self._build_session(retry=_no_transport_retry())
        return self._probe_session

    def _build_session(self, retry: Optional[object] = None) -> requests.Session:
        config = self._config
        # A guarded session (not a plain requests.Session) so every redirect
        # hop is re-checked against the SSRF policy.  See _GuardedSession.
        session = _GuardedSession(
            block_private=bool(getattr(config, "block_private_urls", True))
            if config is not None
            else True
        )

        # Realistic browser-like defaults.
        # NOTE: Accept-Encoding is intentionally NOT set here so urllib3
        # can negotiate the optimal encoding with the server.  Setting it
        # manually (especially to "identity") disables urllib3's content
        # negotiation and can cause some CDNs to behave sub-optimally.
        # urllib3 transparently decompresses gzip/deflate/brotli, which
        # adds minimal CPU overhead (~1-2% per 100 MB/s) vs the benefit
        # of proper server-side content negotiation.
        session.headers.update(
            {
                "User-Agent": config.user_agent if config else DEFAULT_USER_AGENT,
                "Accept": "*/*",
                "Accept-Language": "en-US,en;q=0.9",
                "Connection": "keep-alive",
            }
        )

        pool_conn = config.pool_connections if config else 64
        pool_size = config.pool_maxsize if config else 64

        # Transport retries are owned by the engine (see _no_transport_retry).
        # Redirects are followed by requests itself with SSRF checked per hop.
        if retry is None:
            retry = _no_transport_retry()

        so_rcvbuf = config.socket_buffer_size if config else 0
        adapter = _OptimisedAdapter(
            so_rcvbuf=so_rcvbuf,
            pool_connections=pool_conn,
            pool_maxsize=pool_size,
            max_retries=retry,
            pool_block=False,
        )
        session.mount("http://", adapter)
        session.mount("https://", adapter)

        if config is not None:
            self._apply_networking(session, config)

        return session

    @staticmethod
    def _apply_networking(session: requests.Session, config: AppConfig) -> None:
        # --- Proxy ---------------------------------------------------------
        proxies = config.get_proxy_dict()
        if proxies:
            session.proxies.update(proxies)
            session.trust_env = False  # ignore HTTP_PROXY env surprises

        # --- HTTP authentication ------------------------------------------
        # Bearer token takes precedence; basic auth otherwise.
        if config.http_bearer_token:
            token = config.http_bearer_token.strip()
            session.headers["Authorization"] = f"Bearer {token}"
        elif config.http_username:
            session.auth = HTTPBasicAuth(
                config.http_username, config.http_password or ""
            )

        # --- Cookies -------------------------------------------------------
        # A CookieJar (Netscape file / browser import) is the richest source.
        jar = resolve_cookie_jar(config)
        if jar is not None:
            session.cookies.update(jar)
        # A raw header string is applied as a default header and also merged
        # into the session cookie store so redirects keep the cookies.
        header = cookie_header_from_config(config)
        if header:
            session.headers["Cookie"] = header

    def close(self) -> None:
        for attr in ("_session", "_probe_session"):
            s = getattr(self, attr, None)
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
                setattr(self, attr, None)
