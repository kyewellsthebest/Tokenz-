import os
import stat
import subprocess
import sys

import pytest

import codec
import jsmap
import logfilter
import sniper
from conftest import ROOT

SAMPLES = ROOT / "tests" / "samples"


def cli(*args, cwd=None, stdin=None):
    done = subprocess.run([sys.executable, str(ROOT / "sniper.py"), *args],
                          capture_output=True, text=True, cwd=cwd, input=stdin, timeout=60)
    return done.returncode, done.stdout, done.stderr


# -- map: Python ------------------------------------------------------------ #

def test_map_python_outline_is_exact():
    assert sniper.cmd_map(str(SAMPLES / "sample.py")).split("\n")[1:] == [
        "import os, sys",
        "from __future__ import annotations",
        "from dataclasses import dataclass",
        "from typing import Iterable, Optional",
        "def modern() -> bool [13:14]",
        "class Point(tuple, metaclass=type) [17:30]",
        "  def norm(self) -> float [22:24]",
        "  async def load(path: str, *, strict: bool=False, **extra) -> 'Point' [26:30]",
        "    def parse(raw) [28:29]",
        "def walk(root: str, *patterns: str, depth: int=3) -> Iterable[str] [33:35]",
        "def bare(a, b=1, /, c=2, *args, d, **kw) [38:38]",
    ]


def test_map_ranges_match_the_source_lines():
    lines = (SAMPLES / "sample.py").read_text().split("\n")
    assert lines[17 - 1].startswith("@dataclass") and lines[30 - 1].strip() == "return parse(path)"
    assert lines[33 - 1].startswith("def walk") and lines[35 - 1].strip() == "yield name"


def test_map_header_reports_path_lines_and_engine():
    header = sniper.cmd_map(str(SAMPLES / "sample.py")).split("\n")[0]
    assert header.endswith("sample.py 38 lines (ast)")


def test_map_python_with_syntax_error_falls_back_to_indentation(tmp_path):
    broken = tmp_path / "broken.py"
    broken.write_text("class A:\n    def f(self):\n        return (\n\ndef g(x):\n    return x\n")
    out = sniper.cmd_map(str(broken)).split("\n")
    assert "regex; syntax error at line" in out[0]
    assert out[1:] == ["class A [1:3]", "  def f(self) [2:3]", "def g(x) [5:6]"]


# -- map: JS / TS ----------------------------------------------------------- #

JS_EXPECTED = [
    "import fs from 'fs' [2:2]",
    'import { join, resolve } from "path" [3:3]',
    "export class Cache extends Map [9:34]",
    "  constructor(limit = 10) [12:15]",
    "  get size2() [17:19]",
    "  async fetch(key, { retries = 3 } = {}) [21:29]",
    "  static *keysOf(obj) [31:33]",
    "export function add(a, b) [36:38]",
    "async function* stream(source) [40:44]",
    "export const double = (x) => [46:46]",
    "const compose = (f, g) => [48:50]",
    "export default function main(argv) [52:57]",
    "  function inner() [53:55]",
]
TS_EXPECTED = [
    'import type { Request, Response } from "express" [1:1]',
    'import { Injectable, Logger, } from "@nestjs/common" [2:5]',
    "export interface User [7:11]",
    "export type Handler [13:13]",
    "type Pair [15:18]",
    "export enum Role [20:23]",
    "export abstract class Repo<T extends { id: number }> implements Iterable<T> [25:43]",
    "  constructor(private readonly logger: Logger) [28:28]",
    "  public async find(id: number): Promise<T | undefined> [30:32]",
    "  protected abstract validate(item: T): boolean [34:34]",
    "  static create<U extends { id: number }>(logger: Logger): Repo<U> [36:38]",
    "  *[Symbol.iterator](): Iterator<T> [40:42]",
    "export function isUser(value: unknown): value is User [45:47]",
    "export const toUser = async (raw: Record<string, unknown>): Promise<User> => [49:51]",
    "declare function legacy(x: number): void [53:53]",
]


