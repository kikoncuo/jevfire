# Screen decisions on a Mac

One decision is a screenshot with a numbered 9 x 16 grid plus the phrase the user
said, scored as three fields: `action` (click, drag, type, plan, done), `row` and
`col`. The question is how long it takes on an M4 Max with 48 GB, split into the
part that can run while the user is still talking (the screenshot) and the part
that runs after the key is released (the phrase).

Model: Qwen4-35B-A3B with its vision tower. Cases: 24 desktop screenshots
(Windows and macOS) from ScreenSpot with hand-marked target boxes, fetched by
`fetch_screenspot.py`. Each screenshot is scaled to 1280 px wide.

## Results (16 Dec 2026)

### llama.cpp b13368, UD-Q4_K_M + mmproj-BF16

Server: `llama-server -c 16384 -np 1 --load-mode mmap --lazy-mode on
-ot per_layer_token_embd=CPU --reasoning off --cache-ram 8192`, weights on an
external USB disk. Every row is 20 decisions after warmup, three field requests
each.

| Measure | median | p95 | range | file |
|---|---|---|---|---|
| Cold, new screenshot, one call per decision | 12.7 s | 20.9 s | 9.3-28.6 s | `llamacpp-qwen4-35b-a3b-ud-q4_k_m.json` |
| Warm, same screenshot, new phrase, no prime | 9.5 s | 11.7 s | 8.8-12.4 s | same |
| Warm, no prime, `--checkpoint-min-step 0` | 7.7 s | 22.7 s | 6.5-24.0 s | `...-prefix.json` (`no_prime`) |
| Capture: prime request with the screenshot | 5.1 s | 8.7 s | 3.7-11.1 s | `...-prefix.json` (`split.capture`) |
| After the key: three field requests after a prime | **1.48 s** | 1.95 s | 1.30-2.27 s | `...-prefix.json` (`split.after_key`) |
| Warm, screenshot primed once, new phrase | **1.46 s** | 2.05 s | 1.05-2.16 s | `...-prefix.json` (`warm_prime`) |

Memory of `llama-server`: RSS 6.9 GB in the first run and 23.4 GB in the
second. The weights are memory-mapped, so RSS is the part of them resident at
that moment and shrinks when other apps push them out. `phys_footprint` (KV
cache and compute buffers, without the mapped weights) was 2.1 GB after loading
and 7.3-9.5 GB after the runs.

**Accuracy** on the 24 screenshots, from the cold run:

| | count |
|---|---|
| Answer cell is the target cell (centre of the box) or next to it | 13 / 24 |
| Answer cell lies inside the hand-marked box | 20 / 24 |
| Action as expected (type for "input/type/search for...", else click) | 24 / 24 |

The two counts differ on wide targets such as text fields and menu bars: a cell
at the end of a wide box is inside it but several cells from its centre. For a
click, inside the box is what counts. The primed and unprimed requests gave the
same top token on all 22 compared decisions, so priming does not change answers.

### Why warm is not faster without a prime

Qwen4 does not use plain attention everywhere, so llama-server can only go back
to a context checkpoint. It writes those in the last few dozen tokens of each
prompt, whatever `--checkpoint-min-step` or the batch size say (checked with
`-lv 4`, values 0 and batch 32). The three field prompts share system prompt,
image and grid text (about 1030 tokens), then differ. The shared part ends
before the last checkpoint, so the server throws the checkpoint away and
recomputes about 1130 tokens per request, image included. `tokens_evaluated` in
the response does not show this: it counts cached tokens too. `timings.prompt_n`
is the count the server actually computed.

A request whose prompt stops right before the phrase (the prime) leaves a
checkpoint at the end of the shared part. After it, each field request
recomputes only its own tail (median 102 tokens instead of 1128) and the image
is reused for any later phrase. The prime is what can run while the user talks.

What limits the 1.5 s after the key (measured from the server log): three
field requests one after another, each computing 96-148 tokens at about 250
tokens per second (0.4-0.6 s each); restoring the checkpoint takes about 6 ms. Ways to go
lower that I have not tried: one request for all three fields, shorter field
definitions, and three parallel slots that each restore the checkpoint.

