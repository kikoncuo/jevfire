"""Screen decisions on real screenshots: accuracy, cold and warm latency, RAM.

Configure the engine with the usual DECISION_* variables (see
examples/screen_decision.py), fetch cases with fetch_screenspot.py, then:

    python benchmarks/screen/run_screen_bench.py --cases /tmp/screens \\
        --server-pid 1234 --out benchmarks/screen/results/<backend>.json

accuracy  every case once; a hit is the target cell or one next to it
          (the target cell holds the centre of the hand-marked box).
cold      each decision on a screenshot the server has never seen
          (cases cycle; one pixel changes per round so no cache can match).
warm      one screenshot, one decision to cache it, then each decision
          changes only the phrase; the image and system prompt stay cached.
"""

import argparse
import asyncio
import json
import pathlib
import statistics
import subprocess
import time

from PIL import Image

from jevfire.screen import (
    cell_of,
    draw_grid,
    png_data_url,
    screen_answer,
    screen_request,
)

TYPE_WORDS = ("input", "type", "enter", "search for", "write")


def expected_action(instruction: str) -> str:
    return "type" if instruction.lower().startswith(TYPE_WORDS) else "click"


def rss_mb(pid: int | None) -> float | None:
    if not pid:
        return None
    out = subprocess.run(
        ["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return round(int(out) / 1024, 1) if out else None


def footprint_mb(pid: int | None) -> float | None:
    """Physical footprint (includes GPU-wired unified memory) from footprint(1)."""
    if not pid:
        return None
    out = subprocess.run(
        ["footprint", "-p", str(pid)], capture_output=True, text=True
    ).stdout
    for line in out.splitlines():
        if "phys_footprint:" in line:
            value, unit = line.split("phys_footprint:")[1].split()[:2]
            scale = {"KB": 1 / 1024, "MB": 1, "GB": 1024}[unit]
            return round(float(value) * scale, 1)
    return None


def summary(values: list[float]) -> dict:
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, round(0.95 * (len(ordered) - 1)))]
    return {
        "n": len(values),
        "median_ms": round(statistics.median(values), 1),
        "p95_ms": round(p95, 1),
        "min_ms": round(ordered[0], 1),
        "max_ms": round(ordered[-1], 1),
    }


async def timed(engine, request):
    started = time.perf_counter()
    result = await engine.classify(request)
    return (time.perf_counter() - started) * 1000, result


async def run(args) -> dict:
    from jevfire.app import open_engine

    folder = pathlib.Path(args.cases)
    cases = json.loads((folder / "cases.json").read_text())
    shots = [
        draw_grid(Image.open(folder / case["file"]), args.rows, args.cols)
        for case in cases
    ]
    report = {"rows": args.rows, "cols": args.cols, "image_width": shots[0].width}
    async with open_engine() as engine:
        report["model"] = engine.model
        report["mode"] = engine.mode
        report["rss_mb_loaded"] = rss_mb(args.server_pid)
        report["footprint_mb_loaded"] = footprint_mb(args.server_pid)

        accuracy = []
        for case, shot in zip(cases, shots, strict=True):
            ms, result = await timed(
                engine,
                screen_request(
                    png_data_url(shot),
                    case["instruction"],
                    args.rows,
                    args.cols,
                    late=False,
                ),
            )
            x1, y1, x2, y2 = case["box"]
            target = cell_of((x1 + x2) / 2, (y1 + y2) / 2, args.rows, args.cols)
            corners = {
                cell_of(x1, y1, args.rows, args.cols),
                cell_of(x2, y2, args.rows, args.cols),
            }
            answer = screen_answer(result)
            box_rows = range(min(r for r, _ in corners), max(r for r, _ in corners) + 1)
            box_cols = range(min(c for _, c in corners), max(c for _, c in corners) + 1)
            accuracy.append(
                {
                    "file": case["file"],
                    "instruction": case["instruction"],
                    "box": case["box"],
                    "target_cell": target,
                    "answer": answer,
                    "expected_action": expected_action(case["instruction"]),
                    "cell_in_box": answer["row"] in box_rows
                    and answer["col"] in box_cols,
                    "hit": abs(answer["row"] - target[0]) <= 1
                    and abs(answer["col"] - target[1]) <= 1,
                    "action_ok": answer["action"]
                    == expected_action(case["instruction"]),
                    "ms": round(ms, 1),
                    "raw": result,
                }
            )
        report["accuracy"] = {
            "cases": len(accuracy),
            "hits": sum(a["hit"] for a in accuracy),
            "cell_in_box": sum(a["cell_in_box"] for a in accuracy),
            "action_ok": sum(a["action_ok"] for a in accuracy),
            "decisions": accuracy,
        }

        cold = []
        for i in range(args.warmup + args.n):
            shot = shots[i % len(shots)].copy()
            shot.putpixel((i % shot.width, 0), (i % 256, 7, 11))
            case = cases[i % len(cases)]
            ms, result = await timed(
                engine,
                screen_request(
                    png_data_url(shot),
                    case["instruction"],
                    args.rows,
                    args.cols,
                    late=False,
                ),
            )
            if i >= args.warmup:
                cold.append(
                    {
                        "ms": ms,
                        "usage": result.get("usage"),
                        "answer": screen_answer(result),
                    }
                )
        report["cold"] = summary([c["ms"] for c in cold]) | {"runs": cold}

        shot = shots[args.warm_case]
        url = png_data_url(shot)
        phrases = [c["instruction"] for c in cases]
        prime_ms, _ = await timed(
            engine,
            screen_request(
                url, "(the user is still talking)", args.rows, args.cols, late=False
            ),
        )
        warm = []
        for i in range(args.warmup + args.n):
            ms, result = await timed(
                engine,
                screen_request(
                    url, phrases[i % len(phrases)], args.rows, args.cols, late=False
                ),
            )
            if i >= args.warmup:
                warm.append(
                    {
                        "ms": ms,
                        "usage": result.get("usage"),
                        "answer": screen_answer(result),
                    }
                )
        report["warm"] = summary([w["ms"] for w in warm]) | {
            "prime_ms": round(prime_ms, 1),
            "runs": warm,
        }
        report["rss_mb_after"] = rss_mb(args.server_pid)
        report["footprint_mb_after"] = footprint_mb(args.server_pid)
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--rows", type=int, default=9)
    parser.add_argument("--cols", type=int, default=16)
    parser.add_argument("--n", type=int, default=20)
    parser.add_argument("--warmup", type=int, default=2)
    parser.add_argument("--warm-case", type=int, default=0)
    parser.add_argument("--server-pid", type=int)
    args = parser.parse_args()
    report = asyncio.run(run(args))
    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1, default=str))
    acc = report["accuracy"]
    print(
        json.dumps(
            {
                "model": report["model"],
                "hits": f"{acc['hits']}/{acc['cases']}",
                "cell_in_box": acc["cell_in_box"],
                "action_ok": acc["action_ok"],
                "cold": {k: v for k, v in report["cold"].items() if k != "runs"},
                "warm": {k: v for k, v in report["warm"].items() if k != "runs"},
                "rss_mb_after": report["rss_mb_after"],
                "footprint_mb_after": report["footprint_mb_after"],
            },
            indent=1,
        )
    )


if __name__ == "__main__":
    main()
