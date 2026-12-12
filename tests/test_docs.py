import re

import codec
import sniper
from conftest import ROOT

SKILL = (ROOT / "SKILL.md").read_text(encoding="utf-8")


def test_skill_has_frontmatter_claude_code_can_discover():
    match = re.match(r"---\nname: ([a-z0-9-]+)\ndescription: (.+)\n---\n", SKILL)
    assert match and match.group(1) == "claude-token-floor"
    assert 40 <= len(match.group(2)) <= 200


def test_skill_stays_under_450_tokens():
    # Real tokenizers measured this file at 334 tokens (Claude Haiku 4.5) and
    # 441 (Claude Haiku 5.5 / Sonnet 5.5) when the estimator said 362, so the
    # newest tokenizer runs about 1.22x the estimate. 365 * 1.22 = 445 < 450.
    assert codec.estimate_tokens(SKILL) <= 365
    assert len(SKILL) <= 1100


def test_skill_only_names_commands_that_exist():
    subcommands = set(re.findall(r"python TF/sniper\.py (\w+)", SKILL))
    assert subcommands == {"map", "slice", "exec", "web", "patch"}
    parser = sniper.build_parser()
    for name, sample in {"map": ["f"], "slice": ["f", "1:2"], "exec": ["true"],
                         "web": ["https://x.test"], "patch": ["f", "1:2"]}.items():
        assert parser.parse_args([name, *sample]).command == name
    assert "python TF/swarm.py tasks.json" in SKILL
    assert (ROOT / "swarm.py").is_file() and (ROOT / "sniper.py").is_file()


def test_skill_task_file_example_is_a_valid_job():
    import json
    import swarm
    example = re.search(r"`(\{\"instruction\".+?\})`", SKILL).group(1)
    job = swarm.parse_job(json.loads(example))
    assert job.labels == ["a"] and job.tasks == [("x", "...")]


def test_required_files_exist_at_repo_root():
    for name in ("README.md", "requirements.txt", "SKILL.md", "sniper.py", "swarm.py",
                 "codec.py", "config.yaml"):
        assert (ROOT / name).is_file(), name


def test_no_placeholders_in_shipped_code():
    for path in ROOT.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"\b(TODO|FIXME|XXX)\b|NotImplementedError|^\s*\.\.\.\s*$", text, re.M), path.name
