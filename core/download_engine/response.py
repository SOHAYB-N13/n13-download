"""Response socket inspection and streaming fragment iteration."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

import requests


def _new_part_pool(max_workers: int) -> ThreadPoolExecutor:
    """Create the executor that runs one download's part transfers.

    Scoped to a single ``download_file`` call so a part thread that is stuck
    on a dead peer can never occupy a worker another download needs.
    """
    return ThreadPoolExecutor(
        max_workers=max_workers,
        thread_name_prefix="n13-dl",
    )


def _response_socket(response):
    """Find the live socket behind a streamed response, or ``None``.

    urllib3 2.x clears ``HTTPConnection.sock`` as soon as a streamed response is
    handed to the caller, so the only reliable route is the ``http.client``
    response underneath: ``raw._fp`` (``HTTPResponse``) -> ``.fp``
    (``BufferedReader``) -> ``.raw`` (``SocketIO``) -> ``._sock``.

    Both layouts are tried because the older one is still valid for
    non-streamed responses.  Returning ``None`` is not an error: the caller
    then leaves the request's own timeout in place.
    """
    raw = getattr(response, "raw", None)
    if raw is None:
        return None
    candidates = []
    try:
        conn = getattr(raw, "_connection", None)
        if conn is not None:
            candidates.append(getattr(conn, "sock", None))
    except Exception:
        pass
    try:
        inner = getattr(getattr(raw, "_fp", None), "fp", None)
        inner = getattr(inner, "raw", None)
        candidates.append(getattr(inner, "_sock", None))
    except Exception:
        pass
    for sock in candidates:
        if sock is not None:
            return sock
    return None


def _iter_response_fragments(response, chunk_size: int):
    """Yield response body fragments as soon as bytes arrive, coalesced lightly.

    ``urllib3.HTTPResponse.read1`` returns whatever one socket read produced
    instead of blocking until a full slice is buffered.  Raw reads are
    coalesced into ~256 KiB pieces (or after ~0.2 s when the link is slow) so
    the download loop sees liveness every few hundred milliseconds and pays
    loop/lock cost at a bounded rate.  Requests without a readable raw stream
    fall back to ``iter_content``.
    """
    raw = getattr(response, "raw", None)
    read1 = getattr(raw, "read1", None)
    if read1 is None:
        yield from response.iter_content(chunk_size)
        return
    max_yield = max(4096, int(chunk_size))
    target_yield = min(256 * 1024, max_yield)
    raw_read = getattr(raw, "read", None)
    acc = bytearray()
    last_yield = time.monotonic()
    started = last_yield
    received = 0
    fast_mode = False
    while True:
        if fast_mode and raw_read is not None:
            try:
                data = raw_read(max_yield, decode_content=True)
            except requests.RequestException:
                raise
            except (KeyboardInterrupt, SystemExit):
                raise
            except Exception as exc:
                raise requests.ConnectionError(str(exc)) from exc
            if not data:
                return
            yield data
            continue
        try:
            data = read1(max_yield, decode_content=True)
        except requests.RequestException:
            raise
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as exc:
            raise requests.ConnectionError(str(exc)) from exc
        if not data:
            if acc:
                yield acc
            return
        acc.extend(data)
        received += len(data)
        now = time.monotonic()
        # On a fast link, switch to buffered reads (fewer Python-level calls
        # and better TCP batching).  Slow links keep read1's liveness; if a
        # fast link later stalls, the watchdog aborts it and the retry starts
        # in slow/liveness mode again.
        if (
            raw_read is not None
            and received >= 512 * 1024
            and now - started >= 0.05
            and received / max(1e-6, now - started) >= 1280 * 1024
        ):
            fast_mode = True
            if acc:
                yielded = acc
                acc = bytearray()
                last_yield = now
                yield yielded
            continue
        if len(acc) >= target_yield or now - last_yield >= 0.2:
            yielded = acc
            acc = bytearray()
            last_yield = now
            yield yielded
