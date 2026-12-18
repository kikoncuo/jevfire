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
import zlib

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
UBATCH = 40
IMAGE_UNITS = "\ue000"


def image_unit(data):
    return chr(ord(IMAGE_UNITS) + zlib.crc32(data.encode()) % 6000)


class HybridLlamaServer:
    """llama-server's slot cache as it behaves on a hybrid model.

    A request reuses its slot's cached prompt when it extends it; otherwise
    only up to the last checkpoint at or before where the two prompts part.
    Checkpoints are written where the computed part starts, and 4 and
    4 + ubatch tokens before the prompt ends (characters here); the prompt is
    computed in those pieces.
    Every image that lies after the reused part is encoded and read again.

    With ``split_scores`` the scores also depend on the pieces the prompt was
    computed in and on the requests served at the same time, as the real
    model's do.
    """

    def __init__(self, tokenizer, slots=6, split_scores=False):
        self.tokenizer = tokenizer
        self.slots = slots
        self.split_scores = split_scores
        self.running = 0
        self.ends = [set() for _ in range(slots)]
        self.cached = [""] * slots
        self.checkpoints = [set() for _ in range(slots)]
        self.image_reads = 0
        self.computed_chars = 0
        self.calls = []

    async def __call__(self, http_request):
        self.running += 1
        await asyncio.sleep(0)
        try:
            return self._answer(http_request)
        finally:
            self.running -= 1

    def _answer(self, http_request):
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
            # An image is one unit of the cache, told apart by its content.
            parts = prompt["prompt_string"].split(MARKER)
            images = [image_unit(data) for data in prompt["multimodal_data"]]
            text = parts[0] + "".join(map("".join, zip(images, parts[1:], strict=True)))
        else:
            text = str(prompt)
        if not body["cache_prompt"]:
            self.cached[body["id_slot"]] = ""
            self.checkpoints[body["id_slot"]] = set()
        self._process(body["id_slot"], text)
        if body["n_predict"] == 0:
            return httpx.Response(200, json={"tokens_evaluated": len(text)})
        seen = str(prompt)
        if self.split_scores:
            seen += f"{sorted(self.ends[body['id_slot']])} {self.running}"
        scores = logprobs(logits_for(seen))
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

    def _process(self, slot, text):
        cached = self.cached[slot]
        common = len(os.path.commonprefix([cached, text]))
        if common == len(cached) and common < len(text):
            reused = common
        else:
            before = min(common, len(text) - 1)
            reused = max((c for c in self.checkpoints[slot] if c <= before), default=0)
        self.image_reads += sum(c >= IMAGE_UNITS for c in text[reused:])
        self.computed_chars += len(text) - reused
        self.checkpoints[slot] = {c for c in self.checkpoints[slot] if c <= reused}
        stops = {max(len(text) - back, reused) for back in (4 + UBATCH, 4)}
        self.checkpoints[slot] |= {reused, *stops}
        self.ends[slot] = {e for e in self.ends[slot] if e <= reused}
        self.ends[slot] |= {*stops, len(text)}
        self.cached[slot] = text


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
    assert {json.dumps(c["prompt"]) for c in scored} == {
        json.dumps(c["prompt"]) for c in separate.calls if c["n_predict"] == 1
    }


async def test_the_shared_part_holds_the_images_and_context_but_no_field():
    server = HybridLlamaServer(ChatTokenizer())
    engine = await engine_on(server)
    await engine.classify(screen_request(query="Pulsa guardar"))
    prime, *fields = server.calls
    assert prime["n_predict"] == 0
    shared = prime["prompt"]["prompt_string"]
    assert MARKER in shared and "A form with a Save button." in shared
    assert '"name"' not in shared and "Pulsa guardar" not in shared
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


def only(request, *names):
    fields = {name: request.fields[name] for name in names}
    return request.model_copy(update={"fields": fields})


def with_context(request, context):
    return request.model_copy(update={"context": context})


