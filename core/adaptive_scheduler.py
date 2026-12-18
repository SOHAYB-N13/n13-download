"""Latency- and policy-aware byte-range planning for adaptive downloads.

The legacy :meth:`core.optimizer.SmartOptimizer.segment_count` caps the plan
at ``ceiling * segments_per_connection`` ranges.  That keeps request count
small but makes every range grow linearly with file size, so a 4 GB file is
split into 16 x 256 MB ranges.  If one connection is slow or stalls, every
other connection finishes and idles while one worker drains a huge tail.

This planner keeps the total request count bounded while keeping individual
ranges small enough to balance across workers:

* low-latency links use finer ranges (bounded by the configured minimum range
  size) so a slow connection / CDN edge can only delay one small tile;
* high-latency links keep the policy's larger target range so setup latency
  is amortised over more bytes per request; on longer transfers only the
  final coarse range is split into smaller pieces to parallelise the tail;
* the mode policy still controls the base target (Auto 4 MiB, High
  performance 2 MiB, Conservative 8 MiB) and the range count is still capped
  (``MAX_SEGMENTS``) so huge files cannot fan out into unbounded requests;
* every range tiles the file exactly; this is a scheduling change only and
  never changes the integrity / resume contracts in ``core.download``.
"""

from __future__ import annotations

import math
from typing import Any

#: Upper bound on ranges created per file.  With the default connection
#: ceiling this is far above the worker count (ranges are queued, not one
#: thread each) while avoiding pathological request fan-out for multi-GB files.
MAX_SEGMENTS = 512

#: Probe/metadata latency below which a link is treated as low-latency.
_LOW_LATENCY_S = 0.06

#: Probe/metadata latency at/above which a link is treated as a high-latency
#: (WAN/VPN/tunnel) path.  Such links start with a conservative connection
#: count and amortise request latency over larger ranges; local loopback stays
#: below this threshold.
HIGH_LATENCY_S = 0.25

#: Larger target-range multiplier for high-latency links.  Fewer range
#: requests reduce connection/request pressure on distant origins while a
#: 4 MiB Auto target scales to 8 MiB.
HIGH_LATENCY_TARGET_FACTOR = 2

#: Longer high-latency transfers have more exposure to a slow final range.
#: Split only that last range, retaining coarse body ranges and their low
#: request overhead instead of fragmenting the whole file.
HIGH_LATENCY_TAIL_SPLIT_MIN_BYTES = 64 * 1024 * 1024
HIGH_LATENCY_TAIL_FANOUT = 4

#: Files at or below this size keep the policy's full target range.  Below
#: this threshold the extra request/tile fan-out buys little tail protection
#: (a small file only has a few ranges) while risking extra connection-limit
#: rejections on strict servers.  Larger files use the finer low-latency tile
#: size so one slow worker cannot hold a huge tail.
_FINE_TILE_MIN_BYTES = 16 * 1024 * 1024


def plan_segment_layout(
    total_size: int,
    supports_range: bool,
    min_part_size: int,
    ceiling: int,
    policy: Any,
    latency_s: float = 0.0,
    max_segments: int = MAX_SEGMENTS,
) -> tuple[int, int]:
    """Return ``(base_range_count, final_range_fanout)`` for a download.

    ``latency_s`` is the metadata-probe / request latency measured before the
    plan is built.  It is only a hint for range granularity; correctness never
    depends on it.
    """
    size = int(total_size or 0)
    if not supports_range or size <= 0:
        return 1, 1
    configured_min = max(64 * 1024, int(min_part_size or 64 * 1024))
    # The shipped AppConfig default is 2 MiB for backwards-compatible manual
    # splitting.  Adaptive gets a finer 1 MiB low-latency tile tier by default,
    # while any explicit non-default min_part_size is honoured exactly.
    if configured_min == 2 * 1024 * 1024:
        min_part = 1024 * 1024
    else:
        min_part = configured_min
    ceiling = max(1, int(ceiling or 1))
    name = str(getattr(policy, "name", "auto"))
    base = max(min_part, int(getattr(policy, "target_segment", 4 * 1024 * 1024)))
    try:
        latency = max(0.0, float(latency_s or 0.0))
    except (TypeError, ValueError):
        latency = 0.0

    # Low-latency links can afford finer tiles.  Short high-latency transfers
    # amortise request overhead, while longer ones retain queued tiles for
    # connection growth and tail balancing.  Conservative deliberately keeps
    # larger ranges for fragile servers.
    high_latency = latency >= HIGH_LATENCY_S
    low_latency = (
        not high_latency and latency <= _LOW_LATENCY_S
        and size > _FINE_TILE_MIN_BYTES
    )
    if name == "conservative":
        target = base
    elif high_latency:
        target = max(min_part, base * HIGH_LATENCY_TARGET_FACTOR)
    elif name == "high_performance":
        target = max(min_part, base // (2 if low_latency else 1))
    elif name == "balanced":
        target = max(min_part, base // (2 if low_latency else 1))
    else:  # auto / legacy smart
        target = max(min_part, base // (4 if low_latency else 1))

    max_by_min = max(1, size // min_part)
    wanted = max(1, math.ceil(size / max(1, target)))
    wanted = min(wanted, max_by_min, max(1, int(max_segments)))

    # High-latency paths need at least one range per allowed connection.  The
    # large high-latency target alone (8 MiB for Auto) under-provisions files
    # below ~64 MiB: a 32 MiB file became four ranges while the user allowed
    # eight connections, and a 36 MiB file became five ranges.  Once four
    # connections finished their range, the remaining range(s) ran alone while
    # the other workers idled.  One range per connection removes that
    # starvation; the dynamic scheduler splits remaining active ranges later
    # only when a connection actually becomes free and the tail is worth
    # splitting, so medium files do not pay for a second wave of requests up
    # front.
    if high_latency:
        ceiling_n = max(1, int(ceiling or 1))
        floor_ranges = min(ceiling_n, max_by_min, max(1, int(max_segments)))
        if wanted < floor_ranges:
            wanted = floor_ranges

    # Round up to whole waves of the connection ceiling once the download
    # needs more than one wave.  Every worker then sees the same number of
    # queued tiles in each wave, which reduces the final partial wave's tail.
    if wanted > ceiling:
        rounded = math.ceil(wanted / ceiling) * ceiling
        if rounded <= int(max_segments) and rounded <= max_by_min:
            wanted = rounded

    base_piece_size = size // max(1, wanted)
    final_piece_size = size - max(0, wanted - 1) * base_piece_size
    fanout = 1
    if (
        high_latency
        and name != "conservative"
        and size >= HIGH_LATENCY_TAIL_SPLIT_MIN_BYTES
        and wanted > 1
        and ceiling > 1
        and final_piece_size // HIGH_LATENCY_TAIL_FANOUT >= min_part
        and wanted + HIGH_LATENCY_TAIL_FANOUT - 1 <= int(max_segments)
        and wanted + HIGH_LATENCY_TAIL_FANOUT - 1 <= max_by_min
    ):
        fanout = HIGH_LATENCY_TAIL_FANOUT
    return max(1, min(wanted, size)), fanout


def plan_segments(
    total_size: int,
    supports_range: bool,
    min_part_size: int,
    ceiling: int,
    policy: Any,
    latency_s: float = 0.0,
    max_segments: int = MAX_SEGMENTS,
) -> int:
    """Return the range count, preserving the original public contract."""
    count, _fanout = plan_segment_layout(
        total_size, supports_range, min_part_size, ceiling, policy,
        latency_s, max_segments,
    )
    return count
