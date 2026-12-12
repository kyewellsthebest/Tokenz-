"""Async fan-out engine for multi-criteria boolean checks.

    python swarm.py tasks.json [--out results.json] [--config config.yaml]
    python swarm.py --demo

Each worker is one stateless, tool-free, single-turn call. Tasks are
deduplicated, batched, optionally interned, answered as bitmasks and fanned
back out to every task id.
"""
from __future__ import annotations

import argparse
import asyncio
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


def model_profile(config: dict[str, Any], model: str) -> dict[str, Any]:
    """Capabilities for ``model``: longest matching prefix, else ``default``."""
    profiles = config.get("model_profiles") or {}
    matches = [name for name in profiles if name != "default" and model.startswith(name)]
    if matches:
        return dict(profiles[max(matches, key=len)] or {})
    return dict(profiles.get("default") or {})


@dataclass(frozen=True)
class Job:
    instruction: str
    labels: list[str]
    tasks: list[tuple[str, str]]
    context: str = ""
    synthesize: bool = False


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
    return Job(
        instruction=instruction.strip(),
        labels=labels,
        tasks=pairs,
        context=str(data.get("context") or "").strip(),
        synthesize=bool(data.get("synthesize")),
    )


# --------------------------------------------------------------------------- #
# Prompt construction
# --------------------------------------------------------------------------- #


def static_prefix(job: Job, config: dict[str, Any]) -> str:
    """The byte-stable system text every worker shares (the cacheable part)."""
    encoding = config["output"]["encoding"]
    parts = [job.instruction, "Items are numbered from 0.",
             codec.answer_format(job.labels, encoding)]
    if config["interning"]["enabled"]:
        parts.append("A message may start with an Aliases list: each @n, $n, ~n or %n "
                     "token stands for the string listed there. Aliases are not items.")
    if job.context:
        parts.append("Context:\n" + job.context)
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
    tasks: int = 0
    unique: int = 0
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
        }
        if self.errors:
            out["errors"] = self.errors
        if self.synthesis:
            out["synthesis"] = self.synthesis
        return out


Sleep = Callable[[float], Awaitable[None]]


class Swarm:
    """Runs one :class:`Job` against a :class:`Transport`."""

    def __init__(self, config: dict[str, Any], transport: Transport, *,
                 sleep: Sleep = asyncio.sleep, rng: random.Random | None = None,
                 clock: Callable[[], float] = time.monotonic):
        self.config = config
        self.transport = transport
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
                labels: list[str]) -> Request:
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
        return Request(
            model=model,
            static=static,
            user=body,
            max_tokens=codec.answer_budget(len(inputs), labels, out["encoding"],
                                           out["max_tokens_margin"]),
            stop=(stop,),
            prefill=prefill,
            profile=model_profile(cfg, model),
        )

    async def _solve(self, static: str, inputs: list[str], model: str,
                     labels: list[str], usage: Usage) -> list[int | str]:
        """Answer ``inputs``; each slot is a mask or an error string.

        A reply that is truncated, refused, or has the wrong shape is never
        trusted positionally: the batch is split in half and retried until
        the offending item is isolated.
        """
        request = self.request(static, inputs, model, labels)
        try:
            reply = await self.call(request, usage)
        except TransportError as exc:
            return [f"transport: {exc}"[:200]] * len(inputs)
        problem = ""
        if reply.refused:
            problem = "model refused"
        elif reply.truncated:
            problem = "output hit max_tokens"
        else:
            try:
                return list(codec.parse_answers(
                    reply.text, len(inputs), labels, self.config["output"]["encoding"]))
            except codec.AnswerError as exc:
                problem = str(exc)
        usage.problems.append(problem)
        if len(inputs) == 1:
            return [problem]
        usage.splits += 1
        mid = len(inputs) // 2
        halves = await asyncio.gather(
            self._solve(static, inputs[:mid], model, labels, usage),
            self._solve(static, inputs[mid:], model, labels, usage),
        )
        return halves[0] + halves[1]

    # -- whole job ---------------------------------------------------------- #

    async def run(self, job: Job) -> JobResult:
        cfg = self.config
        model = cfg["models"]["worker"]
        result = JobResult(labels=job.labels, tasks=len(job.tasks))
        ceiling = cfg["batching"]["max_task_input_tokens"]

        accepted: list[tuple[str, str]] = []
        for task_id, text in job.tasks:
            size = codec.estimate_tokens(text)
            if size > ceiling:
                result.errors[task_id] = f"input ~{size} tokens exceeds ceiling {ceiling}"
            else:
                accepted.append((task_id, text))
        if not accepted:
            return result

        if cfg["dedup"]:
            plan = codec.dedupe(accepted)
        else:
            plan = codec.DedupPlan([codec.canonicalize(t) for _, t in accepted],
                                   [[tid] for tid, _ in accepted])
        result.unique = len(plan.unique)

        static = static_prefix(job, cfg)
        groups = codec.chunk(plan.unique, cfg["batching"]["batch_size"],
                             cfg["batching"]["max_batch_input_tokens"])

        async def run_group(group: list[int]) -> list[int | str]:
            return await self._solve(static, [plan.unique[i] for i in group],
                                     model, job.labels, result.usage)

        answers: list[int | str] = [""] * len(plan.unique)
        pending = groups
        if self._should_warm(static, model) and len(groups) > 1:
            # A cache entry is readable only after the first response starts.
            for i, value in zip(groups[0], await run_group(groups[0])):
                answers[i] = value
            pending = groups[1:]
        for group, values in zip(pending, await asyncio.gather(*map(run_group, pending))):
            for i, value in zip(group, values):
                answers[i] = value

        fanned = plan.fan_out(answers)
        for task_id, _ in accepted:  # report in the order the job listed its tasks
            answer = fanned[task_id]
            if isinstance(answer, int):
                result.masks[task_id] = answer
            else:
                result.errors[task_id] = str(answer)
        if job.synthesize and result.masks:
            result.synthesis = await self._synthesize(job, result)
        return result

    def _should_warm(self, static: str, model: str) -> bool:
        """Warm the cache only when the prefix is long enough to be cached."""
        minimum = model_profile(self.config, model).get("cache_min_tokens")
        return bool(self.config["cache"]["warm_first"] and minimum
                    and codec.estimate_tokens(static) >= minimum)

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


async def run_job(job: Job, config: dict[str, Any], transport: Transport | None = None) -> JobResult:
    return await Swarm(config, transport or make_transport(config)).run(job)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("tasks", nargs="?", help="path to tasks.json")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--out", help="write full per-task results to this JSON file")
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
        result = asyncio.run(run_job(job, config))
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
