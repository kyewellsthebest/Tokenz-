"""Live benchmark against any OpenAI-compatible endpoint. Spends real tokens.

    python bench/live_bench.py --base-url https://openrouter.ai/api/v1 \
        --model anthropic/claude-haiku-5.5 --extra-body '{"reasoning":{"enabled":false}}'

Runs the same labelled audit tasks through the naive pipeline (one call per
task, JSON-object answers) and the token-floor pipeline (dedup + batch +
compact answers), then prints provider-reported token usage and accuracy for each as
one JSON object. Ground truth comes from ``demo.oracle``.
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
from swarm import Job, Swarm, Usage, load_config, static_prefix  # noqa: E402
from transports import OpenAICompatTransport, Request, TransportError  # noqa: E402


def _usage(usage: Usage) -> dict:
    return {"calls": usage.calls, "in": usage.input_tokens, "out": usage.output_tokens,
            "total": usage.total_tokens, "retries": usage.retries, "splits": usage.splits,
            "rejected": usage.problems[:4]}


def _accuracy(masks: dict[str, int], truth: dict[str, int], labels: int) -> dict:
    exact = sum(masks.get(tid) == mask for tid, mask in truth.items())
    flags = sum(labels - bin(masks[tid] ^ mask).count("1") if tid in masks else 0
                for tid, mask in truth.items())
    return {"exact": f"{exact}/{len(truth)}", "flags": f"{flags}/{len(truth) * labels}",
            "unanswered": sum(tid not in masks for tid in truth)}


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


async def naive(transport, config, job: Job, truth: dict[str, int], cap: int) -> dict:
    """One call per task with the same retry policy and concurrency as the swarm."""
    swarm = Swarm(config, transport)
    usage = Usage()
    masks: dict[str, int] = {}
    system = demo.naive_system(job.labels)
    model = config["models"]["worker"]
    profile = {**config["model_profiles"]["default"], "prefill": False}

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
    return {"usage": _usage(usage), "accuracy": _accuracy(masks, truth, len(job.labels))}


async def floor(transport, config, job: Job, truth: dict[str, int], **overrides) -> dict:
    cfg = copy.deepcopy(config)
    for dotted, value in overrides.items():
        section, key = dotted.split("__")
        cfg[section][key] = value
    result = await Swarm(cfg, transport).run(job)
    return {"usage": _usage(result.usage), "unique": result.unique,
            "accuracy": _accuracy(result.masks, truth, len(job.labels))}


async def main_async(args: argparse.Namespace) -> dict:
    config = load_config()
    config["models"]["worker"] = args.model
    config["concurrency"]["max_in_flight"] = args.parallel
    config["output"]["encoding"] = args.encoding
    config["output"]["max_tokens_margin"] = args.margin
    profile = {"prefill": args.prefill, "extra_body": json.loads(args.extra_body),
               "max_tokens_param": args.max_tokens_param}
    config["model_profiles"] = {"default": profile}
    labels = demo.LABELS[:args.checks]
    job, truth = demo.build_job(args.tasks, args.unique, labels=labels)
    transport = OpenAICompatTransport(args.base_url, args.api_key_env)

    report: dict = {"model": args.model, "tasks": args.tasks, "unique": args.unique,
                    "checks": args.checks, "encoding": args.encoding}
    report["probe_prefill"] = await probe(transport, config, job, True)
    report["probe_no_prefill"] = await probe(transport, config, job, False)
    if args.probe_only:
        return report
    report["floor"] = await floor(transport, config, job, truth)
    report["floor_int"] = await floor(transport, config, job, truth, output__encoding="int")
    report["floor_interning"] = await floor(transport, config, job, truth,
                                            interning__enabled=True)
    report["naive"] = await naive(transport, config, job, truth, args.naive_max_tokens)
    before, after = report["naive"]["usage"]["total"], report["floor"]["usage"]["total"]
    report["reduction_total_tokens"] = f"{100 * (before - after) / before:.1f}%"
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY")
    parser.add_argument("--prefill", action="store_true", help="send the '[' assistant prefill")
    parser.add_argument("--extra-body", default="{}", help="JSON merged into every request body")
    parser.add_argument("--max-tokens-param", default="max_tokens")
    parser.add_argument("--encoding", choices=("names", "int"), default="names")
    parser.add_argument("--margin", type=float, default=1.5,
                        help="output cap multiplier; reasoning models need far more")
    parser.add_argument("--naive-max-tokens", type=int, default=300)
    parser.add_argument("--tasks", type=int, default=30)
    parser.add_argument("--unique", type=int, default=20)
    parser.add_argument("--checks", type=int, default=4)
    parser.add_argument("--parallel", type=int, default=4)
    parser.add_argument("--probe-only", action="store_true")
    print(json.dumps(asyncio.run(main_async(parser.parse_args())), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
