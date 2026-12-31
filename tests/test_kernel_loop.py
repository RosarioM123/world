"""End-to-end kernel loop: recall, red gate, escalation, checkpoint."""

from __future__ import annotations

import json

import pytest

from world.contracts import LockedSpec, TestContract
from world.core import World
from world.kernel import (
    FREE_TIERS,
    Kernel,
    KernelTask,
    build_prompt,
    free_executors_from_env,
)
from world.memory import MemoryStore
from world.routing import TaskProfile


def _spec() -> LockedSpec:
    return LockedSpec(
        spec_id="slugify",
        title="Write slugify(text)",
        requirements=("lowercase", "spaces become hyphens"),
        acceptance_tests=(
            TestContract("basic", "slugify('Hello World') == 'hello-world'"),
            TestContract("empty", "slugify('') == ''"),
        ),
    ).lock()


def _check(output: str | None) -> dict[str, bool]:
    if output is None:
        return {"basic": False, "empty": False}
    return {
        "basic": "hello-world" in output,
        "empty": "empty-ok" in output,
    }


def _task() -> KernelTask:
    return KernelTask(
        spec=_spec(),
        check=_check,
        profile=TaskProfile(min_capability=50),
        recall_query="how do we format titles for URLs",
    )


def test_free_tiers_cost_zero():
    assert all(t.cost_per_1k_input == 0 for t in FREE_TIERS)
    assert all(t.cost_per_1k_output == 0 for t in FREE_TIERS)


def test_kernel_escalates_until_contract_passes(tmp_path):
    memory = MemoryStore(tmp_path / "memory.db")
    memory.remember(
        "project", "url_style", "hyphenated",
        "URL slugs in this project are lowercase and hyphenated.",
    )
    calls: list[str] = []

    def cheap(task, tier, recalled, prior):
        calls.append(tier.name)
        return "hello-world"  # misses the empty case

    def mid(task, tier, recalled, prior):
        calls.append(tier.name)
        assert prior and prior[0].tier == "free-small"
        assert recalled, "memory should be recalled into the loop"
        return "hello-world empty-ok"

    world = World("kernel-test", dir=tmp_path)
    kernel = Kernel(
        memory=memory,
        world=world,
        executors={"free-small": cheap, "free-mid": mid},
    )
    run = kernel.run(_task())

    assert run.accepted
    assert run.tiers_tried == ("free-small", "free-mid")
    assert calls == ["free-small", "free-mid"]
    assert run.checkpoint is not None
    # Work-state survives a fresh handle (simulated restart).
    reopened = World("kernel-test", dir=tmp_path)
    state = reopened.state(checkpoint=run.checkpoint)
    assert state["last_kernel_run"]["accepted"] is True
    assert state["last_kernel_run"]["spec_hash"] == run.spec_hash
    # Outcome written back to bitemporal memory.
    fact = memory.current("kernel:slugify", "last_run")
    assert fact is not None and fact.object == "accepted"
    assert memory.verify_ledger()


def test_kernel_red_gate_blocks_already_passing_spec(tmp_path):
    memory = MemoryStore(tmp_path / "memory.db")
    kernel = Kernel(
        memory=memory,
        executors={"free-small": lambda *a: "hello-world empty-ok"},
    )
    task = KernelTask(
        spec=_spec(),
        check=lambda output: {"basic": True, "empty": True},
    )
    run = kernel.run(task)
    assert not run.accepted
    assert run.attempts == ()
    assert any("already passes" in r for r in run.red_reasons)


def test_kernel_all_tiers_fail_is_recorded_not_hidden(tmp_path):
    memory = MemoryStore(tmp_path / "memory.db")
    world = World("kernel-fail", dir=tmp_path)
    kernel = Kernel(
        memory=memory,
        world=world,
        executors={
            "free-small": lambda *a: "nope",
            "free-mid": lambda *a: "still nope",
            "free-frontier": lambda *a: "nope again",
        },
    )
    run = kernel.run(_task())
    assert not run.accepted
    assert run.tiers_tried == ("free-small", "free-mid", "free-frontier")
    fact = memory.current("kernel:slugify", "last_run")
    assert fact is not None and fact.object == "rejected"


