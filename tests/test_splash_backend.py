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
        if len(ids) < 2:  # the engine's own minimum
            return httpx.Response(400, json={"error": {"message": "too few"}})
        if self.drop_one and len(ids) > 2:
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


def screen(**updates):
    return request(images=[{"url": data_url(PNG_A)}], **updates)


async def test_a_decision_names_the_part_its_fields_share():
    server = FakeSplash()
    engine = await splash_engine(server)
    server.calls.clear()
    await engine.classify(screen(query="Go left"))
    shared = {body["shared_text"] for body in server.calls}
    assert len(server.calls) == 2 and len(shared) == 1
    (shared,) = shared
    assert shared.endswith("\n") and "Selected field" not in shared
    for body in server.calls:
        assert body["messages"][1]["content"][-1]["text"].startswith(shared)


@pytest.mark.parametrize("fields", [2, 1])
async def test_prefill_computes_what_the_decision_then_starts_with(fields):
    schema = {
        name: {"type": "boolean", "description": f"Is it {name}?"}
        for name in ["red", "blue"][:fields]
    }
    server = FakeSplash()
    engine = await splash_engine(server)
    server.calls.clear()
    salt = {"cache_salt": "one-user"}
    prefilled = await engine.prefill(screen(schema=schema, **salt))
    assert prefilled["backend_requests"] == len(server.calls) == 1
    (early,) = server.calls
    assert early["prefill"] is True and early["cache_salt"] == "one-user"
    server.calls.clear()
    await engine.classify(screen(schema=schema, query="Go left", **salt))
    for body in server.calls:
        assert "prefill" not in body and body["cache_salt"] == "one-user"
        user = body["messages"][1]["content"]
        assert user[0] == early["messages"][1]["content"][0]
        assert user[-1]["text"].startswith(early["shared_text"])
        assert "JEVFIRE_QUERY" not in early["shared_text"]


async def test_text_prompts_share_their_leading_tokens():
    server = FakeSplash()
    engine = await splash_engine(server)
    server.calls.clear()
    await engine.prefill(request())
    await engine.classify(request(query="Go left"))
    early, *late = server.calls
    n = early["shared_tokens"]
    assert early["prefill"] is True and n > 0
    for body in late:
        assert body["shared_tokens"] == n
        assert body["prompt"][:n] == early["prompt"][:n]
