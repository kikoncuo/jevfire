"""Score label tokens on inference servers that run on a Mac.

A backend turns token-ID prompts into the raw next-token logprob of every
requested label token. The engine owns prompts, labels and normalization; a
backend only returns scores, and fails when any requested score is missing.

Results use the engine's internal shape (one choice per prompt):
``{"index": i, "logprobs": {"top_logprobs": [{"token_id:<id>": logprob}]}}``.
"""

import asyncio
import json
import math
from pathlib import Path
from typing import Protocol, Sequence

import httpx

from .core import BackendError

USAGE_KEYS = ("prompt_tokens", "completion_tokens", "total_tokens")


class ScoringBackend(Protocol):
    """What the engine needs from a server that is not vLLM.

    ``images`` is the slot for request images (one sequence per prompt). No Mac
    backend scores images yet: each raises ``ValueError`` when any are given,
    so an image is never dropped silently. A backend that learns to score them
    sets ``supports_images`` and sends them with the prompt it belongs to.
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
    """

    mode = "llamacpp_parallel_categorical_scoring"
    supports_images = False

    def __init__(self, client: httpx.AsyncClient, model: str, top_n: int = 1024):
        if top_n < 1:
            raise ValueError("top_n must be positive")
        self.client = client
        self.model = model
        self.top_n = top_n
        self.n_vocab = 0
        self.max_model_len = 0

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

    async def _complete(self, tokens: list[int], n_probs: int) -> dict:
        response = await self.client.post(
            "/completion",
            json={
                "prompt": tokens,
                "n_predict": 1,
                "temperature": 0,
                "n_probs": n_probs,
                "post_sampling_probs": False,
                "cache_prompt": True,
            },
        )
        if response.is_error:
            raise BackendError(
                f"llama.cpp scoring returned HTTP {response.status_code}"
            )
        return response.json()

    async def _score_one(self, tokens, token_ids):
        wanted = set(token_ids)
        calls = 0
        usage = dict.fromkeys(USAGE_KEYS, 0)
        for n_probs in (min(self.top_n, self.n_vocab), self.n_vocab):
            data = await self._complete(tokens, n_probs)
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

    async def score(self, prompts, token_ids, cache_salt, images=()):
        _refuse_unsupported("llama.cpp", cache_salt, images)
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
