"""llama.cpp only: can the screenshot be processed before the phrase is known?

llama-server keeps a hybrid model's cache only at context checkpoints, and it
writes them near the end of each prompt. A decision's three field prompts
share system prompt, image and grid text, then differ, so the shared part ends
long before any checkpoint and every request recomputes the image. A prime
request whose prompt stops right before the phrase puts a checkpoint at the
end of the shared part; the field requests then recompute only their tail.

Three measures, each over ``warmup + n`` decisions, field requests in turn:

no_prime    one screenshot, only the phrase changes, no prime request.
split       a new screenshot each time (one pixel changes): the prime request
            (capture, can run while the user talks) and then the three field
            requests (after the key is released).
warm_prime  one screenshot primed once, then only the phrase changes.

``prompt_n`` is the server's own count of tokens it computed (``timings``);
``tokens_evaluated`` counts the cached part too. Needs DECISION_TOKENIZER.

    python benchmarks/screen/run_prefix_bench.py --cases /tmp/screens \\
        --server-pid 1234 --out benchmarks/screen/results/<name>.json
"""

import argparse
import asyncio
import json
import os
import pathlib
import time

import httpx
from PIL import Image
from run_screen_bench import footprint_mb, rss_mb, summary
from transformers import AutoTokenizer

from jevfire.backends import LlamaCppBackend
from jevfire.core import build_messages, make_labels
from jevfire.screen import draw_grid, png_data_url, screen_request

CUT = "said:"


async def post(client, text, images, n_predict):
    started = time.perf_counter()
    response = await client.post(
        "/completion",
        json={
            "prompt": {"prompt_string": text, "multimodal_data": images},
            "n_predict": n_predict,
            "temperature": 0,
            "cache_prompt": True,
            "n_probs": 1 if n_predict else 0,
        },
    )
    response.raise_for_status()
    data = response.json()
    top = None
    if n_predict:
        top = data["completion_probabilities"][0]["top_logprobs"][0]["token"]
    return {
        "ms": (time.perf_counter() - started) * 1000,
        "prompt_n": data["timings"]["prompt_n"],
        "tokens_evaluated": data.get("tokens_evaluated"),
        "top": top,
    }


async def run(args) -> dict:
    folder = pathlib.Path(args.cases)
    cases = json.loads((folder / "cases.json").read_text())
    shots = [
        draw_grid(Image.open(folder / c["file"]), args.rows, args.cols) for c in cases
    ]
    phrases = [c["instruction"] for c in cases]
    tokenizer = AutoTokenizer.from_pretrained(os.environ["DECISION_TOKENIZER"])
    labels = make_labels(tokenizer)
    total = args.warmup + args.n
    async with httpx.AsyncClient(base_url=args.url, timeout=600) as client:
        backend = LlamaCppBackend(client, args.model, tokenizer)
        await backend.connect()

        def prompts(url, phrase):
            request = screen_request(url, phrase, args.rows, args.cols, late=False)
            return [backend.render(c) for c in build_messages(request, labels)]

        async def prime(url):
            text, images = prompts(url, "")[0]
            return await post(client, text[: text.index(CUT) + len(CUT)], images, 0)

        async def fields(url, phrase):
            calls = [await post(client, t, i, 1) for t, i in prompts(url, phrase)]
            return {"ms": sum(c["ms"] for c in calls), "calls": calls}

        report = {"rss_mb_loaded": rss_mb(args.server_pid)}
        url = png_data_url(shots[args.warm_case])
        no_prime = [await fields(url, phrases[i % len(phrases)]) for i in range(total)]
        report["no_prime"] = summary([d["ms"] for d in no_prime[args.warmup :]]) | {
            "runs": no_prime[args.warmup :]
        }

        split = []
        for i in range(total):
            shot = shots[i % len(shots)].copy()
            shot.putpixel((i % shot.width, 1), (i % 256, 7, 13))
            shot_url = png_data_url(shot)
            captured = await prime(shot_url)
            after = await fields(shot_url, phrases[i % len(phrases)])
            split.append({"capture": captured, "after_key": after})
        split = split[args.warmup :]
        report["split"] = {
            "capture": summary([d["capture"]["ms"] for d in split]),
            "after_key": summary([d["after_key"]["ms"] for d in split]),
            "total": summary(
                [d["capture"]["ms"] + d["after_key"]["ms"] for d in split]
            ),
            "runs": split,
        }

        primed = await prime(url)
        warm = [await fields(url, phrases[i % len(phrases)]) for i in range(total)]
        report["warm_prime"] = summary([d["ms"] for d in warm[args.warmup :]]) | {
            "prime": primed,
            "runs": warm[args.warmup :],
        }
        # Same prompts with and without a prime must give the same answers.
        report["same_answers"] = [
            [c["top"] for c in a["calls"]] == [c["top"] for c in b["calls"]]
            for a, b in zip(no_prime, warm, strict=True)
        ]
        report["rss_mb_after"] = rss_mb(args.server_pid)
        report["footprint_mb_after"] = footprint_mb(args.server_pid)
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--url", default="http://127.0.0.1:8081")
    parser.add_argument("--model", default="qwen4-35b-a3b")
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
    out.write_text(json.dumps(report, indent=1))
    brief = {
        "no_prime": {k: v for k, v in report["no_prime"].items() if k != "runs"},
        "split": {k: v for k, v in report["split"].items() if k != "runs"},
        "warm_prime": {
            k: v for k, v in report["warm_prime"].items() if k not in ("runs", "prime")
        },
        "same_answers": f"{sum(report['same_answers'])}/{len(report['same_answers'])}",
        "rss_mb_after": report["rss_mb_after"],
        "footprint_mb_after": report["footprint_mb_after"],
    }
    print(json.dumps(brief, indent=1))


if __name__ == "__main__":
    main()
