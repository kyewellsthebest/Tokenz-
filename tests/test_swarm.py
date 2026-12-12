import asyncio
import copy
import json
import random
import re
import subprocess
import sys

import pytest

import codec
import swarm
from conftest import ROOT
from transports import Reply, Request, TransportError

LABELS = ["a", "b", "c"]


def config(**overrides):
    cfg = swarm.load_config()
    cfg["models"]["worker"] = "test-model"
    cfg["model_profiles"] = {"default": {"prefill": False}}
    for dotted, value in overrides.items():
        section, key = dotted.split("__")
        cfg[section][key] = value
    return cfg


def job(n, unique=None, **extra):
    unique = unique or n
    tasks = [(f"t{i}", f"item {i % unique}") for i in range(n)]
    return swarm.Job("Check things.", LABELS, tasks, **extra)


def truth(text):
    return int(text.rsplit(" ", 1)[1]) % 8


def items_of(request):
    return re.findall(r"^\d+: (.*)$", request.user, re.M)


def names_reply(masks):
    body = {str(i): [l for b, l in enumerate(LABELS) if m >> b & 1] for i, m in enumerate(masks)}
    return json.dumps(body, separators=(",", ":"))


def good(request):
    return Reply(names_reply([truth(t) for t in items_of(request)]), 100, 10)


class FakeTransport:
    """Scripted transport that records requests and peak concurrency."""

    def __init__(self, handler=good):
        self.handler = handler
        self.requests: list[Request] = []
        self.in_flight = 0
        self.peak = 0

    async def complete(self, request):
        self.requests.append(request)
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return self.handler(request)
        finally:
            self.in_flight -= 1


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def __call__(self):
        return self.now


def run(job_, cfg=None, transport=None, clock=None, seed=1):
    transport = transport or FakeTransport()
    clock = clock or Clock()
    engine = swarm.Swarm(cfg or config(), transport, sleep=clock.sleep,
                         rng=random.Random(seed), clock=clock)
    return asyncio.run(engine.run(job_)), transport, clock


# -- batching and request shape ------------------------------------------- #

def test_batches_of_ten_with_shared_static_prefix():
    result, transport, _ = run(job(25))
    assert [len(items_of(r)) for r in transport.requests] == [10, 10, 5]
    assert len({r.static for r in transport.requests}) == 1
    assert result.usage.calls == 3
    assert result.masks == {f"t{i}": i % 8 for i in range(25)}
    assert result.errors == {}


def test_request_is_single_turn_with_stop_and_hard_cap():
    _, transport, _ = run(job(10))
    request = transport.requests[0]
    assert request.model == "test-model"
    assert request.stop == ("}",) and request.prefill == "{"
    assert request.max_tokens == codec.answer_budget(10, LABELS)
    assert "Check things." in request.static and '{"0":["a"],"1":[]}' in request.static
    assert request.user.startswith("0: item 0\n1: item 1")


def test_int_encoding_uses_bracket_prefill_and_six_tokens_per_item():
    def ints(request):
        return Reply(json.dumps([truth(t) for t in items_of(request)])[:-1], 50, 5)
    result, transport, _ = run(job(10), config(output__encoding="int"), FakeTransport(ints))
    request = transport.requests[0]
    assert request.stop == ("]",) and request.prefill == "[" and request.max_tokens == 64
    assert "1=a, 2=b, 4=c" in request.static
    assert result.masks == {f"t{i}": i % 8 for i in range(10)}


def test_batch_closes_early_on_token_budget():
    tasks = [(f"t{i}", f"{'word ' * 200}item {i}") for i in range(6)]
    cfg = config(batching__max_batch_input_tokens=450)
    result, transport, _ = run(swarm.Job("x", LABELS, tasks), cfg)
    assert [len(items_of(r)) for r in transport.requests] == [2, 2, 2]
    assert len(result.masks) == 6


