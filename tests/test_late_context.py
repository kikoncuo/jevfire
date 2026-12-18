"""The query goes after each field definition, so the rest can be prefilled.

A decision request with ``query`` renders, per field, ``[system][images]
[context][field definition][query][chat template end]``. ``/v1/prefill`` takes
the same request without ``query`` and computes everything before it, so the
tokens it caches must be an exact prefix of the decision's tokens.
"""

import json
import os
import pathlib

import httpx
import pytest
from pydantic import ValidationError
from test_mac_backends import (
    ChatTokenizer,
    FakeLlamaServer,
    LabelTokenizer,
    data_url,
    llama_engine,
)

from jevfire.app import app
from jevfire.backends import LlamaCppBackend
from jevfire.core import (
    SYSTEM_PROMPT,
    DecisionEngine,
    Label,
    build_messages,
    build_prompts,
    field_definition,
)
from jevfire.models import DecisionRequest

LABELS = [Label(text, i + 1) for i, text in enumerate("ABCDEFGHIJ")]
QUERY = 'cierra "esta" ventana\n¿vale?'


def request(query=None, images=0, **extra):
    body = {
        "context": "A settings window is open.",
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
            "ok": {"type": "boolean", "description": "Is it safe?"},
        },
        **extra,
    }
    if query is not None:
        body["query"] = query
    if images:
        body["images"] = [{"url": data_url(b"\x89PNG shot")}] * images
    return DecisionRequest.model_validate(body)


class TemplateTokenizer(LabelTokenizer):
    """LabelTokenizer with a Qwen-shaped template: the answer prefix at the end."""

    def apply_chat_template(self, messages, **kwargs):
        return ChatTokenizer.apply_chat_template(self, messages, **kwargs) + (
            "<think>\n\n</think>\n\n"
        )


def test_query_is_optional_bounded_text():
    assert request().query is None
    assert request(QUERY).query == QUERY
    for bad in ("", "x" * 100_001, 7):
        with pytest.raises(ValidationError):
            request(bad)


def test_query_comes_after_each_field_definition_and_before_the_template_end():
    tokenizer = TemplateTokenizer()
    prompts = build_prompts(request(QUERY), tokenizer, LABELS)
    late = "\n" + json.dumps({"query": QUERY}, ensure_ascii=False)
    for prompt, (name, field) in zip(prompts, request().fields.items(), strict=True):
        text = tokenizer.decode(prompt)
        definition = field_definition(name, field, LABELS[: len(field.values)])
        assert text.count(late) == 1
        assert text.index(definition) < text.index(late)
        assert text.endswith(definition + late + "<assistant><think>\n\n</think>\n\n")


def test_image_conversations_carry_the_query_after_the_definition_too():
    for conversation in build_messages(request(QUERY, images=1), LABELS):
        image, text = conversation[1]["content"]
        assert image["type"] == "image_url"
        assert text["text"].endswith(
            "\n" + json.dumps({"query": QUERY}, ensure_ascii=False)
        )


def test_without_query_prompts_are_what_they_were():
    tokenizer = TemplateTokenizer()
    expected = []
    for name, field in request().fields.items():
        user = (
            json.dumps({"context": "A settings window is open."})
            + "\nSelected field definition: "
            + field_definition(name, field, LABELS[: len(field.values)])
        )
        expected.append(
            tokenizer.encode(
                f"<system>{SYSTEM_PROMPT}<user>{user}<assistant><think>\n\n</think>\n\n"
            )
        )
    assert build_prompts(request(), tokenizer, LABELS) == expected


def test_aligned_prefill_places_the_query_after_the_definition():
    tokenizer = TemplateTokenizer()
    prompts = build_prompts(
        request(QUERY, strategy="aligned_prefill"), tokenizer, LABELS, 16
    )
    for prompt in prompts:
        assert tokenizer.decode(prompt).endswith(
            "\n"
            + json.dumps({"query": QUERY}, ensure_ascii=False)
            + "<assistant><think>\n\n</think>\n\n"
        )


async def llama(tokenizer, slots=5, vision=True):
    """Fields side by side, each prefilled in its own slot."""
    server = FakeLlamaServer(tokenizer, vision=vision, slots=slots)
    engine = await llama_engine(server, tokenizer=tokenizer, max_images=1)
    engine.backend.one_context = False
    return server, engine


def prompt_tokens(tokenizer, body):
    prompt = body["prompt"]
    if isinstance(prompt, dict):
        return tokenizer.encode(prompt["prompt_string"])
    return prompt


