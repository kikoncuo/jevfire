# Run JEVfire on a CUDA box

JEVfire is a CPU sidecar connected to an existing vLLM server. It relies on
native batched completions, explicit `logprob_token_ids`, token-ID responses,
and automatic prefix caching. The measured backend version is **vLLM 0.29.0**.

## Tested backend configuration

Install vLLM in its own environment using its
[CUDA installation instructions](https://docs.vllm.ai/en/latest/getting_started/installation/gpu/).
The public benchmark used Qwen3.8-27B-FP8 on an RTX PRO 6000 Blackwell (96 GB
class), with the following settings. Capacity settings are specific to that
hardware and shared-GPU memory allocation; check fit on your machine.

```bash
vllm serve Qwen/Qwen3.8-27B-FP8 \
  --revision 017b9c7af6b5689d5dd426a76e0bc077eb5ca20a \
  --served-model-name qwen3.8-27b \
  --host 127.0.0.1 --port 8000 \
  --tensor-parallel-size 1 \
  --gpu-memory-utilization 0.45 \
  --max-num-batched-tokens 2096 \
  --max-num-seqs 64 \
  --max-model-len 16384 \
  --kv-cache-dtype fp8 \
  --reasoning-parser qwen3 \
  --enable-prefix-caching \
  --language-model-only
```

The original deployment had already cached this model revision. This command
pins that recorded snapshot explicitly. Model weights are downloaded by vLLM,
not distributed by JEVfire.

Install JEVfire from the repository in a second environment:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
export DECISION_VLLM_URL=http://127.0.0.1:8000
export DECISION_MODEL=qwen3.8-27b
export DECISION_TOKENIZER=Qwen/Qwen3.8-27B-FP8
export DECISION_TOKENIZER_REVISION=017b9c7af6b5689d5dd426a76e0bc077eb5ca20a
python -m uvicorn jevfire.app:app --host 127.0.0.1 --port 8010 --no-access-log
```

The sidecar exposes `/health`, `/docs`, `/openapi.json`, and `/v1/decisions`.
It verifies the served model and label tokenization at startup. If configured
above 128 requested scores, it also probes all 255 labels before becoming ready.

## Configuration

| Variable | Default | Purpose |
|:--|:--|:--|
| `DECISION_VLLM_URL` | `http://127.0.0.1:8000` | Native vLLM API root |
| `DECISION_MODEL` | `qwen3.8-27b` | Exact model ID returned by `/v1/models` |
| `DECISION_TOKENIZER` | `Qwen/Qwen3.8-27B-FP8` | Matching tokenizer ID or local path |
| `DECISION_TOKENIZER_REVISION` | unset | Pin a matching tokenizer snapshot |
| `DECISION_LOCAL_FILES_ONLY` | `0` | `1` requires a cached/local tokenizer |
| `DECISION_VLLM_API_KEY` | unset | Optional upstream bearer token |
| `DECISION_CACHE_BLOCK_TOKENS` | `0` | Verified cache boundary; zero disables alignment |
| `DECISION_MAX_SCORE_TOKENS` | `128` | Candidate-score chunk width; at most 256 |
| `DECISION_MAX_IMAGES` | `0` | Images accepted per decision request; zero rejects images ([details](image-context.md)) |

The HTTP client ignores proxy environment variables and allows four concurrent
classifications per sidecar process. Each classification can schedule multiple
field rows. Running multiple workers increases aggregate concurrency and must
be benchmarked separately.

The API has no built-in client authentication. The example binds to loopback;
use your own authenticated gateway for remote clients. The service does not
log request contexts; upstream vLLM logging follows your own configuration.
For tenant-specific cache separation, an application gateway can provide a
secret, application-controlled `cache_salt`; do not rely on a caller's salt
as an authentication boundary.

## Run on a Mac (llama.cpp, MLX or Splash)

On Apple silicon, JEVfire can score with `llama-server` from llama.cpp, with
`mlx_lm.server` or with Splash. Choose the backend with `DECISION_BACKEND` (or `--backend`
on `python -m jevfire`). The guarantees are the same as on vLLM: every label
is one token of the served model's tokenizer, every requested label score must
come back, and the answer is always one of the field's own values.

| Backend | Server | How labels are scored |
|:--|:--|:--|
| `llamacpp` | `llama-server` | `/completion` on token IDs with `n_probs`, which reports logprobs from the raw logits. A label outside the top `DECISION_LLAMACPP_TOP_N` (default 1024) is scored again over the whole vocabulary. A decision's fields share one context in one slot, so its images are read once ([details](api.md#one-context-per-decision-on-llamacpp)); `DECISION_LLAMACPP_ONE_CONTEXT=0` runs the fields side by side in separate slots instead. |
| `mlx` | `mlx_lm.server` | `/v1/completions` returns at most 10 top logprobs. Labels outside them are scored in further calls that add the same `logit_bias` to up to nine labels and to the unbiased top token; each label's logprob is that token's logprob plus the label's difference to it. |
| `splash` | [Splash](https://github.com/incoai/splash) started with `splash/serve.py` | A route added to Splash's `/v1/judgments` runs Jevfire's own prompt (chat with images, or token IDs) as a score job of Splash's engine, which returns the raw logits of the label tokens where the prompt ends. Images and `cache_salt` are supported. |

The llama.cpp and MLX backends do not accept `cache_salt`, and `mlx` takes no
images: a request with either is refused with HTTP 422 rather than served
without them.

### llama.cpp

```bash
brew install llama.cpp
llama-server -m "$(hf download unsloth/Qwen3.5-0.8B-GGUF Qwen3.5-0.8B-Q8_0.gguf)" \
  --alias qwen3.5-0.8b --host 127.0.0.1 --port 8080 -c 16384 -np 4
```

`-np 4` gives four slots, so four contexts stay cached; each slot holds
`-c / -np` tokens, and that per-slot size is the context limit JEVfire enforces.
`llama-server` keeps each slot's prompt cache, so a repeated context is reused.
A decision uses one slot, picked from its images and context; with
`DECISION_LLAMACPP_ONE_CONTEXT=0`, field `i` goes to slot `i % slots` instead.
For a vision model add its projector, for example
`--mmproj mmproj-F16.gguf` from the same repository. JEVfire does not send
images to llama.cpp yet; the projector only makes the server ready for it.

```bash
export DECISION_BACKEND=llamacpp
export DECISION_BACKEND_URL=http://127.0.0.1:8080
export DECISION_MODEL=qwen3.5-0.8b          # the --alias
export DECISION_TOKENIZER=Qwen/Qwen3.5-0.8B # the same model's HF tokenizer
python -m jevfire --port 8010
```

At startup JEVfire checks each of the 255 labels with the server's own
`/tokenize`, and checks that a rendered prompt tokenizes the same on both
sides. A tokenizer that does not match the GGUF stops the sidecar.

### MLX

```bash
python -m venv ~/.venvs/mlx && ~/.venvs/mlx/bin/pip install 'mlx-lm>=0.32'
MODEL="$(hf download mlx-community/Qwen3.5-0.8B-8bit)"
~/.venvs/mlx/bin/mlx_lm.server --model "$MODEL" --host 127.0.0.1 --port 8081
```

```bash
export DECISION_BACKEND=mlx
export DECISION_BACKEND_URL=http://127.0.0.1:8081
export DECISION_MODEL="$MODEL"   # the folder the server was started with
python -m jevfire --port 8010
```

With `mlx`, `DECISION_MODEL` is the local model folder: JEVfire reads the
tokenizer and context length from it, and rejects any answer the server
labels with another model (`mlx_lm.server` loads whatever model a request
names). Each request also checks that the server counted the same prompt
tokens JEVfire sent. MLX vision models (`mlx-vlm`) are not wired in.

### Splash

Splash's OpenAI routes refuse `logprobs` and `top_logprobs`, so a plain Splash
server cannot score labels. Its engine can: `splash/serve.py` runs Splash's own
`splash serve` and adds label scoring to `/v1/judgments` (requests without
`label_ids` still get Splash's own judgments).

Splash 1.8.2 refuses to score a prompt with an image. The fork
[`score-images`](https://github.com/kikoncuo/splash/tree/score-images)
([incoai/splash#1325](https://github.com/incoai/splash/pull/1325)) lifts that.
From the JEVfire repository root, build it once (about a minute; needs Xcode's
C++ compiler, not its Metal toolchain) and start it:

```bash
brew install incoai/tap/splash                  # version 1.8.2
splash/build_fork.sh ~/splash-score-images
SPLASH_ROOT=~/splash-score-images \
  ~/splash-score-images/python/bin/python3 -s splash/serve.py serve \
  --model unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M --port 8090 \
  --max-context 32K --max-concurrent-requests 8 --no-webui
```

Splash computes up to `--max-concurrent-requests` fields of a decision in one
pass: 8 is its maximum and 4 its default.

With the weights already on disk, add
`--model-dir /path/to/Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf
--mmproj /path/to/mmproj-BF16.gguf --draft-model /path/to/Qwen4-35B-A3B-DFlash2
--offline`. For text-only decisions the Homebrew install is enough: leave
`SPLASH_ROOT` out and use `$(brew --prefix splash)/libexec/python/bin/python3`.
The 35B model does not fit twice in 48 GB, so stop any `llama-server` that
holds it first. When `curl http://127.0.0.1:8090/ready` succeeds, start JEVfire:

```bash
export DECISION_BACKEND=splash
export DECISION_BACKEND_URL=http://127.0.0.1:8090
export DECISION_MODEL=unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M   # the id /v1/models lists
export DECISION_TOKENIZER=Qwen/Qwen4-35B-A3B
export DECISION_MAX_IMAGES=1
python -m jevfire --port 8010
```

Scores are the label logits through a log-softmax over the requested labels.
For one prompt they differ from full-vocabulary logprobs by a constant, so the
probabilities JEVfire reports are the same.

A decision is one request to Splash: the images and context are read once and the
fields are computed after them, together when memory allows. `POST /v1/prefill` computes the images,
the context and each field's definition before the query is known
([details](api.md#one-call-per-decision-on-splash)).

The route reaches into Splash's server modules, which are not a public API:
after a Splash upgrade, make one live request before relying on it.

### One request from the command line

`--request` answers one request file and exits, without starting HTTP:

```bash
python -m jevfire --backend llamacpp --url http://127.0.0.1:8080 \
  --model qwen3.5-0.8b --tokenizer Qwen/Qwen3.5-0.8B \
  --request examples/racing-request.json
```

### Measured on an M4 Max (48 GB)

Qwen3.5-0.8B, the two-field [racing request](../examples/racing-request.json),
24 timed requests per row after 2 warm-up requests, one at a time, measured
around `classify` in the same process (transport to the server included).
Cold: each request has a new context, so only the fixed system prompt can be
reused. Warm: the same request repeats, and the server serves the context
from its cache (llama.cpp evaluated 4 new tokens per field).
Raw results: [benchmarks/results/mac](../benchmarks/results/mac).

| Backend | Weights | Prefix | Median | p95 |
|:--|:--|:--|--:|--:|
| llama.cpp 0.9.0 (build 12110) | Q8_0 GGUF | cold | 71.0 ms | 75.6 ms |
| llama.cpp 0.9.0 (build 12110) | Q8_0 GGUF | warm | 19.7 ms | 20.5 ms |
| mlx-lm 0.32.2 | MLX 8-bit | cold | 61.8 ms | 63.4 ms |
| mlx-lm 0.32.2 | MLX 8-bit | warm | 14.5 ms | 15.3 ms |

Rerun with `python scripts/mac_latency.py examples/racing-request.json` and the
same `DECISION_*` variables. Many-choice fields cost more calls on MLX (one
per nine labels outside the top 10).

### Configuration for Mac backends

| Variable | Default | Purpose |
|:--|:--|:--|
| `DECISION_BACKEND` | `vllm` | `vllm`, `llamacpp`, `mlx`, `mlxvlm` or `splash` |
| `DECISION_BACKEND_URL` | `DECISION_VLLM_URL`, else per backend | Server root |
| `DECISION_MODEL` | required | llama.cpp alias, the MLX model folder, or Splash's model id |
| `DECISION_TOKENIZER` | required for llama.cpp | The served model's tokenizer; with MLX it must be the model folder |
| `DECISION_LLAMACPP_TOP_N` | `1024` | First-pass `n_probs`; missing labels trigger a full-vocabulary pass |

## Cache alignment

The tested hybrid model used **1,568-token cache blocks** and Mamba `align`
mode. Verify your actual engine's cache settings and runtime cache-hit counters
before enabling this value. It is not a universal Qwen/vLLM constant.
See vLLM's [hybrid KV cache design](https://docs.vllm.ai/en/latest/design/hybrid_kv_cache_manager/).

```bash
# Only after confirming this block size on your deployment:
export DECISION_CACHE_BLOCK_TOKENS=1568
```

Restart the sidecar to load changed environment variables. `auto` then selects
aligned prefill for at least 16 fields, or at least four fields when context is
at least one block long. Without a configured block, it uses ordinary batching.

Alignment inserts newline-token padding at the end of the common context. The
first real field populates the cache; remaining fields follow in a batch. This
changes token positions, so validate both latency and semantic accuracy.
The measured [cache probe](../benchmarks/results/cache-proof.json) recorded
42,336 reused tokens, exactly 27 × 1,568, for 28 fields.

## Optional 256-score patch

**Only tested on vLLM 0.29.0.** Stock vLLM limits `logprob_token_ids` to 128.
JEVfire already supports 129–255 choices by scoring two chunks of the same
full-option prompt, then combining all raw scores before normalization.

The optional patch raises the engine's requested-score limit to 256. Validation
and the GPU sampler use the same constant. This affects engine buffers; it is
not a context-window increase or a model-weight change. Stop/drain your own
vLLM service before applying it, then restart it normally. These instructions
do not manage or stop any processes for you.

In the **vLLM environment**, from the JEVfire repository root:

```bash
python -c 'import importlib.metadata as m; assert m.version("vllm") == "0.29.0", "Patch requires vLLM 0.29.0"'
VLLM_PACKAGE_ROOT="$(python -c 'import importlib.util as u; from pathlib import Path; print(Path(u.find_spec("vllm").origin).parent.parent)')"
patch --dry-run -p1 -d "$VLLM_PACKAGE_ROOT" < patches/vllm-0.29-score-cap.patch
test ! -e "$VLLM_PACKAGE_ROOT/vllm/sampling_params.py.jevfire-backup" && \
  cp "$VLLM_PACKAGE_ROOT/vllm/sampling_params.py" "$VLLM_PACKAGE_ROOT/vllm/sampling_params.py.jevfire-backup"
patch -p1 -d "$VLLM_PACKAGE_ROOT" < patches/vllm-0.29-score-cap.patch
```

Run each step only if the previous step succeeds. After restarting vLLM, set
`DECISION_MAX_SCORE_TOKENS=256` in the sidecar environment and restart it.
Check that `/health` reports `max_score_tokens: 256`; run the live regression:

```bash
DECISION_TEST_URL=http://127.0.0.1:8010 pytest tests/test_parallel_decoding_live.py -q
```

The API still accepts at most **255 choices** per field. The extra backend slot
is not another advertised API choice. A failed capability probe prevents startup.
Package upgrades can replace the patch; recheck version and behavior after upgrades.

### Roll back

Set the sidecar back to `DECISION_MAX_SCORE_TOKENS=128` and restart it first.
Drain/stop your vLLM service, then reverse the patch in the same vLLM environment:

```bash
patch --dry-run -R -p1 -d "$VLLM_PACKAGE_ROOT" < patches/vllm-0.29-score-cap.patch
patch -R -p1 -d "$VLLM_PACKAGE_ROOT" < patches/vllm-0.29-score-cap.patch
```

Restart vLLM and rerun health/live tests. The backup is available for inspection;
do not restore an old package file over a newly upgraded vLLM version.

## Other models

The engine is written against the vLLM API, but compatibility is not guaranteed
by parameter count alone. A tokenizer must supply 255 distinct round-tripping
single-token labels, and the chat template must elicit an immediate label.
Test option ordering, accuracy, prefill cost, cache behavior, and throughput.
This release includes measured results for one model and hardware configuration.
