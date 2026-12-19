"""Serve categorical decisions beside vLLM, llama.cpp or an MLX server."""

import base64
import os
import struct
import zlib
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException

from .core import (
    BackendError,
    DecisionEngine,
    PrefillUnsupportedError,
    build_prompts,
)
from .models import DecisionRequest

BACKENDS = ("vllm", "llamacpp", "mlx", "mlxvlm", "splash")
DEFAULT_URLS = {
    "vllm": "http://127.0.0.1:8000",
    "llamacpp": "http://127.0.0.1:8080",
    "mlx": "http://127.0.0.1:8080",
    "mlxvlm": "http://127.0.0.1:8080",
    "splash": "http://127.0.0.1:8000",
}


def _setting(name: str, backend: str, vllm_default: str | None = None) -> str:
    """vLLM keeps its documented defaults; Mac backends need explicit values."""
    value = os.environ.get(name)
    if value:
        return value
    if backend == "vllm" and vllm_default is not None:
        return vllm_default
    raise RuntimeError(f"{name} is required with DECISION_BACKEND={backend}")


def probe_image_url(size: int = 64) -> str:
    """A gray PNG large enough for vision processors with a minimum patch size."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", size, size, 8, 0, 0, 0, 0)
    pixels = zlib.compress((b"\x00" + b"\x80" * size) * size)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", pixels)
        + chunk(b"IEND", b"")
    )
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


@asynccontextmanager
async def open_engine():
    """Connect to the configured server, verify model and labels, yield an engine."""
    from transformers import AutoTokenizer

    from .backends import LlamaCppBackend, MlxLmBackend, MlxVlmBackend, SplashBackend

    backend_name = os.environ.get("DECISION_BACKEND", "vllm")
    if backend_name not in BACKENDS:
        raise RuntimeError(f"DECISION_BACKEND must be one of {', '.join(BACKENDS)}")
    model = _setting("DECISION_MODEL", backend_name, "qwen3.8-27b")
    if backend_name in ("mlx", "mlxvlm"):
        # The served folder holds the served tokenizer; nothing else may stand in.
        tokenizer_path = os.environ.get("DECISION_TOKENIZER", model)
        if tokenizer_path != model:
            raise RuntimeError("With mlx, DECISION_TOKENIZER must be DECISION_MODEL")
    else:
        tokenizer_path = _setting(
            "DECISION_TOKENIZER", backend_name, "Qwen/Qwen3.8-27B-FP8"
        )
    tokenizer = AutoTokenizer.from_pretrained(
        tokenizer_path,
        revision=os.environ.get("DECISION_TOKENIZER_REVISION"),
        local_files_only=os.environ.get("DECISION_LOCAL_FILES_ONLY", "0") == "1",
    )
    headers = {}
    if os.environ.get("DECISION_VLLM_API_KEY"):
        headers["Authorization"] = "Bearer " + os.environ["DECISION_VLLM_API_KEY"]
    base_url = (
        os.environ.get("DECISION_BACKEND_URL")
        or os.environ.get("DECISION_VLLM_URL")
        or DEFAULT_URLS[backend_name]
    )
    async with httpx.AsyncClient(
        base_url=base_url,
        timeout=httpx.Timeout(120, connect=5),
        headers=headers,
        trust_env=False,
    ) as client:
        max_images = int(os.environ.get("DECISION_MAX_IMAGES", "0"))
        if backend_name == "vllm":
            engine = await _vllm_engine(client, tokenizer, model, max_images)
        else:
            if backend_name == "llamacpp":
                backend = LlamaCppBackend(
                    client,
                    model,
                    tokenizer,
                    top_n=int(os.environ.get("DECISION_LLAMACPP_TOP_N", "1024")),
                    one_context=os.environ.get("DECISION_LLAMACPP_ONE_CONTEXT", "1")
                    != "0",
                )
            elif backend_name == "mlxvlm":
                backend = MlxVlmBackend(client, model, tokenizer)
            elif backend_name == "splash":
                backend = SplashBackend(client, model, tokenizer)
            else:
                backend = MlxLmBackend(client, model, tokenizer)
            await backend.connect()
            if max_images > 0 and not backend.supports_images:
                raise RuntimeError(
                    f"DECISION_MAX_IMAGES is set but the {backend_name} backend "
                    "cannot score images"
                )
            engine = DecisionEngine(
                client,
                tokenizer,
                model,
                backend.max_model_len,
                max_images=max_images,
                backend=backend,
            )
            await backend.verify_labels(engine.labels)
            if backend_name == "llamacpp":
                sample = build_prompts(_SAMPLE, tokenizer, engine.labels)[0]
                await backend.verify_prompt(sample, tokenizer.decode(sample))
        if engine.max_images > 0:
            # Prove the served model sees images and returns label scores
            # before advertising image input.
            await engine.classify(_IMAGE_SAMPLE)
        yield engine


_SAMPLE = DecisionRequest.model_validate(
    {
        "context": "Startup check.",
        "schema": {"ok": {"type": "boolean", "description": "Is this a check?"}},
    }
)

_IMAGE_SAMPLE = DecisionRequest.model_validate(
    {
        "context": "Startup check.",
        "images": [{"url": probe_image_url()}],
        "schema": {
            "gray": {"type": "boolean", "description": "Is the image plain gray?"}
        },
    }
)


async def _vllm_engine(client, tokenizer, model, max_images):
    response = await client.get("/v1/models")
    response.raise_for_status()
    entry = next(
        (item for item in response.json()["data"] if item["id"] == model), None
    )
    if entry is None:
        raise RuntimeError(f"Configured model {model!r} is not served by vLLM")
    engine = DecisionEngine(
        client,
        tokenizer,
        model,
        entry["max_model_len"],
        max_score_tokens=int(os.environ.get("DECISION_MAX_SCORE_TOKENS", "128")),
        cache_block_tokens=int(os.environ.get("DECISION_CACHE_BLOCK_TOKENS", "0")),
        max_images=max_images,
    )
    if engine.max_score_tokens > 128:
        # Fail startup against a stock backend rather than advertise a
        # working endpoint that fails on large category sets.
        await engine._score(
            [tokenizer.encode("Choose A.", add_special_tokens=False)],
            [label.token_id for label in engine.labels],
            None,
        )
    if engine.max_images > 0:
        # Prove the served model sees images and returns label scores on
        # the chat route before advertising image input.
        await engine.classify(
            DecisionRequest.model_validate(
                {
                    "context": "Startup check.",
                    "images": [{"url": probe_image_url()}],
                    "schema": {
                        "gray": {
                            "type": "boolean",
                            "description": "Is the image plain gray?",
                        }
                    },
                }
            )
        )
    return engine


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with open_engine() as engine:
        app.state.engine = engine
        yield


app = FastAPI(
    title="JEVfire",
    version="0.1.0",
    description=(
        "CUDA inference through vLLM batched selected-token scoring. Flat boolean/enum "
        "fields only. Probabilities are relative candidate scores, not calibrated confidence. "
        "Serve on loopback or behind an authenticated gateway."
    ),
    lifespan=lifespan,
)


@app.get("/health")
async def health():
    engine = app.state.engine
    try:
        if engine.backend is not None:
            await engine.backend.health()
        else:
            response = await engine.client.get("/health")
            response.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(503, "Inference backend is unavailable") from exc
    return {
        "status": "ok",
        "backend": engine.mode.removesuffix("_parallel_categorical_scoring"),
        "model": engine.model,
        "max_choices": len(engine.labels),
        "max_score_tokens": engine.max_score_tokens,
        "max_images": engine.max_images,
    }


@app.post("/v1/decisions")
async def decisions(request: DecisionRequest):
    return await _backend_call(app.state.engine.classify, request)


@app.post("/v1/prefill")
async def prefill(request: DecisionRequest):
    """Cache each field's prompt up to its query; answer once it is cached."""
    try:
        return await _backend_call(app.state.engine.prefill, request)
    except PrefillUnsupportedError as exc:
        raise HTTPException(501, str(exc)) from exc


async def _backend_call(method, request: DecisionRequest):
    try:
        return await method(request)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except httpx.TimeoutException as exc:
        raise HTTPException(504, "Backend scoring timed out") from exc
    except (BackendError, httpx.HTTPError) as exc:
        raise HTTPException(
            502, "Backend scoring failed; no decision was substituted"
        ) from exc