@pytest.mark.parametrize("images", [0, 1])
async def test_prefill_caches_an_exact_prefix_of_each_field_in_its_slot(images):
    tokenizer = TemplateTokenizer()
    server, engine = await llama(tokenizer)
    prefilled = await engine.prefill(request(images=images))
    assert prefilled["fields"] == ["action", "row", "ok"]
    prefill_calls = list(server.calls)
    assert [c["n_predict"] for c in prefill_calls] == [0, 0, 0]
    server.calls.clear()
    result = await engine.classify(request(QUERY, images=images))
    assert set(result["parsed_json"]) == {"action", "row", "ok"}
    by_slot = {c["id_slot"]: c for c in server.calls}
    for warm in prefill_calls:
        decision = by_slot[warm["id_slot"]]
        cached = prompt_tokens(tokenizer, warm)
        full = prompt_tokens(tokenizer, decision)
        assert full[: len(cached)] == cached
        rest = tokenizer.decode(full[len(cached) :])
        assert rest == (
            json.dumps({"query": QUERY}, ensure_ascii=False)
            + "<assistant><think>\n\n</think>\n\n"
        )
        if images:
            assert (
                warm["prompt"]["multimodal_data"]
                == (decision["prompt"]["multimodal_data"])
            )
    assert sorted(by_slot) == [0, 1, 2]


async def test_fields_wrap_around_the_servers_slots():
    server, engine = await llama(TemplateTokenizer(), slots=2)
    await engine.prefill(request())
    assert [c["id_slot"] for c in server.calls] == [0, 1, 0]


async def test_prefill_refuses_a_request_that_already_has_its_query():
    server, engine = await llama(TemplateTokenizer())
    with pytest.raises(ValueError, match="without its query"):
        await engine.prefill(request(QUERY))
    assert server.calls == []


async def test_prefill_endpoint_answers_once_the_prefixes_are_cached():
    tokenizer = TemplateTokenizer()
    server, engine = await llama(tokenizer)
    app.state.engine = engine
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://j") as client:
        body = request(images=1).model_dump(by_alias=True, exclude_none=True)
        response = await client.post("/v1/prefill", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["fields"] == ["action", "row", "ok"]
        assert len(server.calls) == 3
        refused = await client.post("/v1/prefill", json=body | {"query": QUERY})
        assert refused.status_code == 422
        decided = await client.post("/v1/decisions", json=body | {"query": QUERY})
        assert decided.status_code == 200, decided.text


async def test_backends_without_prefill_say_so():
    async def never(_):
        raise AssertionError("no backend call expected")

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(never), base_url="http://v"
    )
    app.state.engine = DecisionEngine(client, TemplateTokenizer(), "vllm-model", 4096)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://j") as api:
        body = request().model_dump(by_alias=True, exclude_none=True)
        response = await api.post("/v1/prefill", json=body)
    assert response.status_code == 501
    assert "prefill" in response.json()["detail"]


# The prefix property depends on where the BPE pre-tokenizer splits. A real
# Qwen tokenizer checks it; it is on the model disk, not in CI.
QWEN = os.environ.get("JEVFIRE_TEST_QWEN_TOKENIZER")


@pytest.mark.skipif(
    not QWEN or not pathlib.Path(QWEN).exists(),
    reason="set JEVFIRE_TEST_QWEN_TOKENIZER to a local Qwen model folder",
)
@pytest.mark.parametrize("images", [0, 1])
def test_prefill_is_a_token_prefix_with_a_real_qwen_tokenizer(images):
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(QWEN)
    backend = LlamaCppBackend(None, "qwen", tokenizer)
    backend.media_marker = "<__media__>"
    labels = [Label(t, tokenizer.encode(t)[0]) for t in "ABCDEFGHIJ"]
    for query in (QUERY, "Pulsa guardar", "  leading spaces", "}{\n", "x"):
        late = build_messages(request(query, images=images), labels)
        early = build_messages(request(images=images), labels, prefill=True)
        for full, cut in zip(late, early, strict=True):
            full_text = backend.render(full)[0]
            cut_text = backend.render(cut)[0]
            cached = tokenizer.encode(cut_text, add_special_tokens=False)
            tokens = tokenizer.encode(full_text, add_special_tokens=False)
            assert tokens[: len(cached)] == cached, query
            # What is left after the prefix: the query, then the template's
            # end of turn and answer prefix, nothing else.
            rest = tokenizer.decode(tokens[len(cached) :])
            template_end = full_text[full_text.rindex("<|im_end|>") :]
            assert "<|im_start|>assistant" in template_end
            assert rest == json.dumps({"query": query}, ensure_ascii=False) + (
                template_end
            )
        if not images:
            cut = build_prompts(request(), tokenizer, labels, prefill=True)
            full = build_prompts(request(query), tokenizer, labels)
            for c, f in zip(cut, full, strict=True):
                assert f[: len(c)] == c, query
