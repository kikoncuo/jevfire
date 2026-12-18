"""Splash backend against a simulated Splash server with the label-score route."""

import base64
import json

import httpx
import pytest
from test_mac_backends import (
    PNG_A,
    LabelTokenizer,
    data_url,
    logits_for,
    logprobs,
    request,
)

from jevfire.backends import SplashBackend
from jevfire.core import (
    BackendError,
    DecisionEngine,
    build_messages,
    build_prompts,
)


class FakeSplash:
    """``splash serve`` started through ``splash/serve.py``: /v1/judgments
    answers raw logits of ``label_ids`` where the prompt ends."""

    def __init__(self, vision=True, drop_one=False):
        self.vision = vision
        self.drop_one = drop_one
        self.calls = []

    def __call__(self, http_request):
        path = http_request.url.path
        if path == "/v1/models":
            entry = {"id": "qwen4", "max_model_len": 32768, "vision": self.vision}
            return httpx.Response(200, json={"data": [entry]})
        if path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        assert path == "/v1/judgments"
        body = json.loads(http_request.content)
        self.calls.append(body)
        if "label_ids" not in body:  # Splash's own judgments refuse our fields
            return httpx.Response(400, json={"error": {"message": "unsupported"}})
        assert body["model"] == "qwen4"
        ids = body["label_ids"]
        if len(ids) < 2:  # the engine's own minimum
            return httpx.Response(400, json={"error": {"message": "too few"}})
        if self.drop_one and len(ids) > 2:
            ids = ids[:-1]
        results = []
        for prompt in full_prompts(body):
            logits = logits_for(json.dumps(prompt))
            results.append(
                {"option_logits": [logits[t] for t in ids], "prompt_tokens": 10}
            )
        return httpx.Response(200, json={"results": results})


def full_prompts(body):
    """Each field's whole prompt, as the route puts it together."""
    if "prompt" in body:
        return [body["prompt"] + ending for ending in body["endings"]]
    *before, user = body["messages"]
    *images, text = user["content"]
    return [
        [
            *before,
            {
                **user,
                "content": [*images, {**text, "text": text["text"] + ending}],
            },
        ]
        for ending in body["endings"]
    ]


async def splash_engine(server, max_images=1):
    tokenizer = LabelTokenizer()
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(server), base_url="http://splash"
    )
    backend = SplashBackend(client, "qwen4", tokenizer)
    await backend.connect()
    engine = DecisionEngine(
        client,
        tokenizer,
        "qwen4",
        backend.max_model_len,
        max_images=max_images if backend.supports_images else 0,
        backend=backend,
    )
    await backend.verify_labels(engine.labels)
    return engine


async def test_splash_scores_each_field_with_its_image_from_raw_logits():
    server = FakeSplash()
    engine = await splash_engine(server)
    server.calls.clear()  # the start-up probe
    asked = request(images=[{"url": data_url(PNG_A)}], query="Go left")
    result = await engine.classify(asked)
    (call,) = server.calls
    # Splash gets the very conversations Jevfire builds for every backend.
    prompts = full_prompts(call)
    assert prompts == build_messages(asked, engine.labels)
    url = prompts[0][1]["content"][0]["image_url"]["url"]
    assert base64.b64decode(url.split(",", 1)[1]) == PNG_A
    # Probabilities equal llama.cpp's full-vocabulary ones for the same logits.
    full = logprobs(logits_for(json.dumps(prompts[0])))
    ids = [label.token_id for label in engine.labels[:3]]
    want = [2.718281828 ** full[t] for t in ids]
    want = [w / sum(want) for w in want]
    got = [c["probability"] for c in result["fields"]["maneuver"]["candidates"]]
    assert got == pytest.approx(want)


async def test_splash_scores_text_requests_from_token_prompts():
    server = FakeSplash()
    engine = await splash_engine(server)
    server.calls.clear()
    asked = request(query="Go left")
    result = await engine.classify(asked)
    (call,) = server.calls
    assert full_prompts(call) == build_prompts(asked, engine.tokenizer, engine.labels)
    assert set(result["fields"]) == {"maneuver", "boost"}


async def test_splash_without_the_label_route_fails_at_start():
    def plain_splash(http_request):
        if http_request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen4"}]})
        return httpx.Response(400, json={"error": {"message": "unsupported fields"}})

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(plain_splash), base_url="http://splash"
    )
    backend = SplashBackend(client, "qwen4", LabelTokenizer())
    with pytest.raises(RuntimeError, match="splash/serve.py"):
        await backend.connect()


async def test_splash_rejects_a_missing_label_score():
    engine = await splash_engine(FakeSplash(drop_one=True))
    with pytest.raises(BackendError, match="label"):
        await engine.classify(request())


async def test_splash_refuses_a_model_it_does_not_serve():
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(FakeSplash()), base_url="http://splash"
    )
    backend = SplashBackend(client, "another", LabelTokenizer())
    with pytest.raises(RuntimeError, match="not served"):
        await backend.connect()


def screen(**updates):
    return request(images=[{"url": data_url(PNG_A)}], **updates)


@pytest.mark.parametrize("fields", [2, 1])
async def test_a_decision_is_one_call_that_sends_the_screen_once(fields):
    server = FakeSplash()
    engine = await splash_engine(server)
    server.calls.clear()
    result = await engine.classify(screen(schema=schema(fields), query="Go left"))
    (call,) = server.calls
    assert result["backend_requests"] == 1 and len(call["endings"]) == fields
    shared = call["messages"][1]["content"][-1]["text"]
    assert shared.endswith("\n") and "Selected field" not in shared
    assert all(e.startswith("Selected field definition: ") for e in call["endings"])


def schema(fields):
    return {
        name: {"type": "boolean", "description": f"Is it {name}?"}
        for name in ["red", "blue"][:fields]
    }


@pytest.mark.parametrize("build", [screen, request])
@pytest.mark.parametrize("fields", [2, 1])
async def test_after_a_prefill_a_decision_only_adds_to_each_field(build, fields):
    server = FakeSplash()
    engine = await splash_engine(server)
    server.calls.clear()
    asked = {"schema": schema(fields)}
    if build is screen:
        asked["cache_salt"] = "one-user"
    prefilled = await engine.prefill(build(**asked))
    await engine.classify(build(query="Go left", **asked))
    early, late = server.calls
    assert prefilled["backend_requests"] == 1
    assert early["prefill"] is True and "prefill" not in late
    assert early.get("cache_salt") == late.get("cache_salt") == asked.get("cache_salt")
    assert "JEVFIRE_QUERY" not in json.dumps(early)
    for part in ("messages", "prompt"):
        assert early.get(part) == late.get(part)
    for ready, whole in zip(early["endings"], late["endings"], strict=True):
        assert whole[: len(ready)] == ready and len(whole) > len(ready)