def render(entries):
    return [f"{'  ' * e.depth}{e.text} [{e.start}:{e.end}]" for e in entries]


@pytest.mark.parametrize("name,expected", [("sample.js", JS_EXPECTED), ("sample.ts", TS_EXPECTED)])
def test_js_scanner_outline_without_any_dependency(name, expected):
    source = (SAMPLES / name).read_text()
    assert render(jsmap._scan_outline(source)) == expected


@pytest.mark.parametrize("name,expected", [("sample.js", JS_EXPECTED), ("sample.ts", TS_EXPECTED)])
def test_js_tree_sitter_outline_matches_the_scanner(name, expected):
    pytest.importorskip("tree_sitter")
    source = (SAMPLES / name).read_text()
    entries = jsmap._tree_sitter_outline(source, "." + name.rsplit(".", 1)[1])
    if entries is None:
        pytest.skip("tree-sitter grammar not installed")
    assert render(entries) == expected


def test_js_outline_falls_back_when_tree_sitter_is_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "tree_sitter", None)
    entries, engine = jsmap.outline((SAMPLES / "sample.js").read_text(), ".js")
    assert engine == "scanner" and render(entries) == JS_EXPECTED


def test_js_mask_blanks_braces_in_strings_comments_regex_and_templates():
    source = 'a = "}{"; // }\nb = /[{}]+/g; /* { */ c = `x ${ {k: `}`}.k } }`; {real}'
    masked = jsmap.mask(source)
    assert len(masked) == len(source)
    assert masked.count("{") - masked.count("}") == 0
    assert "{real}" in masked and masked.count("\n") == 1


def test_map_markdown_and_unsupported(tmp_path):
    doc = tmp_path / "doc.md"
    doc.write_text("# Title\nintro\n## A\ntext\ntext\n## B\nend\n")
    assert sniper.cmd_map(str(doc)).split("\n")[1:] == ["# Title [1:2]", "## A [3:5]", "## B [6:7]"]
    other = tmp_path / "data.csv"
    other.write_text("a,b\n1,2\n")
    with pytest.raises(sniper.SniperError, match="use: slice .*data.csv 1:2"):
        sniper.cmd_map(str(other))


# -- slice ------------------------------------------------------------------ #

@pytest.fixture
def ten(tmp_path):
    path = tmp_path / "ten.txt"
    path.write_text("".join(f"line{i}\n" for i in range(1, 11)))
    return path


def test_slice_returns_only_requested_lines_numbered(ten):
    assert sniper.cmd_slice(str(ten), "3:5") == "3|line3\n4|line4\n5|line5"
    assert sniper.cmd_slice(str(ten), "10:10") == "10|line10"
    assert sniper.cmd_slice(str(ten), "1:1") == "1|line1"


def test_slice_clamps_end_to_eof(ten):
    out = sniper.cmd_slice(str(ten), "9:500")
    assert out == f"9|line9\n10|line10\n[end clamped: {ten} has 10 lines]"
    assert "clamped" not in sniper.cmd_slice(str(ten), "9:10")


@pytest.mark.parametrize("spec,reason", [
    ("11:12", "has 10 lines"), ("0:3", "need 1 <= start"), ("5:2", "need 1 <= start"),
    ("3", "expected <start>:<end>"), ("a:b", "expected <start>:<end>"), ("-1:4", "expected"),
])
def test_slice_rejects_bad_ranges(ten, spec, reason):
    with pytest.raises(sniper.SniperError, match=reason):
        sniper.cmd_slice(str(ten), spec)


def test_slice_handles_crlf_missing_final_newline_and_binary(tmp_path):
    crlf = tmp_path / "crlf.txt"
    crlf.write_bytes(b"a\r\nb\r\nc")
    assert sniper.cmd_slice(str(crlf), "1:3") == "1|a\n2|b\n3|c"
    binary = tmp_path / "bin.dat"
    binary.write_bytes(b"\x00\x01\x02")
    with pytest.raises(sniper.SniperError, match="binary"):
        sniper.cmd_slice(str(binary), "1:1")
    with pytest.raises(sniper.SniperError, match="not a file"):
        sniper.cmd_slice(str(tmp_path / "missing.txt"), "1:1")