def test_oversize_task_is_rejected_not_truncated():
    tasks = [("big", "word " * 5000 + "item 1"), ("ok", "item 2")]
    result, transport, _ = run(swarm.Job("x", LABELS, tasks))
    assert "exceeds ceiling" in result.errors["big"]
    assert result.masks == {"ok": 2}
    assert all("word word" not in r.user for r in transport.requests)


# -- dedup fan-out ---------------------------------------------------------- #

def test_dedup_100_tasks_30_unique_makes_3_calls_and_answers_all_100():
    result, transport, _ = run(job(100, unique=30))
    assert result.tasks == 100 and result.unique == 30
    assert len(transport.requests) == 3
    assert sum(len(items_of(r)) for r in transport.requests) == 30
    assert result.masks == {f"t{i}": (i % 30) % 8 for i in range(100)}


def test_dedup_can_be_disabled():
    result, transport, _ = run(job(20, unique=5), {**config(), "dedup": False})
    assert result.unique == 20 and len(transport.requests) == 2


# -- malformed replies ------------------------------------------------------ #

def test_length_mismatch_is_bisected_until_it_fits():
    def flaky(request):
        masks = [truth(t) for t in items_of(request)]
        if len(masks) > 3:
            masks.append(0)  # one answer too many on any batch larger than 3
        return Reply(names_reply(masks), 100, 10)
    result, transport, _ = run(job(10), transport=FakeTransport(flaky))
    assert result.masks == {f"t{i}": i % 8 for i in range(10)}
    assert result.errors == {}
    assert result.usage.splits == 3              # 10 -> 5+5, each 5 -> 2+3
    assert [len(items_of(r)) for r in transport.requests].count(10) == 1
    assert any("expected items 0..9" in p for p in result.usage.problems)


def test_one_poisoned_item_fails_alone():
    def poisoned(request):
        texts = items_of(request)
        if "item 7" in texts:
            return Reply("I cannot help with that.", 100, 8)
        return Reply(names_reply([truth(t) for t in texts]), 100, 10)
    result, _, _ = run(job(10), transport=FakeTransport(poisoned))
    assert set(result.errors) == {"t7"}
    assert "not a JSON object" in result.errors["t7"]
    assert result.masks == {f"t{i}": i % 8 for i in range(10) if i != 7}


def test_truncated_reply_is_never_trusted():
    def truncating(request):
        texts = items_of(request)
        reply = names_reply([truth(t) for t in texts])
        return Reply(reply, 100, 64, truncated=len(texts) > 5)
    result, transport, _ = run(job(10), transport=FakeTransport(truncating))
    assert result.masks == {f"t{i}": i % 8 for i in range(10)}
    assert "output hit max_tokens" in result.usage.problems
    assert len(transport.requests) == 3


def test_truncated_single_item_becomes_an_error():
    result, _, _ = run(job(1), transport=FakeTransport(lambda r: Reply("", 10, 64, truncated=True)))
    assert result.errors == {"t0": "output hit max_tokens"}


def test_refusal_is_isolated_by_bisection():
    def refusing(request):
        texts = items_of(request)
        return Reply(names_reply([truth(t) for t in texts]), 10, 5, refused="item 2" in texts)
    result, _, _ = run(job(4), transport=FakeTransport(refusing))
    assert result.errors == {"t2": "model refused"}
    assert len(result.masks) == 3


def test_unknown_check_name_is_rejected():
    result, _, _ = run(job(1), transport=FakeTransport(lambda r: Reply('{"0":["zzz"]}', 10, 5)))
    assert "unknown check" in result.errors["t0"]


# -- retries, backoff, rate limits ------------------------------------------ #

def scripted(failures):
    """Raise each exception in ``failures`` once, then answer correctly."""
    queue = list(failures)

    def handler(request):
        if queue:
            raise queue.pop(0)
        return good(request)
    return handler


