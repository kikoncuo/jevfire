"""A decision's fields share one context: the screenshot is read once.

Each field's prompt is ``[system][images][context][field definition][query]``.
llama-server keeps one cached prompt per slot. On a hybrid model (recurrent
layers, like Qwen4-35B-A3B) it cannot cut that cache back to an arbitrary
point, only to a checkpoint, and it writes checkpoints where a prompt ends.
So the backend first sends the shared part alone, then scores every field
after it in the same slot: each field computes its own definition, never the
images again.
"""

import asyncio
import json
import os
import pathlib

import httpx
import pytest
from test_mac_backends import (
    ChatTokenizer,
    LabelTokenizer,
    data_url,
    llama_engine,
    logits_for,
    logprobs,
)

from jevfire.backends import LlamaCppBackend
from jevfire.core import Label, build_messages
from jevfire.models import DecisionRequest

VOCAB = 500
MARKER = "<__media__>"


class HybridLlamaServer:
    """llama-server's slot cache as it behaves on a hybrid model.

    A request reuses its slot's cached prompt when it extends it; otherwise
    only up to the last checkpoint at or before where the two prompts part.
    A checkpoint is written where each processed prompt ends. Every image
    whose marker lies after the reused part is encoded and read again.

    The server reads a prompt in pieces: text, image, text. A prompt whose
    reused part ends inside a text piece reads that piece in two, and the
    real model's numbers then move (by up to 0.4 in probability on
    Qwen4-35B-A3B), so here its scores move too.
    """

    def __init__(self, tokenizer, slots=6):
        self.tokenizer = tokenizer
        self.slots = slots
        self.cached = [""] * slots
        self.checkpoints = [set() for _ in range(slots)]
        self.image_reads = 0
        self.computed_chars = 0
        self.calls = []

    def __call__(self, http_request):
        path = http_request.url.path
        if path == "/v1/models":
            meta = {"n_vocab": VOCAB, "n_ctx": 4096}
            return httpx.Response(200, json={"data": [{"id": "tiny", "meta": meta}]})
        if path == "/props":
            props = {"modalities": {"vision": True}, "total_slots": self.slots}
            return httpx.Response(200, json=props)
        body = json.loads(http_request.content)
        if path == "/tokenize":
            return httpx.Response(
                200, json={"tokens": self.tokenizer.encode(body["content"])}
            )
        assert path == "/completion"
        self.calls.append(body)
        prompt = body["prompt"]
        if isinstance(prompt, dict):
            # The server tells images apart by their content, as its cache does.
            parts = prompt["prompt_string"].split(MARKER)
            images = iter(prompt["multimodal_data"])
            text, pieces = parts[0], {0}
            for part in parts[1:]:
                pieces.add(len(text))
                text += MARKER + next(images)
                pieces.add(len(text))
                text += part
        else:
            text, pieces = str(prompt), {0}
        split = self._process(body["id_slot"], text, pieces)
        if body["n_predict"] == 0:
            return httpx.Response(200, json={"tokens_evaluated": len(text)})
        scores = logprobs(logits_for(str(prompt) + ("split" if split else "")))
        ranked = sorted(range(VOCAB), key=lambda t: -scores[t])[: body["n_probs"]]
        top = [{"id": t, "token": "?", "logprob": scores[t]} for t in ranked]
        return httpx.Response(
            200,
            json={
                "completion_probabilities": [{"id": ranked[0], "top_logprobs": top}],
                "tokens_evaluated": len(text),
                "tokens_predicted": 1,
            },
        )

    def _process(self, slot, text, pieces):
        cached = self.cached[slot]
        common = len(os.path.commonprefix([cached, text]))
        if common == len(cached):
            reused = common
        else:
            reused = max((c for c in self.checkpoints[slot] if c <= common), default=0)
        start = text.find(MARKER, reused)
        while start != -1:
            self.image_reads += 1
            start = text.find(MARKER, start + 1)
        self.computed_chars += len(text) - reused
        self.checkpoints[slot] = {c for c in self.checkpoints[slot] if c <= reused}
        self.checkpoints[slot].add(len(text))
        self.cached[slot] = text
        return reused not in pieces | {len(text)}


def screen_request(shot=b"\x89PNG shot", query=None):
    body = {
        "context": "A form with a Save button.",
        "images": [{"url": data_url(shot)}],
        "schema": {
            "action": {
                "type": "enum",
                "description": "What to do.",
                "choices": ["click", "type", "done"],
            },
            "row": {
                "type": "enum",
                "description": "Grid row of the target.",
                "choices": [f"row {i}" for i in range(1, 6)],
            },
            "column": {
                "type": "enum",
                "description": "Grid column of the target.",
                "choices": [f"col {i}" for i in range(1, 9)],
            },
            "sure": {"type": "boolean", "description": "Is it visible?"},
        },
    }
    if query is not None:
        body["query"] = query
    return DecisionRequest.model_validate(body)


