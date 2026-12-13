"""Live benchmark against any OpenAI-compatible endpoint. Spends real tokens.

    python bench/live_bench.py --base-url https://openrouter.ai/api/v1 \
        --model anthropic/claude-haiku-5.5 --extra-body '{"reasoning":{"enabled":false}}' \
        --set hard --configs naive,floor,letters,signals --runs 3

Runs labelled audit tasks through the naive pipeline (one call per task,
JSON-object answers) and through token-floor configurations, and prints
provider-reported token usage and exact-match accuracy for each as JSON.

Sets: ``basic`` (demo.py: 30 tasks, 20 distinct, regex ground truth) and
``hard`` (bench/hard_set.py: 64 distinct snippets full of near misses).

A configuration is one or more parts joined with ``+``:
  naive            one call per task
  floor            the shipped config.yaml
  letters | int | checklist   reply encoding
  interning        interning on
  bsN              batch_size N (bs1 .. bs25)
  examples         the set's worked examples in the cached prefix
  cachectl         send cache_control on the system block (OpenRouter -> Anthropic)
  signals          cascade on with all three signals and no escalation: measures
                   how well each signal finds wrong first-pass answers
  cascade:SIGNAL:MODE:MODEL:VOTES[:SHARE]
                   e.g. cascade:disagree:reason:worker:1:0.25
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import codec  # noqa: E402
import demo  # noqa: E402
import hard_set  # noqa: E402
from swarm import SIGNALS, Job, Swarm, Usage, load_config, model_profile, static_prefix  # noqa: E402
from transports import OpenAICompatTransport, Request, TransportError  # noqa: E402


def _usage(usage: Usage) -> dict:
    return {"calls": usage.calls, "in": usage.input_tokens, "out": usage.output_tokens,
            "total": usage.total_tokens, "cached": usage.cache_read_tokens,
            "cache_written": usage.cache_write_tokens, "retries": usage.retries,
            "splits": usage.splits, "rejected": usage.problems[:4]}


def _exact(masks: dict[str, int], truth: dict[str, int]) -> int:
    return sum(masks.get(tid) == mask for tid, mask in truth.items())


def _accuracy(masks: dict[str, int], truth: dict[str, int], labels: int) -> dict:
    flags = sum(labels - bin(masks[tid] ^ mask).count("1") if tid in masks else 0
                for tid, mask in truth.items())
    return {"exact": f"{_exact(masks, truth)}/{len(truth)}",
            "flags": f"{flags}/{len(truth) * labels}",
            "unanswered": sum(tid not in masks for tid in truth)}


def load_set(name: str, args: argparse.Namespace) -> tuple[Job, dict[str, int], list[dict]]:
    """The job, its ground truth and its worked examples."""
    if name == "hard":
        items = hard_set.build()
        job = Job(hard_set.INSTRUCTION, list(hard_set.LABELS), [(tid, code) for tid, code, _ in items])
        return job, {tid: mask for tid, _, mask in items}, hard_set.examples()
    labels = demo.LABELS[:args.checks]
    job, truth = demo.build_job(args.tasks, args.unique, labels=labels)
    return job, truth, []


def apply(parts: list[str], config: dict, job: Job, examples: list[dict]) -> tuple[dict, Job]:
    """Return the config and job for one configuration name."""
    cfg = copy.deepcopy(config)
    for part in parts:
        if part == "floor":
            continue
        if part in ("letters", "int", "checklist"):
            cfg["output"]["encoding"] = part
        elif part == "interning":
            cfg["interning"]["enabled"] = True
        elif part.startswith("bs") and part[2:].isdigit():
            cfg["batching"]["batch_size"] = int(part[2:])
        elif part == "examples":
            pairs = tuple((e["input"], sum(1 << job.labels.index(n) for n in e["true"]))
                          for e in examples)
            job = Job(job.instruction, job.labels, job.tasks, job.context, job.synthesize, pairs)
        elif part == "cachectl":
            for profile in cfg["model_profiles"].values():
                profile["cache_control"] = True
        elif part == "signals":
            cfg["cascade"] = {"enabled": True, "signals": list(SIGNALS), "max_share": 0}
        elif part.startswith("cascade:"):
            fields = part.split(":")
            cfg["cascade"] = {"enabled": True, "signals": fields[1].split(","), "mode": fields[2],
                              "model": fields[3], "votes": int(fields[4]),
                              "max_share": float(fields[5]) if len(fields) > 5 else 0.25,
                              "max_tokens": cfg["cascade"]["max_tokens"]}
        else:
            raise SystemExit(f"unknown configuration part {part!r}")
    return cfg, job


async def naive(transport, config, job: Job, truth: dict[str, int], cap: int) -> dict:
    """One call per task with the same retry policy and concurrency as the swarm."""
    swarm = Swarm(config, transport)
    usage = Usage()
    masks: dict[str, int] = {}
    system = demo.naive_system(job.labels, job.instruction)
    model = config["models"]["worker"]
    profile = {**model_profile(config, model), "prefill": False}
    for key in ("max_tokens_margin", "batch_size"):
        profile.pop(key, None)

    async def one(task_id: str, text: str) -> None:
        try:
            reply = await swarm.call(Request(model, system, text, cap, profile=profile), usage)
        except TransportError as exc:
            usage.problems.append(str(exc)[:120])
            return
        try:
            body = reply.text[reply.text.index("{"):reply.text.rindex("}") + 1]
            masks[task_id] = codec.encode_bitmask(
                {k: bool(v) for k, v in json.loads(body).items()}, job.labels)
        except ValueError as exc:
            usage.problems.append(f"{exc}: {reply.text[:60]!r}")

    await asyncio.gather(*(one(tid, text) for tid, text in job.tasks))
    return {"total_tokens": usage.total_tokens, "exact": _exact(masks, truth), "of": len(truth),
            "usage": _usage(usage), "accuracy": _accuracy(masks, truth, len(job.labels))}


async def floor(transport, config, job: Job, truth: dict[str, int]) -> dict:
    """One token-floor run, with the cascade's work reported separately."""
    result = await Swarm(config, transport, log=lambda message: None).run(job)
    first = {**result.masks, **result.first_pass}
    wrong_first = {tid for tid, mask in truth.items() if first.get(tid) != mask}
    report = {
        "total_tokens": result.usage.total_tokens + result.cascade_usage.total_tokens,
        "exact": _exact(result.masks, truth), "of": len(truth),
        "prefix_estimate": codec.estimate_tokens(static_prefix(job, config)),
        "usage": _usage(result.usage),
        "accuracy": _accuracy(result.masks, truth, len(job.labels)),
        "wrong": sorted(tid for tid, mask in truth.items() if result.masks.get(tid) != mask),
    }
    if result.flagged:
        escalated = set(result.escalated)
        report["cascade"] = {
            "usage": _usage(result.cascade_usage),
            "first_pass_exact": len(truth) - len(wrong_first),
            "signals": {name: {"flagged": len(ids), "caught": len(wrong_first & set(ids)),
                               "missed": len(wrong_first - set(ids))}
                        for name, ids in result.flagged.items()},
            "escalated": len(escalated),
            "fixed": sum(tid in wrong_first and result.masks.get(tid) == truth[tid]
                         for tid in escalated),
            "broken": sum(tid not in wrong_first and result.masks.get(tid) != truth[tid]
                          for tid in escalated),
        }
    return report


