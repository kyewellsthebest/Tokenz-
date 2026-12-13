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


def run(job_, cfg=None, transport=None, clock=None, seed=1, ledger=None, log=None):
    transport = transport or FakeTransport()
    clock = clock or Clock()
    engine = swarm.Swarm(cfg or config(), transport, sleep=clock.sleep,
                         rng=random.Random(seed), clock=clock, log=log or (lambda message: None))
    return asyncio.run(engine.run(job_, ledger)), transport, clock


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


def test_int_encoding_uses_bracket_stop_and_worst_case_cap():
    def ints(request):
        return Reply(json.dumps([truth(t) for t in items_of(request)])[:-1], 50, 5)
    result, transport, _ = run(job(10), config(output__encoding="int"), FakeTransport(ints))
    request = transport.requests[0]
    assert request.stop == ("]",) and request.prefill == "["
    assert request.max_tokens == codec.answer_budget(10, LABELS, "int", 1.5)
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


def test_short_prefix_is_reported_and_never_padded():
    cfg = config()
    cfg["model_profiles"]["default"]["cache_min_tokens"] = 512
    notes: list[str] = []
    _, transport, _ = run(job(12), cfg, log=notes.append)
    assert len(notes) == 1 and "below the 512-token minimum" in notes[0]
    assert codec.estimate_tokens(transport.requests[0].static) < 100      # not padded

    notes.clear()
    run(job(12, context="context sentence. " * 200), cfg, log=notes.append)
    assert notes == []                                                    # long enough: silent


def test_batch_size_can_go_down_to_one():
    result, transport, _ = run(job(4), config(batching__batch_size=1))
    assert [items_of(r) for r in transport.requests] == [[f"item {i}"] for i in range(4)]
    assert len(result.masks) == 4


def test_a_failure_is_copied_to_every_task_that_shares_the_input():
    def poisoned(request):
        if "item 2" in items_of(request):
            return Reply("no", 50, 5, refused=True)
        return good(request)
    result, _, _ = run(job(9, unique=3), transport=FakeTransport(poisoned))
    assert result.errors == {"t2": "model refused", "t5": "model refused", "t8": "model refused"}
    assert len(result.masks) == 6


@pytest.mark.parametrize("status,retried", [
    (408, True), (409, True), (429, True), (500, True), (503, True), (529, True), (None, True),
    (400, False), (401, False), (403, False), (404, False),
])
def test_which_statuses_are_retried(status, retried):
    calls = []

    def flaky(request):
        calls.append(1)
        if len(calls) == 1:
            raise TransportError("boom", status)
        return good(request)
    result, _, _ = run(job(3), transport=FakeTransport(flaky))
    assert len(calls) == (2 if retried else 1)
    assert bool(result.errors) is not retried


# -- dry run ---------------------------------------------------------------- #

class NoCalls:
    async def complete(self, request):
        raise AssertionError("a dry run must not call the model")


def test_dry_run_reports_the_plan_and_makes_no_call():
    cfg = config()
    report = swarm.Swarm(cfg, NoCalls()).estimate(job(100, unique=30))
    assert report["dry_run"] is True
    assert (report["tasks"], report["unique"], report["batches"]) == (100, 30, 3)
    static = swarm.static_prefix(job(1), cfg)
    assert report["estimated_in"] > 3 * codec.estimate_tokens(static)
    assert report["estimated_out_max"] == 3 * codec.answer_budget(10, LABELS, "names", 1.5)
    assert report["rejected"] == 0 and report["resumed"] == 0


def test_dry_run_estimate_matches_what_a_real_run_sends():
    cfg = config()
    report = swarm.Swarm(cfg, None).estimate(job(25))
    _, transport, _ = run(job(25), cfg)
    sent = sum(codec.estimate_tokens(r.static) + codec.estimate_tokens(r.user)
               for r in transport.requests)
    assert report["estimated_in"] == sent and report["batches"] == len(transport.requests)