def test_kernel_without_executors_says_so(tmp_path):
    kernel = Kernel(memory=MemoryStore(tmp_path / "m.db"), executors={})
    with pytest.raises(RuntimeError, match="no executor configured"):
        kernel.run(_task())


def test_build_prompt_carries_spec_memory_and_failures():
    from world.kernel import Attempt
    from world.memory import Fact, RecallHit

    fact = Fact(1, "p", "style", "hyphenated", "slugs are hyphenated",
                0.0, None, 0.0, None, None)
    hit = RecallHit(fact=fact, score=0.1, fts_rank=1, vector_rank=1)
    prior = Attempt("free-small", "bad", {"basic": False}, False,
                    ("still fails",), 1.0)
    prompt = build_prompt(_task(), [hit], (prior,))
    assert "slugs are hyphenated" in prompt
    assert "failed tests: basic" in prompt
    assert _spec().content_hash in prompt


def test_free_executors_from_env_variants():
    assert free_executors_from_env({}) == {}

    gemini = free_executors_from_env({"GEMINI_API_KEY": "test-key"})
    assert set(gemini) == {"free-small", "free-mid", "free-frontier"}

    ollama = free_executors_from_env({"WORLD_USE_OLLAMA": "1"})
    assert set(ollama) == {"free-small", "free-mid", "free-frontier"}

    custom = free_executors_from_env({
        "WORLD_FREE_BASE_URL": "http://localhost:9999/v1",
        "WORLD_MODEL_SMALL": "tiny",
    })
    assert set(custom) == {"free-small"}


def test_openai_compatible_executor_parses_response(monkeypatch):
    from world.kernel import OpenAICompatibleExecutor

    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, size=-1):
            return json.dumps(
                {"choices": [{"message": {"content": "done"}}]}
            ).encode()

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["body"] = json.loads(request.data.decode())
        return FakeResponse()

    monkeypatch.setattr(
        "world.kernel.urllib.request.build_opener",
        lambda *handlers: type(
            "Opener", (), {"open": staticmethod(fake_urlopen)}
        )(),
    )
    executor = OpenAICompatibleExecutor(
        base_url="http://localhost:11434/v1", model="llama3.2:3b"
    )
    out = executor(_task(), FREE_TIERS[0], [], ())
    assert out == "done"
    assert captured["url"].endswith("/v1/chat/completions")
    assert captured["body"]["model"] == "llama3.2:3b"
    assert captured["body"]["max_tokens"] == 500


def test_kernel_refuses_tampered_locked_spec(tmp_path):
    from world.contracts import LockedSpec

    locked = _spec()
    tampered = LockedSpec(
        spec_id=locked.spec_id,
        title=locked.title,
        requirements=("lowercase", "spaces become hyphens", "extra"),
        acceptance_tests=locked.acceptance_tests,
        content_hash=locked.content_hash,
    )
    kernel = Kernel(
        memory=MemoryStore(tmp_path / "m.db"),
        executors={"free-small": lambda *a: "hello-world empty-ok"},
    )
    task = KernelTask(spec=tampered, check=_check)
    with pytest.raises(ValueError, match="refusing to re-lock"):
        kernel.run(task)


def test_kernel_locks_unlocked_spec(tmp_path):
    from world.contracts import LockedSpec

    unlocked = LockedSpec(
        spec_id="slugify",
        title="Write slugify(text)",
        requirements=("lowercase",),
        acceptance_tests=_spec().acceptance_tests,
    )
    kernel = Kernel(
        memory=MemoryStore(tmp_path / "m.db"),
        executors={"free-small": lambda *a: "hello-world empty-ok"},
    )
    run = kernel.run(KernelTask(spec=unlocked, check=_check))
    assert run.accepted
    assert run.spec_hash == unlocked.lock().content_hash