Load during the runs: other work on the Mac pushed the load average to 9-25
and swap was 14-24 GB, so the p95 values (`no_prime` most of all) carry that
noise. The medians of `after_key` and `warm_prime` agree within 2%.

### MLX, lmstudio-community/Qwen4-35B-A3B-MLX-4bit (mlx-vlm 0.8.5)

Server: `APC_ENABLED=1 mlx_vlm.server --port 8082 --model <folder>
--top-logprobs-k 20`, then reloaded with `apc_memory_reserve_gb: 0` and
`apc_disk_enabled: false` (through `PATCH /v1/settings`). With the automatic
reserve, every request failed with "cannot fit the APC prefill memory budget"
next to the 30 GB of weights. Each decision is six requests (three fields, top
20 logprobs plus the bias pass for labels outside them). 20 decisions per row
after 2 warmup decisions. File: `mlxvlm-qwen4-35b-a3b-4bit.json`.

| Measure | median | p95 | range |
|---|---|---|---|
| Cold, new screenshot | 7.2 s | 10.8 s | 4.9-12.8 s |
| Warm, same screenshot, new phrase | **2.99 s** | 3.28 s | 2.87-3.36 s |
| First request on a screenshot (prime, one decision) | 5.7 s | | one run |

The prefix cache does reuse the screenshot here without any prime trick: the
server log shows a repeated field request with 1366 of 1367 tokens cached
(prefill 0.02 s) and a new phrase on a cached screenshot with 1282 of 1409
cached (0.28 s), against 1.3-1.5 s for a full prefill of about 1400 tokens.
What is left in the 3 s warm decision is six requests at about 0.5 s each,
most of it outside the prefill; I infer image decoding and vision preprocessing
per request plus HTTP, but did not profile it. `usage.prompt_tokens` sums all
six requests and does not say how many were cached.

Memory: `phys_footprint` of the server 31.7 GB after loading, 32.8 GB after the
runs (RSS is 0.2-0.3 GB because MLX memory is GPU-wired). Loading took about 8
min from the external disk. During the run the Mac's free memory went down to
10% with swap steady at about 10.5 GB.

**Accuracy** on the same 24 screenshots:

| | MLX 4-bit | llama.cpp UD-Q4_K_M |
|---|---|---|
| Target cell or next to it | 10 / 24 | 13 / 24 |
| Answer cell inside the hand-marked box | 16 / 24 | 20 / 24 |
| Action as expected | 24 / 24 | 24 / 24 |

### Both backends side by side

| | llama.cpp | MLX |
|---|---|---|
| Cold decision, median / p95 | 12.7 / 20.9 s | 7.2 / 10.8 s |
| Warm decision (screenshot cached), median / p95 | 1.46 / 2.05 s (with prime) | 2.99 / 3.28 s |
| After the key, screenshot sent while talking | 1.48 / 1.95 s | about 3.0 s (warm row) |
| Memory of the server | 7-24 GB mapped + 2-9.5 GB own | 32 GB |
| Inside the box | 20 / 24 | 16 / 24 |

Neither is at milliseconds. llama.cpp is faster after the key and more
accurate, and uses less memory; MLX is faster cold and needs no prime.

## Run it

```sh
python benchmarks/screen/fetch_screenspot.py --out /tmp/screens --count 24

# any backend: accuracy, cold, warm, memory
DECISION_BACKEND=llamacpp DECISION_BACKEND_URL=http://127.0.0.1:8081 \
DECISION_MODEL=qwen4-35b-a3b DECISION_TOKENIZER=<MLX model folder> DECISION_MAX_IMAGES=1 \
  python benchmarks/screen/run_screen_bench.py --cases /tmp/screens \
  --server-pid <pid> --out benchmarks/screen/results/<name>.json

# llama.cpp only: no prime, capture plus after-key, primed warm
DECISION_TOKENIZER=<MLX model folder> \
  python benchmarks/screen/run_prefix_bench.py --cases /tmp/screens \
  --server-pid <pid> --out benchmarks/screen/results/<name>-prefix.json
```

For MLX: `APC_ENABLED=1 mlx_vlm.server --port 8082 --model <folder>
--top-logprobs-k 20`, then `run_screen_bench.py` with `DECISION_BACKEND=mlxvlm`,
`DECISION_MODEL` and `DECISION_TOKENIZER` set to that folder.
