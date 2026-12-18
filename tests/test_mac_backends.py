"""Mac backends against simulated llama-server and mlx_lm.server processes."""

import json
import math

import httpx
import pytest

from jevfire.backends import LlamaCppBackend, MlxLmBackend
from jevfire.core import BackendError, DecisionEngine
from jevfire.models import DecisionRequest

VOCAB = 500
MODEL = "/models/tiny-mlx"


class LabelTokenizer:
    """Short strings are one token each; anything longer is one token per char."""

    all_special_ids = []

    def __init__(self):
        self.table = {}

    def encode(self, text, **kwargs):
        if len(text) <= 2 and text.strip():
            return [self.table.setdefault(text, len(self.table) + 1)]
        return [1000 + ord(c) for c in text]

    def decode(self, ids):
        reverse = {v: k for k, v in self.table.items()}
        return "".join(reverse[i] if i < 1000 else chr(i - 1000) for i in ids)

    def convert_ids_to_tokens(self, token_id):
        return self.decode([token_id])

    def apply_chat_template(self, messages, **kwargs):
        return "<s>" + messages[0]["content"] + "<u>" + messages[1]["content"] + "<a>"


def logits_for(prompt_key: str) -> list[float]:
    """Deterministic raw logits per prompt, over a small vocabulary."""
    seed = sum(map(ord, prompt_key)) % 97
    return [math.sin(seed + 0.37 * i) * 6 for i in range(VOCAB)]


def logprobs(logits):
    top = max(logits)
    total = math.log(sum(math.exp(x - top) for x in logits)) + top
    return [x - total for x in logits]


def request(choices=3, **extra):
    return DecisionRequest.model_validate(
        {
            "context": "synthetic race",
            "schema": {
                "maneuver": {
                    "type": "enum",
                    "description": "pick one",
                    "choices": [f"option {i}" for i in range(choices)],
                },
                "boost": {"type": "boolean", "description": "boost?"},
            },
            **extra,
        }
    )


class FakeLlamaServer:
    def __init__(self, tokenizer, drop=(), vision=False, media_marker=None, slots=1):
        self.tokenizer = tokenizer
        self.slots = slots
        self.drop = set(drop)
        self.vision = vision
        self.media_marker = media_marker
        self.calls = []

    @property
    def scored(self):
        """Scoring calls; a decision first sends its shared context unscored."""
        return [call for call in self.calls if call["n_predict"] == 1]

    def __call__(self, http_request):
        path = http_request.url.path
        if path == "/v1/models":
            meta = {"n_vocab": VOCAB, "n_ctx": 4096}
            return httpx.Response(200, json={"data": [{"id": "tiny", "meta": meta}]})
        if path == "/props":
            props = {
                "modalities": {"vision": self.vision, "audio": False},
                "total_slots": self.slots,
            }
            if self.media_marker:
                props["media_marker"] = self.media_marker
            return httpx.Response(200, json=props)
        body = json.loads(http_request.content)
        if path == "/tokenize":
            tokens = self.tokenizer.encode(body["content"])
            return httpx.Response(200, json={"tokens": tokens})
        assert path == "/completion"
        self.calls.append(body)
        assert 0 <= body["id_slot"] < self.slots
        if body["n_predict"] == 0:
            return httpx.Response(200, json={"tokens_evaluated": 1})
        assert body["n_predict"] == 1 and body["post_sampling_probs"] is False
        scores = logprobs(logits_for(str(body["prompt"])))
        ranked = sorted(range(VOCAB), key=lambda t: -scores[t])[: body["n_probs"]]
        top = [
            {"id": t, "token": "?", "logprob": scores[t]}
            for t in ranked
            if t not in self.drop
        ]
        return httpx.Response(
            200,
            json={
                "completion_probabilities": [{"id": ranked[0], "top_logprobs": top}],
                "tokens_evaluated": len(body["prompt"]),
                "tokens_predicted": 1,
            },
        )


async def llama_engine(server, top_n=256, tokenizer=None, max_images=0):
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(server), base_url="http://llama"
    )
    backend = LlamaCppBackend(client, "tiny", tokenizer, top_n=top_n)
    await backend.connect()
    engine = DecisionEngine(
        client,
        server.tokenizer,
        "tiny",
        backend.max_model_len,
        max_images=max_images,
        backend=backend,
    )
    await backend.verify_labels(engine.labels)
    return engine


