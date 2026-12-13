"""Offline demo: 100 code-audit tasks, naive pipeline vs token-floor pipeline.

Nothing here talks to a network. Both pipelines run against the same
simulated model, and both are counted with the same estimator over the exact
strings that would be sent and received.
"""
from __future__ import annotations

import asyncio
import copy
import json
import random
import re
from typing import Any

import codec
from swarm import Job, Swarm, Usage, batch_size, model_price, model_profile, static_prefix
from transports import Request, SimulatedTransport

CHECKS = {
    "bare_except": "an except clause with no exception type",
    "eval_call": "calls eval()",
    "hardcoded_secret": "a credential string literal in the code",
    "sql_concat": "SQL built by string concatenation",
    "mutable_default": "a list or dict default argument",
    "no_timeout": "requests call without timeout=",
}
LABELS = list(CHECKS)

_ORACLE = {
    "bare_except": re.compile(r"^\s*except\s*:", re.M),
    "eval_call": re.compile(r"\beval\("),
    "hardcoded_secret": re.compile(r"=\s*\"sk_live_"),
    "sql_concat": re.compile(r"\"\s*\+\s*\w+"),
    "mutable_default": re.compile(r"def \w+\([^)]*=\s*(\[\]|\{\})"),
    "no_timeout": re.compile(r"requests\.get\((?![^)]*timeout)"),
}


def instruction(labels: list[str]) -> str:
    """The terse task statement shared by both pipelines."""
    return "Audit each Python snippet. " + " ".join(f"{name}: {CHECKS[name]}." for name in labels)


def naive_system(labels: list[str], task: str | None = None) -> str:
    """What a typical one-agent-per-task setup sends: a conversational system
    prompt and a request for a JSON object. ``task`` replaces the demo's own
    check definitions."""
    return (
        "You are an expert senior Python security and code-quality auditor. You will be "
        "given a single source file excerpt. Carefully review the code and determine "
        "whether each of the listed issues is present. Be thorough and precise, and "
        "consider the code exactly as written.\n\n"
        + (task or instruction(labels))
        + "\n\nRespond with a JSON object whose keys are the check names and whose "
        "values are booleans. Do not include any other text."
    )


_CONFIG_PATH = "/srv/monorepo/services/payments-gateway/config/production/settings.yaml"
_PACKAGES = [
    "/srv/monorepo/services/payments-gateway/src/handlers/v2",
    "/srv/monorepo/services/identity-provider/src/adapters/oauth",
    "/srv/monorepo/libs/python/observability/exporters/internal",
]
_NAMES = ["refund", "ledger", "invoice", "session", "webhook", "payout",
          "profile", "catalog", "receipt", "shipment"]


def oracle(code: str, labels: list[str] = LABELS) -> int:
    """Ground truth for a snippet: the bitmask of checks its text triggers."""
    return sum(1 << i for i, label in enumerate(labels) if _ORACLE[label].search(code))


def snippet(index: int, mask: int) -> str:
    """Build one small Python snippet whose issues are exactly ``mask``."""
    flag = lambda bit: bool(mask >> bit & 1)
    name = f"{_NAMES[index % len(_NAMES)]}_{index}"
    package = _PACKAGES[index % len(_PACKAGES)]
    default = "[]" if flag(4) else "None"
    lines = [
        f"# {package}/{name}_processor.py",
        "import os, requests",
        f"SETTINGS = \"{_CONFIG_PATH}\"",
        ("TOKEN = \"sk_live_9f8a7b6c5d4e3f2a1b0c\"" if flag(2)
         else "TOKEN = os.environ[\"PAYMENTS_TOKEN\"]"),
        f"def load_{name}(db, user_id, items={default}):",
        ("    rows = db.execute(\"SELECT * FROM t WHERE id = \" + user_id)" if flag(3)
         else "    rows = db.execute(\"SELECT * FROM t WHERE id = %s\", (user_id,))"),
        ("    resp = requests.get(SETTINGS)" if flag(5)
         else "    resp = requests.get(SETTINGS, timeout=10)"),
        "    try:",
        ("        return eval(resp.text)" if flag(1) else "        return resp.json()"),
        ("    except:" if flag(0) else "    except ValueError:"),
        "        return rows",
    ]
    return "\n".join(lines)