def test_cli_dry_run_needs_no_key_and_no_transport(tmp_path, monkeypatch, capsys):
    tasks = tmp_path / "tasks.json"
    tasks.write_text(json.dumps({
        "instruction": "Check things.", "labels": LABELS,
        "tasks": [{"id": f"t{i}", "input": f"item {i % 6}"} for i in range(14)]}))

    def forbidden(cfg):
        raise AssertionError("a dry run must not build a transport")
    monkeypatch.setattr(swarm, "make_transport", forbidden)
    assert swarm.main([str(tasks), "--dry-run"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["tasks"] == 14 and printed["unique"] == 6 and printed["batches"] == 1
    assert printed["estimated_in"] > 0 and printed["estimated_out_max"] > 0
    assert "prompt caching" in printed["cache"]


# -- resume ----------------------------------------------------------------- #

def test_resume_skips_finished_batches_after_an_interruption(tmp_path):
    cfg = config(concurrency__max_in_flight=1)        # one batch at a time, in order
    the_job = job(60, unique=30)
    path = tmp_path / "done.jsonl"

    class Interrupted(FakeTransport):
        async def complete(self, request):
            if len(self.requests) == 2:               # the third batch never returns
                raise KeyboardInterrupt
            return await super().complete(request)

    first = Interrupted()
    with pytest.raises(KeyboardInterrupt):
        run(the_job, cfg, first, ledger=swarm.Ledger(path, the_job, cfg))
    finished = [item for request in first.requests for item in items_of(request)]
    assert len(finished) == 20 and len(path.read_text().splitlines()) == 20

    def only_new(request):
        assert not set(items_of(request)) & set(finished), "a finished batch was re-sent"
        return good(request)

    result, second, _ = run(the_job, cfg, FakeTransport(only_new),
                            ledger=swarm.Ledger(path, the_job, cfg))
    assert len(second.requests) == 1 and len(items_of(second.requests[0])) == 10
    assert result.masks == {f"t{i}": (i % 30) % 8 for i in range(60)} and not result.errors
    assert result.resumed == 20 and result.usage.calls == 1
    assert len(path.read_text().splitlines()) == 30

    third = run(the_job, cfg, NoCalls(), ledger=swarm.Ledger(path, the_job, cfg))[0]
    assert third.masks == result.masks and third.usage.calls == 0      # nothing costs twice


def test_resume_does_not_record_failures(tmp_path):
    cfg = config()
    the_job = job(10)
    path = tmp_path / "done.jsonl"

    def poisoned(request):
        items = items_of(request)
        if "item 7" in items:
            return Reply("I cannot help with that.", 50, 5, refused=True)
        return good(request)

    result, _, _ = run(the_job, cfg, FakeTransport(poisoned), ledger=swarm.Ledger(path, the_job, cfg))
    assert list(result.errors) == ["t7"]
    keys = {json.loads(line)["key"] for line in path.read_text().splitlines()}
    assert len(keys) == 9 and codec.payload_hash("item 7") not in keys

    retried, transport, _ = run(the_job, cfg, ledger=swarm.Ledger(path, the_job, cfg))
    assert [items_of(r) for r in transport.requests] == [["item 7"]]    # only the failure is retried
    assert not retried.errors and len(retried.masks) == 10


def test_resume_file_is_scoped_to_the_job_and_survives_a_torn_line(tmp_path):
    cfg = config()
    path = tmp_path / "done.jsonl"
    run(job(5), cfg, ledger=swarm.Ledger(path, job(5), cfg))
    with open(path, "a", encoding="utf-8") as handle:
        handle.write('{"job":"deadbeef","key":"x","ma')               # cut short mid-write

    other = swarm.Job("A different instruction.", LABELS, job(5).tasks)
    _, transport, _ = run(other, cfg, ledger=swarm.Ledger(path, other, cfg))
    assert len(transport.requests) == 1                               # other job: nothing reused
    same = run(job(5), cfg, NoCalls(), ledger=swarm.Ledger(path, job(5), cfg))[0]
    assert same.resumed == 5 and len(same.masks) == 5


def test_cli_resume_flag(tmp_path, monkeypatch, capsys):
    tasks = tmp_path / "tasks.json"
    tasks.write_text(json.dumps({
        "instruction": "Check things.", "labels": LABELS,
        "tasks": [{"id": f"t{i}", "input": f"item {i}"} for i in range(4)]}))
    done = tmp_path / "done.jsonl"
    monkeypatch.setattr(swarm, "make_transport", lambda cfg: FakeTransport())
    assert swarm.main([str(tasks), "--resume", str(done)]) == 0
    first = json.loads(capsys.readouterr().out)
    monkeypatch.setattr(swarm, "make_transport", lambda cfg: NoCalls())
    assert swarm.main([str(tasks), "--resume", str(done)]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["true"] == first["true"] and second["resumed"] == 4
    assert second["usage"]["calls"] == 0 and first["errors"] == {}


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
    assert summary["usage"]["calls"] == 1 and summary["errors"] == {}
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
    claimed = float(re.search(r"this workload \(70% duplicates\):\s+([\d.]+)%", report).group(1))
    assert claimed == pytest.approx(100 * (naive_total - floor_total) / naive_total, abs=0.06)
    assert done.stderr == ""
    for needed in ("0% duplicates (dedup off)", "not of the tool", "simulated model is always",
                   "NOT a\n  multi-turn tool-using subagent", "dedup off", "interning", "int-bitmask",
                   "Prompt caching: static prefix", "Thinking: the shipped profile", "Batch size: 20 items", "Estimated cost at config.yaml prices"):
        assert needed in report, needed


def test_demo_numbers_are_computed_from_the_workload():
    import demo
    small, _ = demo.build_job(tasks=40, unique=40)
    result = asyncio.run(swarm.Swarm(config(), demo.SimulatedTransport(demo.floor_model)).run(small))
    assert result.unique == 40 and result.usage.calls == 4
    naive = asyncio.run(demo.run_naive(small, "m"))
    assert naive.calls == 40
    assert result.usage.total_tokens < naive.total_tokens


# -- examples (in-context learning) ----------------------------------------- #

def test_examples_are_rendered_once_in_the_static_prefix():
    cfg = config()
    with_examples = swarm.Job("Check things.", LABELS, job(25).tasks,
                              examples=(("item 5", 5), ("item 0", 0)))
    _, transport, _ = run(with_examples, cfg)
    statics = {r.static for r in transport.requests}
    assert len(statics) == 1 and len(transport.requests) == 3
    static = statics.pop()
    assert static.endswith('Example message:\n0: item 5\n1: item 0\nExample reply:\n{"0":["a","c"],"1":[]}')
    assert all("Example" not in r.user for r in transport.requests)
    lettered = swarm.static_prefix(with_examples, config(output__encoding="letters"))
    assert lettered.endswith('Example reply:\n{"0":"ac","1":""}')


def test_parse_job_validates_examples():
    base = {"instruction": "x", "labels": ["a", "b"], "tasks": [{"id": "1", "input": "i"}]}
    parsed = swarm.parse_job({**base, "examples": [{"input": "e", "true": ["b"]}, {"input": "f", "true": []}]})
    assert parsed.examples == (("e", 2), ("f", 0))
    for bad in ([{"input": "e", "true": ["zzz"]}], [{"input": "e"}], [{"true": []}], "nope", ["x"]):
        with pytest.raises(swarm.JobError, match="examples"):
            swarm.parse_job({**base, "examples": bad})


def test_examples_are_part_of_the_result_cache_identity(tmp_path):
    cfg = config()
    plain = job(3)
    shown = swarm.Job(plain.instruction, LABELS, plain.tasks, examples=(("item 9", 1),))
    assert swarm.Ledger(tmp_path / "f", plain, cfg).job != swarm.Ledger(tmp_path / "f", shown, cfg).job


# -- checklist encoding and profile margin ---------------------------------- #

def test_checklist_requests_have_no_stop_sequence():
    def checklist(request):
        masks = [truth(t) for t in items_of(request)]
        return Reply(codec.render_reply(masks, LABELS, "checklist"), 100, 40)
    result, transport, _ = run(job(12), config(output__encoding="checklist"), FakeTransport(checklist))
    assert all(r.stop == () for r in transport.requests)
    assert result.masks == {f"t{i}": i % 8 for i in range(12)}


def test_a_thinking_profile_can_widen_the_output_cap():
    cfg = config()
    plain = swarm.Swarm(cfg, None).request("S", ["a", "b"], "test-model", LABELS).max_tokens
    cfg["model_profiles"]["default"]["max_tokens_margin"] = 8
    wide = swarm.Swarm(cfg, None).request("S", ["a", "b"], "test-model", LABELS).max_tokens
    assert plain == codec.answer_budget(2, LABELS, "names", 1.5)
    assert wide == codec.answer_budget(2, LABELS, "names", 8)


# -- cascade ---------------------------------------------------------------- #

def cascade(**settings):
    cfg = config()
    cfg["models"]["orchestrator"] = "big-model"
    cfg["cascade"] = {"enabled": True, "signals": ["self_flag"], "mode": "direct",
                      "model": "worker", "votes": 1, "max_share": 1.0, "max_tokens": 300, **settings}
    return cfg


def sloppy(wrong=("item 3", "item 7"), flag=True):
    """A worker that gets ``wrong`` items wrong inside a batch but right alone."""
    def handler(request):
        items = items_of(request) or [request.user]
        if "ANSWER:" in request.static:                       # reason mode, one item
            names = [l for b, l in enumerate(LABELS) if truth(items[0]) >> b & 1]
            return Reply("line one\nline two\nANSWER: " + json.dumps(names), 80, 30)
        masks = [truth(t) ^ (1 if t in wrong and len(items) > 1 else 0) for t in items]
        body = json.loads(names_reply(masks))
        if '"?"' in request.static:
            body["?"] = [i for i, t in enumerate(items) if t in wrong] if flag else []
        return Reply(json.dumps(body, separators=(",", ":")), 100, 10)
    return handler


def test_cascade_is_off_by_default_and_adds_nothing():
    result, transport, _ = run(job(10))
    assert swarm.cascade_settings(swarm.load_config())["signals"] == []
    assert '"?"' not in transport.requests[0].static
    assert result.flagged == {} and "cascade" not in result.summary()


def test_self_flagged_items_are_escalated_and_fixed():
    result, transport, _ = run(job(10), cascade(), FakeTransport(sloppy()))
    assert result.masks == {f"t{i}": i % 8 for i in range(10)}            # both errors repaired
    assert result.flagged == {"self_flag": ["t3", "t7"]} and result.escalated == ["t3", "t7"]
    assert result.first_pass["t3"] == 3 ^ 1 and result.first_pass["t0"] == 0
    singles = [r for r in transport.requests if len(items_of(r)) == 1]
    assert sorted(items_of(r)[0] for r in singles) == ["item 3", "item 7"]
    assert all('"?"' not in r.static for r in singles)                    # escalation asks plainly
    assert (result.usage.calls, result.cascade_usage.calls) == (1, 2)     # reported separately
    assert result.summary()["cascade"] == {"flagged": 2, "escalated": 2, "changed": 2,
                                           "calls": 2, "in": 200, "out": 20}
    assert result.summary()["usage"]["calls"] == 1


def test_unflagged_errors_are_missed_by_the_self_flag_signal():
    result, _, _ = run(job(10), cascade(), FakeTransport(sloppy(flag=False)))
    assert result.escalated == [] and result.masks["t3"] == 3 ^ 1


def test_disagree_signal_runs_a_second_pass_in_reverse_order():
    seen = []

    def handler(request):
        items = items_of(request)
        seen.append(items)
        masks = [truth(t) ^ (1 if t == "item 3" and len(seen) == 1 else 0) for t in items]
        return Reply(names_reply(masks), 100, 10)
    result, _, _ = run(job(10), cascade(signals=["disagree"]), FakeTransport(handler))
    assert seen[0] == [f"item {i}" for i in range(10)]
    assert seen[1] == [f"item {i}" for i in range(9, -1, -1)]             # different batch-mates
    assert seen[2] == ["item 3"]                                          # only the disagreement
    assert result.flagged == {"disagree": ["t3"]} and result.masks["t3"] == 3
    assert result.cascade_usage.calls == 2 and result.usage.calls == 1


def test_split_signal_flags_items_that_came_out_of_a_split():
    calls = []

    def handler(request):
        items = items_of(request)
        calls.append(len(items))
        if len(items) == 10:
            return Reply(names_reply([0] * 9), 100, 10)                   # wrong length once
        return Reply(names_reply([truth(t) for t in items]), 100, 10)
    result, _, _ = run(job(20), cascade(signals=["split"], max_share=0.25), FakeTransport(handler))
    assert len(result.flagged["split"]) == 20                             # both batches were split
    assert len(result.escalated) == 5                                     # 25% of 20: the hard cap
    assert result.masks == {f"t{i}": i % 8 for i in range(20)}


def test_cascade_budget_cap_limits_escalations():
    wrong = tuple(f"item {i}" for i in range(8))
    result, _, _ = run(job(8), cascade(max_share=0.25), FakeTransport(sloppy(wrong)))
    assert len(result.flagged["self_flag"]) == 8 and len(result.escalated) == 2
    assert result.cascade_usage.calls == 2
    assert sum(result.masks[f"t{i}"] == i % 8 for i in range(8)) == 2      # the rest stay wrong
    none, _, _ = run(job(8), cascade(max_share=0), FakeTransport(sloppy(wrong)))
    assert none.escalated == [] and none.cascade_usage.calls == 0


def test_reason_mode_asks_one_item_with_room_to_reason_and_discards_the_reasoning():
    result, transport, _ = run(job(10), cascade(mode="reason", model="orchestrator"),
                               FakeTransport(sloppy()))
    reasoned = [r for r in transport.requests if "ANSWER:" in r.static]
    assert len(reasoned) == 2 and {r.user for r in reasoned} == {"item 3", "item 7"}
    assert all(r.model == "big-model" and r.max_tokens == 300 and r.stop == () for r in reasoned)
    assert "three short lines" in reasoned[0].static and "Check things." in reasoned[0].static
    assert result.masks["t3"] == 3 and result.masks["t7"] == 7


def test_votes_take_the_majority_and_a_tie_keeps_the_first_answer():
    def voter(replies):
        count = iter(range(100))

        def handler(request):
            items = items_of(request)
            if len(items) > 1:
                body = json.loads(names_reply([0] * len(items)))
                body["?"] = [0]
                return Reply(json.dumps(body), 100, 10)
            return Reply(names_reply([replies[next(count)]]), 50, 5)
        return handler
    three, _, _ = run(job(4), cascade(votes=3), FakeTransport(voter([1, 3, 2])))
    assert three.masks["t0"] == 3                       # a: 2 of 3, b: 2 of 3
    assert three.cascade_usage.calls == 3
    two, _, _ = run(job(4), cascade(votes=2), FakeTransport(voter([1, 0])))
    assert two.masks["t0"] == 0                         # 1-1 tie on a: first pass said 0


def test_failed_escalation_keeps_the_first_answer():
    def handler(request):
        items = items_of(request)
        if len(items) == 1:
            raise TransportError("bad request", 400)
        body = json.loads(names_reply([truth(t) for t in items]))
        body["?"] = [2]
        return Reply(json.dumps(body), 100, 10)
    result, _, _ = run(job(5), cascade(), FakeTransport(handler))
    assert result.masks == {f"t{i}": i for i in range(5)} and not result.errors


def test_cascade_settings_are_validated():
    for bad in ({"signals": ["hunch"]}, {"mode": "ponder"}, {"model": "intern"}):
        with pytest.raises(swarm.JobError, match="cascade"):
            swarm.cascade_settings(cascade(**bad))
    assert swarm.cascade_settings(cascade(signals="split"))["signals"] == ["split"]


def test_cascade_records_final_answers_in_the_result_cache(tmp_path):
    cfg = cascade()
    the_job = job(10)
    path = tmp_path / "done.jsonl"
    run(the_job, cfg, FakeTransport(sloppy()), ledger=swarm.Ledger(path, the_job, cfg))
    stored = {json.loads(line)["key"]: json.loads(line)["mask"] for line in path.read_text().splitlines()}
    assert stored[codec.payload_hash("item 3")] == 3    # the escalated answer, not the first pass
    again = run(the_job, cfg, NoCalls(), ledger=swarm.Ledger(path, the_job, cfg))[0]
    assert again.masks == {f"t{i}": i % 8 for i in range(10)} and again.usage.calls == 0


def test_dry_run_reports_the_cascade_ceiling():
    report = swarm.Swarm(cascade(signals=["disagree"], votes=3, max_share=0.5), None).estimate(job(20))
    assert report["cascade_second_pass_batches"] == 2
    assert report["cascade_max_escalation_calls"] == 30
    assert swarm.Swarm(config(), None).estimate(job(20))["cascade_max_escalation_calls"] == 0


def test_results_file_in_config_works_like_resume(tmp_path, monkeypatch, capsys):
    tasks = tmp_path / "tasks.json"
    tasks.write_text(json.dumps({
        "instruction": "Check things.", "labels": LABELS,
        "tasks": [{"id": f"t{i}", "input": f"item {i}"} for i in range(4)]}))
    cfg = config()
    cfg["cache"]["results_file"] = str(tmp_path / "cache.jsonl")
    monkeypatch.setattr(swarm, "load_config", lambda path: cfg)
    monkeypatch.setattr(swarm, "make_transport", lambda c: FakeTransport())
    assert swarm.main([str(tasks)]) == 0
    monkeypatch.setattr(swarm, "make_transport", lambda c: NoCalls())
    assert swarm.main([str(tasks)]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["resumed"] == 4


def test_a_model_profile_can_set_its_own_batch_size():
    cfg = config()
    cfg["model_profiles"]["default"]["batch_size"] = 4
    _, transport, _ = run(job(12), cfg)
    assert [len(items_of(r)) for r in transport.requests] == [4, 4, 4]
    assert swarm.batch_size(config(), "test-model") == config()["batching"]["batch_size"]


def test_a_thinking_budget_is_added_to_the_output_cap():
    cfg = config()
    cfg["model_profiles"]["default"]["thinking_budget"] = 1024
    cap = swarm.Swarm(cfg, None).request("S", ["a", "b"], "test-model", LABELS).max_tokens
    assert cap == 1024 + codec.answer_budget(2, LABELS, "names", 1.5)   # the API needs cap > budget


def test_shipped_haiku_profile_thinks_and_batches_twenty():
    cfg = swarm.load_config()
    for name in ("claude-haiku-5-5", "anthropic/claude-haiku-5.5"):
        profile = swarm.model_profile(cfg, name)
        assert profile["batch_size"] == 20 and profile["max_tokens_margin"] == 8
    assert swarm.model_profile(cfg, "claude-haiku-5-5")["thinking"] == "adaptive"
    assert swarm.model_profile(cfg, "anthropic/claude-haiku-5.5")["extra_body"] == {
        "reasoning": {"effort": "low"}}
    assert "batch_size" not in swarm.model_profile(cfg, "claude-haiku-4-5")
