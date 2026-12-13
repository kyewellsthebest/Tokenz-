"""Async fan-out engine for multi-criteria boolean checks.

    python swarm.py tasks.json [--out results.json] [--config config.yaml]
    python swarm.py tasks.json --dry-run        # plan and estimate, no API call
    python swarm.py tasks.json --resume done.jsonl
    python swarm.py --demo

Each worker is one stateless, tool-free, single-turn call. Tasks are
deduplicated, batched, optionally interned, answered as bitmasks and fanned
back out to every task id.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import random
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import codec
from transports import (
    AnthropicTransport,
    OpenAICompatTransport,
    Reply,
    Request,
    Transport,
    TransportError,
)

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "config.yaml"


class JobError(ValueError):
    """The job file or the configuration is invalid."""


# --------------------------------------------------------------------------- #
# Configuration and job loading
# --------------------------------------------------------------------------- #


def load_config(path: Path | str = DEFAULT_CONFIG) -> dict[str, Any]:
    """Read ``config.yaml``. PyYAML is the engine's only required dependency."""
    try:
        import yaml
    except ImportError as exc:
        raise JobError("swarm.py needs PyYAML: pip install pyyaml") from exc
    with open(path, encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    if not isinstance(config, dict):
        raise JobError(f"{path}: expected a mapping at the top level")
    return config


def by_prefix(table: dict[str, Any] | None, model: str) -> dict[str, Any]:
    """The entry of ``table`` whose key is the longest prefix of ``model``, else ``default``."""
    table = table or {}
    matches = [name for name in table if name != "default" and model.startswith(name)]
    if matches:
        return dict(table[max(matches, key=len)] or {})
    return dict(table.get("default") or {})


def model_profile(config: dict[str, Any], model: str) -> dict[str, Any]:
    """Request shape for ``model`` from ``model_profiles``."""
    return by_prefix(config.get("model_profiles"), model)


def batch_size(config: dict[str, Any], model: str) -> int:
    """Items per call: the model profile's ``batch_size`` if it has one, else ``batching``'s."""
    return int(model_profile(config, model).get("batch_size", config["batching"]["batch_size"]))


def model_price(config: dict[str, Any], model: str) -> dict[str, Any]:
    """USD per million tokens for ``model`` from ``prices`` ({} when unlisted)."""
    return by_prefix(config.get("prices"), model)


@dataclass(frozen=True)
class Job:
    instruction: str
    labels: list[str]
    tasks: list[tuple[str, str]]
    context: str = ""
    synthesize: bool = False
    examples: tuple[tuple[str, int], ...] = ()   # (input, mask) pairs shown to every worker


def parse_job(data: Any) -> Job:
    """Validate the ``tasks.json`` structure and return a :class:`Job`."""
    if not isinstance(data, dict):
        raise JobError("job must be a JSON object")
    instruction = data.get("instruction")
    labels = data.get("labels")
    tasks = data.get("tasks")
    if not isinstance(instruction, str) or not instruction.strip():
        raise JobError("'instruction' must be a non-empty string")
    if not isinstance(labels, list) or not all(isinstance(x, str) and x for x in labels):
        raise JobError("'labels' must be a list of 1-8 non-empty strings")
    if not 1 <= len(labels) <= codec.MAX_FLAGS or len(set(labels)) != len(labels):
        raise JobError(f"'labels' must hold 1-{codec.MAX_FLAGS} unique names")
    if not isinstance(tasks, list) or not tasks:
        raise JobError("'tasks' must be a non-empty list")
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for i, task in enumerate(tasks):
        if not isinstance(task, dict) or not isinstance(task.get("input"), str):
            raise JobError(f"tasks[{i}] needs a string 'input'")
        task_id = str(task.get("id", i))
        if task_id in seen:
            raise JobError(f"duplicate task id {task_id!r}")
        seen.add(task_id)
        pairs.append((task_id, task["input"]))
    examples: list[tuple[str, int]] = []
    listed = data.get("examples") or []
    if not isinstance(listed, list):
        raise JobError("'examples' must be a list of {\"input\": str, \"true\": [labels]}")
    for i, example in enumerate(listed):
        if not isinstance(example, dict) or not isinstance(example.get("input"), str) \
                or not isinstance(example.get("true"), list):
            raise JobError(f"examples[{i}] needs a string 'input' and a list 'true'")
        unknown = [name for name in example["true"] if name not in labels]
        if unknown:
            raise JobError(f"examples[{i}] names unknown labels {unknown}")
        examples.append((example["input"], sum(1 << labels.index(name)
                                               for name in set(example["true"]))))
    return Job(
        instruction=instruction.strip(),
        labels=labels,
        tasks=pairs,
        context=str(data.get("context") or "").strip(),
        synthesize=bool(data.get("synthesize")),
        examples=tuple(examples),
    )


# --------------------------------------------------------------------------- #
# Prompt construction
# --------------------------------------------------------------------------- #


SIGNALS = ("self_flag", "disagree", "split")


def cascade_settings(config: dict[str, Any]) -> dict[str, Any]:
    """The ``cascade`` block with defaults; ``signals`` is empty when it is off."""
    block = dict(config.get("cascade") or {})
    signals = block.get("signals") or []
    if isinstance(signals, str):
        signals = [signals]
    unknown = [name for name in signals if name not in SIGNALS]
    if unknown:
        raise JobError(f"cascade.signals: unknown {unknown} (choose from {', '.join(SIGNALS)})")
    mode, tier = block.get("mode", "reason"), block.get("model", "worker")
    if mode not in ("direct", "reason") or tier not in ("worker", "orchestrator"):
        raise JobError("cascade.mode is direct | reason and cascade.model is worker | orchestrator")
    return {
        "signals": list(signals) if block.get("enabled") else [],
        "mode": mode,
        "model": tier,
        "votes": max(1, int(block.get("votes", 1))),
        "max_share": float(block.get("max_share", 0.25)),
        "max_tokens": int(block.get("max_tokens", 600)),
    }


def static_prefix(job: Job, config: dict[str, Any], self_flag: bool | None = None) -> str:
    """The byte-stable system text every worker shares (the cacheable part)."""
    encoding = config["output"]["encoding"]
    if self_flag is None:
        self_flag = "self_flag" in cascade_settings(config)["signals"]
    parts = [job.instruction, "Items are numbered from 0.",
             codec.answer_format(job.labels, encoding, self_flag)]
    if config["interning"]["enabled"]:
        parts.append("A message may start with an Aliases list: each @n, $n, ~n or %n "
                     "token stands for the string listed there. Aliases are not items.")
    if job.context:
        parts.append("Context:\n" + job.context)
    if job.examples:
        texts = [codec.canonicalize(text) for text, _ in job.examples]
        reply = codec.render_reply([mask for _, mask in job.examples], job.labels, encoding)
        parts.append(f"Example message:\n{codec.pack_batch(texts)}\nExample reply:\n{reply}")
    return "\n".join(parts)


def reason_prefix(job: Job) -> str:
    """System text for one escalated item answered with brief visible reasoning."""
    parts = [job.instruction]
    if job.context:
        parts.append("Context:\n" + job.context)
    parts.append(
        "One item follows. Reason in at most three short lines, then end with a line "
        "ANSWER: followed by a JSON list of the names of the checks that are true, "
        f"e.g. ANSWER: [\"{job.labels[0]}\"] or ANSWER: [].")
    return "\n".join(parts)


# --------------------------------------------------------------------------- #
# Engine
# --------------------------------------------------------------------------- #


@dataclass
class Usage:
    """Provider-reported token accounting for one run."""

    calls: int = 0
    retries: int = 0
    splits: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    problems: list[str] = field(default_factory=list)  # replies that were rejected

    def add(self, reply: Reply) -> None:
        self.calls += 1
        self.input_tokens += reply.input_tokens
        self.output_tokens += reply.output_tokens
        self.cache_read_tokens += reply.cache_read_tokens
        self.cache_write_tokens += reply.cache_write_tokens

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass
class JobResult:
    labels: list[str]
    masks: dict[str, int] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    usage: Usage = field(default_factory=Usage)
    synthesis_usage: Usage = field(default_factory=Usage)
    cascade_usage: Usage = field(default_factory=Usage)   # second pass + escalation calls
    first_pass: dict[str, int] = field(default_factory=dict)     # masks before escalation
    flagged: dict[str, list[str]] = field(default_factory=dict)  # signal -> task ids
    escalated: list[str] = field(default_factory=list)           # task ids re-asked
    tasks: int = 0
    unique: int = 0
    resumed: int = 0  # distinct inputs answered from the --resume file, not sent
    synthesis: str = ""

    def flags(self) -> dict[str, dict[str, bool]]:
        return {tid: codec.decode_bitmask(m, self.labels) for tid, m in self.masks.items()}

    def summary(self) -> dict[str, Any]:
        """Compact view for an LLM reader: which task ids are true per label."""
        by_label = {
            label: [tid for tid, mask in self.masks.items() if mask >> bit & 1]
            for bit, label in enumerate(self.labels)
        }
        usage = self.usage
        out: dict[str, Any] = {
            "tasks": self.tasks,
            "unique": self.unique,
            "true": by_label,
            "usage": {"calls": usage.calls, "in": usage.input_tokens,
                      "out": usage.output_tokens, "cached": usage.cache_read_tokens,
                      "retries": usage.retries},
            "errors": self.errors,
        }
        if self.resumed:
            out["resumed"] = self.resumed
        if self.flagged:
            extra = self.cascade_usage
            out["cascade"] = {
                "flagged": len({tid for ids in self.flagged.values() for tid in ids}),
                "escalated": len(self.escalated),
                "changed": sum(self.masks.get(tid) != mask for tid, mask in self.first_pass.items()
                               if tid in self.masks),
                "calls": extra.calls, "in": extra.input_tokens, "out": extra.output_tokens,
            }
        if self.synthesis:
            out["synthesis"] = self.synthesis
        return out


class Ledger:
    """Append-only JSONL file of finished dedup keys, for ``--resume``.

    One line per distinct input that was answered: the job fingerprint, the
    input's dedup key and its mask. Failures are never written, so they are
    retried on the next run. Lines of other jobs in the same file are ignored.
    """

    def __init__(self, path: Path | str, job: Job, config: dict[str, Any]):
        self.path = Path(path)
        identity = [job.instruction, job.labels, job.context, list(job.examples),
                    config["models"]["worker"], config["output"]["encoding"]]
        self.job = hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()[:16]

    def load(self) -> dict[str, int]:
        """Masks already recorded for this job, by dedup key."""
        done: dict[str, int] = {}
        if not self.path.exists():
            return done
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # a line cut short by the interruption
            if isinstance(entry, dict) and entry.get("job") == self.job \
                    and isinstance(entry.get("mask"), int):
                done[str(entry.get("key"))] = entry["mask"]
        return done

    def record(self, key: str, mask: int) -> None:
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"job": self.job, "key": key, "mask": mask},
                                    separators=(",", ":")) + "\n")