def test_429_and_5xx_are_retried_with_exponential_backoff():
    errors = [TransportError("rate", 429), TransportError("boom", 503),
              TransportError("net"), TransportError("overloaded", 529)]
    result, transport, clock = run(job(3), transport=FakeTransport(scripted(errors)))
    assert result.masks == {"t0": 0, "t1": 1, "t2": 2}
    assert result.usage.retries == 4 and len(transport.requests) == 5
    assert len(clock.sleeps) == 4
    for attempt, slept in enumerate(clock.sleeps):
        assert 0 <= slept <= 2 ** attempt  # full jitter under a doubling bound


def test_backoff_is_capped_and_jittered():
    engine = swarm.Swarm(config(concurrency__backoff_cap_seconds=5.0), FakeTransport(),
                         rng=random.Random(3))
    delays = [engine._backoff(attempt, None) for attempt in range(12)]
    assert max(delays) <= 5.0
    assert len(set(delays)) == len(delays)


def test_retry_after_header_is_a_floor():
    errors = [TransportError("rate", 429, retry_after=17.0)]
    _, _, clock = run(job(1), transport=FakeTransport(scripted(errors)))
    assert clock.sleeps[0] >= 17.0


def test_non_retryable_error_fails_the_batch_without_retry_or_bisect():
    def unauthorized(request):
        raise TransportError("HTTP 401: bad key", 401)
    result, transport, clock = run(job(4), transport=FakeTransport(unauthorized))
    assert len(transport.requests) == 1 and clock.sleeps == []
    assert set(result.errors) == {"t0", "t1", "t2", "t3"}
    assert "401" in result.errors["t0"] and result.masks == {}


def test_retries_are_bounded():
    def always(request):
        raise TransportError("rate", 429)
    cfg = config(concurrency__max_retries=3)
    result, transport, _ = run(job(2), cfg, FakeTransport(always))
    assert len(transport.requests) == 4
    assert result.usage.retries == 3 and len(result.errors) == 2


def test_partial_failure_one_batch_fails_others_succeed():
    def partial(request):
        if "item 15" in items_of(request):
            raise TransportError("HTTP 400: bad request", 400)
        return good(request)
    result, _, _ = run(job(30), transport=FakeTransport(partial))
    assert set(result.errors) == {f"t{i}" for i in range(10, 20)}
    assert result.masks == {f"t{i}": i % 8 for i in range(30) if not 10 <= i < 20}
    summary = result.summary()
    assert set(summary["errors"]) == set(result.errors)


def test_a_429_sets_a_cooldown_shared_by_all_workers():
    started: list[float] = []
    clock = Clock()
    state = {"limited": True}

    def handler(request):
        started.append(clock.now)
        if state["limited"]:
            state["limited"] = False
            raise TransportError("rate", 429, retry_after=30.0)
        return good(request)
    cfg = config(batching__batch_size=1, concurrency__max_in_flight=1)
    result, _, _ = run(job(4), cfg, FakeTransport(handler), clock)
    assert len(result.masks) == 4
    assert started[0] == 0.0
    assert all(t >= 30.0 for t in started[1:])  # nobody ran inside the cooldown


# -- concurrency ------------------------------------------------------------ #

@pytest.mark.parametrize("cap", [1, 5, 20])
def test_semaphore_cap_is_respected_and_reached(cap):
    cfg = config(batching__batch_size=1, concurrency__max_in_flight=cap)
    result, transport, _ = run(job(100), cfg)
    assert len(transport.requests) == 100
    assert transport.peak == cap
    assert len(result.masks) == 100


# -- caching ---------------------------------------------------------------- #

def test_static_prefix_is_identical_for_every_worker_and_put_first():
    job_ = job(30, context="shared codebase notes " * 10)
    _, transport, _ = run(job_)
    assert len({r.static for r in transport.requests}) == 1
    assert "shared codebase notes" in transport.requests[0].static
    assert "shared codebase notes" not in transport.requests[0].user