def test_slice_cli_exit_codes(ten):
    assert cli("slice", str(ten), "2:3") == (0, "2|line2\n3|line3\n", "")
    code, out, _ = cli("slice", str(ten), "99:100")
    assert code == 2 and out.startswith("error: ")


# -- circuit breaker -------------------------------------------------------- #

def test_breaker_passes_small_output_through_untouched():
    text = "short\noutput"
    assert sniper.breaker(text, 1200) is text


@pytest.mark.parametrize("limit", [60, 300, 1200])
def test_breaker_caps_tokens_and_keeps_head_and_tail(limit):
    lines = [f"row {i} of the table with some words" for i in range(5000)]
    out = sniper.breaker("\n".join(lines), limit)
    assert codec.estimate_tokens(out) <= limit
    kept = out.split("\n")
    assert kept[0] == lines[0] and kept[-2] == lines[-1]
    assert kept[-1] == "[TRUNCATED: use narrower slice]"
    assert any(line.startswith("[... ") and "lines omitted" in line for line in kept)
    head = kept[:kept.index(next(l for l in kept if l.startswith("[... ")))]
    assert head == lines[:len(head)]  # the middle is what went missing


def test_breaker_default_limit_is_1200_tokens():
    assert sniper.DEFAULT_LIMIT == 1200
    out = sniper.breaker("\n".join(f"word{i} " * 8 for i in range(2000)))
    assert 900 <= codec.estimate_tokens(out) <= 1200


def test_breaker_handles_one_enormous_line():
    out = sniper.breaker("x" * 10 + "abc def " * 50_000 + "THE END", 200)
    assert codec.estimate_tokens(out) <= 200
    assert out.startswith("xxxxxxxxxx") and "THE END" in out and "chars omitted" in out
    assert out.endswith("[TRUNCATED: use narrower slice]")


def test_breaker_handles_many_enormous_lines():
    out = sniper.breaker("\n".join(["word " * 3000] * 10), 150)
    assert codec.estimate_tokens(out) <= 150 and "[TRUNCATED" in out


def test_every_subcommand_output_goes_through_the_breaker(tmp_path):
    big = tmp_path / "big.py"
    big.write_text("".join(f"def function_number_{i}(argument_one, argument_two): pass\n"
                           for i in range(3000)))
    for args in (("map", str(big)), ("slice", str(big), "1:3000"),
                 ("exec", f"cat {big}"), ("exec", "--", "cat", str(big))):
        code, out, _ = cli(*args)
        assert code == 0
        assert codec.estimate_tokens(out) <= 1200, args
        assert "[TRUNCATED: " in out.rstrip().split("\n")[-1]
    code, out, _ = cli("--max-tokens", "100", "slice", str(big), "1:3000")
    assert codec.estimate_tokens(out) <= 100


# -- exec ------------------------------------------------------------------- #

def py(code):
    return ["--", sys.executable, "-c", code]


def test_exec_success_shows_output_and_exit_zero():
    assert cli("exec", "echo hello && echo world") == (0, "exit=0\nhello\nworld\n", "")


@pytest.mark.parametrize("status", [1, 3, 42, 255])
def test_exec_preserves_the_exit_code(status):
    code, out, _ = cli("exec", f"echo before; exit {status}")
    assert code == status and out == f"exit={status}\nbefore\n"


def test_exec_argv_form_does_not_use_a_shell(tmp_path):
    marker = tmp_path / "pwned"
    code, out, _ = cli("exec", "--", "echo", f"$(touch {marker}); x && y")
    assert code == 0 and "$(touch" in out and not marker.exists()


def test_exec_captures_stderr_and_closes_stdin():
    code, out, _ = cli("exec", *py("import sys; print('E', file=sys.stderr); print(repr(sys.stdin.read()))"))
    assert code == 0 and "E" in out and "''" in out


