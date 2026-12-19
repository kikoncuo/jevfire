"""Label scores on Splash's engine: /v1/judgments with "label_ids".

Splash's own /v1/judgments scores options from raw last-position logits, but only for
its fixed text prompt. Its engine returns the raw logits of chosen tokens where any
prompt ends: a job with max_new_tokens 0 and score_tokens. (A prompt with images needs
the fork that build_fork.sh builds; Splash 1.8.2 refuses it.) This add-on gives that to
Jevfire for a whole decision in one call: what its fields share, once, and how each
field's prompt goes on from there.

  {"label_ids": [...], "messages": [...], "endings": ["...", ...]}
      a chat conversation whose last text part is the shared context. Each ending is
      added to that text, and the conversation is prepared as /v1/chat/completions
      prepares it, with thinking off;
  {"label_ids": [...], "prompt": [ids], "endings": [[ids], ...]}
      the same from token ids, scored as given.

All the prompts go to the engine together. It computes them in one pass when it has memory
for a state per prompt, at most --max-concurrent-requests of them, and otherwise in turn.

A model with recurrent layers resumes a prompt only where Splash kept a state. Splash
keeps one near the end of a prompt and one where its head, normally the system prompt,
ends. Here the head ends with the shared part, so the images and context are read once.

With "prefill": true each prompt stops where its ending does, before the template closes
the turn, so a state is kept there too, and the logits in the answer mean nothing.

Answer: {"results": [{"option_logits", "prompt_tokens", "cached_tokens",
"forward_seconds", "total_seconds"}, ...]}, one per ending. Bodies without "label_ids"
go to Splash's own judgments.
"""

import dataclasses
import typing

from server import protocol as wire
from server import request_fields
from server.dialects import scoring
from server.errors import APIError

# Added to an ending to find where it stops in the rendered prompt: the prompts with and
# without it agree up to there. The template never closes a turn with it.
BOUNDARY_PROBE = "{"


class Prompt(typing.NamedTuple):
    job: typing.Any
    ready_tokens: int  # what a prefill computes: the prompt without the template's end
    shared_tokens: int


def _ids(value, what):
    if (
        not isinstance(value, list)
        or not value
        or not all(type(x) is int for x in value)
    ):
        raise APIError(400, f"{what} must be a non-empty array of token ids")
    return value


def _shared_length(a, b):
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return i
    return min(len(a), len(b))


def _with_ending(messages, ending):
    *before, last = messages
    content = last["content"]
    if isinstance(content, list):
        *parts, text = content
        content = [*parts, {**text, "text": text["text"] + ending}]
    else:
        content += ending
    return [*before, {**last, "content": content}]


def _chat_prompts(app, body, endings, deadline):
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

    def tokens_before_probe(job, ending):
        probed = prepare(ending + BOUNDARY_PROBE)
        return _shared_length(job.prompt_tokens, probed.prompt_tokens)

    jobs = [prepare(ending) for ending in endings]
    shared = tokens_before_probe(prepare(""), "")
    return [
        Prompt(job, tokens_before_probe(job, ending), shared)
        for job, ending in zip(jobs, endings)
    ]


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
        prompts.append(Prompt(job, len(tokens), len(shared)))
    return prompts


def _jobs(app, body, deadline):
    label_ids = _ids(body["label_ids"], "label_ids")
    endings = body.get("endings")
    if not isinstance(endings, list) or not endings:
        raise APIError(400, "endings must be a non-empty array")
    if "messages" in body:
        prompts = _chat_prompts(app, body, endings, deadline)
    elif "prompt" in body:
        prompts = _token_prompts(app, body, endings, deadline)
    else:
        raise APIError(400, "send messages or prompt with label_ids")
    jobs = []
    for job, ready_tokens, shared_tokens in prompts:
        # A score job runs with default greedy sampling, as Splash's judgments.
        changes = {
            "max_new_tokens": 0,
            "score_tokens": tuple(label_ids),
            "sampling": wire.SamplingParameters(),
            "seed": 0,
            "head_tokens": min(shared_tokens, ready_tokens - 1),
        }
        if body.get("prefill") is True:
            changes |= {
                "prompt_tokens": job.prompt_tokens[:ready_tokens],
                "generation_prompt_tokens": 0,
            }
        jobs.append(dataclasses.replace(job, **changes))
    return jobs


def _run_together(exchange, jobs):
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