def build_snippets(count: int, seed: int = 7, labels: list[str] = LABELS) -> list[tuple[str, int]]:
    """``count`` distinct snippets paired with their ground-truth masks.

    Checks are assigned through the first ``len(labels)`` bits; when there are
    more snippets than masks the masks repeat on differently named code.
    """
    rng = random.Random(seed)
    space = list(range(1 << len(labels)))
    masks = [m for _ in range(-(-count // len(space))) for m in rng.sample(space, len(space))]
    wide = lambda mask: sum(1 << LABELS.index(label) for i, label in enumerate(labels) if mask >> i & 1)
    return [(snippet(i, wide(mask)), mask) for i, mask in enumerate(masks[:count])]


def build_job(tasks: int = 100, unique: int = 30, seed: int = 7,
              labels: list[str] = LABELS) -> tuple[Job, dict[str, int]]:
    """A job with ``tasks`` tasks drawn from ``unique`` distinct snippets.

    Duplicates differ only by formatting noise (CRLF endings, trailing
    spaces), so they exercise canonicalisation as well as hashing.
    """
    rng = random.Random(seed)
    pool = build_snippets(unique, seed, labels)
    picks = list(range(unique)) + [rng.randrange(unique) for _ in range(tasks - unique)]
    rng.shuffle(picks)
    pairs, truth = [], {}
    for n, pick in enumerate(picks):
        code, mask = pool[pick]
        noise = n % 3
        if noise == 1:
            code = code.replace("\n", "\r\n")
        elif noise == 2:
            code = code.replace("\n", "  \n") + "\n\n"
        task_id = f"t{n:03d}"
        pairs.append((task_id, code))
        truth[task_id] = mask
    return Job(instruction(labels), list(labels), pairs), truth


# --------------------------------------------------------------------------- #
# Simulated model
# --------------------------------------------------------------------------- #


def _items(user: str) -> list[str]:
    """Undo ``codec.pack_batch`` (and any alias legend) on a user message."""
    legend: dict[str, str] = {}
    lines = user.split("\n")
    if lines[0] == "Aliases:":
        end = lines.index("Items:")
        legend = dict(line.split("=", 1) for line in lines[1:end])
        lines = lines[end + 1:]
    body = "\n".join(lines)
    for alias in sorted(legend, key=len, reverse=True):
        body = body.replace(alias, legend[alias])
    return [part.strip("\n") for part in re.split(r"^<<\d+>>\n", body, flags=re.M)[1:]]


def floor_model(request: Request) -> str:
    """Answers a packed batch the way a perfectly obedient worker would."""
    masks = [oracle(item) for item in _items(request.user)]
    if request.stop == ("}",):
        reply = json.dumps({str(i): [label for bit, label in enumerate(LABELS) if mask >> bit & 1]
                            for i, mask in enumerate(masks)}, separators=(",", ":"))
    else:
        reply = json.dumps(masks, separators=(",", ":"))
    if request.prefill and request.profile.get("prefill"):
        reply = reply[1:]
    return reply[:-1]  # the stop sequence swallows the closing bracket


def naive_model(request: Request) -> str:
    """Answers one task with the pretty-printed JSON object naive prompts get."""
    return json.dumps(codec.decode_bitmask(oracle(request.user), LABELS), indent=2)


async def run_naive(job: Job, model: str) -> Usage:
    """One call per task: no dedup, no batching, JSON-object answers."""
    transport = SimulatedTransport(naive_model)
    usage = Usage()
    for _, text in job.tasks:
        usage.add(await transport.complete(Request(model, naive_system(job.labels), text, 256)))
    return usage


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #

def _pct(before: int, after: int) -> str:
    return f"{100 * (before - after) / before:.1f}%"


def _cost(usage: Usage, price: dict[str, Any]) -> float:
    """USD for ``usage`` at ``price`` (USD per million input / output tokens)."""
    return (usage.input_tokens * price["input"] + usage.output_tokens * price["output"]) / 1e6


def _cost_line(model: str, price: dict[str, Any], naive: Usage, full: Usage) -> str:
    if not price:
        return f"Cost: config.yaml lists no price for {model}, so no cost figure is given."
    before, after = _cost(naive, price), _cost(full, price)
    return (f"Estimated cost at config.yaml prices for {model} (${price['input']:.2f} in / "
            f"${price['output']:.2f} out per MTok): ${before:.6f} -> ${after:.6f}, "
            f"{100 * (before - after) / before:.1f}% lower")


def run(config: dict[str, Any]) -> str:
    """Run both pipelines offline and return the Token Savings Report."""
    job, truth = build_job()
    model = config["models"]["worker"]

    async def floor(overrides: dict[str, Any]):
        cfg = copy.deepcopy(config)
        for dotted, value in overrides.items():
            section, key = dotted.split(".") if "." in dotted else (None, dotted)
            (cfg[section] if section else cfg)[key] = value
        swarm = Swarm(cfg, SimulatedTransport(floor_model), log=lambda message: None)
        return await swarm.run(job)

    async def everything():
        return (await run_naive(job, model),
                await floor({}),
                await floor({"dedup": False}),
                await floor({"interning.enabled": True}),
                await floor({"output.encoding": "int"}))

    naive, result, without_dedup, with_interning, as_int = asyncio.run(everything())
    full, no_dedup, interned = result.usage, without_dedup.usage, with_interning.usage
    wrong = [tid for tid, mask in truth.items() if result.masks.get(tid) != mask]
    static_tokens = codec.estimate_tokens(static_prefix(job, config))
    cache_min = model_profile(config, model).get("cache_min_tokens")
    duplicates = round(100 * (len(job.tasks) - result.unique) / len(job.tasks))

    def row(name: str, usage: Usage) -> str:
        return (f"  {name:<34}{usage.calls:>6}{usage.input_tokens:>9}"
                f"{usage.output_tokens:>8}{usage.total_tokens:>9}")

    lines = [
        "TOKEN SAVINGS REPORT - OFFLINE SIMULATION (no API call was made)",
        "",
        f"Workload: {len(job.tasks)} audit tasks, {result.unique} distinct after "
        f"canonicalisation, {len(LABELS)} boolean checks each.",
        "Counting: both pipelines answer through the same simulated model; tokens are",
        "  ESTIMATES from codec.estimate_tokens over the exact strings sent and",
        "  received (system + user as input, reply as output). No tokenizer, no",
        "  caching discount and no retries are modelled.",
        f"Baseline (\"naive\"): one single-turn call per task, a {codec.estimate_tokens(naive_system(LABELS))}"
        "-token conversational",
        "  system prompt, pretty-printed JSON-object answers, no dedup. It is NOT a",
        "  multi-turn tool-using subagent; that costs far more and is not simulated.",
        "",
        f"  {'pipeline':<34}{'calls':>6}{'input':>9}{'output':>8}{'total':>9}",
        row("naive", naive),
        row("token-floor (shipped config)", full),
        row("token-floor, dedup off", no_dedup),
        row("token-floor, + interning (opt-in)", interned),
        row("token-floor, int-bitmask answers", as_int.usage),
        "",
        "Token reduction vs naive (estimated tokens):",
        f"  shipped config, this workload ({duplicates}% duplicates): "
        f"{_pct(naive.total_tokens, full.total_tokens)}",
        f"  shipped config, 0% duplicates (dedup off):      "
        f"{_pct(naive.total_tokens, no_dedup.total_tokens)}"
        "  <- batching + short answers + terse prompt alone",
        _cost_line(model, model_price(config, model), naive, full),
        f"Interning (opt-in) would save:          "
        f"{full.total_tokens - interned.total_tokens} more tokens "
        f"({_pct(full.total_tokens, interned.total_tokens)} of the shipped-config total)",
        f"Int-bitmask answers instead of names:   "
        f"{_pct(naive.total_tokens, as_int.usage.total_tokens)} reduction here, but against real models it",
        "  costs accuracy the simulation cannot show (README, \"What it saves, measured\").",
        "",
        f"Pipeline correctness: {len(truth) - len(wrong)}/{len(truth)} task ids received the right "
        "mask after fan-out",
        "  (this checks dedup, packing and decoding; the simulated model is always",
        "  right, so it says nothing about real model accuracy).",
        f"Prompt caching: static prefix is ~{static_tokens} tokens; {model} caches prefixes of "
        f"{cache_min or '?'}+ tokens,",
        "  so this job gets " + (
            "no cache discount. Caching pays only with a large shared context."
            if not cache_min or static_tokens < cache_min else
            "cache reads on every call after the first."),
        f"Batch size: {batch_size(config, model)} items per call (the {model} profile; "
        f"other models use {config['batching']['batch_size']}).",
        "Thinking: the shipped profile lets the worker think at low effort. Thinking is",
        "  billed as output and is NOT simulated here, so real output is several times",
        "  the figure above. Measured live on 2026-12-13 (64 near-miss snippets, no",
        "  duplicates, 3 runs): 16.8k-17.4k tokens and 64/64 exact, against 37k-44k for",
        "  one call per task; in dollars 15% below naive without thinking, 48% below",
        "  naive with it. With thinking off the same job cost 11.9k tokens and scored",
        "  36-40/64. README, \"Reasoning tactics, measured\".",
        "The duplicate rate is a property of this demo workload, not of the tool.",
        "For measured numbers against real models run: python bench/live_bench.py",
    ]
    return "\n".join(lines)
