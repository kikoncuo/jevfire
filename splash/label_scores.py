"""Label scores on Splash's engine, images included: /v1/judgments with "label_ids".

Splash's own /v1/judgments scores options from raw last-position logits, but only for
its fixed text prompt. Its engine scores any prompt: a job with max_new_tokens 0 and
score_tokens returns the raw logits of those tokens where the prompt ends. This add-on
gives that to Jevfire:

  {"label_ids": [...], "messages": [...]}  a chat conversation (image parts allowed),
      prepared exactly as /v1/chat/completions prepares it (template with thinking off,
      image encoding, prefix cache), then scored;
  {"label_ids": [...], "prompt": [ids]}    token ids, scored as given.

On a model with recurrent layers, Splash resumes a prompt only where it kept a state:
at the end of the system prompt and at the end of each prompt. Prompts that differ in
their last lines share neither, so each would read the same image again. A request can
name the part it shares with others, and a state is kept there too:

  "shared_text": "..."   with messages: the last text part starts with this text;
  "shared_tokens": n     with prompt: its first n ids.

With "prefill": true nothing after the shared part is computed: the call leaves that
state cached, and its logits mean nothing.

Answer: {"option_logits", "prompt_tokens", "cached_tokens", "forward_seconds",
"total_seconds"}. Bodies without "label_ids" go to Splash's own judgments.
"""

import dataclasses

from server import protocol as wire
from server import request_fields
from server.dialects import scoring
from server.errors import APIError


def _ids(value, what):
    if (
        not isinstance(value, list)
        or not value
        or not all(type(x) is int for x in value)
    ):
        raise APIError(400, f"{what} must be a non-empty array of token ids")
    return value


def _with_last_text(messages, text):
    """The conversation with its last text part replaced."""
    *before, last = messages
    content = last["content"]
    if isinstance(content, list):
        content = [*content[:-1], {**content[-1], "text": text}]
    else:
        content = text
    return [*before, {**last, "content": content}]


def _last_text(messages):
    content = messages[-1]["content"]
    return content[-1]["text"] if isinstance(content, list) else content


def _shared_length(a, b):
    """How many leading tokens two prompts have in common."""
    for i, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return i
    return min(len(a), len(b))


def _shared_tokens(app, chat, body, job, deadline):
    """Where the request's shared part ends in its prompt, or 0 without one.

    For a conversation, the same one is prepared again ending right after the
    shared text: the two prompts agree up to that point and no further.
    """
    if "shared_tokens" in body:
        shared = body["shared_tokens"]
        if type(shared) is not int or not 0 < shared <= len(job.prompt_tokens):
            raise APIError(400, "shared_tokens must be a length within the prompt")
        return shared
    if "shared_text" not in body:
        return 0
    text = body["shared_text"]
    try:
        valid = bool(text) and _last_text(body["messages"]).startswith(text)
    except (AttributeError, IndexError, KeyError, TypeError):
        valid = False
    if not valid:
        raise APIError(400, "shared_text must start the last text part of messages")
    ended = {**chat, "messages": _with_last_text(body["messages"], text)}
    return _shared_length(
        job.prompt_tokens, app.prepare(ended, deadline=deadline).prompt_tokens
    )


def _keep_shared(job, shared, prefill):
    """Have the engine keep a state where the shared part ends.

    It keeps one at the end of a prompt's head, normally its system prompt, and
    at the end of a prompt, which is where a prefill stops.
    """
    if prefill:
        if not shared:
            raise APIError(400, "prefill needs shared_text or shared_tokens")
        return dataclasses.replace(
            job,
            prompt_tokens=job.prompt_tokens[:shared],
            generation_prompt_tokens=0,
            head_tokens=min(job.head_tokens, shared - 1),
        )
    if 0 < shared < len(job.prompt_tokens):
        return dataclasses.replace(job, head_tokens=shared)
    return job


def wrap(original):
    def post(exchange, body, deadline):
        if "label_ids" not in body:
            return original(exchange, body, deadline)
        app = exchange.app
        app.check_model(body)
        label_ids = _ids(body["label_ids"], "label_ids")
        chat = None
        if "messages" in body:
            chat = {
                "messages": body["messages"],
                "max_tokens": 1,
                "temperature": 0,
                "reasoning_effort": "none",
            }
            for key in ("model", "cache_salt", "priority"):
                if key in body:
                    chat[key] = body[key]
            job = app.prepare(chat, deadline=deadline)
            # A score job runs with default greedy sampling, as Splash's judgments.
            job = dataclasses.replace(
                job,
                max_new_tokens=0,
                score_tokens=tuple(label_ids),
                sampling=wire.SamplingParameters(),
                seed=0,
            )
        elif "prompt" in body:
            prompt = _ids(body["prompt"], "prompt")
            if len(prompt) > app.max_context:
                raise APIError(400, "prompt is longer than the context")
            job = app.score_job(
                prompt,
                label_ids,
                deadline,
                request_fields.priority(body),
                request_fields.cache_salt(body),
            )
        else:
            raise APIError(400, "send messages or prompt with label_ids")
        shared = _shared_tokens(app, chat, body, job, deadline)
        job = _keep_shared(job, shared, body.get("prefill") is True)
        exchange.submit(job)
        result = scoring.await_done(exchange, job)
        exchange.send_json(
            200,
            {
                "option_logits": list(result.option_logits),
                "prompt_tokens": result.prompt_tokens,
                "cached_tokens": result.cache.matched_tokens,
                "forward_seconds": result.start_to_first_token_ms / 1000.0,
                "total_seconds": result.request_wall_ms / 1000.0,
            },
        )

    return post
