# Use images as decision context

JEVfire can decide on an image in **one pass**: the request carries the image,
the served vision model sees its pixels, and the labels are scored at the
answer position of that same forward pass. Nothing is generated before the
scores, so no description text is written or read.

```text
image(s) + context + field definition → vision model, 1 token → label logprobs → typed fields
```

When the decision model has no vision, the **two-stage** mode still works: a
separate vision model writes a text observation, then JEVfire scores that text.
It costs an extra generation and loses whatever the observation leaves out. The
[Python example](../examples/image_context.py) runs either mode.

## Single pass

### Request

Add `images` to an ordinary [decision request](api.md#images): one to eight
`{"url": ...}` objects, each an HTTP(S) URL or a base64 data URL
(`data:image/png;base64,...`; PNG, JPEG, WebP or GIF).

```json
{
  "context": "Spoken command: click the blue button.",
  "images": [{"url": "data:image/png;base64,iVBORw0KGgo..."}],
  "schema": {
    "action": {"type": "enum", "description": "Which action fits the command?",
               "choices": ["click", "drag", "type"]},
    "visible": {"type": "boolean", "description": "Is a blue button visible?"}
  }
}
```

The response has the same shape as a text request, plus `images` (how many the
model saw). Values still come only from each field's declared choices; missing
or non-finite label scores still fail with 502 and never become a default.

### What the backend receives

The shared layer ([`build_messages`](../jevfire/core.py)) turns each field into
one OpenAI-style chat conversation: the system instruction, then a user turn with
the image parts in request order, then the context and that field's definition
as text. The images and context form a prefix shared by every field. A backend
with a chat route that accepts image parts and returns label logprobs can score
these conversations as they are.

On vLLM the sidecar sends all fields in one call to `/v1/chat/completions/batch`
(vLLM 0.29), which runs the model's processor on the images:

```json
{
  "model": "vision",
  "messages": [
    [{"role": "system", "content": "You classify fields ..."},
     {"role": "user", "content": [
       {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}},
       {"type": "text", "text": "{\"context\": \"Spoken command: ...\"}\nSelected field definition: {...}"}
     ]}],
    "... one conversation per field ..."
  ],
  "max_tokens": 1,
  "temperature": 0,
  "logprobs": true,
  "top_logprobs": 0,
  "logprob_token_ids": [32, 33, 34],
  "return_tokens_as_token_ids": true,
  "add_generation_prompt": true,
  "chat_template_kwargs": {"enable_thinking": false}
}
```

Each returned choice has exactly one position in `logprobs.content`; its
`top_logprobs` holds the requested label tokens (`token_id:<id>`), which are
scored exactly like the text path. More than one position, or any missing
label, is rejected. Text requests keep using `/v1/completions` with token IDs.

### Deployment

Serve a vision model with image input enabled, and tell the sidecar how many
images a request may carry:

```bash
vllm serve Qwen/Qwen2.5-VL-3B-Instruct --served-model-name vision \
  --limit-mm-per-prompt '{"image": 2}'

DECISION_MODEL=vision DECISION_TOKENIZER=Qwen/Qwen2.5-VL-3B-Instruct \
DECISION_MAX_IMAGES=2 uvicorn jevfire.app:app --port 8010
```

`DECISION_MAX_IMAGES` defaults to `0`. With a positive value the sidecar
scores a small gray test image at startup and refuses to start if the backend
cannot. Keep it at or below the backend's image limit. Use your installed vLLM
version's options; a model served with a reasoning parser must still return
logprobs for the answer position.

### Models without vision

Images are never dropped. A request with images gets **422** and is not scored
when:

- the sidecar runs with `DECISION_MAX_IMAGES=0` (the default): "Model 'X' is
  served without image input; this deployment cannot score images...";
- the request has more images than `DECISION_MAX_IMAGES`;
- the backend itself says the model is not multimodal or allows zero images
  (vLLM's `is not a multimodal model` and `At most 0 image(s) may be provided`).

Other backend errors stay 502, as for text.

### Limits

- `aligned_prefill` pads text-token prompts and is refused with images; `auto`
  resolves to `batch`, and `prefill_then_batch` works.
- The sidecar cannot count image tokens, so the context-window check happens
  in the backend; `max_prompt_tokens` is `null` and `usage.prompt_tokens`
  includes image tokens.
- Remote URLs are fetched by the backend under its own media policy; send a
  data URL for screenshots the server cannot reach.
- No latency or accuracy figure is claimed for the single pass yet. The
  README's text speedups were measured on text only.

### Run the example

```bash
python examples/image_context.py --single-pass \
  --image assets/browser-demo.png --endpoint http://127.0.0.1:8010
```

It sends one request to JEVfire with the image as a data URL and prints the
typed decision, its token usage and its timing (`mode`:
`single_pass_image_decisions`). It stops on abstention or any out-of-schema
value.

## Two stages: vision to text, then decide

Use this when the decision model has no vision.

```text
image + task text → vision chat endpoint → text observation
                                               ↓
                          JEVfire /v1/decisions → typed fields
```

### Requirements

- A running JEVfire sidecar and its text-scoring backend; use the
  [normal quickstart](../README.md#quickstart).
- A vision-capable model served through vLLM's `/v1/chat/completions`, with
  image input enabled, its processor/vision weights loaded, and a working chat
  template. A text-only checkpoint or a server configured with an image limit
  of zero will not work. The served model name comes from `/v1/models`.
- Python 3.11+ and the repository's normal dependencies (`httpx` and `pydantic`
  are already included). The helper does not load model weights locally.

vLLM accepts image content through its Chat Completions API, including remote
URLs and base64 data URLs. Its model table lists Qwen2.5-VL among supported
vision models. See the upstream [multimodal input guide](https://docs.vllm.ai/en/stable/features/multimodal_inputs/)
and [supported models](https://docs.vllm.ai/en/stable/models/supported_models/).

For a **separate vision backend**, this is an example launch configuration on
a suitable CUDA host with a compatible vLLM installation and available GPU
memory. It is not a command to run alongside an already full GPU:

```bash
vllm serve Qwen/Qwen2.5-VL-3B-Instruct \
  --served-model-name vision \
  --host 127.0.0.1 --port 8020 \
  --max-model-len 8192 \
  --limit-mm-per-prompt '{"image": 1}'
```

Use your installed vLLM version's CLI options and verify model compatibility.
The vision URL and JEVfire's backend can point to the same server **if that
deployment supports both image chat and JEVfire's required text scoring**;
the pipeline still makes two stages of inference. A second model is optional.

### Run the two-stage example

From the repository root, after installing the package and starting the services:

```bash
python examples/image_context.py \
  --image assets/browser-demo.png \
  --context 'Describe the depicted game scene and any readable interface text.' \
  --vision-url http://127.0.0.1:8020 \
  --vision-model vision \
  --endpoint http://127.0.0.1:8010
```

Replace the local image with your own PNG, JPEG, WebP, or GIF. The helper
base64-encodes its bytes and sends them to the vision endpoint; the server does
not need access to your local filesystem. It also accepts an HTTP(S) URL:

```bash
python examples/image_context.py \
  --image https://vllm-public-assets.s3.us-west-2.amazonaws.com/multimodal_asset/duck.jpg \
  --vision-url http://127.0.0.1:8020 --vision-model vision
```

`--image 'data:image/png;base64,...'` is supported too; substitute actual base64
data. For large images, prefer a file argument rather than a long shell argument.
Remote URLs are fetched by the vision server. Use sources accessible to that
server and apply its normal media-access policy.

Both endpoint arguments accept a server origin or a base ending in `/v1`.
If your endpoints require bearer authentication, set `VISION_API_KEY` and/or
`DECISION_API_KEY` separately. The latter is for a gateway in front of JEVfire;
the example does not add authentication to the sidecar.

The demo classifies three fixed fields: `scene` (`indoor`, `outdoor`, `unknown`),
`readable_text` (`present`, `absent`, `unknown`), and `needs_review` (boolean).
Customize `vision_request`, `decision_request`, and `ImageDecision` together
for another application. Its prompt asks the vision stage to preserve missing
evidence and uncertainty rather than guess. The helper stops if observation
generation is empty or truncated, the API fails, or JEVfire abstains; it does
not silently substitute a fabricated observation.

Example **response shape**, not a recorded inference result:

```json
{
  "mode": "vision_observation_then_text_decisions",
  "observation": "A rendered outdoor scene with readable interface labels.",
  "parsed_json": {
    "scene": "outdoor",
    "readable_text": "present",
    "needs_review": false
  },
  "vision_usage": {"prompt_tokens": 500, "completion_tokens": 20},
  "elapsed_ms": {"vision": 1200, "decisions": 120, "total": 1320}
}
```

### The two-stage HTTP payloads

The first request goes to the **vision server**, not JEVfire:

```http
POST /v1/chat/completions
Content-Type: application/json
```

```json
{
  "model": "vision",
  "messages": [{
    "role": "user",
    "content": [
      {"type": "text", "text": "Describe the scene and readable text. Note uncertainty."},
      {"type": "image_url", "image_url": {"url": "https://vllm-public-assets.s3.us-west-2.amazonaws.com/multimodal_asset/duck.jpg"}}
    ]
  }],
  "temperature": 0,
  "max_tokens": 256
}
```

For a local file, the helper replaces `image_url.url` with
`data:image/png;base64,<encoded bytes>`. vLLM's server processes the image;
there is no manual `<image>` token in the text. The example additionally uses
a system instruction and disables thinking through a vLLM chat-template
argument, where the model's template supports it.

The second request goes to **JEVfire**, using the returned observation:

```json
{
  "context": "Task: classify the image. Vision observation: An outdoor duck beside water; no readable text is visible.",
  "schema": {
    "scene": {
      "type": "enum",
      "description": "Classify the scene from the observation. Use unknown when evidence is missing or ambiguous.",
      "choices": ["indoor", "outdoor", "unknown"]
    }
  }
}
```

The Python helper implements a larger three-field version of this request.

### Cost, guarantees, and browser limits

Image encoding/transfer, vision processing, image-token prefill, and generation
of the observation all add latency. Then JEVfire prefills and scores the text.
The helper measures both stages and total wall time, including HTTP; it makes
no claim that the README's text-only speedup applies to images. Reusing an
observation for an unchanged scene can save a vision call, but your application
must expire it when the scene changes and reject stale decisions.

JEVfire still guarantees declared keys and allowed values in its assembled
output. It cannot guarantee that the vision model saw the scene correctly,
that its summary preserved every important detail, or that the classifier
chose the right label. Evaluate **perception errors** separately from
**decision errors**, and preserve an explicit `unknown` path. Relative label
scores are not calibrated probabilities of correctness. Application rules
remain responsible for executing actions.

The [browser demo](../web/README.md) currently passes symbolic text to its
pinned Qwen 3.5 0.8B build; it does not send screenshots to the model. WebLLM
does have [image content types](https://github.com/mlc-ai/web-llm/blob/main/src/openai_api_protocols/chat_completion.ts),
but image inference also requires a compatible compiled model with an image
embedding entry point. The model family's vision capability does not establish
that this demo's compiled text-scoring path supports images. This Python helper
uses a server and does not change the browser demo's local-only behavior.

## Verification status

CPU tests mock the HTTP boundaries; they check contracts, not a vision model's
accuracy. Run:

```bash
python -m pytest -q tests/test_native_images.py tests/test_image_context.py
```

`tests/test_native_images.py` covers the request schema, the vLLM payload (one
batched chat call carrying every image in every field's conversation,
`max_tokens: 1`, label token IDs), reading the labels from the single scored
position, and the 422 paths for deployments without vision. The payload was
also validated against vLLM 0.29.0's own `BatchChatCompletionRequest` model,
and a choice built with its logprob classes decodes to the expected label.

The single pass has **not** yet run against a live vision model. On September
16, 2026, a two-stage request reached the existing Qwen3.8-27B vLLM deployment
and got HTTP 400: `At most 0 image(s) may be provided in one prompt.` That
deployment serves no images; with this change the sidecar turns that answer
into a 422 instead of a decision.