def test_exec_strips_ansi_and_carriage_return_progress():
    noisy = (r"import sys; w=sys.stdout.write; "
             r"w('\x1b[1;31mred\x1b[0m plain \x1b]0;title\x07\x1b[2K\n'); "
             r"w('10%\r50%\r100% done\n'); w('\x1b[32mok\x1b[39m\x08\n')")
    code, out, _ = cli("exec", *py(noisy))
    assert out == "exit=0\nred plain\n100% done\nok\n"
    assert "\x1b" not in out and "\r" not in out


def test_exec_collapses_repeated_lines_and_blocks():
    code, out, _ = cli("exec", *py("print('same\\n' * 500 + 'a\\nb\\n' * 40 + 'end')"))
    assert out == ("exit=0\nsame\n  [previous line repeated x500]\n"
                   "a\nb\n  [previous 2-line block repeated x40]\nend\n")


PYTEST_LOG = """\
============================= test session starts ==============================
collected 5 items

test_x.py::test_one PASSED                                               [ 20%]
test_x.py::test_two PASSED                                               [ 40%]
test_x.py::test_bad FAILED                                               [ 60%]
test_x.py::test_three PASSED                                             [ 80%]
test_x.py::test_worse FAILED                                             [100%]

=================================== FAILURES ===================================
___________________________________ test_bad ___________________________________

    def test_bad():
>       assert 1 == 2
E       assert 1 == 2

test_x.py:9: AssertionError
__________________________________ test_worse __________________________________

    def test_worse():
>       raise RuntimeError("second failure")
E       RuntimeError: second failure

test_x.py:12: RuntimeError
=========================== short test summary info ============================
FAILED test_x.py::test_bad - assert 1 == 2
FAILED test_x.py::test_worse - RuntimeError: second failure
========================= 2 failed, 3 passed in 0.03s ==========================
"""


def test_compress_failing_pytest_keeps_first_failure_and_summary():
    out = logfilter.compress(PYTEST_LOG, 1)
    lines = out.split("\n")
    assert lines[0] == "exit=1 | 3 passing lines hidden | first of 2 failures"
    assert "PASSED" not in out
    assert ">       assert 1 == 2" in out and "test_x.py:9: AssertionError" in out
    assert 'raise RuntimeError("second failure")' in out        # within 5 lines of context
    assert "FAILED test_x.py::test_worse" not in out            # beyond the context window
    assert lines[-1].startswith("========================= 2 failed, 3 passed")


def test_compress_first_failure_block_has_five_lines_of_context():
    log = "\n".join([f"pre {i}" for i in range(20)]
                    + ["Traceback (most recent call last):", '  File "a.py", line 1, in <module>',
                       "    boom()", "ValueError: nope"]
                    + [f"post {i}" for i in range(20)])
    lines = logfilter.compress(log, 1).split("\n")
    assert lines[0] == "exit=1"
    assert lines[1:6] == [f"pre {i}" for i in range(15, 20)]
    assert lines[6] == "Traceback (most recent call last):" and lines[9] == "ValueError: nope"
    assert lines[10:15] == [f"post {i}" for i in range(5)]
    assert lines[15:] == ["[... 15 lines ...]", "post 19"]


def test_compress_success_strips_passing_lines_only():
    log = "collected 2 items\ntest_a.py::test_x PASSED   [ 50%]\ntest_a.py .. [100%]\n2 passed in 0.01s\n"
    assert logfilter.compress(log, 0) == "exit=0 | 2 passing lines hidden\ncollected 2 items\n2 passed in 0.01s"
    for runner_line in ("test_add (tests.T) ... ok", "  \u2713 adds numbers (3 ms)", "--- PASS: TestAdd (0.00s)",
                        "ok  \tgithub.com/x/y\t0.012s", "test tests::it_works ... ok", "ok 3 - parses"):
        assert logfilter.compress(runner_line + "\nkept", 0) == "exit=0 | 1 passing lines hidden\nkept"
    assert logfilter.compress("PASSED the salt\nok then", 0) == "exit=0\nPASSED the salt\nok then"


