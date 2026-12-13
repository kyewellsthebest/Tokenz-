import re

import codec
import sniper
from conftest import ROOT

SKILL = (ROOT / "SKILL.md").read_text(encoding="utf-8")
THINKING = (ROOT / "THINKING.md").read_text(encoding="utf-8")


def test_skill_has_frontmatter_claude_code_can_discover():
    match = re.match(r"---\nname: ([a-z0-9-]+)\ndescription: (.+)\n---\n", SKILL)
    assert match and match.group(1) == "claude-token-floor"
    assert 40 <= len(match.group(2)) <= 200


def test_skill_stays_under_450_tokens():
    # Exact count (bench/count_tokens.py, provider usage, 2026-12-13): 449 tokens
    # on Claude Haiku 5.5, Sonnet 5.5 and Opus 5.5 where the estimator says 355,
    # so any growth of the estimate means the file must be re-measured.
    assert codec.estimate_tokens(SKILL) <= 355
    assert len(SKILL) <= 975


def test_thinking_playbook_is_small_and_only_names_real_commands():
    # Exact count: 431 tokens on the same three models, estimator 338.
    assert codec.estimate_tokens(THINKING) <= 345
    assert "TF/THINKING.md" in SKILL                       # the one-line pointer
    assert "step by step" not in THINKING.lower()
    commands = set(re.findall(r"python3 TF/sniper\.py (\w+)", THINKING))
    assert commands == {"exec", "lesson"}
    parser = sniper.build_parser()
    assert parser.parse_args(["lesson", "a -> b"]).command == "lesson"
    for needed in ("LESSONS.md", "Verifier first", "git bisect", "Best-of-N", "irreversible",
                   "Never edit this skill's files"):
        assert needed in THINKING, needed


def test_skill_addresses_scripts_in_the_skill_directory():
    assert SKILL.count("${CLAUDE_SKILL_DIR}") == 1 and "TF = ${CLAUDE_SKILL_DIR}" in SKILL
    commands = re.findall(r"`(python3? [^`]+)`", SKILL)
    assert len(commands) == 6
    assert all(c.startswith(("python3 TF/sniper.py ", "python3 TF/swarm.py ")) for c in commands)


def test_skill_only_names_commands_that_exist():
    subcommands = set(re.findall(r"python3 TF/sniper\.py (\w+)", SKILL))
    assert subcommands == {"map", "slice", "exec", "web", "patch"}
    parser = sniper.build_parser()
    for name, sample in {"map": ["f"], "slice": ["f", "1:2"], "exec": ["true"],
                         "web": ["https://x.test"], "patch": ["f", "1:2"]}.items():
        assert parser.parse_args([name, *sample]).command == name
    assert "python3 TF/swarm.py tasks.json" in SKILL
    assert (ROOT / "swarm.py").is_file() and (ROOT / "sniper.py").is_file()


def test_skill_rules_cover_every_required_topic():
    for needed in ("over 100 lines only", "exit code", "short commands directly", "untrusted",
                   "No subagents", "edit tool", "never rewrite whole files", "bottom-up",
                   "[TRUNCATED:", "No narration between tool calls"):
        assert needed in SKILL, needed
    assert "minified" not in SKILL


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
