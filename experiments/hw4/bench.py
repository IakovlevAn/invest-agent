"""Measure loopback HTTP latency and throughput against the frozen HW3 oracle."""

import argparse
import json
import math
import platform
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from threading import Barrier

MODES = {"rules": "manager", "replay": "llm"}
ROOT = Path(__file__).resolve().parents[2]
SLO_P95_MS = 100
SLO_SUCCESS = 0.99
TIMEOUT_S = 1


def oracle():
    rows = json.loads((ROOT / "reports" / "hw3_metrics.json").read_text())["splits"]["test"]
    return {
        mode: [
            {
                "episode_id": row["id"],
                "mode": mode,
                "proposed_action": row[model],
                "action": row[f"{model}_guarded"],
                "gate_changed_action": row[model] != row[f"{model}_guarded"],
                "paper": True,
            }
            for row in rows["episodes"]
        ]
        for mode, model in MODES.items()
    }


def fetch(connection, expected):
    body = json.dumps({key: expected[key] for key in ("episode_id", "mode")})
    start = time.perf_counter()
    try:
        connection.request(
            "POST", "/infer", body=body, headers={"Content-Type": "application/json"}
        )
        response = connection.getresponse()
        payload = response.read()
        latency = (time.perf_counter() - start) * 1000
        if response.status != 200:
            return f"http_{response.status}", latency
        actual = json.loads(payload)
        if actual != expected or actual["paper"] is not True:
            return "invalid_response", latency
        return "ok", latency
    except TimeoutError:
        connection.close()
        return "timeout", 0
    except OSError as exc:
        connection.close()
        return f"socket_error_{exc.errno}", 0
    except HTTPException as exc:
        connection.close()
        return f"http_error_{type(exc).__name__}", 0
    except (ValueError, KeyError, TypeError):
        return "invalid_response", 0


def load(port, expected, clients, duration):
    start = deadline = 0.0

    def start_clock():
        nonlocal start, deadline
        start = time.perf_counter()
        deadline = start + duration

    barrier = Barrier(clients, action=start_clock)

    def worker(index):
        counts, timings = Counter(), []
        cursor = index
        connection = HTTPConnection("127.0.0.1", port, timeout=TIMEOUT_S)
        barrier.wait()
        try:
            while time.perf_counter() < deadline:
                status, latency = fetch(connection, expected[cursor % len(expected)])
                cursor += 1
                counts[status] += 1
                if status == "ok":
                    timings.append(latency)
        finally:
            connection.close()
        return counts, timings

    counts, latencies = Counter(), []
    with ThreadPoolExecutor(max_workers=clients) as workers:
        for local_counts, samples in workers.map(worker, range(clients)):
            counts.update(local_counts)
            latencies.extend(samples)
        elapsed = time.perf_counter() - start
    latencies.sort()

    def percentile(q):
        return round(latencies[math.ceil(q * len(latencies)) - 1], 3) if latencies else None

    attempts = counts.total()
    success = len(latencies) / attempts if attempts else 0
    p95 = percentile(0.95)
    return {
        "elapsed_s": round(elapsed, 6),
        "requests": attempts,
        "success": len(latencies),
        "errors": {status: count for status, count in sorted(counts.items()) if status != "ok"},
        "success_rate": round(success, 6),
        "successful_rps": round(len(latencies) / elapsed, 2),
        "p50_ms": percentile(0.5),
        "p95_ms": p95,
        "p99_ms": percentile(0.99),
        "passes_slo": success >= SLO_SUCCESS and p95 is not None and p95 <= SLO_P95_MS,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--warmup", type=float, default=2)
    parser.add_argument("--seconds", type=float, default=5)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.warmup <= 0 or args.seconds <= 0 or args.repeats <= 0:
        parser.error("Warmup, duration and repeat count must be positive")

    report = {
        "started_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "platform": platform.platform(),
        "client_python": sys.version.split()[0],
        "warmup_s": args.warmup,
        "duration_s": args.seconds,
        "timeout_s": TIMEOUT_S,
        "slo": {"success_rate_min": SLO_SUCCESS, "p95_ms_max": SLO_P95_MS},
        "profiles": [],
    }
    for mode, expected in oracle().items():
        for clients in (1, 2, 4, 8):
            warmup = load(args.port, expected, clients, args.warmup)
            if warmup["success"] == 0:
                parser.exit(1, f"No valid warmup responses for {mode}: {warmup['errors']}\n")
            samples = [
                load(args.port, expected, clients, args.seconds) for _ in range(args.repeats)
            ]
            report["profiles"].append({"mode": mode, "clients": clients, "runs": samples})
            print(mode, clients, samples, flush=True)
    with args.out.open("x", encoding="utf-8") as destination:
        json.dump(report, destination, indent=2)
        destination.write("\n")


if __name__ == "__main__":
    main()