def test_kernel_red_gate_run_carries_checkpoint(tmp_path):
    world = World("kernel-red", dir=tmp_path)
    kernel = Kernel(
        memory=MemoryStore(tmp_path / "m.db"),
        world=world,
        executors={"free-small": lambda *a: "hello-world empty-ok"},
    )
    task = KernelTask(
        spec=_spec(),
        check=lambda output: {"basic": True, "empty": True},
    )
    run = kernel.run(task)
    assert not run.accepted
    assert run.checkpoint is not None
    state = World("kernel-red", dir=tmp_path).state(checkpoint=run.checkpoint)
    assert state["last_kernel_run"]["accepted"] is False


def test_kernel_executor_error_escalates_instead_of_crashing(tmp_path):
    def rate_limited(task, tier, recalled, prior):
        raise RuntimeError("HTTP 429: free tier rate limit")

    kernel = Kernel(
        memory=MemoryStore(tmp_path / "m.db"),
        executors={
            "free-small": rate_limited,
            "free-mid": lambda *a: "hello-world empty-ok",
        },
    )
    run = kernel.run(_task())
    assert run.accepted
    assert run.tiers_tried == ("free-small", "free-mid")
    assert run.attempts[0].error is not None
    assert "429" in run.attempts[0].error
    assert run.to_state()["attempts"][0]["error"] == run.attempts[0].error


def test_kernel_all_executors_error_is_recorded(tmp_path):
    def down(task, tier, recalled, prior):
        raise ConnectionError("endpoint down")

    memory = MemoryStore(tmp_path / "m.db")
    kernel = Kernel(memory=memory, executors={"free-small": down})
    run = kernel.run(_task())
    assert not run.accepted
    assert run.final_output is None
    fact = memory.current("kernel:slugify", "last_run")
    assert fact is not None and fact.object == "rejected"


def test_kernel_retries_flaky_executor_before_escalating(tmp_path):
    calls = {"n": 0}
    sleeps: list[float] = []

    def flaky(task, tier, recalled, prior):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("HTTP 429")
        return "hello-world empty-ok"

    kernel = Kernel(
        memory=MemoryStore(tmp_path / "m.db"),
        executors={"free-small": flaky},
        executor_retries=2,
        retry_backoff_secs=0.25,
        sleep_fn=sleeps.append,
    )
    run = kernel.run(_task())
    assert run.accepted
    assert run.tiers_tried == ("free-small",)  # no escalation needed
    assert run.attempts[0].retries == 1
    assert sleeps == [0.25]


def test_kernel_retry_budget_exhausted_then_escalates(tmp_path):
    calls = {"n": 0}

    def always_down(task, tier, recalled, prior):
        calls["n"] += 1
        raise ConnectionError("down")

    kernel = Kernel(
        memory=MemoryStore(tmp_path / "m.db"),
        executors={
            "free-small": always_down,
            "free-mid": lambda *a: "hello-world empty-ok",
        },
        executor_retries=2,
        retry_backoff_secs=0.0,
        sleep_fn=lambda _s: None,
    )
    run = kernel.run(_task())
    assert run.accepted
    assert calls["n"] == 3  # initial + 2 retries, then escalate
    assert run.attempts[0].retries == 2
    with pytest.raises(ValueError):
        Kernel(memory=MemoryStore(tmp_path / "x.db"), executors={},
               executor_retries=-1)


def test_kernel_check_crash_fails_attempt_and_escalates(tmp_path):
    def check(output):
        if output is None:
            return {"basic": False, "empty": False}
        if "crash" in output:
            raise SyntaxError("builder output does not parse")
        return {"basic": "hello-world" in output,
                "empty": "empty-ok" in output}

    kernel = Kernel(
        memory=MemoryStore(tmp_path / "m.db"),
        executors={
            "free-small": lambda *a: "crash",
            "free-mid": lambda *a: "hello-world empty-ok",
        },
    )
    run = kernel.run(KernelTask(spec=_spec(), check=check))
    assert run.accepted
    assert "check raised SyntaxError" in run.attempts[0].reasons[0]


