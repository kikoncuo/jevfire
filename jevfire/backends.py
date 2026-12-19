"""Score label tokens on inference servers that run on a Mac.

A backend turns token-ID prompts into the raw next-token logprob of every
requested label token. The engine owns prompts, labels and normalization; a
backend only returns scores, and fails when any requested score is missing.

Results use the engine's internal shape (one choice per prompt):
``{"index": i, "logprobs": {"top_logprobs": [{"token_id:<id>": logprob}]}}``.
"""

import asyncio
import base64
import json
import math
import os
import zlib
from pathlib import Path
from typing import Protocol, Sequence

import httpx

from .core import FIELD_INTRO, BackendError, cut_at_query

USAGE_KEYS = ("prompt_tokens", "completion_tokens", "total_tokens")


class ScoringBackend(Protocol):
    """What the engine needs from a server that is not vLLM.

    ``prompts`` are token-ID lists, or for image requests the chat
    conversations of ``core.build_messages``. A backend that can score those
    sets ``supports_images``; one that cannot raises ``ValueError``, so an image
    is never dropped silently. ``images`` (raw bytes per prompt) is refused by
    every backend: images travel inside the conversations.

    A backend may also define
    ``async prefill(prompts, cache_salt) -> (usage, calls)``: compute and keep each prompt, already cut where its query goes, without
    scoring it. ``/v1/prefill`` answers 501 on a backend without it.
    """

    mode: str
    supports_images: bool
    max_model_len: int

    async def verify_labels(self, labels) -> None: ...

    async def score(
        self,
        prompts: list[list[int]],
        token_ids: list[int],
        cache_salt: str | None,
        images: Sequence[Sequence[bytes]] = (),
    ) -> tuple[list[dict], dict, int]: ...

    async def health(self) -> None: ...


# llama-server replaces each marker with that image's embeddings and adds the
# model's own vision start/end tokens around them.
LLAMACPP_MEDIA_MARKER = "<__media__>"
_QWEN_IMAGE = "<|vision_start|><|image_pad|><|vision_end|>"


def _image_bytes(url: str) -> bytes:
    if not url.startswith("data:"):
        raise ValueError("Mac backends take images as base64 data URLs only")
    return base64.b64decode(url.split(",", 1)[1], validate=True)


def _is_conversation(prompt) -> bool:
    return bool(prompt) and isinstance(prompt[0], dict)


def _refuse_unsupported(name: str, cache_salt, images) -> None:
    if any(images):
        raise ValueError(f"The {name} backend does not score images yet")
    if cache_salt is not None:
        raise ValueError(f"The {name} backend does not support cache_salt")


def _finite(value) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite logprob")
    return number


def _choice(index: int, scores: dict[int, float]) -> dict:
    return {
        "index": index,
        "logprobs": {
            "top_logprobs": [
                {f"token_id:{tid}": logprob for tid, logprob in scores.items()}
            ]
        },
    }


