import ast
import re
import sys

import pytest

from conftest import ROOT

sys.path.insert(0, str(ROOT / "bench"))

import hard_set  # noqa: E402
import live_bench  # noqa: E402
import swarm  # noqa: E402


def test_hard_set_is_64_distinct_valid_python_snippets():
    items = hard_set.build()
    assert len(items) == 64 and len({code for _, code, _ in items}) == 64
    assert len({tid for tid, _, _ in items}) == 64
    for _, code, mask in items:
        ast.parse(code)
        assert 0 <= mask < 1 << len(hard_set.LABELS)
    assert hard_set.build() == items                         # deterministic


# An independent statement of each definition, to cross-check the constructed truth.
_INDEPENDENT = {
    "bare_except": lambda code: bool(re.search(r"^\s*except\s*:", code, re.M)),
    "eval_call": lambda code: any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "eval"
        for node in ast.walk(ast.parse(code))),
    "hardcoded_secret": lambda code: bool(re.search(r"\"(sk_live_|ghp_|Tr0ub4dor)", code)),
    "sql_concat": lambda code: bool(re.search(
        r"(SELECT|DELETE)[^\n]*(\" \+ \w|\{\w+\}|\" % \w)", code)),
    "mutable_default": lambda code: any(
        isinstance(default, (ast.List, ast.Dict, ast.Set))
        or (isinstance(default, ast.Call) and getattr(default.func, "id", "") in ("list", "dict", "set"))
        for node in ast.walk(ast.parse(code)) if isinstance(node, ast.FunctionDef)
        for default in node.args.defaults + node.args.kw_defaults if default is not None),
    "no_timeout": lambda code: any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and getattr(node.func.value, "id", "") == "requests"
        and not any(k.arg == "timeout" for k in node.keywords)
        for node in ast.walk(ast.parse(code))),
}


def test_hard_set_ground_truth_agrees_with_an_independent_oracle():
    for tid, code, mask in hard_set.build():
        for bit, label in enumerate(hard_set.LABELS):
            assert _INDEPENDENT[label](code) == bool(mask >> bit & 1), (tid, label, code)


def test_hard_set_is_full_of_near_misses():
    positives = sum(bin(mask).count("1") for _, _, mask in hard_set.build())
    fragments = 64 * 4
    assert 0.35 < positives / fragments < 0.65              # about half the fragments are traps


def test_hard_set_examples_form_a_valid_job_and_do_not_leak_test_items():
    examples = hard_set.examples()
    job = swarm.parse_job({"instruction": hard_set.INSTRUCTION, "labels": hard_set.LABELS,
                           "tasks": [{"id": "x", "input": "pass"}], "examples": examples})
    assert len(job.examples) == 3
    codes = {code for _, code, _ in hard_set.build()}
    for example in examples:
        ast.parse(example["input"])
        assert example["input"] not in codes
        for label in hard_set.LABELS:
            assert _INDEPENDENT[label](example["input"]) == (label in example["true"])


def test_bench_configuration_names():
    config = swarm.load_config()
    job = swarm.Job("x", hard_set.LABELS, [("a", "b")])
    cfg, shaped = live_bench.apply(["letters", "bs20", "examples"], config, job, hard_set.examples())
    assert cfg["output"]["encoding"] == "letters" and cfg["batching"]["batch_size"] == 20
    assert len(shaped.examples) == 3 and config["batching"]["batch_size"] == 10    # original untouched
    cfg, _ = live_bench.apply(["cascade:disagree,split:reason:orchestrator:3:0.5"], config, job, [])
    assert swarm.cascade_settings(cfg) == {"signals": ["disagree", "split"], "mode": "reason",
                                           "model": "orchestrator", "votes": 3, "max_share": 0.5,
                                           "max_tokens": config["cascade"]["max_tokens"]}
    cfg, _ = live_bench.apply(["signals"], config, job, [])
    assert swarm.cascade_settings(cfg)["signals"] == list(swarm.SIGNALS)
    with pytest.raises(SystemExit):
        live_bench.apply(["nonsense"], config, job, [])