@dataclass
class Slot:
    """The answer to one distinct input and how it was obtained."""

    value: int | str            # mask, or the reason there is none
    split: bool = False         # came out of a split-and-retry
    unsure: bool = False        # the worker listed it under "?"


@dataclass
class Plan:
    """What a run will send, worked out before any call is made."""

    static: str
    accepted: list[tuple[str, str]]          # (task id, input) under the size ceiling
    rejected: dict[str, str]                 # task id -> reason
    dedup: codec.DedupPlan
    keys: list[str]                          # dedup key of each distinct input
    done: dict[int, int]                     # distinct-input index -> mask from the ledger
    groups: list[list[int]]                  # batches of distinct-input indexes to send
    prefix_tokens: int
    cache_min_tokens: int | None

    @property
    def cacheable(self) -> bool:
        return bool(self.cache_min_tokens) and self.prefix_tokens >= self.cache_min_tokens

    def cache_note(self, model: str) -> str:
        if not self.cache_min_tokens:
            return f"prompt caching: no cache_min_tokens in the profile of {model}"
        if self.cacheable:
            return (f"prompt caching: prefix ~{self.prefix_tokens} tokens reaches the "
                    f"{self.cache_min_tokens}-token minimum of {model}")
        return (f"prompt caching: prefix ~{self.prefix_tokens} tokens is below the "
                f"{self.cache_min_tokens}-token minimum of {model}; nothing will be cached")