async def probe(transport, config, job: Job, prefill: bool) -> dict:
    """One raw batch call, to see how prefill, the stop sequence and the cap behave."""
    cfg = copy.deepcopy(config)
    cfg["model_profiles"]["default"]["prefill"] = prefill
    swarm = Swarm(cfg, transport)
    inputs = [codec.canonicalize(text) for _, text in job.tasks[:cfg["batching"]["batch_size"]]]
    request = swarm.request(static_prefix(job, cfg), inputs, cfg["models"]["worker"], job.labels)
    try:
        reply = await transport.complete(request)
    except TransportError as exc:
        return {"error": str(exc)[:300]}
    return {"text": reply.text, "in": reply.input_tokens, "out": reply.output_tokens,
            "max_tokens": request.max_tokens, "truncated": reply.truncated,
            "estimated_in": codec.estimate_tokens(request.static + request.user)}


async def main_async(args: argparse.Namespace) -> dict:
    config = load_config()
    config["models"]["worker"] = args.model
    config["models"]["orchestrator"] = args.orchestrator or args.model
    config["concurrency"]["max_in_flight"] = args.parallel
    if not args.shipped_profile:
        config["output"]["max_tokens_margin"] = args.margin
    config["cascade"]["max_tokens"] = args.cascade_max_tokens
    profile = {"prefill": False, "extra_body": json.loads(args.extra_body),
               "max_tokens_param": args.max_tokens_param}
    if not args.shipped_profile:
        config["model_profiles"] = {"default": profile}
    if args.orchestrator and not args.shipped_profile:
        config["model_profiles"][args.orchestrator] = {
            "prefill": False, "extra_body": json.loads(args.orchestrator_extra_body)}
    job, truth, examples = load_set(args.set, args)
    transport = OpenAICompatTransport(args.base_url, args.api_key_env)

    report: dict = {"model": args.model, "set": args.set, "tasks": len(job.tasks),
                    "checks": len(job.labels), "runs": {}}
    if args.probe:
        report["probe_prefill"] = await probe(transport, config, job, True)
        report["probe_no_prefill"] = await probe(transport, config, job, False)
    for name in args.configs.split(","):
        for _ in range(args.runs):
            if name == "naive":
                run = await naive(transport, config, job, truth, args.naive_max_tokens)
            else:
                cfg, shaped = apply(name.split("+"), config, job, examples)
                run = await floor(transport, cfg, shaped, truth)
            report["runs"].setdefault(name, []).append(run)
            print(f"{name}: {run['exact']}/{run['of']} exact, {run['total_tokens']} tokens",
                  file=sys.stderr, flush=True)
            if args.out:
                Path(args.out).write_text(json.dumps(report, indent=1), encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--extra-body", default="{}", help="JSON merged into every worker request")
    parser.add_argument("--shipped-profile", action="store_true",
                        help="use config.yaml's model profile for --model instead of the flags")
    parser.add_argument("--orchestrator", help="model for cascade:...:orchestrator escalations")
    parser.add_argument("--orchestrator-extra-body", default="{}")
    parser.add_argument("--max-tokens-param", default="max_tokens")
    parser.add_argument("--margin", type=float, default=1.5,
                        help="output cap multiplier; reasoning models need far more")
    parser.add_argument("--cascade-max-tokens", type=int, default=600)
    parser.add_argument("--naive-max-tokens", type=int, default=300)
    parser.add_argument("--set", choices=("basic", "hard"), default="basic")
    parser.add_argument("--configs", default="naive,floor,int",
                        help="comma-separated configurations (see the module docstring)")
    parser.add_argument("--runs", type=int, default=1, help="repeats of every configuration")
    parser.add_argument("--tasks", type=int, default=30, help="basic set: tasks")
    parser.add_argument("--unique", type=int, default=20, help="basic set: distinct snippets")
    parser.add_argument("--checks", type=int, default=4, help="basic set: checks")
    parser.add_argument("--parallel", type=int, default=4)
    parser.add_argument("--probe", action="store_true", help="also send one raw batch each way")
    parser.add_argument("--out", help="rewrite this JSON file after every run")
    print(json.dumps(asyncio.run(main_async(parser.parse_args())), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