def test_cache_is_warmed_only_when_the_prefix_is_long_enough():
    cfg = config()
    cfg["model_profiles"]["default"]["cache_min_tokens"] = 150
    order: list[str] = []

    def handler(request):
        order.append("end")
        return good(request)

    class Ordered(FakeTransport):
        async def complete(self, request):
            order.append("start")
            return await super().complete(request)

    long_job = job(30, context="context sentence. " * 40)
    run(long_job, cfg, Ordered(handler))
    assert order[:2] == ["start", "end"]          # first batch ran alone
    assert order[2:4] == ["start", "start"]       # then the rest in parallel

    order.clear()
    run(job(30), cfg, Ordered(handler))           # short prefix: nothing to warm
    assert order[:3] == ["start", "start", "start"]


# -- interning -------------------------------------------------------------- #

def test_repeated_paths_are_aliased_with_a_legend():
    path = "/srv/monorepo/services/payments-gateway/config/production/settings.yaml"
    tasks = [(f"t{i}", f"open {path} item {i}") for i in range(5)]
    _, transport, _ = run(swarm.Job("x", LABELS, tasks), config(interning__enabled=True))
    user = transport.requests[0].user
    assert user.startswith(f"Aliases:\n@0={path}\nItems:\n0: open @0 item 0")
    assert user.count(path) == 1

    _, transport, _ = run(swarm.Job("x", LABELS, tasks), config(interning__enabled=False))
    assert transport.requests[0].user.count(path) == 5


def test_interning_is_opt_in_in_the_shipped_config():
    assert swarm.load_config()["interning"]["enabled"] is False


# -- synthesis -------------------------------------------------------------- #

def test_synthesis_goes_to_the_orchestrator_model_once():
    def handler(request):
        if request.model == "big-model":
            return Reply("Two tasks have check a.", 200, 30)
        return good(request)
    cfg = config()
    cfg["models"]["orchestrator"] = "big-model"
    result, transport, _ = run(job(12, synthesize=True), cfg, FakeTransport(handler))
    big = [r for r in transport.requests if r.model == "big-model"]
    assert len(big) == 1 and big[0].stop == () and big[0].prefill == ""
    assert '"true":{' in big[0].user
    assert result.synthesis == "Two tasks have check a."
    assert result.synthesis_usage.calls == 1 and result.usage.calls == 2


def test_no_synthesis_unless_requested():
    _, transport, _ = run(job(3))
    assert {r.model for r in transport.requests} == {"test-model"}


# -- results ---------------------------------------------------------------- #

def test_summary_lists_task_ids_per_true_check():
    result, _, _ = run(job(4))
    summary = result.summary()
    assert summary["true"] == {"a": ["t1", "t3"], "b": ["t2", "t3"], "c": []}
    assert summary["usage"]["calls"] == 1 and "errors" not in summary
    assert result.flags()["t3"] == {"a": True, "b": True, "c": False}


# -- job and config validation ---------------------------------------------- #

@pytest.mark.parametrize("data,reason", [
    ([], "JSON object"),
    ({"labels": ["a"], "tasks": [{"input": "x"}]}, "instruction"),
    ({"instruction": "x", "labels": [], "tasks": [{"input": "x"}]}, "labels"),
    ({"instruction": "x", "labels": [str(i) for i in range(9)], "tasks": [{"input": "x"}]}, "labels"),
    ({"instruction": "x", "labels": ["a", "a"], "tasks": [{"input": "x"}]}, "labels"),
    ({"instruction": "x", "labels": ["a"], "tasks": []}, "tasks"),
    ({"instruction": "x", "labels": ["a"], "tasks": [{"id": 1}]}, "input"),
    ({"instruction": "x", "labels": ["a"], "tasks": [{"id": 1, "input": "x"}, {"id": 1, "input": "y"}]},
     "duplicate"),
])
def test_parse_job_rejects_bad_input(data, reason):
    with pytest.raises(swarm.JobError, match=reason):
        swarm.parse_job(data)


