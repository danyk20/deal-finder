#!/usr/bin/env python3
"""Time the Facebook, Ricardo and tutti adapters on the same searches.

Run from the repo root:  .venv/bin/python -u benchmarks/bench_scrapers.py

Each search goes through deal_finder.pipeline._search_isolated, the same call the app
makes, so browser startup is included in the timing. Results are rewritten to
benchmarks/results/<timestamp>.json after every search, and a Markdown summary is
written beside it at the end.
"""

from __future__ import annotations

import argparse
import importlib.metadata as md
import json
import logging
import os
import socket
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
os.chdir(REPO)
sys.path.insert(0, str(REPO))

DEFAULT_SITES = ["facebook", "ricardo", "tutti"]
DEFAULT_QUERIES = ["Dyson V11", "Herman Miller Aeron", "Brompton", "Thule Chariot", "Sony WH-1000XM4"]
PACKAGES = ["facebook-marketplace-scraper", "ricardo-scraper", "tutti-scraper"]
RESULTS_DIR = REPO / "benchmarks" / "results"
PAUSE_SECONDS = 5
APP_PORT = 8010


def preflight() -> None:
    """Import the scraper packages (untimed) and check the environment is safe to use."""
    import fb_scraper.browser  # noqa: F401
    import fb_scraper.scraper  # noqa: F401
    import pin_camoufox_browser
    import ricardo_scraper  # noqa: F401

    if not pin_camoufox_browser.is_pinned_build_installed():
        sys.exit(
            "Preflight failed: the pinned Camoufox build is not installed. Not downloading it. "
            "Install it through the app first, then rerun."
        )
    try:
        with socket.create_connection(("127.0.0.1", APP_PORT), timeout=1):
            listening = True
    except OSError:
        listening = False
    if listening:
        sys.exit(
            f"Preflight failed: something listens on 127.0.0.1:{APP_PORT}. The running app may be "
            "using the same Facebook profile. Stop it, then rerun."
        )


