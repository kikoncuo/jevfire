"""llama.cpp: what is left after the key with the phrase as a late ``query``.

Every decision uses a screenshot the server has not seen (one pixel changes),
1280 px wide, through the engine that ``jevfire.app`` serves. Three arms per
decision, each on its own copy of the screenshot:

late      ``engine.prefill`` with the request without ``query`` (can run while
          the user talks), then the decision with ``query`` (after the key).
current   the earlier order: the phrase ends the context, before each field
          definition. Before the key, every slot gets the shared prompt up to
          the phrase (the most that order lets a client prepare); after the
          key, the decision.
cold      the late request with ``query`` and no prefill.

For each server call the script keeps the slot and ``timings.prompt_n``, the
tokens the server computed (``tokens_evaluated`` counts cached ones too). It
also checks, with the server's own tokenizer, that each field's prefill text
tokenizes to a prefix of its decision text.

    DECISION_BACKEND=llamacpp DECISION_BACKEND_URL=http://127.0.0.1:8081 \\
    DECISION_MODEL=qwen4-35b-a3b DECISION_TOKENIZER=<Qwen4 folder> \\
    DECISION_MAX_IMAGES=1 python benchmarks/screen/run_late_context_bench.py \\
        --cases /tmp/screens --fields 3 --out results/<name>.json
"""

import argparse
import asyncio
import json
import pathlib
import time

from PIL import Image
from run_screen_bench import summary

from jevfire.app import open_engine
from jevfire.core import build_messages
from jevfire.screen import cell_of, draw_grid, png_data_url, screen_request

CUT = "said:\\n"  # the phrase follows inside the JSON context


class Recorder:
    """Keeps slot, n_predict and prompt_n of every /completion call."""

    def __init__(self):
        self.calls = []
        self.sent = {}

    async def request(self, request):
        self.sent[id(request)] = time.perf_counter()

    async def __call__(self, response):
        if response.request.url.path != "/completion":
            return
        await response.aread()
        wall = time.perf_counter() - self.sent.pop(id(response.request))
        sent = json.loads(response.request.content)
        timings = response.json().get("timings", {})
        self.calls.append(
            {
                "slot": sent.get("id_slot"),
                "n_predict": sent.get("n_predict"),
                "prompt_n": timings.get("prompt_n"),
                "prompt_ms": timings.get("prompt_ms"),
                # Upload, image decode on the server, queueing and the reply.
                "wall_ms": wall * 1000,
            }
        )

    def take(self):
        calls, self.calls = self.calls, []
        return calls


async def timed(coroutine):
    started = time.perf_counter()
    result = await coroutine
    return (time.perf_counter() - started) * 1000, result


def answer(result, case, rows, cols):
    parsed = result["parsed_json"]
    row, col = int(parsed["row"].split()[-1]), int(parsed["col"].split()[-1])
    x1, y1, x2, y2 = case["box"]
    top, left = cell_of(x1, y1, rows, cols)
    bottom, right = cell_of(x2, y2, rows, cols)
    return {
        "action": parsed["action"],
        "row": row,
        "col": col,
        "in_box": top <= row <= bottom and left <= col <= right,
    }


async def check_prefix(engine, request):
    """Server tokenizer: prefill text is a token prefix of the decision text."""
    backend = engine.backend
    cut = build_messages(
        request.model_copy(update={"query": None}), engine.labels, prefill=True
    )
    full = build_messages(request, engine.labels)
    out = []
    for c, f in zip(cut, full, strict=True):
        tokens = []
        for text in (backend.render(c)[0], backend.render(f)[0]):
            response = await engine.client.post(
                "/tokenize", json={"content": text, "add_special": False}
            )
            tokens.append(response.json()["tokens"])
        out.append(tokens[1][: len(tokens[0])] == tokens[0])
    return out


