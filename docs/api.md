# Decision API

`POST /v1/decisions` takes a context and a **JEVfire field schema**. The `schema`
property is a mapping of field names to definitions; it is not standard JSON Schema.
The [racing request](../examples/racing-request.json) is a complete example.

| Parameter | Default | Contract |
|:--|:--|:--|
| `context` | required | Nonempty string, at most 100,000 characters; rendered prompt must fit backend token limit |
| `query` | unset | Nonempty string, at most 100,000 characters, rendered after each field definition; see [Late query and prefill](#late-query-and-prefill) |
| `images` | unset | 1–8 images the model sees in the scoring pass; see [Images](#images) |
| `schema` | required | 1–64 independent fields |
| `strategy` | `auto` | `auto`, `batch`, `prefill_then_batch`, `aligned_prefill` |
| `score_temperature` | `1.0` | 0.05–10; rescales label logprobs, not generation temperature |
| `min_probability` | unset | Relative-score abstention threshold from 0–1 |
| `cache_salt` | unset | Nonempty string, at most 256 chars; passed to vLLM and Splash. The llama.cpp and MLX backends refuse it (422) |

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
whose user turn holds the images, in request order, then the context, the
field definition and the query, if any. The images and context come first, so all fields share that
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

## Late query and prefill

`context` comes before every field definition. `query` comes after it, as
`{"query": "..."}` on its own line at the end of the user turn, followed only
by the chat template's end of turn and answer prefix. A request without
`query` renders exactly as before.

So everything except the query (system prompt, images, context, the field
definition) is a prefix that does not depend on it. A client that knows the
screen and the schema before it knows the words, such as a voice agent while
the user is still talking, sends that request without `query` to
`POST /v1/prefill`:

```json
{"context": "...", "images": [{"url": "data:image/png;base64,..."}],
 "schema": {"action": {...}, "row": {...}, "col": {...}}}
```

The sidecar computes each field's prompt up to where its query starts and
answers once the server holds all of them:

```json
{"model": "qwen4-35b-a3b", "fields": ["action", "row", "col"],
 "backend_requests": 3, "elapsed_ms": 4620.3,
 "usage": {"prompt_tokens": 3396, "completion_tokens": 0, "total_tokens": 3396}}
```

The decision is then the same request with `query` added, sent to
`/v1/decisions`. Each field's prefill tokens are an exact prefix of that
field's decision tokens, so the server computes only the query and the end of
the template. A prefill request that has `query` is refused with 422. Prefill
does not score or return a decision.

The llama.cpp and Splash backends implement prefill; the others answer 501 and
their decisions with `query` work as usual. Send the same `cache_salt`, if any,
with both requests.

### One context per decision on llama.cpp

Every field prompt starts with the same system prompt, images and context. By
default (`DECISION_LLAMACPP_ONE_CONTEXT=1`) the llama.cpp backend sends that
shared part once, unscored, to one server slot and then scores each field after
it in the same slot, one after another. The images are read once per decision
instead of once per field. On a hybrid model such as Qwen4-35B-A3B this is
what makes the reuse possible: llama-server can only go back in a slot's cache
to a checkpoint, and it writes them where a prompt ends, so the shared part
has to end a request of its own. Fields stay independent: no field sees
another field's answer, and each field's full prompt is what gets scored.

The slot is chosen from the images and shared text, so a prefill and the
decision that follows land in the same slot. Prefill then computes only the
shared part, once; the decision computes each field's definition and the query.

#### The same question gets the same scores

llama-server puts the prompts it receives together in one batch, and it cuts
each prompt into pieces at points that depend on where the prompt ends and on
what its slot had cached. The model's numbers depend on both. On one context
the backend keeps both fixed:

- Decisions take turns: only one request of this sidecar is on the server.
- Every prompt is cut at the end of its context, also when a screen decision has
  one field, so a field is computed in the same pieces whichever fields are asked
  with it.
- The cached shared part is reused only when it is exactly the same one.

A text-only decision with one field is the exception: its prompt goes whole, in
one call, and resumes from whatever part of it is cached. Cutting it cost about
0.2 s of 0.7 s; its probability moved by up to 0.035 in the same test.

Two things stay outside. Another client of the same `llama-server`, such as a
chat, can still share a batch with a decision. And a stable score is not a
calibrated one: a small change in the context can still move a field the
screen does not answer.

With `DECISION_LLAMACPP_ONE_CONTEXT=0`, field `i` runs in server slot
`i % slots` and fields run side by side: start `llama-server` with `-np` at
least the number of fields, so each field keeps its own prefix. A prefill then
computes every field's prompt up to the query, and the decision computes only
the query and the end of the template. With fewer slots, fields that share a
slot overwrite each other's prefix. A prefix stays only until the next request
in that slot with a different prefix, so prefill once per screen and schema,
right before the decision.

### One call per decision on Splash

Splash also resumes a prompt only where it kept a state. The Splash backend
sends a decision as one call: the part its fields share (system prompt, images,
context) once, and how each field goes on. Splash computes the shared part once,
keeps a state where it ends, and then computes the fields together, up to its
`--max-concurrent-requests`. Each field computed at once needs memory for its own
state (about 135 MiB on Qwen4-35B-A3B). When that is short, Splash computes the
fields in turn, still within the one call.

Prefill computes the shared part and also each field's definition, without
scoring, and keeps a state after each. The decision that follows computes only
the last few tokens of a definition, the query and the end of the chat template.
A decision that asks other fields on the same images and context still starts
after the shared part.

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
| 422 | Invalid schema, unsupported strategy configuration, overlong prompt, images sent to a deployment without image input, or a prefill request with `query` |
| 501 | `/v1/prefill` on a backend without prefill |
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
