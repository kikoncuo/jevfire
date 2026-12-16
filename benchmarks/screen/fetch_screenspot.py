"""Fetch desktop and web screenshots with hand-marked targets from ScreenSpot.

ScreenSpot (Cheng et al. 2024, arXiv:2401.10935, Apache-2.0) has human
annotated target boxes. We take every ``stride``-th desktop or web sample,
save the image and write cases.json: file, instruction, box (fractions).
Needs huggingface_hub and pyarrow.

    python benchmarks/screen/fetch_screenspot.py --out /tmp/screens --count 24
"""

import argparse
import json
import pathlib

import pyarrow.parquet as pq
from huggingface_hub import hf_hub_download

REPO = "bevaya/ScreenSpot"
REVISION = "0be08781e2e188582f6131625ae1598d443b4d5d"
SHARDS = [f"data/test-0000{i}-of-00003.parquet" for i in range(3)]
SOURCES = {"macos", "windows", "shop", "forum", "gitlab", "tool"}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--count", type=int, default=24)
    parser.add_argument("--stride", type=int, default=13)
    args = parser.parse_args()
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rows = []
    for shard in SHARDS:
        path = hf_hub_download(REPO, shard, repo_type="dataset", revision=REVISION)
        rows += pq.read_table(path).to_pylist()
    picked = [r for r in rows if r["data_source"] in SOURCES][:: args.stride]
    cases = []
    for row in picked[: args.count]:
        (out / row["file_name"]).write_bytes(row["image"]["bytes"])
        cases.append(
            {
                "file": row["file_name"],
                "instruction": row["instruction"],
                "box": row["bbox"],
                "source": row["data_source"],
                "kind": row["data_type"],
            }
        )
    (out / "cases.json").write_text(json.dumps(cases, indent=1))
    print(f"{len(cases)} cases in {out}")


if __name__ == "__main__":
    main()