def test_compress_failure_without_marker_keeps_everything():
    assert logfilter.compress("3 files differ\nno marker here", 1) == "exit=1\n3 files differ\nno marker here"


@pytest.mark.parametrize("line", [
    "src/main.c:10:5: error: expected ';' before 'return'", "error[E0308]: mismatched types",
    "FAIL: test_x (tests.T)", "--- FAIL: TestAdd (0.00s)", "  \u2715 adds numbers (5 ms)",
    "npm ERR! code ELIFECYCLE", "panic: runtime error: index out of range",
    "TypeError: undefined is not a function", "ERROR: Could not find a version",
])
def test_failure_markers_from_common_toolchains(line):
    log = "\n".join(["noise"] * 30 + [line] + ["after"] * 30)
    out = logfilter.compress(log, 1)
    assert line in out and len(out.split("\n")) < 25


def test_exec_real_failing_pytest_run(tmp_path):
    (tmp_path / "test_real.py").write_text(
        "def test_ok(): assert True\n"
        "def test_bad():\n    value = {'a': 1}\n    assert value['a'] == 2, 'wrong value'\n")
    code, out, _ = cli("exec", f"{sys.executable} -m pytest -v --color=yes -p no:cacheprovider test_real.py",
                       cwd=tmp_path)
    assert code == 1
    first = out.split("\n")[0]
    assert first.startswith("exit=1 | 1 passing lines hidden | full log ")
    assert "\x1b" not in out and "test_ok PASSED" not in out
    assert "AssertionError: wrong value" in out and "1 failed, 1 passed" in out
    log = first.split("full log ")[1].split(" (")[0]
    assert "test_ok" in open(log).read()        # nothing is lost: the raw log is on disk


def test_exec_huge_output_is_bounded_and_code_preserved():
    code, out, _ = cli("exec", *py("import sys\nfor i in range(200000): print('row', i, 'x' * 30)\nsys.exit(7)"))
    assert code == 7
    assert codec.estimate_tokens(out) <= 1200
    lines = out.rstrip().split("\n")
    assert lines[0] == "exit=7" and lines[1].startswith("row 0 ") and lines[-2].startswith("row 199999 ")
    assert lines[-1].startswith("[TRUNCATED: full log ") and "slice" in lines[-1]


def test_exec_timeout_kills_the_process_group():
    code, out, _ = cli("exec", "--timeout", "1", "sleep 30 & sleep 30")
    assert code == 124 and "killed after 1s timeout" in out


def test_exec_missing_program_and_signal_exit():
    code, out, _ = cli("exec", "--", "definitely-not-a-real-program")
    assert (code, out) == (127, "exit=127\ncommand not found: definitely-not-a-real-program\n")
    code, out, _ = cli("exec", "--", "echo $HOME")       # one argv word is still not a shell line
    assert code == 127 and "command not found: echo $HOME" in out
    code, out, _ = cli("exec", "kill -9 $$")
    assert code == 137 and out.startswith("exit=137")
    code, out, _ = cli("exec")
    assert code == 2 and "exec needs a command" in out


def test_log_directory_is_private_and_pruned(tmp_path, monkeypatch):
    monkeypatch.setattr(logfilter.tempfile, "gettempdir", lambda: str(tmp_path))
    for i in range(logfilter.KEEP_LOGS + 15):
        logfilter.new_log("exec", str(i), ".log").write_text("x")
    directory = logfilter.log_dir()
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert len(list(directory.glob("exec-*"))) == logfilter.KEEP_LOGS


# -- patch ------------------------------------------------------------------ #

@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "f.txt").write_text("a\nb\nc\nd\ne\n")
    return tmp_path