async def ask_again(engine, request):
    await engine.classify(request)
    return [await engine.classify(request)]


async def ask_after_prefill(engine, request):
    await engine.prefill(request.model_copy(update={"query": None}))
    return [await engine.classify(request)]


async def ask_in_reverse(engine, request):
    return [await engine.classify(only(request, *reversed(request.fields)))]


async def ask_one_by_one(engine, request):
    return [await engine.classify(only(request, name)) for name in request.fields]


async def ask_after_a_context_that_starts_alike(engine, request):
    await engine.classify(with_context(request, request.context + " Then more."))
    return [await engine.classify(request)]


async def ask_while_others_ask(engine, request):
    others = [with_context(request, f"Another form {i}.") for i in range(3)]
    results = await asyncio.gather(*map(engine.classify, [request, *others]))
    return results[:1]


@pytest.mark.parametrize("images", [True, False], ids=["screenshot", "text"])
@pytest.mark.parametrize("slots", [1, 2])
@pytest.mark.parametrize(
    "ask",
    [
        ask_again,
        ask_after_prefill,
        ask_in_reverse,
        ask_one_by_one,
        ask_after_a_context_that_starts_alike,
        ask_while_others_ask,
    ],
)
async def test_a_question_scores_the_same_however_it_is_asked(ask, slots, images):
    if ask is ask_one_by_one and not images:
        pytest.skip("a text field on its own is sent whole, for speed")
    request = screen_request(query="Pulsa guardar")
    if not images:
        request = request.model_copy(update={"images": None})

    async def fresh_engine():
        tokenizer = ChatTokenizer() if images else LabelTokenizer()
        server = HybridLlamaServer(tokenizer, slots=slots, split_scores=True)
        engine = await engine_on(server)
        engine.backend.tokenizer = tokenizer
        return engine

    expected = scores_by_field(await (await fresh_engine()).classify(request))
    got = {}
    for result in await ask(await fresh_engine(), request):
        got |= scores_by_field(result)
    assert got == expected


async def test_a_text_field_on_its_own_takes_one_call_and_finds_its_prefill():
    server = HybridLlamaServer(LabelTokenizer())
    engine = await engine_on(server)
    engine.backend.tokenizer = server.tokenizer
    request = screen_request().model_copy(update={"images": None})
    request = only(request, "action")
    await engine.prefill(request)
    prefilled = server.computed_chars
    await engine.classify(request.model_copy(update={"query": "Pulsa guardar"}))
    # One call per pass: the top labels, then the whole vocabulary.
    assert all(c["n_predict"] == 1 for c in server.calls[1:])
    assert len({c["id_slot"] for c in server.calls}) == 1
    assert server.computed_chars - prefilled < prefilled / 2


QWEN = os.environ.get("JEVFIRE_TEST_QWEN_TOKENIZER")


@pytest.mark.skipif(
    not QWEN or not pathlib.Path(QWEN).exists(),
    reason="set JEVFIRE_TEST_QWEN_TOKENIZER to a local Qwen model folder",
)
def test_the_shared_part_is_a_token_prefix_with_a_real_qwen_tokenizer():
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(QWEN)
    backend = LlamaCppBackend(None, "qwen", tokenizer)
    labels = [Label(t, tokenizer.encode(t)[0]) for t in "ABCDEFGHIJ"]
    for query in (None, "Pulsa guardar", "}{\n"):
        prompts = [
            {"prompt_string": text, "multimodal_data": data}
            for text, data in map(
                backend.render, build_messages(screen_request(query=query), labels)
            )
        ]
        for prompt in prompts:
            shared = backend.shared_prefix(prompt)
            assert shared == backend.shared_prefix(prompts[0])
            cached = tokenizer.encode(shared["prompt_string"], add_special_tokens=False)
            tokens = tokenizer.encode(prompt["prompt_string"], add_special_tokens=False)
            assert tokens[: len(cached)] == cached, query