class LlamaCppBackend:
    """llama.cpp ``llama-server``: raw logits, top ``n_probs`` per position.

    ``n_probs`` reports pre-sampling probabilities from the raw logits, so
    the scores are the model's own next-token logprobs. A first pass asks for
    the top ``top_n`` tokens; a prompt whose labels are not all among them is
    scored again over the whole vocabulary. A label still absent fails.

    With ``one_context`` (the default) a decision's fields share one context.
    Field prompts start alike: system prompt, images, context. On a hybrid
    model (recurrent layers) llama-server can only go back in a slot's cache
    to a checkpoint, and it writes them where a prompt ends. So the shared
    part is sent alone first, then every field is scored after it in the same
    slot: the images and context are read once per decision, not per field.
    The slot is picked from the images and context, so a prefill and the
    decision that follows it land in the same one.

    The same question then gets the same scores. llama-server computes the
    prompts that arrive together in one batch, and the model's numbers depend
    on how a prompt is split into batches (up to 0.46 in a probability). So
    decisions take turns, and a prompt is always split at the same place: see
    ``shared_prefix``. Another client of the same server can still share a
    batch with a decision.

    Without it, field ``i`` runs in slot ``i % slots``: with ``-np`` at least
    the number of fields, fields run side by side and each keeps its own
    cached prompt between ``prefill`` and the decision.
    """

    mode = "llamacpp_parallel_categorical_scoring"

    def __init__(
        self,
        client: httpx.AsyncClient,
        model: str,
        tokenizer=None,
        top_n: int = 1024,
        one_context: bool = True,
    ):
        if top_n < 1:
            raise ValueError("top_n must be positive")
        self.client = client
        self.model = model
        self.tokenizer = tokenizer
        self.supports_images = False
        self.media_marker = LLAMACPP_MEDIA_MARKER
        self.top_n = top_n
        self.n_vocab = 0
        self.max_model_len = 0
        self.slots = 1
        self.one_context = one_context
        self._one_at_a_time = asyncio.Lock()
        self._slot_holds: dict[int, str] = {}

    async def connect(self) -> None:
        response = await self.client.get("/v1/models")
        response.raise_for_status()
        entry = next(
            (
                item
                for item in response.json().get("data", [])
                if item.get("id") == self.model
                or self.model in (item.get("aliases") or [])
            ),
            None,
        )
        if entry is None:
            raise RuntimeError(
                f"Configured model {self.model!r} is not served by llama-server"
            )
        meta = entry.get("meta") or {}
        if not meta.get("n_vocab") or not meta.get("n_ctx"):
            raise RuntimeError("llama-server did not report n_vocab and n_ctx")
        self.n_vocab = int(meta["n_vocab"])
        # Per-slot context: with -np N each slot holds n_ctx / N tokens.
        self.max_model_len = int(meta["n_ctx"])
        props = await self.client.get("/props")
        props.raise_for_status()
        modalities = props.json().get("modalities") or {}
        # Newer servers pick a random marker per start and publish it here.
        self.media_marker = props.json().get("media_marker") or LLAMACPP_MEDIA_MARKER
        self.slots = int(props.json().get("total_slots") or 1)
        # Started with --mmproj: the server reports vision and takes
        # multimodal_data. Rendering image turns needs the chat template.
        self.supports_images = bool(modalities.get("vision")) and (
            self.tokenizer is not None
        )

    def render(self, conversation: list[dict]) -> tuple[str, list[str]]:
        """Chat conversation -> prompt text with media markers, base64 images.

        A prefill conversation's text stops where its query would start.
        """
        images = []
        messages = []
        for message in conversation:
            content = message["content"]
            if isinstance(content, list):
                parts = []
                for part in content:
                    if part["type"] == "image_url":
                        images.append(
                            base64.b64encode(
                                _image_bytes(part["image_url"]["url"])
                            ).decode("ascii")
                        )
                        parts.append({"type": "image"})
                    else:
                        parts.append(part)
                content = parts
            messages.append({**message, "content": content})
        text = self.tokenizer.apply_chat_template(
            messages,
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=False,
        )
        if text.count(_QWEN_IMAGE) != len(images):
            raise ValueError(
                "The chat template does not mark images the way llama.cpp expects"
            )
        return cut_at_query(text).replace(_QWEN_IMAGE, self.media_marker), images

    async def verify_labels(self, labels) -> None:
        """Check every label against the served model's own tokenizer."""
        for label in labels:
            response = await self.client.post(
                "/tokenize", json={"content": label.text, "add_special": False}
            )
            response.raise_for_status()
            if response.json().get("tokens") != [label.token_id]:
                raise RuntimeError(
                    f"Label {label.text!r} is not token {label.token_id} on the "
                    "served model; DECISION_TOKENIZER does not match it"
                )

    async def verify_prompt(self, tokens: list[int], text: str) -> None:
        response = await self.client.post(
            "/tokenize", json={"content": text, "add_special": False}
        )
        response.raise_for_status()
        if response.json().get("tokens") != tokens:
            raise RuntimeError(
                "The served model tokenizes prompts differently from DECISION_TOKENIZER"
            )

    async def _complete(
        self, prompt, n_probs: int, slot: int, n_predict=1, cache_prompt=True
    ) -> dict:
        response = await self.client.post(
            "/completion",
            json={
                "prompt": prompt,
                "n_predict": n_predict,
                "temperature": 0,
                "n_probs": n_probs,
                "post_sampling_probs": False,
                "cache_prompt": cache_prompt,
                "id_slot": slot,
            },
        )
        if response.is_error:
            raise BackendError(
                f"llama.cpp scoring returned HTTP {response.status_code}"
            )
        return response.json()

    async def _score_one(self, tokens, token_ids, slot):
        wanted = set(token_ids)
        calls = 0
        usage = dict.fromkeys(USAGE_KEYS, 0)
        for n_probs in (min(self.top_n, self.n_vocab), self.n_vocab):
            data = await self._complete(tokens, n_probs, slot)
            calls += 1
            usage["prompt_tokens"] += int(data.get("tokens_evaluated") or 0)
            usage["completion_tokens"] += int(data.get("tokens_predicted") or 0)
            try:
                positions = data["completion_probabilities"]
                if len(positions) != 1:
                    raise ValueError("Expected exactly one scored position")
                found = {
                    int(entry["id"]): _finite(entry["logprob"])
                    for entry in positions[0]["top_logprobs"]
                    if int(entry["id"]) in wanted
                }
            except (KeyError, IndexError, TypeError, ValueError) as exc:
                raise BackendError("llama.cpp returned no usable logprobs") from exc
            if len(found) == len(wanted):
                usage["total_tokens"] = (
                    usage["prompt_tokens"] + usage["completion_tokens"]
                )
                return {tid: found[tid] for tid in token_ids}, usage, calls
            if n_probs >= self.n_vocab:
                break
        raise BackendError("llama.cpp omitted requested candidate token logprobs")

    def _server_prompts(self, prompts):
        if not any(map(_is_conversation, prompts)):
            return prompts
        if not self.supports_images:
            raise ValueError(
                "The llama.cpp backend does not score images: start "
                "llama-server with --mmproj and set DECISION_TOKENIZER"
            )
        return [
            {"prompt_string": text, "multimodal_data": data}
            for text, data in map(self.render, prompts)
        ]

    def shared_prefix(self, prompt):
        """The part of a prompt before its field's definition: images, context.

        It is cut at a place that depends on this prompt alone, so a field is
        read in the same pieces whichever fields are asked with it. The cut
        follows a newline, which ends a piece for BPE pre-tokenizers, so the
        shared text tokenizes as a prefix of the prompt. JSON escapes the
        newlines of user data: the first match is the separator itself.
        """
        if isinstance(prompt, dict):
            text = prompt["prompt_string"]
            cut = text.find("\n" + FIELD_INTRO) + 1
            if not cut:
                return None
            return {**prompt, "prompt_string": text[:cut]}
        if self.tokenizer is None:
            return None
        intro = self.tokenizer.encode(FIELD_INTRO.rstrip(), add_special_tokens=False)
        for start in range(1, len(prompt) - len(intro) + 1):
            if prompt[start : start + len(intro)] == intro and self.tokenizer.decode(
                [prompt[start - 1]]
            ).endswith("\n"):
                return prompt[:start]
        return None

    async def _in_one_context(self, prompts, run=None):
        """Send the shared part, then ``run(prompt, slot)`` for each prompt.

        Without ``run`` (a prefill) only the shared part is computed.

        A text prompt on its own is sent whole, always to the same slot, and
        goes on from whatever part of it is cached there. That is faster than
        two calls, and its score can move a little with what was cached.
        """
        lone_text = len(prompts) == 1 and not isinstance(prompts[0], dict)
        shared = None if lone_text else self.shared_prefix(prompts[0])
        key = json.dumps(shared, sort_keys=True)
        slot = zlib.crc32(key.encode()) % self.slots
        async with self._one_at_a_time:
            # A different shared part may start like the cached one. Going on
            # from the middle of that one would split the reading elsewhere, so
            # only the very same part is taken from the cache.
            same = self._slot_holds.pop(slot, None) == key
            primed = []
            if shared is not None:
                primed = [await self._complete(shared, 0, slot, 0, cache_prompt=same)]
                self._slot_holds[slot] = key
            elif run is None:
                primed = [await self._complete(p, 0, slot, 0) for p in prompts]
            return primed, [await run(p, slot) for p in prompts] if run else []

    async def prefill(self, prompts, cache_salt=None):
        _refuse_unsupported("llama.cpp", cache_salt, ())
        prompts = self._server_prompts(prompts)
        if self.one_context:
            results, _ = await self._in_one_context(prompts)
        else:
            results = await asyncio.gather(
                *(
                    self._complete(prompt, 0, i % self.slots, n_predict=0)
                    for i, prompt in enumerate(prompts)
                )
            )
        usage = dict.fromkeys(USAGE_KEYS, 0)
        usage["prompt_tokens"] = usage["total_tokens"] = sum(
            int(data.get("tokens_evaluated") or 0) for data in results
        )
        return usage, len(results)

    async def score(self, prompts, token_ids, cache_salt, images=()):
        _refuse_unsupported("llama.cpp", cache_salt, images)
        prompts = self._server_prompts(prompts)
        primed = []
        if self.one_context:
            primed, results = await self._in_one_context(
                prompts, lambda prompt, slot: self._score_one(prompt, token_ids, slot)
            )
        else:
            results = await asyncio.gather(
                *(
                    self._score_one(prompt, token_ids, i % self.slots)
                    for i, prompt in enumerate(prompts)
                )
            )
        totals = {key: sum(r[1][key] for r in results) for key in USAGE_KEYS}
        shared = sum(int(data.get("tokens_evaluated") or 0) for data in primed)
        totals["prompt_tokens"] += shared
        totals["total_tokens"] += shared
        return (
            [_choice(i, r[0]) for i, r in enumerate(results)],
            totals,
            sum(r[2] for r in results) + len(primed),
        )

    async def health(self) -> None:
        response = await self.client.get("/health")
        response.raise_for_status()


