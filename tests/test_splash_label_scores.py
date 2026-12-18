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
    def __init__(self, fail_at=None):
        self.app = App()
        self.app.backend = types.SimpleNamespace(cancel=self.cancel)
        self.fail_at = fail_at
        self.log = []

    def submit(self, job):
        if len(self.log) == self.fail_at:
            raise APIError("refused")
        self.log.append(("submit", job))

    def cancel(self, job):
        self.log.append(("cancel", job))

    def send_json(self, status, body):
        self.answer = status, body


@pytest.fixture
def run(monkeypatch):
    def done(exchange, job):
        exchange.log.append(("wait", job))
        return types.SimpleNamespace(
            option_logits=[float(len(job.prompt_tokens))] * len(job.score_tokens),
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

    def post(exchange=None, **body):
        exchange = exchange or Exchange()
        route.wrap(None)(exchange, {"label_ids": [1, 2], **body}, None)
        status, answer = exchange.answer
        assert status == 200
        jobs = [job for step, job in exchange.log if step == "submit"]
        want = [[float(len(job.prompt_tokens))] * 2 for job in jobs]
        assert [r["option_logits"] for r in answer["results"]] == want
        return jobs

    return post


def conversation(text):
    image = {"type": "image_url", "image_url": {"url": "data:,"}}
    return [
        {"role": "system", "content": "Choose."},
        {"role": "user", "content": [image, {"type": "text", "text": text}]},
    ]


def text_of(tokens):
    return "".join("#" if t == IMAGE else chr(t) for t in tokens)


SCREEN = "<s>Choose.####screen\n"


def test_each_ending_goes_on_from_the_shared_conversation(run):
    jobs = run(messages=conversation("screen\n"), endings=["row", "column"])
    assert [text_of(job.prompt_tokens) for job in jobs] == [
        SCREEN + "row<end><answer>",
        SCREEN + "column<end><answer>",
    ]
    for job in jobs:
        assert job.max_new_tokens == 0 and job.score_tokens == (1, 2)


@pytest.mark.parametrize("endings", [["row", "column"], ["row"], ["row", "rows"]])
def test_a_state_is_kept_where_the_shared_part_ends(run, endings):
    for job in run(messages=conversation("screen\n"), endings=endings):
        assert text_of(job.prompt_tokens[: job.head_tokens]) == SCREEN


def test_prefill_stops_each_prompt_where_its_ending_does(run):
    jobs = run(
        messages=conversation("screen\n"), endings=["row\n", "column\n"], prefill=True
    )
    assert [text_of(job.prompt_tokens) for job in jobs] == [
        SCREEN + "row\n",
        SCREEN + "column\n",
    ]
    for job in jobs:
        assert text_of(job.prompt_tokens[: job.head_tokens]) == SCREEN
        # The engine keeps its state before the answer prefix: none is here.
        assert job.generation_prompt_tokens == 0


def test_text_content_takes_endings_too(run):
    messages = [
        {"role": "system", "content": "Choose."},
        {"role": "user", "content": "state\n"},
    ]
    (job,) = run(messages=messages, endings=["row"])
    assert text_of(job.prompt_tokens) == "<s>Choose.state\nrow<end><answer>"


def test_token_prompts_take_token_endings(run):
    jobs = run(prompt=[5, 6, 7], endings=[[8], [9, 10]])
    assert [job.prompt_tokens for job in jobs] == [[5, 6, 7, 8], [5, 6, 7, 9, 10]]
    assert [job.head_tokens for job in jobs] == [3, 3]


def test_every_field_is_submitted_before_any_is_waited_for(run):
    exchange = Exchange()
    run(exchange, prompt=[5], endings=[[6], [7], [8]])
    assert [step for step, _ in exchange.log] == ["submit"] * 3 + ["wait"] * 3


def test_a_field_that_fails_ends_the_others(run):
    exchange = Exchange(fail_at=2)
    with pytest.raises(APIError, match="refused"):
        run(exchange, prompt=[5], endings=[[6], [7], [8]])
    submitted = [job for step, job in exchange.log if step == "submit"]
    cancelled = [job for step, job in exchange.log if step == "cancel"]
    assert len(submitted) == 2
    assert all(any(job is c for c in cancelled) for job in submitted)


@pytest.mark.parametrize(
    "body",
    [
        {"messages": conversation("screen")},
        {"messages": conversation("screen"), "endings": []},
        {"messages": conversation("screen"), "endings": [[5]]},
        {"messages": [], "endings": ["row"]},
        {"prompt": [5, 6], "endings": ["row"]},
        {"prompt": [5, 6], "endings": [[]]},
        {"prompt": [5, True], "endings": [[7]]},
        {"prompt": [5] * 1000, "endings": [[7]]},
        {"endings": ["row"]},
    ],
)
def test_a_request_without_a_prompt_for_each_ending_is_refused(run, body):
    with pytest.raises(APIError):
        run(**body)