def _stderr(message: str) -> None:
    print(message, file=sys.stderr)


Sleep = Callable[[float], Awaitable[None]]


class Swarm:
    """Runs one :class:`Job` against a :class:`Transport`."""

    def __init__(self, config: dict[str, Any], transport: Transport | None, *,
                 sleep: Sleep = asyncio.sleep, rng: random.Random | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 log: Callable[[str], None] = _stderr):
        self.config = config
        self.transport = transport
        self._log = log
        self._sleep = sleep
        self._clock = clock
        self._rng = rng or random.Random()
        self._resume_at = 0.0  # shared cooldown: no call starts before this time
        limits = config["concurrency"]
        self._semaphore = asyncio.Semaphore(limits["max_in_flight"])
        self._max_retries = limits["max_retries"]
        self._backoff_base = limits["backoff_base_seconds"]
        self._backoff_cap = limits["backoff_cap_seconds"]

    # -- transport call with retry ---------------------------------------- #

    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        """Full-jitter exponential backoff, never shorter than Retry-After."""
        bound = min(self._backoff_cap, self._backoff_base * 2 ** attempt)
        return max(self._rng.uniform(0, bound), retry_after or 0.0)

    async def call(self, request: Request, usage: Usage) -> Reply:
        """One transport call under the semaphore, retried with backoff.

        A 429 also sets a cooldown shared by every worker, so queued calls
        wait out the rate-limit window instead of each burning a retry on it.
        """
        attempt = 0
        while True:
            wait = self._resume_at - self._clock()
            if wait > 0:
                await self._sleep(wait)
            try:
                async with self._semaphore:
                    reply = await self.transport.complete(request)
            except TransportError as exc:
                if not exc.retryable or attempt >= self._max_retries:
                    raise
                usage.retries += 1
                delay = self._backoff(attempt, exc.retry_after)
                if exc.status == 429:
                    self._resume_at = max(self._resume_at, self._clock() + delay)
                await self._sleep(delay)
                attempt += 1
                continue
            usage.add(reply)
            return reply

    # -- batches ------------------------------------------------------------ #

    def request(self, static: str, inputs: list[str], model: str,
                labels: list[str], self_flag: bool = False) -> Request:
        """Build the single-turn request for one batch of inputs."""
        cfg = self.config
        interning = cfg["interning"]
        table = (codec.intern(inputs, legend=interning["legend"],
                              identifiers=interning["identifiers"])
                 if interning["enabled"] else codec.InternTable(list(inputs)))
        body = codec.pack_batch(table.texts)
        if table.symbols and interning["legend"]:
            body = f"Aliases:\n{table.legend()}\nItems:\n{body}"
        out = cfg["output"]
        prefill, stop = codec.ENCODINGS[out["encoding"]]
        profile = model_profile(cfg, model)
        # A profile that lets the model think needs room for the thinking tokens too.
        margin = profile.get("max_tokens_margin", out["max_tokens_margin"])
        cap = codec.answer_budget(len(inputs), labels, out["encoding"], margin, self_flag)
        if profile.get("thinking_budget"):   # the API requires max_tokens above the budget
            cap = max(cap, profile["thinking_budget"] + codec.answer_budget(
                len(inputs), labels, out["encoding"], out["max_tokens_margin"], self_flag))
        return Request(
            model=model,
            static=static,
            user=body,
            max_tokens=cap,
            stop=(stop,) if stop else (),
            prefill=prefill,
            profile=profile,
        )

    async def _solve(self, static: str, inputs: list[str], model: str, labels: list[str],
                     usage: Usage, self_flag: bool = False, split: bool = False) -> list[Slot]:
        """Answer ``inputs``; each slot holds a mask or an error string.

        A reply that is truncated, refused, or has the wrong shape is never
        trusted positionally: the batch is split in half and retried until
        the offending item is isolated.
        """
        request = self.request(static, inputs, model, labels, self_flag)
        try:
            reply = await self.call(request, usage)
        except TransportError as exc:
            return [Slot(f"transport: {exc}"[:200], split) for _ in inputs]
        problem = ""
        if reply.refused:
            problem = "model refused"
        elif reply.truncated:
            problem = "output hit max_tokens"
        else:
            try:
                masks, unsure = codec.parse_reply(
                    reply.text, len(inputs), labels, self.config["output"]["encoding"], self_flag)
                return [Slot(mask, split, i in unsure) for i, mask in enumerate(masks)]
            except codec.AnswerError as exc:
                problem = str(exc)
        usage.problems.append(problem)
        if len(inputs) == 1:
            return [Slot(problem, split)]
        usage.splits += 1
        mid = len(inputs) // 2
        halves = await asyncio.gather(
            self._solve(static, inputs[:mid], model, labels, usage, self_flag, True),
            self._solve(static, inputs[mid:], model, labels, usage, self_flag, True),
        )
        return halves[0] + halves[1]

    # -- cascade: spend more only on flagged items --------------------------- #

    async def _second_pass(self, plan: Plan, job: Job, order: list[int], model: str,
                           usage: Usage) -> dict[int, int | str]:
        """Answer ``order`` again in reverse, so every item meets different batch-mates."""
        cfg = self.config
        flipped = order[::-1]
        groups = [[flipped[j] for j in group] for group in codec.chunk(
            [plan.dedup.unique[i] for i in flipped], batch_size(cfg, model),
            cfg["batching"]["max_batch_input_tokens"])]
        static = static_prefix(job, cfg, self_flag=False)
        solved = await asyncio.gather(*[
            self._solve(static, [plan.dedup.unique[i] for i in group], model, job.labels, usage)
            for group in groups])
        return {i: slot.value for group, slots in zip(groups, solved)
                for i, slot in zip(group, slots)}

    async def _vote(self, job: Job, text: str, settings: dict[str, Any], usage: Usage) -> int | None:
        """One escalated answer for one item, or None when the call or its reply fails."""
        cfg = self.config
        model = cfg["models"][settings["model"]]
        if settings["mode"] == "direct":
            slot = (await self._solve(static_prefix(job, cfg, self_flag=False), [text], model,
                                      job.labels, usage))[0]
            return slot.value if isinstance(slot.value, int) else None
        request = Request(model=model, static=reason_prefix(job), user=text,
                          max_tokens=settings["max_tokens"] + model_profile(cfg, model).get(
                              "thinking_budget", 0), profile=model_profile(cfg, model))
        try:
            reply = await self.call(request, usage)
            if reply.truncated or reply.refused:
                return None
            return codec.parse_reasoned(reply.text, job.labels)
        except (TransportError, codec.AnswerError) as exc:
            usage.problems.append(str(exc)[:120])
            return None

    async def _escalate(self, job: Job, text: str, first: int | str, settings: dict[str, Any],
                        usage: Usage) -> int | str:
        """Re-ask one item ``votes`` times; each check goes with the majority.

        A tied check keeps the first-pass value. If every vote fails the
        first-pass answer stands.
        """
        votes = [v for v in await asyncio.gather(*[
            self._vote(job, text, settings, usage) for _ in range(settings["votes"])])
            if v is not None]
        if not votes:
            return first
        mask = 0
        for bit in range(len(job.labels)):
            ones = sum(v >> bit & 1 for v in votes)
            if 2 * ones > len(votes) or (2 * ones == len(votes)
                                         and isinstance(first, int) and first >> bit & 1):
                mask |= 1 << bit
        return mask

    async def _cascade(self, plan: Plan, job: Job, slots: dict[int, Slot], model: str,
                       result: JobResult) -> None:
        """Flag uncertain first-pass answers and replace them with escalated ones."""
        settings = cascade_settings(self.config)
        order = sorted(slots)
        hits: dict[str, set[int]] = {name: set() for name in settings["signals"]}
        if "self_flag" in hits:
            hits["self_flag"] = {i for i in order if slots[i].unsure}
        if "split" in hits:
            hits["split"] = {i for i in order if slots[i].split}
        if "disagree" in hits:
            again = await self._second_pass(plan, job, order, model, result.cascade_usage)
            hits["disagree"] = {i for i in order if again[i] != slots[i].value}
        owners = plan.dedup.owners
        result.flagged = {name: [tid for i in sorted(found) for tid in owners[i]]
                          for name, found in hits.items()}
        ranked = sorted(set().union(*hits.values()),
                        key=lambda i: (-sum(i in found for found in hits.values()), i))
        chosen = ranked[:int(settings["max_share"] * len(order))]   # hard budget cap
        answers = await asyncio.gather(*[
            self._escalate(job, plan.dedup.unique[i], slots[i].value, settings,
                           result.cascade_usage) for i in chosen])
        for i, answer in zip(chosen, answers):
            slots[i] = Slot(answer, slots[i].split, slots[i].unsure)
            result.escalated.extend(owners[i])

    # -- whole job ---------------------------------------------------------- #

    def plan(self, job: Job, ledger: Ledger | None = None) -> Plan:
        """Apply the size ceiling, dedup, the resume ledger and batching. No call is made."""
        cfg = self.config
        model = cfg["models"]["worker"]
        ceiling = cfg["batching"]["max_task_input_tokens"]
        accepted: list[tuple[str, str]] = []
        rejected: dict[str, str] = {}
        for task_id, text in job.tasks:
            size = codec.estimate_tokens(text)
            if size > ceiling:
                rejected[task_id] = f"input ~{size} tokens exceeds ceiling {ceiling}"
            else:
                accepted.append((task_id, text))
        if cfg["dedup"]:
            dedup = codec.dedupe(accepted)
        else:
            dedup = codec.DedupPlan([codec.canonicalize(t) for _, t in accepted],
                                    [[tid] for tid, _ in accepted])
        keys = [codec.payload_hash(text) for text in dedup.unique]
        recorded = ledger.load() if ledger else {}
        done = {i: recorded[key] for i, key in enumerate(keys)
                if key in recorded and 0 <= recorded[key] < 1 << len(job.labels)}
        todo = [i for i in range(len(keys)) if i not in done]
        groups = [[todo[j] for j in group] for group in codec.chunk(
            [dedup.unique[i] for i in todo], batch_size(cfg, model),
            cfg["batching"]["max_batch_input_tokens"])] if todo else []
        static = static_prefix(job, cfg)
        return Plan(static, accepted, rejected, dedup, keys, done, groups,
                    codec.estimate_tokens(static),
                    model_profile(cfg, model).get("cache_min_tokens"))

    def estimate(self, job: Job, ledger: Ledger | None = None) -> dict[str, Any]:
        """The ``--dry-run`` report: what would be sent, sized with the estimator."""
        plan = self.plan(job, ledger)
        model = self.config["models"]["worker"]
        settings = cascade_settings(self.config)
        requests = [self.request(plan.static, [plan.dedup.unique[i] for i in group],
                                 model, job.labels, "self_flag" in settings["signals"])
                    for group in plan.groups]
        sent = sum(len(group) for group in plan.groups)
        return {
            "dry_run": True,
            "tasks": len(job.tasks),
            "unique": len(plan.keys),
            "resumed": len(plan.done),
            "rejected": len(plan.rejected),
            "batches": len(requests),
            "estimated_in": sum(codec.estimate_tokens(r.static) + codec.estimate_tokens(r.user)
                                for r in requests),
            "estimated_out_max": sum(r.max_tokens for r in requests),
            "cascade_second_pass_batches": len(requests) if "disagree" in settings["signals"] else 0,
            "cascade_max_escalation_calls": (int(settings["max_share"] * sent) * settings["votes"]
                                             if settings["signals"] else 0),
            "cache": plan.cache_note(model),
        }

    async def run(self, job: Job, ledger: Ledger | None = None) -> JobResult:
        cfg = self.config
        model = cfg["models"]["worker"]
        plan = self.plan(job, ledger)
        result = JobResult(labels=job.labels, tasks=len(job.tasks),
                           unique=len(plan.keys), resumed=len(plan.done))
        result.errors.update(plan.rejected)
        if not plan.accepted:
            return result
        if plan.groups and plan.cache_min_tokens and not plan.cacheable:
            self._log(plan.cache_note(model))

        settings = cascade_settings(cfg)
        self_flag = "self_flag" in settings["signals"]
        slots: dict[int, Slot] = {}     # answers obtained in this run, by distinct-input index

        async def run_group(group: list[int]) -> None:
            solved = await self._solve(plan.static, [plan.dedup.unique[i] for i in group],
                                       model, job.labels, result.usage, self_flag)
            for i, slot in zip(group, solved):
                slots[i] = slot
                if ledger and not settings["signals"] and isinstance(slot.value, int):
                    ledger.record(plan.keys[i], slot.value)  # failures stay unrecorded

        pending = plan.groups
        if cfg["cache"]["warm_first"] and plan.cacheable and len(pending) > 1:
            # A cache entry is readable only after the first response starts.
            await run_group(pending[0])
            pending = pending[1:]
        await asyncio.gather(*map(run_group, pending))

        if settings["signals"] and slots:
            first = {i: slot.value for i, slot in slots.items()}
            await self._cascade(plan, job, slots, model, result)
            for i, value in first.items():
                if isinstance(value, int):
                    result.first_pass.update(dict.fromkeys(plan.dedup.owners[i], value))
            if ledger:                  # with a cascade, an answer is final only now
                for i, slot in slots.items():
                    if isinstance(slot.value, int):
                        ledger.record(plan.keys[i], slot.value)

        answers: list[int | str] = [""] * len(plan.keys)
        for i, mask in plan.done.items():
            answers[i] = mask
        for i, slot in slots.items():
            answers[i] = slot.value
        fanned = plan.dedup.fan_out(answers)
        for task_id, _ in plan.accepted:  # report in the order the job listed its tasks
            answer = fanned[task_id]
            if isinstance(answer, int):
                result.masks[task_id] = answer
            else:
                result.errors[task_id] = str(answer)
        if job.synthesize and result.masks:
            result.synthesis = await self._synthesize(job, result)
        return result

    async def _synthesize(self, job: Job, result: JobResult) -> str:
        cfg = self.config
        model = cfg["models"]["orchestrator"]
        summary = {k: v for k, v in result.summary().items() if k in ("tasks", "true", "errors")}
        request = Request(
            model=model,
            static="Summarise these audit results for an engineer in plain prose. "
                   "State counts and name the affected task ids. No preamble.",
            user=f"Checks: {job.instruction}\n{json.dumps(summary, separators=(',', ':'))}",
            max_tokens=cfg["output"]["synthesis_max_tokens"],
            profile=model_profile(cfg, model),
        )
        try:
            reply = await self.call(request, result.synthesis_usage)
        except TransportError as exc:
            return f"[synthesis failed: {exc}]"[:200]
        return reply.text.strip()


