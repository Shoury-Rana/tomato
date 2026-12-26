"""Compare two Tomato Live report.json files side-by-side.

Usage:
    uv run python scripts/compare_reports.py test_results/before/report.json test_results/after/report.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def _load(path: str) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _fmt_delta(old: float | None, new: float | None, suffix: str = "") -> str:
    if old is None or new is None:
        return "-"
    diff = new - old
    if old == 0:
        return f"{diff:+.1f}{suffix}"
    pct = (diff / old) * 100.0
    return f"{diff:+.1f}{suffix} ({pct:+.0f}%)"


def _bucket_map(report: dict[str, Any], phase: str) -> dict[str, dict[str, Any]]:
    return {
        f"{b['method']} {b['endpoint']}": b
        for b in report.get("endpoints_batched", {}).get(phase, [])
    }


def compare(before_path: str, after_path: str) -> str:
    a = _load(before_path)
    b = _load(after_path)
    ma, mb = a["meta"], b["meta"]

    lines = [
        "# Tomato Live Report Comparison",
        "",
        f"- **Before:** `{ma['mode']}/{ma['level']}` @ `{ma['timestamp_utc']}` (git `{ma['git']['commit']}`)",
        f"- **After :** `{mb['mode']}/{mb['level']}` @ `{mb['timestamp_utc']}` (git `{mb['git']['commit']}`)",
        "",
        "## Overall",
        "| Metric | Before | After | Delta |",
        "| :--- | ---: | ---: | ---: |",
        f"| Checks passed | {a['summary']['passed_checks']}/{a['summary']['total_checks']} | {b['summary']['passed_checks']}/{b['summary']['total_checks']} | {b['summary']['passed_checks'] - a['summary']['passed_checks']:+d} |",
    ]

    la, lb = a.get("load_summary") or {}, b.get("load_summary") or {}
    if la and lb and not la.get("aborted") and not lb.get("aborted"):
        for label, getter, unit in [
            ("Delivered orders", lambda x: x.get("orders_delivered"), ""),
            ("Throughput (orders/s)", lambda x: x.get("orders_per_sec"), " o/s"),
            ("HTTP req/s", lambda x: x.get("http_req_per_sec"), " r/s"),
            ("HTTP errors", lambda x: x.get("http_errors"), ""),
            ("HTTP timeouts", lambda x: x.get("http_timeouts"), ""),
            ("Double assignments", lambda x: x.get("double_assignments"), ""),
            ("Capacity violations", lambda x: x.get("capacity_violations"), ""),
            ("Seed single-shot ms", lambda x: x.get("seed", {}).get("single_shot_ms"), "ms"),
            ("Assign p50 ms", lambda x: x.get("assignment_latency_ms", {}).get("p50"), "ms"),
            ("Assign p95 ms", lambda x: x.get("assignment_latency_ms", {}).get("p95"), "ms"),
            ("E2E p50 ms", lambda x: x.get("e2e_delivery_ms", {}).get("p50"), "ms"),
            ("E2E p95 ms", lambda x: x.get("e2e_delivery_ms", {}).get("p95"), "ms"),
        ]:
            va, vb = getter(la), getter(lb)
            lines.append(f"| {label} | {va} | {vb} | {_fmt_delta(va, vb, unit)} |")

    ca = {f"{c['suite']}/{c['name']}": c["pass"] for c in a.get("checks", [])}
    cb = {f"{c['suite']}/{c['name']}": c["pass"] for c in b.get("checks", [])}
    flips = [
        f"- `{k}`: `{ca.get(k)}` → `{cb.get(k)}`"
        for k in sorted(set(ca) | set(cb))
        if ca.get(k) != cb.get(k)
    ]
    if flips:
        lines.extend(["", "## Check Changes", *flips])

    ma_load = _bucket_map(a, "load")
    mb_load = _bucket_map(b, "load")
    common_keys = sorted(set(ma_load) | set(mb_load))
    if common_keys:
        lines.extend([
            "",
            "## Load Endpoints (`p50 / p95` ms)",
            "| Endpoint | Before p50 | After p50 | Δ p50 | Before p95 | After p95 | Err (B→A) |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | :--- |",
        ])
        for k in common_keys:
            ba, bb = ma_load.get(k), mb_load.get(k)
            p50a = ba["latency_ms"]["p50"] if ba else None
            p50b = bb["latency_ms"]["p50"] if bb else None
            p95a = ba["latency_ms"]["p95"] if ba else None
            p95b = bb["latency_ms"]["p95"] if bb else None
            ea = ba["errors"] if ba else "-"
            eb = bb["errors"] if bb else "-"
            lines.append(
                f"| `{k}` | {p50a} | {p50b} | {_fmt_delta(p50a, p50b, 'ms')} | {p95a} | {p95b} | {ea}→{eb} |"
            )

    return "\n".join(lines) + "\n"


def main() -> None:
    p = argparse.ArgumentParser(description="Compare two Tomato Live report.json files")
    p.add_argument("before", help="Path to baseline report.json")
    p.add_argument("after", help="Path to comparison report.json")
    p.add_argument("--out", default=None, help="Optional output markdown file path")
    args = p.parse_args()
    md = compare(args.before, args.after)
    if args.out:
        Path(args.out).write_text(md, encoding="utf-8")
    print(md)


if __name__ == "__main__":
    main()
