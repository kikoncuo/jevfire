"""Run the sidecar, or answer one request file, against a chosen backend.

    python -m jevfire --backend llamacpp --url http://127.0.0.1:8080 \\
        --model qwen3.5-0.8b --tokenizer Qwen/Qwen3.5-0.8B
    python -m jevfire --backend mlx --model /path/to/mlx-model \\
        --request examples/racing-request.json
"""

import argparse
import asyncio
import json
import os
import sys

from .app import BACKENDS

FLAGS = {
    "backend": "DECISION_BACKEND",
    "url": "DECISION_BACKEND_URL",
    "model": "DECISION_MODEL",
    "tokenizer": "DECISION_TOKENIZER",
}


async def _answer(path: str) -> dict:
    from .app import open_engine
    from .models import DecisionRequest

    with open(path, encoding="utf-8") as handle:
        request = DecisionRequest.model_validate(json.load(handle))
    async with open_engine() as engine:
        return await engine.classify(request)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m jevfire")
    parser.add_argument("--backend", choices=BACKENDS, help="DECISION_BACKEND")
    parser.add_argument("--url", help="server root (DECISION_BACKEND_URL)")
    parser.add_argument("--model", help="served model (DECISION_MODEL)")
    parser.add_argument("--tokenizer", help="DECISION_TOKENIZER")
    parser.add_argument("--request", help="answer this request file and exit")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8010)
    args = parser.parse_args(argv)
    for flag, name in FLAGS.items():
        if getattr(args, flag):
            os.environ[name] = getattr(args, flag)
    if args.request:
        print(json.dumps(asyncio.run(_answer(args.request)), indent=2))
        return 0
    import uvicorn

    uvicorn.run("jevfire.app:app", host=args.host, port=args.port, access_log=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
