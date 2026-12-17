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
from jevfire.core import BackendError, DecisionEngine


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
        key = json.dumps(body.get("messages", body.get("prompt")))
        logits = logits_for(key)
        ids = body["label_ids"]
        if self.drop_one and len(ids) > 1:
            ids = ids[:-1]
        return httpx.Response(
            200,
            json={
                "option_logits": [logits[t] for t in ids],
                "prompt_tokens": 10,
                "cached_tokens": 0,
            },
        )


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
    result = await engine.classify(request(images=[{"url": data_url(PNG_A)}]))
    assert len(server.calls) == 2
    for body in server.calls:
        user = body["messages"][1]["content"]
        assert user[0]["type"] == "image_url"
        url = user[0]["image_url"]["url"]
        assert base64.b64decode(url.split(",", 1)[1]) == PNG_A
    # Probabilities equal llama.cpp's full-vocabulary ones for the same logits.
    full = logprobs(logits_for(json.dumps(server.calls[0]["messages"])))
    ids = [label.token_id for label in engine.labels[:3]]
    want = [2.718281828 ** full[t] for t in ids]
    want = [w / sum(want) for w in want]
    got = [c["probability"] for c in result["fields"]["maneuver"]["candidates"]]
    assert got == pytest.approx(want)


async def test_splash_scores_text_requests_from_token_prompts():
    server = FakeSplash()
    engine = await splash_engine(server)
    server.calls.clear()
    result = await engine.classify(request())
    assert len(server.calls) == 2 and all(
        isinstance(body["prompt"][0], int) for body in server.calls
    )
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