def test_patch_replace_grow_shrink_delete_insert(workdir):
    f = workdir / "f.txt"
    assert sniper.cmd_patch("f.txt", "2:3", "B\n") == "patched f.txt 2:3 -> 2:2 (2 lines -> 1; file now 4 lines)"
    assert f.read_text() == "a\nB\nd\ne\n"
    sniper.cmd_patch("f.txt", "1:1", "a1\na2\na3")
    assert f.read_text() == "a1\na2\na3\nB\nd\ne\n"
    assert "deleted" in sniper.cmd_patch("f.txt", "2:3", "")
    assert f.read_text() == "a1\nB\nd\ne\n"
    sniper.cmd_patch("f.txt", "0+", "top")
    sniper.cmd_patch("f.txt", "5+", "bottom\n")
    sniper.cmd_patch("f.txt", "2+", "mid")
    assert f.read_text() == "top\na1\nmid\nB\nd\ne\nbottom\n"


@pytest.mark.parametrize("spec,reason", [
    ("4:9", "past the end"), ("6:6", "past the end"), ("0:1", "need 1 <= start"),
    ("3:2", "need 1 <= start"), ("7+", "cannot insert after 7"), ("x", "expected <start>:<end>"),
])
def test_patch_rejects_bad_ranges_and_leaves_file_alone(workdir, spec, reason):
    with pytest.raises(sniper.SniperError, match=reason):
        sniper.cmd_patch("f.txt", spec, "X")
    assert (workdir / "f.txt").read_text() == "a\nb\nc\nd\ne\n"


def test_patch_preserves_crlf_mode_and_missing_final_newline(workdir):
    crlf = workdir / "crlf.txt"
    crlf.write_bytes(b"a\r\nb\r\nc\r\n")
    sniper.cmd_patch("crlf.txt", "2:2", "B1\nB2")
    assert crlf.read_bytes() == b"a\r\nB1\r\nB2\r\nc\r\n"

    bare = workdir / "bare.txt"
    bare.write_bytes(b"a\nb")
    sniper.cmd_patch("bare.txt", "2:2", "B")
    assert bare.read_bytes() == b"a\nB"
    sniper.cmd_patch("bare.txt", "2+", "c")
    assert bare.read_bytes() == b"a\nB\nc"          # still no final newline

    script = workdir / "run.sh"
    script.write_text("#!/bin/sh\necho 1\n")
    script.chmod(0o750)
    sniper.cmd_patch("run.sh", "2:2", "echo 2")
    assert stat.S_IMODE(script.stat().st_mode) == 0o750 and script.read_text() == "#!/bin/sh\necho 2\n"
    assert sorted(p.name for p in workdir.iterdir()) == ["bare.txt", "crlf.txt", "f.txt", "run.sh"]


def test_patch_expect_guards_against_stale_line_numbers(workdir):
    sha = sniper.cmd_slice("f.txt", "2:3", with_digest=True).split("\n")[-1]
    assert sha.startswith("sha=") and sha.endswith(" 2:3")
    digest = sha.split()[0][4:]
    sniper.cmd_patch("f.txt", "1:1", "a\nnew")                     # shifts everything down
    with pytest.raises(sniper.SniperError, match="changed since they were read"):
        sniper.cmd_patch("f.txt", "2:3", "X", expect=digest)
    assert sniper.cmd_patch("f.txt", "3:4", "X", expect=digest).startswith("patched")
    assert (workdir / "f.txt").read_text() == "a\nnew\nX\nd\ne\n"