class ChatTokenizer(LabelTokenizer):
    """Renders image parts the way Qwen chat templates do."""

    def apply_chat_template(self, messages, **kwargs):
        assert kwargs["enable_thinking"] is False
        out = []
        for message in messages:
            content = message["content"]
            if isinstance(content, list):
                content = "".join(
                    "<|vision_start|><|image_pad|><|vision_end|>"
                    if part["type"] == "image"
                    else part["text"]
                    for part in content
                )
            out.append(f"<{message['role']}>{content}")
        return "".join(out) + "<assistant>"


PNG_A = b"\x89PNG first image"
PNG_B = b"\x89PNG second image"


def data_url(raw):
    import base64

    return "data:image/png;base64," + base64.b64encode(raw).decode()


async def test_llamacpp_scores_each_field_with_its_images_in_place():
    import base64

    tokenizer = ChatTokenizer()
    server = FakeLlamaServer(tokenizer, vision=True)
    engine = await llama_engine(server, tokenizer=tokenizer, max_images=2)
    result = await engine.classify(
        request(images=[{"url": data_url(PNG_A)}, {"url": data_url(PNG_B)}])
    )
    assert result["images"] == 2
    assert len(server.scored) == 2
    for body in server.scored:
        prompt = body["prompt"]
        assert [base64.b64decode(d) for d in prompt["multimodal_data"]] == [
            PNG_A,
            PNG_B,
        ]
        text = prompt["prompt_string"]
        # Both images sit before the context, each as one media marker.
        assert text.count("<__media__>") == 2
        assert text.index("<__media__>") < text.index("synthetic race")
        assert "<|image_pad|>" not in text
    assert '"name":"maneuver"' in server.scored[0]["prompt"]["prompt_string"]
    assert '"name":"boost"' in server.scored[1]["prompt"]["prompt_string"]
    scores = logprobs(logits_for(str(server.scored[1]["prompt"])))
    boost = result["fields"]["boost"]["candidates"]
    assert [c["logprob"] for c in boost] == pytest.approx(
        [scores[label.token_id] for label in engine.labels[:2]]
    )


async def test_llamacpp_uses_the_media_marker_the_server_publishes():
    marker = "<__media_WdtfDpJ6PG01__>"
    tokenizer = ChatTokenizer()
    server = FakeLlamaServer(tokenizer, vision=True, media_marker=marker)
    engine = await llama_engine(server, tokenizer=tokenizer, max_images=1)
    await engine.classify(request(images=[{"url": data_url(PNG_A)}]))
    for body in server.calls:
        text = body["prompt"]["prompt_string"]
        assert text.count(marker) == 1
        assert "<__media__>" not in text


async def test_llamacpp_without_mmproj_refuses_images():
    tokenizer = ChatTokenizer()
    server = FakeLlamaServer(tokenizer, vision=False)
    engine = await llama_engine(server, tokenizer=tokenizer, max_images=1)
    with pytest.raises(ValueError, match="--mmproj"):
        await engine.classify(request(images=[{"url": data_url(PNG_A)}]))
    assert server.calls == []


def expected(engine, prompt_tokens, count):
    scores = logprobs(logits_for(str(prompt_tokens)))
    return [scores[label.token_id] for label in engine.labels[:count]]


async def test_llamacpp_returns_raw_label_logprobs_from_token_prompts():
    server = FakeLlamaServer(LabelTokenizer())
    engine = await llama_engine(server)
    result = await engine.classify(request())
    assert result["mode"] == "llamacpp_parallel_categorical_scoring"
    assert all(isinstance(call["prompt"], list) for call in server.calls)
    maneuver = result["fields"]["maneuver"]
    first_prompt = server.scored[0]["prompt"]
    assert [c["logprob"] for c in maneuver["candidates"]] == pytest.approx(
        expected(engine, first_prompt, 3)
    )
    assert maneuver["selected_value"] in ["option 0", "option 1", "option 2"]
    assert result["parsed_json"]["boost"] in (True, False)


async def test_llamacpp_rescores_over_whole_vocabulary_when_labels_fall_outside_top():
    server = FakeLlamaServer(LabelTokenizer())
    engine = await llama_engine(server, top_n=2)
    result = await engine.classify(request(choices=40, strategy="batch"))
    assert [call["n_probs"] for call in server.calls].count(VOCAB) >= 1
    candidates = result["fields"]["maneuver"]["candidates"]
    assert len(candidates) == 40
    prompt = next(c["prompt"] for c in server.calls if c["n_probs"] == VOCAB)
    by_prompt = [c for c in server.calls if c["prompt"] == prompt]
    assert len(by_prompt) == 2


