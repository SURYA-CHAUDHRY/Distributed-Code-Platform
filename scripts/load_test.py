#!/usr/bin/env python3
"""Concurrency load test: requests/sec + p50/p95/p99 latency.

Stdlib only. Platform-neutral: point it at a running stack (default
http://localhost/api) or at any single endpoint.

Examples:
  # Stack via nginx gateway, cache on (default) and off (bypass header):
  python3 scripts/load_test.py --endpoint /health --requests 1000 --concurrency 20
  python3 scripts/load_test.py --endpoint /health --requests 1000 --concurrency 20 --cache off

  # Submissions list (goes through MongoDB when cache is off/bypassed):
  python3 scripts/load_test.py --endpoint /submissions --cache off

"Cache off" sends `X-Bypass-Cache: 1` + `Cache-Control: no-cache`, which
the API cache middleware honors. Alternatively set CACHE_ENABLED=false
on the api-service and every request misses.
"""

import argparse
import concurrent.futures
import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.request


def percentile(sorted_values, pct):
    if not sorted_values:
        return 0.0
    rank = max(1, math.ceil(pct / 100 * len(sorted_values)))
    return sorted_values[min(rank, len(sorted_values)) - 1]


def one_request(url, headers):
    start = time.perf_counter()
    try:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
        return (time.perf_counter() - start) * 1000, resp.status
    except urllib.error.HTTPError as e:
        return (time.perf_counter() - start) * 1000, e.code
    except Exception:
        return (time.perf_counter() - start) * 1000, 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default=os.environ.get("API_URL", "http://localhost/api"))
    parser.add_argument("--endpoint", default="/health")
    parser.add_argument("--requests", type=int, default=500)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--cache", choices=["on", "off"], default="on")
    parser.add_argument("--warmup", type=int, default=20)
    args = parser.parse_args()

    url = args.base_url.rstrip("/") + "/" + args.endpoint.lstrip("/")
    headers = {"Accept": "application/json"}
    if args.cache == "off":
        headers["X-Bypass-Cache"] = "1"
        headers["Cache-Control"] = "no-cache"

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        list(pool.map(lambda _: one_request(url, headers), range(args.warmup)))

    start = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        results = list(pool.map(lambda _: one_request(url, headers), range(args.requests)))
    elapsed = time.perf_counter() - start

    latencies_ms = sorted(lat for lat, _ in results)
    errors = sum(1 for _, status in results if status != 200)
    summary = {
        "url": url,
        "cache": args.cache,
        "requests": args.requests,
        "concurrency": args.concurrency,
        "errors": errors,
        "elapsed_sec": round(elapsed, 3),
        "requests_per_sec": round(args.requests / elapsed, 1) if elapsed else 0,
        "p50_ms": round(percentile(latencies_ms, 50), 2),
        "p95_ms": round(percentile(latencies_ms, 95), 2),
        "p99_ms": round(percentile(latencies_ms, 99), 2),
        "mean_ms": round(statistics.mean(latencies_ms), 2) if latencies_ms else 0,
    }
    print(json.dumps(summary, indent=2))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
