"""Images reach the scoring pass itself; a model without vision fails clearly."""

import base64
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_parallel_decoding import FakeTokenizer

from jevfire import app as app_module
from jevfire.app import probe_image_url
from jevfire.core import BackendError, DecisionEngine, ImageInputError
from jevfire.models import DecisionRequest

PNG = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\nxx").decode()
URL = "https://example.org/screen.png"


def image_request(images=None, **overrides):
    return DecisionRequest.model_validate(
        {
            "context": "Say: click the blue button.",
            "images": [{"url": URL}, {"url": PNG}] if images is None else images,
            "schema": {
                "action": {
                    "type": "enum",
                    "description": "Which action fits the spoken command?",
                    "choices": ["click", "drag", "type"],
                },
                "visible": {
                    "type": "boolean",
                    "description": "Is a blue button visible?",
                },
            },
            **overrides,
        }
    )


@pytest.mark.parametrize(
    "images",
    [
        [{"url": URL}],
        [{"url": PNG}],
        [{"url": "http://10.0.0.2/a.jpg"}, {"url": PNG}],
        [{"url": URL}] * 8,
    ],
)
def test_schema_accepts_image_urls_and_base64(images):
    assert len(image_request(images).images) == len(images)


@pytest.mark.parametrize(
    "images",
    [
        [],
        [{"url": URL}] * 9,
        [{"url": "file:///etc/passwd"}],
        [{"url": "ftp://example.org/a.png"}],
        [{"url": "data:image/png;base64,%%%"}],
        [{"url": "data:image/svg+xml;base64,PHN2Zy8+"}],
        [{"url": "data:text/plain;base64,aGk="}],
        [{"url": "data:image/png,raw"}],
        [{"url": URL, "detail": "high"}],
        [URL],
    ],
)
def test_schema_rejects_other_image_inputs(images):
    with pytest.raises(ValidationError):
        image_request(images)


def test_schema_without_images_is_unchanged():
    request = DecisionRequest.model_validate(
        {"context": "c", "schema": {"f": {"type": "boolean", "description": "d"}}}
    )
    assert request.images is None


def vllm_choice(index, ids, winner, positions=1):
    """The shape vLLM 0.29 returns with return_tokens_as_token_ids."""
    top = [
        {"token": f"token_id:{tid}", "logprob": -0.05 if tid == winner else -6.0}
        for tid in ids
    ]
    entry = {"token": f"token_id:{winner}", "logprob": -0.05, "top_logprobs": top}
    return {
        "index": index,
        "message": {"role": "assistant", "content": "B"},
        "logprobs": {"content": [entry] * positions},
        "finish_reason": "length",
    }


async def score_images(request, handler, max_images=8):
    async with httpx.AsyncClient(
        base_url="http://vllm", transport=httpx.MockTransport(handler)
    ) as client:
        engine = DecisionEngine(
            client, FakeTokenizer(), "vision", 16000, max_images=max_images
        )
        return engine, await engine.classify(request)


@pytest.mark.asyncio
async def test_backend_receives_images_in_the_scoring_request():
    calls = []

    def handle(req):
        payload = json.loads(req.content)
        calls.append((req.url.path, payload))
        ids = payload["logprob_token_ids"]
        # Field 0 ("action") picks its 2nd label, field 1 ("visible") its 1st.
        winners = [ids[1], ids[0]]
        return httpx.Response(
            200,
            json={
                "choices": [
                    vllm_choice(i, ids, winners[i]) for i in (1, 0)
                ],  # out of order on purpose
                "usage": {"prompt_tokens": 2000, "completion_tokens": 2},
            },
        )

    request = image_request(cache_salt="screen-1")
    engine, result = await score_images(request, handle)
    assert len(calls) == 1
    path, payload = calls[0]
    assert path == "/v1/chat/completions/batch"
    assert payload["max_tokens"] == 1
    assert payload["logprobs"] is True
    assert payload["return_tokens_as_token_ids"] is True
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert payload["cache_salt"] == "screen-1"
    labels = engine.labels[:3]
    assert payload["logprob_token_ids"] == [label.token_id for label in labels]
    assert len(payload["messages"]) == len(request.fields)
    for conversation, name in zip(payload["messages"], request.fields, strict=True):
        system, user = conversation
        assert system["role"] == "system" and user["role"] == "user"
        assert user["content"][:2] == [
            {"type": "image_url", "image_url": {"url": URL}},
            {"type": "image_url", "image_url": {"url": PNG}},
        ]
        assert user["content"][2]["type"] == "text"
        assert f'"name":"{name}"' in user["content"][2]["text"]
    assert result["parsed_json"] == {"action": "drag", "visible": True}
    assert result["images"] == 2
    assert result["backend_requests"] == 1
    assert result["strategy"] == "batch" and result["requested_strategy"] == "auto"
    action = result["fields"]["action"]["candidates"]
    assert [c["label"] for c in action] == [label.text for label in labels]
    assert action[1]["logprob"] == -0.05 and action[0]["logprob"] == -6.0


