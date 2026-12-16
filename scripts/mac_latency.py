"""Measure decision latency against the configured backend, cold and warm prefix.

Cold: every request has a new context (only the fixed system prompt can be
reused). Warm: the same request repeats, so the context is already cached.
Configure the backend with the same DECISION_* variables as the sidecar.

    python scripts/mac_latency.py examples/racing-request.json --runs 24
"""

import argparse
import asyncio
import json
import statistics
import time
import uuid

from jevfire.app import open_engine
from jevfire.models import DecisionRequest


def percentile(values, q):
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, round(q * (len(ordered) - 1))))
    return ordered[index]


async def measure(base: dict, runs: int, warmup: int) -> dict:
    results = {}
    async with open_engine() as engine:
        for condition in ("cold", "warm"):
            latencies = []
            for i in range(warmup + runs):
                body = dict(base)
                if condition == "cold":
                    body["context"] = f"Race {uuid.uuid4()}. " + base["context"]
                request = DecisionRequest.model_validate(body)
                started = time.perf_counter()
                result = await engine.classify(request)
                elapsed = (time.perf_counter() - started) * 1000
                if i >= warmup:
                    latencies.append(elapsed)
            results[condition] = {
                "runs": runs,
                "median_ms": round(statistics.median(latencies), 1),
                "p95_ms": round(percentile(latencies, 0.95), 1),
                "min_ms": round(min(latencies), 1),
                "max_ms": round(max(latencies), 1),
                "backend_requests": result["backend_requests"],
                "last_parsed_json": result["parsed_json"],
            }
        results["mode"] = engine.mode
        results["model"] = engine.model
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("request")
    parser.add_argument("--runs", type=int, default=24)
    parser.add_argument("--warmup", type=int, default=2)
    args = parser.parse_args()
    with open(args.request, encoding="utf-8") as handle:
        base = json.load(handle)
    print(json.dumps(asyncio.run(measure(base, args.runs, args.warmup)), indent=2))


if __name__ == "__main__":
    main()