async def engine_on(server, **backend_options):
    tokenizer = server.tokenizer
    engine = await llama_engine(server, tokenizer=tokenizer, max_images=1)
    for name, value in backend_options.items():
        setattr(engine.backend, name, value)
    return engine


def scores_by_field(result):
    return {
        name: [c["logprob"] for c in field["candidates"]]
        for name, field in result["fields"].items()
    }


async def test_a_decision_reads_its_screenshot_once():
    server = HybridLlamaServer(ChatTokenizer())
    engine = await engine_on(server)
    await engine.classify(screen_request(query="Pulsa guardar"))
    assert server.image_reads == 1


async def test_fields_in_one_context_score_exactly_what_separate_prompts_scored():
    separate = HybridLlamaServer(ChatTokenizer())
    shared = HybridLlamaServer(ChatTokenizer())
    expected = await (await engine_on(separate, one_context=False)).classify(
        screen_request(query="Pulsa guardar")
    )
    result = await (await engine_on(shared)).classify(
        screen_request(query="Pulsa guardar")
    )
    assert separate.image_reads == 4
    assert result["parsed_json"] == expected["parsed_json"]
    got, want = scores_by_field(result), scores_by_field(expected)
    assert list(got) == list(want)
    for name in want:
        assert got[name] == pytest.approx(want[name])
    # Each field's own prompt still goes to the server whole.
    scored = [c for c in shared.calls if c["n_predict"] == 1]
    assert [c["prompt"] for c in scored] == [
        c["prompt"] for c in separate.calls if c["n_predict"] == 1
    ]


async def test_the_shared_part_ends_where_the_last_image_ends():
    server = HybridLlamaServer(ChatTokenizer())
    engine = await engine_on(server)
    await engine.classify(screen_request(query="Pulsa guardar"))
    prime, *fields = server.calls
    assert prime["n_predict"] == 0
    shared = prime["prompt"]["prompt_string"]
    assert shared.endswith(MARKER)
    assert "A form with a Save button." not in shared and "Pulsa guardar" not in shared
    assert len({json.dumps(c["prompt"]) for c in fields}) == 4
    assert {c["id_slot"] for c in server.calls} == {prime["id_slot"]}
    for call in fields:
        assert call["prompt"]["prompt_string"].startswith(shared)
        assert call["prompt"]["multimodal_data"] == prime["prompt"]["multimodal_data"]


async def test_prefill_reads_the_screenshot_and_the_decision_does_not():
    server = HybridLlamaServer(ChatTokenizer())
    engine = await engine_on(server)
    prefilled = await engine.prefill(screen_request())
    assert prefilled["backend_requests"] == 1
    assert server.image_reads == 1
    await engine.classify(screen_request(query="Pulsa guardar"))
    assert server.image_reads == 1


async def test_decisions_running_at_once_each_read_their_screenshot_once():
    server = HybridLlamaServer(ChatTokenizer(), slots=2)
    engine = await engine_on(server)
    shots = [f"\x89PNG shot {i}".encode() for i in range(5)]
    await asyncio.gather(
        *(engine.classify(screen_request(shot, "Pulsa guardar")) for shot in shots)
    )
    assert server.image_reads == len(shots)


async def test_text_only_fields_share_their_context_too():
    server = HybridLlamaServer(LabelTokenizer())
    engine = await engine_on(server)
    request = screen_request(query="Pulsa guardar").model_copy(update={"images": None})
    await engine.classify(request)
    prime, *fields = server.calls
    assert prime["n_predict"] == 0
    assert len({json.dumps(c["prompt"]) for c in fields}) == 4
    for call in fields:
        assert call["prompt"][: len(prime["prompt"])] == prime["prompt"]


QWEN = os.environ.get("JEVFIRE_TEST_QWEN_TOKENIZER")


@pytest.mark.skipif(
    not QWEN or not pathlib.Path(QWEN).exists(),
    reason="set JEVFIRE_TEST_QWEN_TOKENIZER to a local Qwen model folder",
)
def test_the_shared_part_is_a_token_prefix_with_a_real_qwen_tokenizer():
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(QWEN)

    def server_tokens(text):
        # llama-server tokenizes the text between images piece by piece.
        tokens = []
        for i, piece in enumerate(text.split(MARKER)):
            tokens += (["image"] if i else []) + tokenizer.encode(
                piece, add_special_tokens=False
            )
        return tokens

    backend = LlamaCppBackend(None, "qwen", tokenizer)
    labels = [Label(t, tokenizer.encode(t)[0]) for t in "ABCDEFGHIJ"]
    for query in (None, "Pulsa guardar", "}{\n"):
        prompts = [
            {"prompt_string": text, "multimodal_data": data}
            for text, data in map(
                backend.render, build_messages(screen_request(query=query), labels)
            )
        ]
        cached = server_tokens(backend.shared_prefix(prompts)["prompt_string"])
        for prompt in prompts:
            tokens = server_tokens(prompt["prompt_string"])
            assert tokens[: len(cached)] == cached, query