async def run(args) -> dict:
    folder = pathlib.Path(args.cases)
    cases = json.loads((folder / "cases.json").read_text())
    shots = [
        draw_grid(Image.open(folder / c["file"]), args.rows, args.cols) for c in cases
    ]
    drag = args.fields == 5
    recorder = Recorder()
    report = {
        "fields": args.fields,
        "rows": args.rows,
        "cols": args.cols,
        "salt": args.salt,
    }
    async with open_engine() as engine:
        engine.client.event_hooks["request"].append(recorder.request)
        engine.client.event_hooks["response"].append(recorder)
        backend = engine.backend
        report["slots"] = backend.slots

        def url(i, arm):
            shot = shots[i % len(shots)].copy()
            # A new pixel per decision, arm and run: nothing is cached yet.
            shot.putpixel((i % shot.width, 1 + arm), (i % 256, 7 + arm, args.salt))
            return png_data_url(shot)

        async def prime_current(request):
            text, images = backend.render(build_messages(request, engine.labels)[0])
            shared = text[: text.index(CUT) + len(CUT)]
            await asyncio.gather(
                *(
                    engine.client.post(
                        "/completion",
                        json={
                            "prompt": {
                                "prompt_string": shared,
                                "multimodal_data": images,
                            },
                            "n_predict": 0,
                            "cache_prompt": True,
                            "id_slot": slot,
                        },
                    )
                    for slot in range(min(args.fields, backend.slots))
                )
            )

        recorder.take()
        late, current, cold = [], [], []
        total = args.warmup + args.n
        for i in range(total):
            case = cases[i % len(cases)]
            phrase = case["instruction"]
            # late: prefill while talking, decide after the key.
            u = url(i, 0)
            before = screen_request(u, None, args.rows, args.cols, drag=drag)
            ms_prefill, _ = await timed(engine.prefill(before))
            prefill_calls = recorder.take()
            request = screen_request(u, phrase, args.rows, args.cols, drag=drag)
            ms_after, result = await timed(engine.classify(request))
            late.append(
                {
                    "case": i % len(cases),
                    "prefill_ms": ms_prefill,
                    "after_key_ms": ms_after,
                    "prefill_calls": prefill_calls,
                    "after_key_calls": recorder.take(),
                    "answer": answer(result, case, args.rows, args.cols),
                }
            )
            # current order: shared prefix primed in each slot, then decide.
            u = url(i, 1)
            request = screen_request(
                u, phrase, args.rows, args.cols, drag=drag, late=False
            )
            ms_prime, _ = await timed(prime_current(request))
            prime_calls = recorder.take()
            ms_after, result = await timed(engine.classify(request))
            current.append(
                {
                    "case": i % len(cases),
                    "prefill_ms": ms_prime,
                    "after_key_ms": ms_after,
                    "prefill_calls": prime_calls,
                    "after_key_calls": recorder.take(),
                    "answer": answer(result, case, args.rows, args.cols),
                }
            )
            if i < args.warmup + args.cold:
                u = url(i, 2)
                request = screen_request(u, phrase, args.rows, args.cols, drag=drag)
                ms, result = await timed(engine.classify(request))
                cold.append(
                    {
                        "case": i % len(cases),
                        "ms": ms,
                        "calls": recorder.take(),
                        "answer": answer(result, case, args.rows, args.cols),
                    }
                )
            print(
                i,
                round(late[-1]["after_key_ms"]),
                round(current[-1]["after_key_ms"]),
                flush=True,
            )
        report["prefix_check"] = await check_prefix(
            engine,
            screen_request(
                url(0, 3), cases[0]["instruction"], args.rows, args.cols, drag=drag
            ),
        )
    late, current = late[args.warmup :], current[args.warmup :]
    cold = cold[args.warmup :]
    report["late"] = {
        "prefill": summary([d["prefill_ms"] for d in late]),
        "after_key": summary([d["after_key_ms"] for d in late]),
        "in_box": sum(d["answer"]["in_box"] for d in late),
        "runs": late,
    }
    report["current"] = {
        "prime": summary([d["prefill_ms"] for d in current]),
        "after_key": summary([d["after_key_ms"] for d in current]),
        "in_box": sum(d["answer"]["in_box"] for d in current),
        "runs": current,
    }
    report["cold"] = {"ms": summary([d["ms"] for d in cold]), "runs": cold}
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--fields", type=int, choices=(3, 5), default=3)
    parser.add_argument("--rows", type=int, default=20)
    parser.add_argument("--cols", type=int, default=32)
    parser.add_argument("--n", type=int, default=20)
    parser.add_argument("--warmup", type=int, default=2)
    parser.add_argument("--cold", type=int, default=3)
    parser.add_argument("--salt", type=int, default=int(time.time()) % 256)
    args = parser.parse_args()
    report = asyncio.run(run(args))
    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1))
    brief = {
        arm: {k: v for k, v in report[arm].items() if k != "runs"}
        for arm in ("late", "current", "cold")
    }
    brief["prefix_check"] = report["prefix_check"]
    print(json.dumps(brief, indent=1))


if __name__ == "__main__":
    main()
