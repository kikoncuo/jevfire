"""Label scores on Splash's engine, images included: /v1/judgments with "label_ids".

Splash's own /v1/judgments scores options from raw last-position logits, but only for
its fixed text prompt. Its engine scores any prompt: a job with max_new_tokens 0 and
score_tokens returns the raw logits of those tokens where the prompt ends. This add-on
gives that to Jevfire:

  {"label_ids": [...], "messages": [...]}  a chat conversation (image parts allowed),
      prepared exactly as /v1/chat/completions prepares it (template with thinking off,
      image encoding, prefix cache), then scored;
  {"label_ids": [...], "prompt": [ids]}    token ids, scored as given.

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


def wrap(original):
    def post(exchange, body, deadline):
        if "label_ids" not in body:
            return original(exchange, body, deadline)
        app = exchange.app
        app.check_model(body)
        label_ids = _ids(body["label_ids"], "label_ids")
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