class _WarningCapture(logging.Handler):
    """Collects WARNING+ log lines emitted during each search so they go into the results."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(f"{record.name}: {record.getMessage()}"[:500])


def _versions() -> dict[str, str]:
    out = {}
    for pkg in PACKAGES:
        try:
            out[pkg] = md.version(pkg)
        except md.PackageNotFoundError:
            out[pkg] = "not installed"
    return out


def _run_search(site: str, query: str, settings, capture: _WarningCapture) -> dict:
    from deal_finder.adapters.base import AdapterError, MarketplaceQuery
    from deal_finder.pipeline import _search_isolated
    from deal_finder.registry import get_adapter

    adapter = get_adapter(site)
    mq = MarketplaceQuery(category="general", terms=[query])
    capture.records.clear()
    status, error, count = "ok", None, 0
    t0 = time.perf_counter()
    try:
        count = len(_search_isolated(adapter, mq, settings))
    except AdapterError as exc:
        status, error = "error", str(exc)
        count = len(exc.partial_listings)
    except Exception as exc:  # noqa: BLE001 - keep going, record what went wrong
        status, error = "error", f"{type(exc).__name__}: {exc}"
    seconds = time.perf_counter() - t0
    if status == "ok" and count == 0:
        status = "empty"
    return {
        "site": site,
        "query": query,
        "seconds": round(seconds, 3),
        "listings": count,
        "seconds_per_listing": round(seconds / count, 3) if count else None,
        "status": status,
        "error": error,
        "warnings": list(capture.records),
    }


def _write_json(path: Path, meta: dict, records: list[dict]) -> None:
    path.write_text(json.dumps({"meta": meta, "records": records}, indent=2, ensure_ascii=False))


def _fmt(value: float | None, unit: str = "") -> str:
    return "n/a" if value is None else f"{value:.1f}{unit}"


def _summary(meta: dict, records: list[dict], sites: list[str], queries: list[str]) -> str:
    lines = [
        f"# Scraper benchmark {meta['started_at']}",
        "",
        f"Queries: {len(queries)} | sites: {', '.join(sites)} | max items per search: {meta['max_items']} "
        f"| Facebook detail workers: {meta['facebook_detail_workers']}",
        "",
        "Timings use ok searches only (status ok = at least one listing, no error).",
        "",
        "## Per site",
        "",
        "| Site | ok / searches | median s | min s | max s | median s/listing | total listings (ok) |",
        "|---|---|---|---|---|---|---|",
    ]
    for site in sites:
        mine = [r for r in records if r["site"] == site]
        ok = [r for r in mine if r["status"] == "ok"]
        secs = [r["seconds"] for r in ok]
        per = [r["seconds_per_listing"] for r in ok if r["seconds_per_listing"] is not None]
        total = sum(r["listings"] for r in ok)
        lines.append(
            f"| {site} | {len(ok)} / {len(queries)} | "
            f"{_fmt(statistics.median(secs) if secs else None)} | "
            f"{_fmt(min(secs) if secs else None)} | {_fmt(max(secs) if secs else None)} | "
            f"{_fmt(statistics.median(per) if per else None)} | {total} |"
        )
    lines += ["", "## Query x site (seconds, listings in brackets; status where not ok)", ""]
    lines.append("| Query | " + " | ".join(sites) + " |")
    lines.append("|---|" + "---|" * len(sites))
    for query in queries:
        cells = []
        for site in sites:
            rec = next((r for r in records if r["site"] == site and r["query"] == query), None)
            if rec is None:
                cells.append("not run")
            elif rec["status"] == "ok":
                cells.append(f"{rec['seconds']:.1f}s [{rec['listings']}]")
            else:
                cells.append(rec["status"])
        lines.append(f"| {query} | " + " | ".join(cells) + " |")
    problems = [r for r in records if r["status"] != "ok"]
    lines += ["", "## Not ok", ""]
    if not problems:
        lines.append("None.")
    for r in problems:
        lines.append(f"- {r['site']} / {r['query']}: {r['status']} ({r['listings']} listings)"
                     + (f": {r['error']}" if r["error"] else ""))
    short = [r for r in records if r["status"] == "ok" and r["listings"] < 5]
    if short:
        lines += ["", "Ok but under 5 listings:"]
        lines += [f"- {r['site']} / {r['query']}: {r['listings']}" for r in short]
    warned = [r for r in records if r["warnings"]]
    if warned:
        lines += ["", "## Warnings logged during searches", ""]
        for r in warned:
            for w in r["warnings"]:
                lines.append(f"- {r['site']} / {r['query']}: {w}")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sites", nargs="+", default=DEFAULT_SITES, choices=DEFAULT_SITES)
    parser.add_argument("--queries", nargs="+", default=DEFAULT_QUERIES)
    parser.add_argument("--max-items", type=int, default=5)
    args = parser.parse_args()

    preflight()

    from deal_finder.config import Settings
    import fb_scraper.scraper as fb_scraper_module

    settings = Settings(browser_max_items_per_run=args.max_items, facebook_email="", facebook_password="")
    capture = _WarningCapture()
    logging.getLogger().addHandler(capture)

    sites, queries = args.sites, args.queries
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    json_path = RESULTS_DIR / f"{stamp}.json"
    md_path = RESULTS_DIR / f"{stamp}.md"
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    meta = {
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "finished": False,
        "sites": sites,
        "queries": queries,
        "max_items": args.max_items,
        "package_versions": _versions(),
        "facebook_detail_workers": fb_scraper_module.DEFAULT_DETAIL_WORKERS,
        "python": sys.version.split()[0],
        "category": "general",
        "location": None,
        "radius_km": None,
    }

    total = len(queries) * len(sites)
    records: list[dict] = []
    facebook_failed = False
    searches_run = 0
    idx = 0
    for qi, query in enumerate(queries):
        shift = qi % len(sites)
        order = sites[shift:] + sites[:shift]  # rotate which site goes first
        for site in order:
            idx += 1
            label = f'[{idx}/{total}] {site} "{query}"'
            if site == "facebook" and facebook_failed:
                records.append({
                    "site": site, "query": query, "seconds": None, "listings": None,
                    "seconds_per_listing": None, "status": "skipped",
                    "error": "skipped after an earlier Facebook error", "warnings": [],
                })
                print(f"{label} ... skipped (earlier Facebook error)", flush=True)
                _write_json(json_path, meta, records)
                continue
            if searches_run:
                time.sleep(PAUSE_SECONDS)
            print(f"{label} ... started", flush=True)
            rec = _run_search(site, query, settings, capture)
            searches_run += 1
            records.append(rec)
            detail = f"{rec['seconds']:.1f}s, {rec['listings']} listings"
            if rec["status"] != "ok":
                detail += f" [{rec['status']}: {rec['error']}]"
            print(f"{label} ... done: {detail}", flush=True)
            for w in rec["warnings"]:
                print(f"    warning: {w}", flush=True)
            if site == "facebook" and rec["status"] == "error":
                facebook_failed = True
            _write_json(json_path, meta, records)

    capture_handler_removed = logging.getLogger()
    capture_handler_removed.removeHandler(capture)
    meta["finished"] = True
    meta["finished_at"] = datetime.now().isoformat(timespec="seconds")
    _write_json(json_path, meta, records)
    summary = _summary(meta, records, sites, queries)
    md_path.write_text(summary)
    print(summary, flush=True)
    print(f"Results: {json_path}", flush=True)
    print(f"Summary: {md_path}", flush=True)


if __name__ == "__main__":
    main()
