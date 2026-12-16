# Decision API

`POST /v1/decisions` takes a context and a **JEVfire field schema**. The `schema`
property is a mapping of field names to definitions; it is not standard JSON Schema.
The [racing request](../examples/racing-request.json) is a complete example.

| Parameter | Default | Contract |
|:--|:--|:--|
| `context` | required | Nonempty string, at most 100,000 characters; rendered prompt must fit backend token limit |
| `images` | unset | 1–8 images the model sees in the scoring pass; see [Images](#images) |
| `schema` | required | 1–64 independent fields |
| `strategy` | `auto` | `auto`, `batch`, `prefill_then_batch`, `aligned_prefill` |
| `score_temperature` | `1.0` | 0.05–10; rescales label logprobs, not generation temperature |
| `min_probability` | unset | Relative-score abstention threshold from 0–1 |
| `cache_salt` | unset | Nonempty string, at most 256 chars; passed to vLLM. The llama.cpp and MLX backends refuse it (422) |

Boolean field: `{"type":"boolean","description":"Is boost explicitly charged?"}`.
Enum field: `{"type":"enum","description":"Choose a lane.","choices":["left","hold","right"]}`.
Enums need 2–255 distinct, nonblank strings; each is at most 1,000 characters.
Descriptions are 1–4,000 characters; names are 1–128 characters without controls.
Additional properties are rejected.

## Images

`images` is a list of `{"url": ...}` objects. Each `url` is either an HTTP(S)
URL, fetched by the backend, or a base64 data URL:
`data:image/<png|jpeg|webp|gif>;base64,<data>`. The base64 must decode; other
schemes (`file:`, `ftp:`), other media types and extra keys are rejected with 422.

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

With images, the model scores the labels with the pixels in the same pass:
there is no text description step. Each field becomes one chat conversation
whose user turn holds the images, in request order, then the context and the
field definition. The images and context come first, so all fields share that
prefix. The backend runs the model's own processor, generates one token, and
returns the label logprobs at that position. Field values still come only from
the declared choices.

Only a deployment set up for images accepts them. The sidecar's
`DECISION_MAX_IMAGES` (default `0`) is the most images it accepts per request,
and at startup it checks that the served model scores a test image. A request
with images to a text-only deployment, or with more images than allowed, is
rejected with 422 before inference and never scored on the text alone.

Image requests use `batch` or `prefill_then_batch`; `auto` resolves to `batch`.
`aligned_prefill` pads text-token prompts and returns 422 with images. The
context-window check for image requests happens in the backend, because only
its processor knows how many tokens an image takes; `max_prompt_tokens` is
`null` and `usage.prompt_tokens` includes the image tokens.

## Response

The response includes:

| Property | Meaning |
|:--|:--|
| `parsed_json` | Field names mapped to booleans/strings, or `null` on abstention |
| `fields` | Per-field winner, original candidate scores and normalized probabilities |
| `scores_are_calibrated` | Always `false` |
| `abstained_fields` | Fields below the requested relative-score threshold |
| `strategy`, `requested_strategy` | Resolved strategy and caller selection |
| `images` | Number of images the model saw while scoring |
| `mode` | Scoring backend, for example `vllm_parallel_categorical_scoring` or `llamacpp_parallel_categorical_scoring` |
| `backend_requests` | Number of completion calls to the backend |
| `elapsed_ms` | Service-side elapsed time; client latency includes transport |
| `usage` | Logical prompt/output token usage, including cached tokens and padding |
| `max_prompt_tokens`, `cache_block_tokens` | Prompt length and configured cache boundary |

Each entry of `fields` includes `value`, `selected_value`, `probability`,
`abstained`, `candidate_probability_mass`, and a `candidates` list containing
`value`, `label`, `probability`, and `logprob`. `selected_value` remains visible
when `value` is `null`; do not execute it as though abstention succeeded.

The winning probability is normalized **only over that field's candidate labels**.
It is not calibrated correctness. The model may assign little vocabulary mass
to all offered labels. Label mapping and order can influence outcomes.

## Strategies

- `batch`: score all field prompts together.
- `prefill_then_batch`: finish the first field, then submit the remaining fields.
- `aligned_prefill`: align the common prefix to the configured cache boundary,
  finish the first field, then submit the remainder. Requires a positive verified
  `DECISION_CACHE_BLOCK_TOKENS`.
- `auto`: use alignment for at least 16 fields, or at least four fields with
  context at least one cache block long; otherwise batch. With no configured
  cache block, always batch.

Each field includes its full label-to-value mapping in every score chunk. For
more choices than the score cap, raw logprobs from identical prompt chunks are
combined before normalization. The generated token itself is not used.

## Failures

| HTTP | Meaning |
|:--|:--|
| 422 | Invalid schema, unsupported strategy configuration, overlong prompt, or images sent to a deployment without image input |
| 502 | Backend error or missing/nonfinite requested scores |
| 503 | `/health` could not reach a healthy backend |
| 504 | Backend scoring timed out |

There is no fabricated first-choice answer or external-provider fallback.

## Nested objects and arrays

The inference contract is flat. Your application can deterministically compose
known nested structure after scoring, as in [tool_router.py](../examples/tool_router.py):

```python
decision = response["parsed_json"]
command = {
    "routing": {"tool": decision["tool"], "priority": decision["priority"]},
    "checks": [{"name": "confirmation", "required": decision["confirmation"]}],
}
```

This does not infer array length, free-text arguments, sibling dependencies, or
arbitrary nested objects. For dependent decisions, use sequential stages or a
single enum of valid joint actions. Validate action permissions in your own app.
