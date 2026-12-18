"""Label scores on Splash's engine, images included: /v1/judgments with "label_ids".

Splash's own /v1/judgments scores options from raw last-position logits, but only for
its fixed text prompt. Its engine scores any prompt: a job with max_new_tokens 0 and
score_tokens returns the raw logits of those tokens where the prompt ends. This add-on
gives that to Jevfire for a whole decision in one call: what its fields share, once,
and how each field's prompt goes on from there.

  {"label_ids": [...], "messages": [...], "endings": ["...", ...]}
      a chat conversation (image parts allowed) whose last text part is the shared
      context. Each ending is added to that text, and the conversation is prepared
      exactly as /v1/chat/completions prepares it (template with thinking off, image
      encoding, prefix cache);
  {"label_ids": [...], "prompt": [ids], "endings": [[ids], ...]}
      the same from token ids, scored as given.

All the prompts go to the engine together, which computes up to --max-concurrent-requests
of them in one pass.

On a model with recurrent layers, Splash resumes a prompt only where it kept a state: at
the end of its head (normally the system prompt) and at the end of the prompt. The head
is moved here to the end of the shared part, so the images and context are read once.

With "prefill": true nothing is scored. Each prompt stops where its ending does, before
the template closes the turn, so a state is kept there too: a later call whose endings
start with these ones computes only what it adds.

Answer: {"results": [{"option_logits", "prompt_tokens", "cached_tokens",
"forward_seconds", "total_seconds"}, ...]}, one per ending. Bodies without "label_ids"
go to Splash's own judgments.
"""

import dataclasses

from server import protocol as wire
from server import request_fields
from server.dialects import scoring
from server.errors import APIError

# Any text a prompt does not go on with by itself: shows where an ending stops.
GOES_ON = "{"


def _ids(value, what):
    if (
        not isinstance(value, list)
        or not value
        or not all(type(x) is int for x in value)
    ):
        raise APIError(400, f"{what} must be a non-empty array of token ids")
    return value


def _shared_length(a, b):
    """How many leading tokens two prompts have in common."""
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return i
    return min(len(a), len(b))


def _with_ending(messages, ending):
    """The conversation with more text at the end of its last text part."""
    *before, last = messages
    content = last["content"]
    if isinstance(content, list):
        *parts, text = content
        content = [*parts, {**text, "text": text["text"] + ending}]
    else:
        content += ending
    return [*before, {**last, "content": content}]


def _chat_prompts(app, body, endings, prefill, deadline):
    """(job, where its ending stops) per ending, and where the shared part ends."""
    chat = {"max_tokens": 1, "temperature": 0, "reasoning_effort": "none"}
    for key in ("model", "cache_salt", "priority"):
        if key in body:
            chat[key] = body[key]

    def prepare(ending):
        try:
            messages = _with_ending(body["messages"], ending)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            raise APIError(
                400, "messages must end in text and endings must be strings"
            ) from None
        return app.prepare({**chat, "messages": messages}, deadline=deadline)

    prompts = []
    for ending in endings:
        job = prepare(ending)
        end = len(job.prompt_tokens)
        if prefill:
            longer = prepare(ending + GOES_ON)
            end = _shared_length(job.prompt_tokens, longer.prompt_tokens)
        prompts.append((job, end))
    shared = _shared_length(prompts[0][0].prompt_tokens, prepare("").prompt_tokens)
    return prompts, shared


def _token_prompts(app, body, endings, deadline):
    shared = _ids(body["prompt"], "prompt")
    prompts = []
    for ending in endings:
        tokens = shared + _ids(ending, "each ending")
        if len(tokens) > app.max_context:
            raise APIError(400, "prompt is longer than the context")
        job = app.score_job(
            tokens,
            (),
            deadline,
            request_fields.priority(body),
            request_fields.cache_salt(body),
        )
        prompts.append((job, len(tokens)))
    return prompts, len(shared)


def _jobs(app, body, deadline):
    label_ids = _ids(body["label_ids"], "label_ids")
    endings = body.get("endings")
    if not isinstance(endings, list) or not endings:
        raise APIError(400, "endings must be a non-empty array")
    prefill = body.get("prefill") is True
    if "messages" in body:
        prompts, shared = _chat_prompts(app, body, endings, prefill, deadline)
    elif "prompt" in body:
        prompts, shared = _token_prompts(app, body, endings, deadline)
    else:
        raise APIError(400, "send messages or prompt with label_ids")
    jobs = []
    for job, end in prompts:
        # A score job runs with default greedy sampling, as Splash's judgments.
        changes = {
            "max_new_tokens": 0,
            "score_tokens": tuple(label_ids),
            "sampling": wire.SamplingParameters(),
            "seed": 0,
            "head_tokens": min(shared, end - 1),
        }
        if prefill:
            changes |= {
                "prompt_tokens": job.prompt_tokens[:end],
                "generation_prompt_tokens": 0,
            }
        jobs.append(dataclasses.replace(job, **changes))
    return jobs


def _run_together(exchange, jobs):
    """Every job's result. One that fails ends the others."""
    try:
        for job in jobs:
            exchange.submit(job)
        return [scoring.await_done(exchange, job) for job in jobs]
    except BaseException:
        for job in jobs:
            exchange.app.backend.cancel(job)
        raise


def wrap(original):
    def post(exchange, body, deadline):
        if "label_ids" not in body:
            return original(exchange, body, deadline)
        exchange.app.check_model(body)
        results = _run_together(exchange, _jobs(exchange.app, body, deadline))
        exchange.send_json(
            200,
            {
                "results": [
                    {
                        "option_logits": list(result.option_logits),
                        "prompt_tokens": result.prompt_tokens,
                        "cached_tokens": result.cache.matched_tokens,
                        "forward_seconds": result.start_to_first_token_ms / 1000.0,
                        "total_seconds": result.request_wall_ms / 1000.0,
                    }
                    for result in results
                ]
            },
        )

    return post