class MlxLmBackend:
    """``mlx_lm.server``: OpenAI completions with at most 10 top logprobs.

    One unbiased call gives the top 10 tokens with their true logprobs. Labels
    outside them are scored in further calls that add the same ``logit_bias``
    to up to nine labels and to the unbiased top token (the anchor). A shared
    bias keeps differences between biased logits exact, so each label's true
    logprob is the anchor's true logprob plus its difference to the anchor.
    """

    mode = "mlx_lm_parallel_categorical_scoring"
    supports_images = False
    top_logprobs = 10
    bias = 30.0

    def __init__(self, client: httpx.AsyncClient, model: str, tokenizer):
        self.client = client
        self.model = model
        self.tokenizer = tokenizer
        self.max_model_len = 0

    async def connect(self) -> None:
        config_path = Path(self.model) / "config.json"
        if not config_path.is_file():
            raise RuntimeError(
                "DECISION_MODEL must be the local model folder mlx_lm.server "
                "was started with (its --model path)"
            )
        config = json.loads(config_path.read_text())
        text_config = config.get("text_config", config)
        if "max_position_embeddings" not in text_config:
            raise RuntimeError("Model config has no max_position_embeddings")
        self.max_model_len = int(text_config["max_position_embeddings"])
        # Also proves the server answers for this exact model: mlx_lm.server
        # echoes the model it used, and loads any other name it is sent.
        await self._complete([self.tokenizer.encode("A", add_special_tokens=False)[0]])

    async def verify_labels(self, labels) -> None:
        """Labels come from this tokenizer, which is the served model's own."""
        for label in labels:
            if self.tokenizer.convert_ids_to_tokens(label.token_id) is None:
                raise RuntimeError(f"Label {label.text!r} has no token")

    async def _complete(self, tokens, bias_ids=()):
        text = self.tokenizer.decode(tokens)
        if self.tokenizer.encode(text, add_special_tokens=False) != tokens:
            raise BackendError("Prompt does not round-trip through the tokenizer")
        payload = {
            "model": self.model,
            "prompt": text,
            "max_tokens": 1,
            "temperature": 0,
            "logprobs": True,
            "top_logprobs": self.top_logprobs,
        }
        if bias_ids:
            payload["logit_bias"] = {str(tid): self.bias for tid in bias_ids}
        response = await self.client.post("/v1/completions", json=payload)
        if response.is_error:
            raise BackendError(f"MLX scoring returned HTTP {response.status_code}")
        data = response.json()
        if data.get("model") != self.model:
            raise BackendError("MLX server answered with a different model")
        try:
            usage = data.get("usage") or {}
            if usage.get("prompt_tokens") != len(tokens):
                raise ValueError("Server tokenized the prompt differently")
            (choice,) = data["choices"]
            (position,) = choice["logprobs"]["content"]
            top = {
                int(entry["id"]): _finite(entry["logprob"])
                for entry in position["top_logprobs"]
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise BackendError("MLX returned no usable logprobs") from exc
        return top, usage

    async def _score_one(self, tokens, token_ids):
        top, usage = await self._complete(tokens)
        calls = 1
        usages = [usage]
        anchor = max(top, key=top.__getitem__)
        found = {tid: top[tid] for tid in token_ids if tid in top}
        missing = [tid for tid in token_ids if tid not in found]
        group = self.top_logprobs - 1
        for start in range(0, len(missing), group):
            chunk = missing[start : start + group]
            biased, usage = await self._complete(tokens, [anchor, *chunk])
            calls += 1
            usages.append(usage)
            if not all(tid in biased for tid in (anchor, *chunk)):
                raise BackendError("MLX omitted requested candidate token logprobs")
            for tid in chunk:
                found[tid] = top[anchor] + biased[tid] - biased[anchor]
        totals = {key: sum(u.get(key, 0) or 0 for u in usages) for key in USAGE_KEYS}
        return {tid: found[tid] for tid in token_ids}, totals, calls

    async def score(self, prompts, token_ids, cache_salt, images=()):
        _refuse_unsupported("MLX", cache_salt, images)
        if any(map(_is_conversation, prompts)):
            raise ValueError("The MLX backend does not score images yet")
        results = await asyncio.gather(
            *(self._score_one(tokens, token_ids) for tokens in prompts)
        )
        totals = {key: sum(r[1][key] for r in results) for key in USAGE_KEYS}
        return (
            [_choice(i, r[0]) for i, r in enumerate(results)],
            totals,
            sum(r[2] for r in results),
        )

    async def health(self) -> None:
        response = await self.client.get("/health")
        response.raise_for_status()


class MlxVlmBackend:
    """``mlx_vlm.server``: chat completions with images, top 20 logprobs.

    Scores the chat conversations of ``core.build_messages`` (image requests);
    text-only requests belong to ``MlxLmBackend``. Like mlx_lm, the server
    applies ``logit_bias`` before it computes logprobs, so labels outside the
    top 20 are scored with the same shared-bias anchor as ``MlxLmBackend``.
    Top logprobs name tokens by text: labels are single tokens whose text is
    unique, so text maps back to the label's id. Start the server with
    ``--top-logprobs-k 20``.
    """

    mode = "mlx_vlm_parallel_categorical_scoring"
    supports_images = True
    top_logprobs = 20
    bias = 30.0

    def __init__(self, client: httpx.AsyncClient, model: str, tokenizer):
        self.client = client
        self.model = model
        self.tokenizer = tokenizer
        self.max_model_len = 0

    async def connect(self) -> None:
        config_path = Path(self.model) / "config.json"
        if not config_path.is_file():
            raise RuntimeError(
                "DECISION_MODEL must be the local model folder mlx_vlm.server "
                "was started with (its --model path)"
            )
        config = json.loads(config_path.read_text())
        if "vision_config" not in config:
            raise RuntimeError("The MLX model folder has no vision tower")
        text_config = config.get("text_config", config)
        self.max_model_len = int(text_config.get("max_position_embeddings", 32768))

    async def verify_labels(self, labels) -> None:
        self.text_of = {}
        for label in labels:
            if self.tokenizer.decode([label.token_id]) != label.text:
                raise RuntimeError(f"Label {label.text!r} does not round-trip")
            self.text_of[label.token_id] = label.text

    async def _chat(self, conversation, bias_ids=()):
        payload = {
            "model": self.model,
            "messages": conversation,
            "max_tokens": 1,
            "temperature": 0,
            "logprobs": True,
            "top_logprobs": self.top_logprobs,
            "enable_thinking": False,
        }
        if bias_ids:
            payload["logit_bias"] = {str(tid): self.bias for tid in bias_ids}
        response = await self.client.post("/v1/chat/completions", json=payload)
        if response.is_error:
            raise BackendError(f"MLX-VLM scoring returned HTTP {response.status_code}")
        data = response.json()
        try:
            (choice,) = data["choices"]
            position = choice["logprobs"]["content"][0]
            top = {
                entry["token"]: _finite(entry["logprob"])
                for entry in position["top_logprobs"]
            }
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise BackendError("MLX-VLM returned no usable logprobs") from exc
        return top, data.get("usage") or {}

    async def _score_one(self, conversation, token_ids):
        top, usage = await self._chat(conversation)
        calls, usages = 1, [usage]
        found = {
            tid: top[self.text_of[tid]] for tid in token_ids if self.text_of[tid] in top
        }
        # The anchor needs a known id and true logprob: the best label seen,
        # else the top token when its text is exactly one token.
        if found:
            anchor = max(found, key=found.__getitem__)
            anchor_text = self.text_of[anchor]
        else:
            anchor_text = max(top, key=top.__getitem__)
            ids = self.tokenizer.encode(anchor_text, add_special_tokens=False)
            if len(ids) != 1 or self.tokenizer.decode(ids) != anchor_text:
                raise BackendError("MLX-VLM top token does not map to one token id")
            anchor = ids[0]
        missing = [tid for tid in token_ids if tid not in found]
        group = self.top_logprobs - 1
        for start in range(0, len(missing), group):
            chunk = missing[start : start + group]
            biased, usage = await self._chat(conversation, [anchor, *chunk])
            calls += 1
            usages.append(usage)
            texts = [anchor_text, *(self.text_of[tid] for tid in chunk)]
            if not all(text in biased for text in texts):
                raise BackendError("MLX-VLM omitted requested candidate token logprobs")
            for tid in chunk:
                found[tid] = (
                    top[anchor_text] + biased[self.text_of[tid]] - biased[anchor_text]
                )
        totals = {key: sum(u.get(key, 0) or 0 for u in usages) for key in USAGE_KEYS}
        return {tid: found[tid] for tid in token_ids}, totals, calls

    async def score(self, prompts, token_ids, cache_salt, images=()):
        _refuse_unsupported("MLX-VLM", cache_salt, images)
        if not all(map(_is_conversation, prompts)):
            raise ValueError(
                "The mlx-vlm backend scores image requests; use the mlx backend for text"
            )
        # One at a time: the server keeps one prompt cache, and fields share
        # the image prefix, so sequential calls reuse it.
        results = [await self._score_one(c, token_ids) for c in prompts]
        totals = {key: sum(r[1][key] for r in results) for key in USAGE_KEYS}
        return (
            [_choice(i, r[0]) for i, r in enumerate(results)],
            totals,
            sum(r[2] for r in results),
        )

    async def health(self) -> None:
        response = await self.client.get("/health")
        response.raise_for_status()


class SplashBackend:
    """Splash (github.com/incoai/splash) with the label-score route.

    Splash's OpenAI routes refuse ``logprobs``, but its engine reads the raw
    logits of chosen tokens where a prompt ends (what its /v1/judgments uses).
    ``splash/serve.py`` in this repository starts ``splash serve`` with a route
    that scores Jevfire's own prompts that way: chat conversations with images
    (prepared as Splash prepares a chat request, prefix cache included) or
    token-ID prompts.

    The scores are the label logits put through a log-softmax over the
    requested labels: per prompt they differ from full-vocabulary logprobs by a
    constant, so the normalized probabilities are the same.

    A decision's prompts start alike: system prompt, images, context. Each
    request names that shared part, and the route has the engine keep a state
    where it ends. The first prompt runs alone, so the images and context are
    read once and the others resume after them. ``prefill`` computes only the
    shared part, so a decision that follows it starts there too.
    """

    mode = "splash_engine_label_scoring"

    def __init__(self, client: httpx.AsyncClient, model: str, tokenizer):
        self.client = client
        self.model = model
        self.tokenizer = tokenizer
        self.supports_images = False
        self.max_model_len = 0

    async def connect(self) -> None:
        response = await self.client.get("/v1/models")
        response.raise_for_status()
        entry = next(
            (e for e in response.json().get("data", []) if e.get("id") == self.model),
            None,
        )
        if entry is None:
            raise RuntimeError(
                f"Configured model {self.model!r} is not served by Splash"
            )
        self.max_model_len = int(entry.get("max_model_len") or 32768)
        self.supports_images = bool(entry.get("vision"))
        try:
            await self._score_one([0, 0], [0, 1])
        except BackendError as exc:
            raise RuntimeError(
                "Splash has no label-score route: start it with splash/serve.py"
            ) from exc

    async def verify_labels(self, labels) -> None:
        for label in labels:
            if self.tokenizer.decode([label.token_id]) != label.text:
                raise RuntimeError(f"Label {label.text!r} does not round-trip")

    @staticmethod
    def shared_prefix(prompts) -> dict:
        """The route's name for what every prompt starts with, {} if nothing.

        A prefill prompt ends where its query goes, so a single one is shared
        whole. A shared text ends after a newline, where a BPE pre-tokenizer
        also ends a piece.
        """
        if not _is_conversation(prompts[0]):
            shared = len(os.path.commonprefix(prompts))
            return {"shared_tokens": shared} if shared else {}
        texts = []
        for conversation in prompts:
            content = conversation[-1]["content"]
            texts.append(content if isinstance(content, str) else content[-1]["text"])
        common = cut_at_query(os.path.commonprefix(texts))
        common = common[: common.rfind("\n") + 1]
        return {"shared_text": common} if common else {}

    async def _score_one(self, prompt, token_ids, cache_salt=None, shared=None):
        body = {"model": self.model, "label_ids": list(token_ids), **(shared or {})}
        body["messages" if _is_conversation(prompt) else "prompt"] = prompt
        if cache_salt is not None:
            body["cache_salt"] = cache_salt
        response = await self.client.post("/v1/judgments", json=body)
        if response.is_error:
            raise BackendError(f"Splash scoring returned HTTP {response.status_code}")
        data = response.json()
        try:
            logits = [_finite(x) for x in data["option_logits"]]
        except (KeyError, TypeError, ValueError) as exc:
            raise BackendError("Splash returned no usable label logits") from exc
        if len(logits) != len(token_ids):
            raise BackendError("Splash omitted a requested label logit")
        top = max(logits)
        total = math.log(sum(math.exp(x - top) for x in logits)) + top
        scores = {tid: x - total for tid, x in zip(token_ids, logits)}
        return scores, int(data.get("prompt_tokens") or 0)

    def _check_vision(self, prompts) -> None:
        if any(map(_is_conversation, prompts)) and not self.supports_images:
            raise ValueError("This Splash model was served without image input")

    async def prefill(self, prompts, cache_salt=None):
        self._check_vision(prompts)
        shared = self.shared_prefix(prompts)
        if not shared:
            raise ValueError("The prompts have no shared part to prefill")
        _, tokens = await self._score_one(
            prompts[0], (0, 1), cache_salt, {**shared, "prefill": True}
        )
        usage = {
            "prompt_tokens": tokens,
            "completion_tokens": 0,
            "total_tokens": tokens,
        }
        return usage, 1

    async def score(self, prompts, token_ids, cache_salt, images=()):
        if any(images):
            raise ValueError("The Splash backend takes images inside conversations")
        self._check_vision(prompts)
        shared = self.shared_prefix(prompts) if len(prompts) > 1 else {}
        first = await self._score_one(prompts[0], token_ids, cache_salt, shared)
        rest = await asyncio.gather(
            *(self._score_one(p, token_ids, cache_salt, shared) for p in prompts[1:])
        )
        results = [first, *rest]
        tokens = sum(r[1] for r in results)
        usage = {
            "prompt_tokens": tokens,
            "completion_tokens": 0,
            "total_tokens": tokens,
        }
        return [_choice(i, r[0]) for i, r in enumerate(results)], usage, len(results)

    async def health(self) -> None:
        response = await self.client.get("/health")
        response.raise_for_status()