async def test_llamacpp_rejects_a_missing_label_score():
    tokenizer = LabelTokenizer()
    server = FakeLlamaServer(tokenizer)
    engine = await llama_engine(server)
    server.drop = {engine.labels[1].token_id}
    with pytest.raises(BackendError, match="omitted"):
        await engine.classify(request())


async def test_llamacpp_refuses_a_tokenizer_that_differs_from_the_served_one():
    server = FakeLlamaServer(LabelTokenizer())
    engine = await llama_engine(server)
    server.tokenizer = LabelTokenizer()
    server.tokenizer.table = {"Z": 1}
    with pytest.raises(RuntimeError, match="does not match"):
        await engine.backend.verify_labels(engine.labels)


@pytest.mark.parametrize(
    "kwargs", [{"cache_salt": "tenant"}, {"images": [[b"\x89PNG"]]}]
)
async def test_llamacpp_refuses_what_it_cannot_honour(kwargs):
    engine = await llama_engine(FakeLlamaServer(LabelTokenizer()))
    with pytest.raises(ValueError, match="llama.cpp backend does not"):
        await engine.backend.score(
            [[1]], [1], kwargs.get("cache_salt"), kwargs.get("images", ())
        )


class FakeMlxServer:
    """Applies logit_bias before logprobs and returns at most 10, like mlx_lm."""

    def __init__(self, tokenizer, model=MODEL):
        self.tokenizer = tokenizer
        self.model = model
        self.calls = []

    def __call__(self, http_request):
        assert http_request.url.path == "/v1/completions"
        body = json.loads(http_request.content)
        self.calls.append(body)
        assert body["top_logprobs"] <= 10 and body["max_tokens"] == 1
        tokens = self.tokenizer.encode(body["prompt"])
        logits = logits_for(str(tokens))
        for token, bias in (body.get("logit_bias") or {}).items():
            logits[int(token)] += bias
        scores = logprobs(logits)
        ranked = sorted(range(VOCAB), key=lambda t: -scores[t])[:10]
        top = [{"id": t, "token": "?", "logprob": scores[t]} for t in ranked]
        choice = {"index": 0, "logprobs": {"content": [{"top_logprobs": top}]}}
        return httpx.Response(
            200,
            json={
                "model": self.model,
                "choices": [choice],
                "usage": {"prompt_tokens": len(tokens), "completion_tokens": 1},
            },
        )


async def mlx_engine(server, tmp_path):
    folder = tmp_path / "model"
    folder.mkdir()
    (folder / "config.json").write_text(
        json.dumps({"text_config": {"max_position_embeddings": 4096}})
    )
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(server), base_url="http://mlx"
    )
    server.model = str(folder)
    backend = MlxLmBackend(client, str(folder), server.tokenizer)
    await backend.connect()
    engine = DecisionEngine(
        client, server.tokenizer, str(folder), backend.max_model_len, backend=backend
    )
    return engine


async def test_mlx_recovers_true_logprobs_beyond_the_top_ten(tmp_path):
    server = FakeMlxServer(LabelTokenizer())
    engine = await mlx_engine(server, tmp_path)
    server.calls.clear()
    result = await engine.classify(request(choices=40, strategy="batch"))
    biased = [c for c in server.calls if c.get("logit_bias")]
    assert biased and all(len(c["logit_bias"]) <= 10 for c in biased)
    tokens = engine.tokenizer.encode(server.calls[0]["prompt"])
    candidates = result["fields"]["maneuver"]["candidates"]
    assert [c["logprob"] for c in candidates] == pytest.approx(
        expected(engine, tokens, 40), abs=1e-9
    )
    assert result["mode"] == "mlx_lm_parallel_categorical_scoring"


async def test_mlx_rejects_answers_from_another_model(tmp_path):
    server = FakeMlxServer(LabelTokenizer())
    engine = await mlx_engine(server, tmp_path)
    server.model = "someone/else"
    with pytest.raises(BackendError, match="different model"):
        await engine.classify(request())


async def test_mlx_rejects_a_label_the_bias_did_not_surface(tmp_path):
    server = FakeMlxServer(LabelTokenizer())
    engine = await mlx_engine(server, tmp_path)
    engine.backend.bias = -50.0
    with pytest.raises(BackendError, match="omitted"):
        await engine.classify(request(choices=40))