def test_patch_refuses_paths_outside_cwd_symlinks_binary_and_missing(workdir, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "secret.txt"
    outside.write_text("keep\n")
    for path in (str(outside), os.path.relpath(outside, workdir)):
        with pytest.raises(sniper.SniperError, match="outside"):
            sniper.cmd_patch(path, "1:1", "X")
    (workdir / "link.txt").symlink_to(outside)
    with pytest.raises(sniper.SniperError, match="outside"):
        sniper.cmd_patch("link.txt", "1:1", "X")
    assert outside.read_text() == "keep\n"
    assert sniper.cmd_patch(str(outside), "1:1", "ok", allow_outside=True).startswith("patched")
    assert outside.read_text() == "ok\n"

    (workdir / "bin.dat").write_bytes(b"a\n\x00b\n")
    with pytest.raises(sniper.SniperError, match="binary"):
        sniper.cmd_patch("bin.dat", "1:1", "X")
    (workdir / "latin.txt").write_bytes(b"caf\xe9\n")
    with pytest.raises(sniper.SniperError, match="not UTF-8"):
        sniper.cmd_patch("latin.txt", "1:1", "X")
    with pytest.raises(sniper.SniperError, match="not a file"):
        sniper.cmd_patch("missing.txt", "1:1", "X")


def test_patch_cli_reads_stdin(workdir):
    code, out, _ = cli("patch", "f.txt", "2:2", cwd=workdir, stdin="B1\nB2\n")
    assert code == 0 and out == "patched f.txt 2:2 -> 2:3 (1 lines -> 2; file now 6 lines)\n"
    assert (workdir / "f.txt").read_text() == "a\nB1\nB2\nc\nd\ne\n"
    code, out, _ = cli("patch", "f.txt", "99:99", "--text", "X", cwd=workdir)
    assert code == 2 and "past the end" in out


def test_sniper_core_commands_need_only_the_standard_library(tmp_path):
    blocker = tmp_path / "block.py"
    blocker.write_text(
        "import sys\n"
        "for name in ('yaml', 'trafilatura', 'tree_sitter', 'tiktoken', 'anthropic', 'aiohttp'):\n"
        "    sys.modules[name] = None\n"
        "import runpy\n"
        f"sys.argv = ['sniper.py'] + sys.argv[1:]\n"
        f"sys.path.insert(0, {str(ROOT)!r})\n"
        f"runpy.run_path({str(ROOT / 'sniper.py')!r}, run_name='__main__')\n")
    run = lambda *a: subprocess.run([sys.executable, str(blocker), *a], capture_output=True, text=True)
    done = run("map", str(SAMPLES / "sample.ts"))
    assert done.returncode == 0 and "(scanner)" in done.stdout and "class Repo" in done.stdout
    assert run("map", str(SAMPLES / "sample.py")).returncode == 0
    assert run("slice", str(SAMPLES / "sample.py"), "1:2").returncode == 0
    assert run("exec", "true").stdout == "exit=0\n"


# -- lesson ------------------------------------------------------------------ #

def test_lesson_appends_dedups_and_keeps_one_line(tmp_path):
    path = tmp_path / ".claude" / "LESSONS.md"
    assert "1 lessons" in sniper.cmd_lesson("flaky test ->  rerun\nwith -x", path)
    assert "already recorded" in sniper.cmd_lesson("Flaky test -> rerun with -x", path)
    sniper.cmd_lesson("import error -> activate the venv", path)
    lines = path.read_text().splitlines()
    assert lines == [sniper.LESSONS_HEADER, "- flaky test -> rerun with -x",
                     "- import error -> activate the venv"]


def test_lesson_file_is_capped_by_dropping_the_oldest(tmp_path):
    path = tmp_path / "LESSONS.md"
    for i in range(40):
        sniper.cmd_lesson(f"trigger number {i} -> the fix that worked for case {i}", path, max_tokens=150)
    text = path.read_text()
    assert sniper.estimate_tokens(text) <= 150
    assert "case 39" in text and "case 0 " not in text and "trigger number 0 " not in text
    note = sniper.cmd_lesson("a much longer final lesson " * 3 + "-> and its equally long fix",
                             path, max_tokens=150)
    assert "dropped the" in note and "case 39" in path.read_text()


def test_lesson_rejects_empty_and_overlong_text(tmp_path):
    for bad in ("   ", "x" * 300):
        with pytest.raises(sniper.SniperError):
            sniper.cmd_lesson(bad, tmp_path / "L.md")
    assert not (tmp_path / "L.md").exists()


def test_lesson_cli_writes_only_the_project_lessons_file(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert sniper.main(["lesson", "a -> b"]) == 0
    assert ".claude/LESSONS.md: 1 lessons" in capsys.readouterr().out
    assert [str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()] == [".claude/LESSONS.md"]