def test_kernel_red_check_crash_is_recorded_not_raised(tmp_path):
    def check(output):
        raise RuntimeError("harness broken")

    memory = MemoryStore(tmp_path / "m.db")
    kernel = Kernel(
        memory=memory,
        executors={"free-small": lambda *a: "hello-world empty-ok"},
    )
    run = kernel.run(KernelTask(spec=_spec(), check=check))
    assert not run.accepted
    assert run.attempts == ()
    assert "red-phase check raised RuntimeError" in run.red_reasons[0]


def test_openai_executor_validates_config():
    from world.kernel import OpenAICompatibleExecutor

    for kwargs in (
        {"base_url": "localhost:11434/v1", "model": "m"},
        {"base_url": "ftp://example.com/v1", "model": "m"},
        {"base_url": "http://localhost:11434/v1", "model": " "},
        {"base_url": "http://localhost:11434/v1", "model": "m",
         "timeout_secs": 0},
        {"base_url": "http://localhost:11434/v1", "model": "m",
         "temperature": 3.0},
    ):
        with pytest.raises(ValueError):
            OpenAICompatibleExecutor(**kwargs)


def test_openai_executor_wraps_connection_and_shape_errors(monkeypatch):
    import urllib.error

    from world.kernel import OpenAICompatibleExecutor

    executor = OpenAICompatibleExecutor(
        base_url="http://localhost:11434/v1", model="llama3.2:3b"
    )

    def refused(request, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(
        "world.kernel.urllib.request.build_opener",
        lambda *handlers: type(
            "Opener", (), {"open": staticmethod(refused)}
        )(),
    )
    with pytest.raises(RuntimeError, match="cannot reach"):
        executor(_task(), FREE_TIERS[0], [], ())

    class NullContent:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, size=-1):
            return json.dumps(
                {"choices": [{"message": {"content": None}}]}
            ).encode()

    monkeypatch.setattr(
        "world.kernel.urllib.request.build_opener",
        lambda *handlers: type(
            "Opener", (),
            {"open": staticmethod(
                lambda request, timeout=None: NullContent())},
        )(),
    )
    with pytest.raises(RuntimeError, match="no text content"):
        executor(_task(), FREE_TIERS[0], [], ())


def test_kernel_rejects_non_finite_backoff(tmp_path):
    for bad in (float("nan"), float("inf"), -1.0, True):
        with pytest.raises(ValueError, match="retry_backoff_secs"):
            Kernel(
                memory=MemoryStore(tmp_path / "m.db"),
                executors={},
                retry_backoff_secs=bad,
            )


def test_kernel_non_str_executor_output_escalates(tmp_path):
    memory = MemoryStore(tmp_path / "m.db")
    kernel = Kernel(
        memory=memory,
        executors={
            "free-small": lambda *a: None,
            "free-mid": lambda *a: "hello-world empty-ok",
        },
        executor_retries=0,
    )
    run = kernel.run(_task())
    assert run.accepted
    assert run.attempts[0].error and "NoneType" in run.attempts[0].error
    assert run.final_output == "hello-world empty-ok"


def test_kernel_check_returning_non_dict_is_recorded(tmp_path):
    memory = MemoryStore(tmp_path / "m.db")
    calls = {"n": 0}

    def flaky_check(output):
        calls["n"] += 1
        if output is None:
            return {"basic": False, "empty": False}
        if calls["n"] == 2:
            return None  # green-phase contract violation
        return {"basic": True, "empty": True}

    task = KernelTask(spec=_spec(), check=flaky_check)
    kernel = Kernel(
        memory=memory,
        executors={
            "free-small": lambda *a: "x",
            "free-mid": lambda *a: "y",
        },
        executor_retries=0,
    )
    run = kernel.run(task)
    assert run.accepted  # second tier still got its chance
    assert "check raised TypeError" in run.attempts[0].reasons[0]