async def test_mlx_refuses_images_until_supported(tmp_path):
    engine = await mlx_engine(FakeMlxServer(LabelTokenizer()), tmp_path)
    with pytest.raises(ValueError, match="does not score images"):
        await engine.backend.score([[1]], [1], None, [[b"img"]])


def test_mac_backends_need_explicit_model(monkeypatch):
    import asyncio

    from jevfire.app import open_engine

    monkeypatch.setenv("DECISION_BACKEND", "llamacpp")
    monkeypatch.delenv("DECISION_MODEL", raising=False)

    async def start():
        async with open_engine():
            pass

    with pytest.raises(RuntimeError, match="DECISION_MODEL is required"):
        asyncio.run(start())


class FakeMlxVlmServer:
    """mlx_vlm.server chat route: bias before logprobs, top 20 by token text."""

    def __init__(self, tokenizer):
        self.tokenizer = tokenizer
        self.calls = []

    def __call__(self, http_request):
        body = json.loads(http_request.content)
        assert http_request.url.path == "/v1/chat/completions"
        assert body["enable_thinking"] is False and body["max_tokens"] == 1
        self.calls.append(body)
        logits = logits_for(json.dumps(body["messages"]))
        for tid, bias in (body.get("logit_bias") or {}).items():
            logits[int(tid)] += bias
        scores = logprobs(logits)
        ranked = sorted(range(VOCAB), key=lambda t: -scores[t])[: body["top_logprobs"]]
        reverse = {v: k for k, v in self.tokenizer.table.items()}
        for t in ranked:
            if t not in reverse:  # give every other token a one-token text
                reverse[t] = chr(0x4E00 + t)
                self.tokenizer.table[reverse[t]] = t
        top = [
            {"token": reverse[t], "logprob": scores[t], "bytes": None} for t in ranked
        ]
        return httpx.Response(
            200,
            json={
                "choices": [{"logprobs": {"content": [{"top_logprobs": top}]}}],
                "usage": {"prompt_tokens": 9, "completion_tokens": 1},
            },
        )


async def test_mlxvlm_recovers_true_logprobs_for_labels_outside_top_20(tmp_path):
    from jevfire.backends import MlxVlmBackend

    tokenizer = ChatTokenizer()
    # Labels A..Z, AA.. are tokens 1..N; every other token id is unnamed.
    server = FakeMlxVlmServer(tokenizer)
    folder = tmp_path / "model"
    folder.mkdir()
    (folder / "config.json").write_text(
        json.dumps(
            {"vision_config": {}, "text_config": {"max_position_embeddings": 4096}}
        )
    )
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(server), base_url="http://vlm"
    )
    backend = MlxVlmBackend(client, str(folder), tokenizer)
    await backend.connect()
    engine = DecisionEngine(
        client,
        tokenizer,
        str(folder),
        backend.max_model_len,
        max_images=1,
        backend=backend,
    )
    await backend.verify_labels(engine.labels)
    result = await engine.classify(
        request(choices=40, images=[{"url": data_url(PNG_A)}])
    )
    first = server.calls[0]
    truth = logprobs(logits_for(json.dumps(first["messages"])))
    got = [c["logprob"] for c in result["fields"]["maneuver"]["candidates"]]
    want = [truth[label.token_id] for label in engine.labels[:40]]
    assert got == pytest.approx(want, abs=1e-9)
    assert any(call.get("logit_bias") for call in server.calls)
    assert first["messages"][1]["content"][0]["type"] == "image_url"


async def test_mlxvlm_refuses_text_only_prompts(tmp_path):
    from jevfire.backends import MlxVlmBackend

    backend = MlxVlmBackend(None, str(tmp_path), ChatTokenizer())
    with pytest.raises(ValueError, match="use the mlx backend"):
        await backend.score([[1, 2]], [1], None)


@pytest.mark.parametrize("backend", ["llamacpp", "mlx"])
async def test_mac_engines_without_image_input_refuse_images_clearly(backend, tmp_path):
    from jevfire.core import ImageInputError

    if backend == "llamacpp":
        server = FakeLlamaServer(LabelTokenizer())
        engine = await llama_engine(server)
    else:
        server = FakeMlxServer(LabelTokenizer())
        engine = await mlx_engine(server, tmp_path)
    calls = len(getattr(server, "calls", []))
    image = {"url": "data:image/png;base64,iVBORw0KGgo="}
    with pytest.raises(ImageInputError, match="served without image input"):
        await engine.classify(request(images=[image]))
    assert len(getattr(server, "calls", [])) == calls