@pytest.mark.asyncio
async def test_backend_scores_must_come_from_exactly_one_position():
    def handle(req):
        ids = json.loads(req.content)["logprob_token_ids"]
        return httpx.Response(
            200,
            json={
                "choices": [vllm_choice(i, ids, ids[0], positions=2) for i in (0, 1)]
            },
        )

    with pytest.raises(BackendError, match="omitted"):
        await score_images(image_request(), handle)


@pytest.mark.asyncio
async def test_missing_label_scores_never_become_a_default():
    def handle(req):
        ids = json.loads(req.content)["logprob_token_ids"]
        choices = [vllm_choice(i, ids[:1], ids[0]) for i in (0, 1)]
        return httpx.Response(200, json={"choices": choices})

    with pytest.raises(BackendError, match="omitted"):
        await score_images(image_request(), handle)


@pytest.mark.asyncio
async def test_suppressed_logprobs_are_rejected():
    def handle(req):
        choice = {"index": 0, "message": {"content": ""}, "logprobs": None}
        return httpx.Response(200, json={"choices": [choice, {**choice, "index": 1}]})

    with pytest.raises(BackendError):
        await score_images(image_request(), handle)


def refuse(req):
    raise AssertionError("an image request reached the backend")


@pytest.mark.asyncio
async def test_text_only_model_rejects_images_before_inference():
    with pytest.raises(ImageInputError, match="served without image input"):
        await score_images(image_request(), refuse, max_images=0)


@pytest.mark.asyncio
async def test_too_many_images_are_rejected_before_inference():
    with pytest.raises(ImageInputError, match="at most 1 image"):
        await score_images(image_request(), refuse, max_images=1)


@pytest.mark.asyncio
async def test_aligned_prefill_cannot_carry_images():
    with pytest.raises(ValueError, match="cannot carry images"):
        await score_images(image_request(strategy="aligned_prefill"), refuse)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "At most 0 image(s) may be provided in one prompt.",
        "qwen3.8-27b is not a multimodal model",
    ],
)
async def test_backend_without_vision_is_a_clear_error(message):
    def handle(req):
        return httpx.Response(
            400, json={"error": {"message": message, "type": "BadRequestError"}}
        )

    with pytest.raises(ImageInputError, match="not served with image input"):
        await score_images(image_request(), handle)


@pytest.mark.asyncio
async def test_other_backend_400_is_not_reported_as_missing_vision():
    def handle(req):
        return httpx.Response(400, json={"error": {"message": "image fetch failed"}})

    with pytest.raises(BackendError, match="HTTP 400"):
        await score_images(image_request(), handle)


@pytest.mark.parametrize(
    "max_images,detail", [(0, "served without image input"), (1, "at most 1")]
)
def test_http_api_answers_a_clear_422_without_vision(max_images, detail):
    client = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    app_module.app.state.engine = DecisionEngine(
        client, FakeTokenizer(), "text-model", 16000, max_images=max_images
    )
    # No `with`: the lifespan would connect to a real backend.
    response = TestClient(app_module.app).post(
        "/v1/decisions", json=image_request().model_dump(by_alias=True)
    )
    assert response.status_code == 422
    assert detail in response.json()["detail"]
    assert "parsed_json" not in response.text


def test_startup_probe_image_is_a_valid_png():
    url = probe_image_url()
    assert (
        DecisionRequest.model_validate(
            {
                "context": "c",
                "images": [{"url": url}],
                "schema": {"f": {"type": "boolean", "description": "d"}},
            }
        )
        .images[0]
        .url.startswith("data:image/png;base64,iVBORw0KGgo")
    )