def make_transport(config: dict[str, Any]) -> Transport:
    """Build the transport named by ``config['provider']``."""
    provider = config.get("provider")
    if provider == "anthropic":
        return AnthropicTransport()
    if provider == "openai_compatible":
        settings = config["openai_compatible"]
        return OpenAICompatTransport(settings["base_url"], settings["api_key_env"])
    raise JobError(f"unknown provider {provider!r} (anthropic | openai_compatible)")


async def run_job(job: Job, config: dict[str, Any], transport: Transport | None = None,
                  ledger: Ledger | None = None) -> JobResult:
    return await Swarm(config, transport or make_transport(config)).run(job, ledger)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("tasks", nargs="?", help="path to tasks.json")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--out", help="write full per-task results to this JSON file")
    parser.add_argument("--dry-run", action="store_true",
                        help="print tasks, unique inputs, batches and estimated tokens; no API call")
    parser.add_argument("--resume", metavar="FILE",
                        help="append finished inputs to FILE and skip the ones already in it")
    parser.add_argument("--demo", action="store_true",
                        help="offline simulation of 100 audit tasks; needs no API key")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        if args.demo:
            import demo
            print(demo.run(config))
            return 0
        if not args.tasks:
            parser.error("give a tasks.json path or --demo")
        with open(args.tasks, encoding="utf-8") as handle:
            job = parse_job(json.load(handle))
        results_file = args.resume or (config.get("cache") or {}).get("results_file")
        ledger = Ledger(results_file, job, config) if results_file else None
        if args.dry_run:
            print(json.dumps(Swarm(config, None).estimate(job, ledger), separators=(",", ":")))
            return 0
        result = asyncio.run(run_job(job, config, None, ledger))
    except (JobError, OSError, json.JSONDecodeError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.out:
        detail = {"flags": result.flags(), "errors": result.errors, "synthesis": result.synthesis}
        Path(args.out).write_text(json.dumps(detail, indent=1), encoding="utf-8")
    print(json.dumps(result.summary(), separators=(",", ":")))
    return 1 if result.errors else 0


if __name__ == "__main__":
    sys.exit(main())
