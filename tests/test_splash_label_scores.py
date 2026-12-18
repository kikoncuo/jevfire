"""The label-score route of splash/label_scores.py on a stand-in Splash app."""

import dataclasses
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROUTE = Path(__file__).parent.parent / "splash" / "label_scores.py"
IMAGE = -7  # an image's placeholder token


class APIError(Exception):
    pass


@dataclasses.dataclass
class Job:
    prompt_tokens: list
    generation_prompt_tokens: int = 0
    head_tokens: int = 0
    max_new_tokens: int = 1
    score_tokens: tuple = ()
    sampling: object = None
    seed: int | None = None


class App:
    """Renders a conversation one character per token, as Splash would."""

    max_context = 1000

    def check_model(self, body):
        pass

    def prepare(self, chat, deadline):
        system, user = chat["messages"]
        head = [ord(c) for c in f"<s>{system['content']}"]
        content = user["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        body = []
        for part in content:
            body += (
                [IMAGE] * 4
                if part["type"] == "image_url"
                else [ord(c) for c in part["text"]]
            )
        answer = [ord(c) for c in "<answer>"]
        return Job(
            head + body + [ord(c) for c in "<end>"] + answer, len(answer), len(head)
        )

    def score_job(self, prompt, label_ids, deadline, priority, cache_salt):
        return Job(prompt, max_new_tokens=0, score_tokens=tuple(label_ids))


class Exchange:
    def __init__(self):
        self.app = App()
        self.job = None

    def submit(self, job):
        self.job = job

    def send_json(self, status, body):
        self.answer = status, body


@pytest.fixture
def run(monkeypatch):
    def done(exchange, job):
        return types.SimpleNamespace(
            option_logits=[0.0] * len(job.score_tokens),
            prompt_tokens=len(job.prompt_tokens),
            cache=types.SimpleNamespace(matched_tokens=0),
            start_to_first_token_ms=1.0,
            request_wall_ms=1.0,
        )

    modules = {
        "server": {},
        "server.protocol": {"SamplingParameters": object},
        "server.request_fields": {
            "priority": lambda body: 0,
            "cache_salt": lambda body: 0,
        },
        "server.dialects": {},
        "server.dialects.scoring": {"await_done": done},
        "server.errors": {"APIError": lambda status, text: APIError(text)},
    }
    for name, values in modules.items():
        module = types.ModuleType(name)
        module.__dict__.update(values)
        monkeypatch.setitem(sys.modules, name, module)
        parent, _, child = name.rpartition(".")
        if parent:
            setattr(sys.modules[parent], child, module)
    spec = importlib.util.spec_from_file_location("label_scores", ROUTE)
    route = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(route)

    def post(**body):
        exchange = Exchange()
        route.wrap(None)(exchange, {"label_ids": [1, 2], **body}, None)
        assert exchange.answer[0] == 200
        return exchange.job

    return post


def conversation(text):
    image = {"type": "image_url", "image_url": {"url": "data:,"}}
    return [
        {"role": "system", "content": "Choose."},
        {"role": "user", "content": [image, {"type": "text", "text": text}]},
    ]


def text_of(tokens):
    return "".join("#" if t == IMAGE else chr(t) for t in tokens)


def test_a_state_is_kept_where_the_shared_text_ends(run):
    job = run(messages=conversation("screen\nfield"), shared_text="screen\n")
    assert text_of(job.prompt_tokens[: job.head_tokens]) == "<s>Choose.####screen\n"
    assert text_of(job.prompt_tokens).endswith("field<end><answer>")


def test_prefill_stops_where_the_shared_text_ends(run):
    job = run(
        messages=conversation("screen\nfield"), shared_text="screen\n", prefill=True
    )
    assert text_of(job.prompt_tokens) == "<s>Choose.####screen\n"
    # The engine keeps its state before the answer prefix: there is none here.
    assert job.generation_prompt_tokens == 0
    assert job.head_tokens < len(job.prompt_tokens)


def test_without_a_shared_part_the_head_stays_the_system_prompt(run):
    job = run(messages=conversation("screen\nfield"))
    assert text_of(job.prompt_tokens[: job.head_tokens]) == "<s>Choose."


def test_token_prompts_share_a_length(run):
    assert run(prompt=[5, 6, 7, 8], shared_tokens=3).head_tokens == 3
    job = run(prompt=[5, 6, 7, 8], shared_tokens=3, prefill=True)
    assert job.prompt_tokens == [5, 6, 7]


@pytest.mark.parametrize(
    "body",
    [
        {"messages": conversation("screen"), "shared_text": "other"},
        {"messages": conversation("screen"), "shared_text": ""},
        {"messages": conversation("screen"), "prefill": True},
        {"prompt": [5, 6], "shared_tokens": 3},
        {"prompt": [5, 6], "shared_tokens": True},
        {"prompt": [5, 6], "prefill": True},
    ],
)
def test_a_shared_part_the_prompt_does_not_have_is_refused(run, body):
    with pytest.raises(APIError):
        run(**body)
