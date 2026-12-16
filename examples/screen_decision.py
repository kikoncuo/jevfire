"""One screen decision: a screenshot and a phrase in, action, row and column out.

    python examples/screen_decision.py --image shot.png --say "close this window" \\
        --backend llamacpp --url http://127.0.0.1:8080 --model qwen4-35b-a3b \\
        --tokenizer /path/to/Qwen4-35B-A3B-MLX-4bit --max-images 1

The flags set the same DECISION_* variables as ``python -m jevfire``. The
gridded image it sent is written next to --save-grid when given.
"""

import argparse
import asyncio
import json
import os
import sys

from PIL import Image

from jevfire.screen import draw_grid, png_data_url, screen_answer, screen_request

FLAGS = {
    "backend": "DECISION_BACKEND",
    "url": "DECISION_BACKEND_URL",
    "model": "DECISION_MODEL",
    "tokenizer": "DECISION_TOKENIZER",
    "max_images": "DECISION_MAX_IMAGES",
}


async def decide(args) -> dict:
    from jevfire.app import open_engine

    gridded = draw_grid(Image.open(args.image), args.rows, args.cols)
    if args.save_grid:
        gridded.save(args.save_grid)
    request = screen_request(png_data_url(gridded), args.say, args.rows, args.cols)
    async with open_engine() as engine:
        result = await engine.classify(request)
    return {
        **screen_answer(result),
        "probabilities": {
            name: field["probability"] for name, field in result["fields"].items()
        },
        "elapsed_ms": round(result["elapsed_ms"], 1),
        "backend_requests": result["backend_requests"],
        "mode": result["mode"],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--image", required=True)
    parser.add_argument("--say", required=True, help="what the user said")
    parser.add_argument("--rows", type=int, default=9)
    parser.add_argument("--cols", type=int, default=16)
    parser.add_argument("--save-grid")
    for flag in FLAGS:
        parser.add_argument("--" + flag.replace("_", "-"))
    args = parser.parse_args(argv)
    for flag, name in FLAGS.items():
        if getattr(args, flag):
            os.environ[name] = str(getattr(args, flag))
    print(json.dumps(asyncio.run(decide(args)), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