def test_openai_executor_rejects_credentialed_base_url():
    from world.kernel import OpenAICompatibleExecutor

    for url in (
        "https://user:pass@example.com/v1",
        "https://example.com/v1?key=abc",
        "https://example.com/v1#frag",
    ):
        with pytest.raises(ValueError, match="base_url"):
            OpenAICompatibleExecutor(base_url=url, model="m")


def test_no_redirect_handler_refuses():
    import urllib.error

    from world.kernel import _NoRedirectHandler

    handler = _NoRedirectHandler()
    with pytest.raises(urllib.error.HTTPError, match="redirect refused"):
        handler.redirect_request(
            None, None, 302, "Found", {}, "https://evil.example/"
        )


def test_free_executors_env_misconfiguration_is_named():
    with pytest.raises(ValueError, match="no model is set"):
        free_executors_from_env(
            {"WORLD_FREE_BASE_URL": "http://localhost:9999/v1"}
        )
    # Blank model names are ignored, not a raw executor ValueError.
    assert free_executors_from_env(
        {"WORLD_MODEL_SMALL": "  "}
    ) == {}
    ollama = free_executors_from_env(
        {"OLLAMA_HOST": "http://localhost:11434/v1"}
    )
    assert ollama["free-small"].base_url == "http://localhost:11434/v1"  # type: ignore[attr-defined]
    assert free_executors_from_env({"WORLD_USE_OLLAMA": "true"})


def test_kernel_run_to_state_is_complete_and_detached(tmp_path):
    memory = MemoryStore(tmp_path / "m.db")
    kernel = Kernel(
        memory=memory,
        executors={"free-small": lambda *a: "hello-world empty-ok"},
    )
    run = kernel.run(_task())
    state = run.to_state()
    assert "checkpoint_seq" in state and "red_reasons" in state
    state["attempts"][0]["results"]["basic"] = False
    assert run.attempts[0].results["basic"] is True


def test_build_prompt_truncates_runaway_prior_output():
    from world.kernel import Attempt, build_prompt

    attempt = Attempt(
        tier="free-small", output="x" * 100_000,
        results={"basic": False}, accepted=False, reasons=(),
        latency_ms=1.0,
    )
    prompt = build_prompt(_task(), [], (attempt,))
    assert len(prompt) < 6000
    assert "[truncated]" in prompt


def test_kernel_rejects_typo_executor_keys(tmp_path):
    with pytest.raises(ValueError, match="free-smal"):
        Kernel(
            memory=MemoryStore(tmp_path / "m.db"),
            executors={"free-smal": lambda *a: "x"},
        )


def test_free_executor_env_keys_are_stripped():
    from world.kernel import OpenAICompatibleExecutor

    gemini = free_executors_from_env({"GEMINI_API_KEY": "  key123\n"})
    assert gemini["free-small"]._api_key == "key123"  # type: ignore[attr-defined]
    custom = free_executors_from_env({
        "WORLD_FREE_BASE_URL": "http://localhost:9999/v1",
        "WORLD_MODEL_SMALL": "tiny",
        "WORLD_FREE_API_KEY": "   ",
    })
    assert custom["free-small"]._api_key is None  # type: ignore[attr-defined]
    with pytest.raises(ValueError, match="api_key"):
        OpenAICompatibleExecutor(
            base_url="http://localhost:11434/v1", model="m",
            api_key="two words",
        )


@pytest.mark.parametrize("finish", ["length", "content_filter"])
def test_openai_executor_rejects_truncated_completion(monkeypatch, finish):
    from world.kernel import OpenAICompatibleExecutor

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, size=-1):
            return json.dumps({"choices": [{
                "message": {"content": "partial"},
                "finish_reason": finish,
            }]}).encode()

    monkeypatch.setattr(
        "world.kernel.urllib.request.build_opener",
        lambda *handlers: type(
            "Opener", (), {"open": staticmethod(
                lambda request, timeout=None: FakeResponse())}
        )(),
    )
    executor = OpenAICompatibleExecutor(
        base_url="http://localhost:11434/v1", model="m"
    )
    with pytest.raises(RuntimeError, match="stopped early"):
        executor(_task(), FREE_TIERS[0], [], ())