def test_parse_job_defaults_ids_to_positions():
    parsed = swarm.parse_job({"instruction": " x ", "labels": ["a"],
                              "tasks": [{"input": "p"}, {"id": "q", "input": "r"}]})
    assert parsed.tasks == [("0", "p"), ("q", "r")] and parsed.instruction == "x"


def test_shipped_config_is_complete():
    cfg = swarm.load_config()
    assert cfg["provider"] in ("anthropic", "openai_compatible")
    assert cfg["concurrency"]["max_in_flight"] == 20
    assert cfg["batching"]["batch_size"] == 10
    assert cfg["output"]["encoding"] == "names"
    assert cfg["models"]["worker"] == "claude-haiku-5-5"
    assert swarm.model_profile(cfg, "claude-haiku-5-5")["prefill"] is False
    assert swarm.model_profile(cfg, "claude-haiku-4-5-20251001")["cache_min_tokens"] == 4096
    assert not any(profile.get("prefill") for profile in cfg["model_profiles"].values())
    assert swarm.model_profile(cfg, "some-unknown-model") == {"prefill": False}


def test_make_transport_rejects_unknown_provider():
    with pytest.raises(swarm.JobError, match="unknown provider"):
        swarm.make_transport({"provider": "carrier-pigeon"})


# -- CLI -------------------------------------------------------------------- #

def test_cli_runs_a_tasks_file(tmp_path, monkeypatch, capsys):
    tasks = tmp_path / "tasks.json"
    tasks.write_text(json.dumps({
        "instruction": "Check things.", "labels": LABELS,
        "tasks": [{"id": f"t{i}", "input": f"item {i}"} for i in range(4)]}))
    monkeypatch.setattr(swarm, "make_transport", lambda cfg: FakeTransport())
    out = tmp_path / "out.json"
    assert swarm.main([str(tasks), "--out", str(out)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["true"]["a"] == ["t1", "t3"] and printed["tasks"] == 4
    assert json.loads(out.read_text())["flags"]["t2"] == {"a": False, "b": True, "c": False}


def test_cli_reports_bad_job_file(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert swarm.main([str(bad)]) == 2
    assert "error:" in capsys.readouterr().err


def test_demo_runs_offline_without_key_or_network():
    env = {"PATH": "/usr/bin:/bin", "HTTPS_PROXY": "http://127.0.0.1:9", "HOME": "/nonexistent"}
    done = subprocess.run([sys.executable, str(ROOT / "swarm.py"), "--demo"],
                          capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0, done.stderr
    report = done.stdout
    assert "TOKEN SAVINGS REPORT - OFFLINE SIMULATION (no API call was made)" in report
    assert "ESTIMATES" in report and "Baseline" in report
    assert "100/100 task ids received the right mask" in report
    naive_total = int(re.search(r"^  naive\s+\d+\s+\d+\s+\d+\s+(\d+)", report, re.M).group(1))
    floor_total = int(re.search(r"^  token-floor \(shipped config\)\s+\d+\s+\d+\s+\d+\s+(\d+)", report, re.M).group(1))
    claimed = float(re.search(r"shipped config:\s+([\d.]+)%", report).group(1))
    assert claimed == pytest.approx(100 * (naive_total - floor_total) / naive_total, abs=0.06)


def test_demo_numbers_are_computed_from_the_workload():
    import demo
    small, _ = demo.build_job(tasks=40, unique=40)
    result = asyncio.run(swarm.Swarm(config(), demo.SimulatedTransport(demo.floor_model)).run(small))
    assert result.unique == 40 and result.usage.calls == 4
    naive = asyncio.run(demo.run_naive(small, "m"))
    assert naive.calls == 40
    assert result.usage.total_tokens < naive.total_tokens
