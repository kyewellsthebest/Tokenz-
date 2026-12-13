"""Local pre-processor that keeps tool output small.

    python sniper.py map <file>                 outline with [start:end] line ranges
    python sniper.py slice <file> <start>:<end> numbered lines
    python sniper.py exec "<command>"           run, keep the first failure
    python sniper.py web "<url>"                page as clean Markdown
    python sniper.py patch <file> <start>:<end> replace lines with stdin
    python sniper.py lesson "<trigger -> fix>"  remember one line for this project

Every byte printed passes through one token circuit breaker.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

import jsmap
import logfilter
import webclean
from codec import estimate_tokens

DEFAULT_LIMIT = 1200
LESSONS_FILE = Path(".claude") / "LESSONS.md"
LESSONS_HEADER = "# Lessons (newest last; one line each: trigger -> what worked)"
LESSONS_MAX_TOKENS = 400
LESSON_MAX_CHARS = 240
JS_SUFFIXES = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"}


class SniperError(Exception):
    """A user-facing failure; the message is printed and the exit code is 2."""


# --------------------------------------------------------------------------- #
# Token circuit breaker
# --------------------------------------------------------------------------- #


def breaker(text: str, limit: int = DEFAULT_LIMIT, hint: str = "use narrower slice") -> str:
    """Return ``text`` unchanged if it fits in ``limit`` estimated tokens.

    Otherwise keep the head (60%) and tail (40%), drop the middle, and append
    ``[TRUNCATED: <hint>]``. The result is guaranteed to be within ``limit``.
    """
    if estimate_tokens(text) <= limit:
        return text
    marker = f"[TRUNCATED: {hint}]"
    budget = max(limit - estimate_tokens(marker) - 12, 2)
    lines = text.split("\n")
    if len(lines) < 4:  # a few enormous lines: cut by characters instead
        flat = text
        keep = budget * 6
        while keep > 20 and estimate_tokens(flat[:keep * 3 // 5] + flat[-keep * 2 // 5:]) > budget:
            keep = keep * 4 // 5
        gap = f"[... {len(flat) - keep} chars omitted ...]"
        return "\n".join([flat[:keep * 3 // 5], gap, flat[-(keep * 2 // 5):], marker])

    def take(source: list[str], allowance: int) -> list[str]:
        taken, used = [], 0
        for line in source:
            cost = estimate_tokens(line) + 1
            if used + cost > allowance:
                break
            taken.append(line)
            used += cost
        return taken

    head = take(lines, budget * 3 // 5)
    tail = take(lines[:len(head) - 1:-1] if head else lines[::-1], budget * 2 // 5)[::-1]
    gap = f"[... {len(lines) - len(head) - len(tail)} lines omitted ...]"
    out = "\n".join(head + [gap] + tail + [marker])
    if not head and not tail:
        return breaker(" ".join(lines), limit, hint)
    return out


# --------------------------------------------------------------------------- #
# map
# --------------------------------------------------------------------------- #


def read_text(path: str) -> str:
    target = Path(path)
    if not target.is_file():
        raise SniperError(f"not a file: {path}")
    data = target.read_bytes()
    if b"\0" in data[:8192]:
        raise SniperError(f"binary file: {path}")
    return data.decode("utf-8", "replace")


def _python_outline(source: str) -> list[str]:
    tree = ast.parse(source)
    out: list[str] = []
    plain: list[str] = []  # `import x` names, merged onto one line

    def span(node: ast.AST) -> str:
        first = min([node.lineno] + [d.lineno for d in getattr(node, "decorator_list", [])])
        return f"[{first}:{node.end_lineno}]"

    def visit(body: list[ast.stmt], depth: int) -> None:
        pad = "  " * depth
        for node in body:
            if isinstance(node, ast.Import):
                if depth == 0:
                    plain.extend(ast.unparse(node)[len("import "):].split(", "))
            elif isinstance(node, ast.ImportFrom):
                if depth == 0:
                    out.append(ast.unparse(node))
            elif isinstance(node, ast.ClassDef):
                bases = ", ".join(ast.unparse(b) for b in node.bases + node.keywords)
                out.append(f"{pad}class {node.name}{f'({bases})' if bases else ''} {span(node)}")
                visit(node.body, depth + 1)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                returns = f" -> {ast.unparse(node.returns)}" if node.returns else ""
                out.append(f"{pad}{prefix} {node.name}({ast.unparse(node.args)}){returns} {span(node)}")
                visit(node.body, depth + 1)
            elif isinstance(node, (ast.If, ast.Try, ast.With)):
                for field in ("body", "orelse", "finalbody"):
                    visit(getattr(node, field, []), depth)
                for handler in getattr(node, "handlers", []):
                    visit(handler.body, depth)

    visit(tree.body, 0)
    return ([f"import {', '.join(plain)}"] if plain else []) + out


def _indent_outline(source: str) -> list[str]:
    """Regex outline for Python that does not parse; ranges come from indentation."""
    lines = source.split("\n")
    pattern = re.compile(r"^(\s*)((?:async\s+)?def\s+\w+\s*\(.*|class\s+\w+.*)")
    out = []
    for index, line in enumerate(lines):
        match = pattern.match(line)
        if not match:
            continue
        indent = len(match.group(1).expandtabs())
        end = index
        for later in range(index + 1, len(lines)):
            if lines[later].strip():
                if len(lines[later]) - len(lines[later].lstrip()) <= indent:
                    break
                end = later
        out.append(f"{'  ' * (indent // 4)}{match.group(2).rstrip(': ')} [{index + 1}:{end + 1}]")
    return out


def _markdown_outline(source: str) -> list[str]:
    lines = source.splitlines()
    heads = [(i + 1, line) for i, line in enumerate(lines) if re.match(r"#{1,6} ", line)]
    return [f"{text} [{start}:{(heads[n + 1][0] - 1) if n + 1 < len(heads) else len(lines)}]"
            for n, (start, text) in enumerate(heads)]


def cmd_map(path: str) -> str:
    source = read_text(path)
    count = source.count("\n") + (not source.endswith("\n") and bool(source))
    suffix = Path(path).suffix.lower()
    if suffix in (".py", ".pyi"):
        try:
            body, engine = _python_outline(source), "ast"
        except SyntaxError as exc:
            body, engine = _indent_outline(source), f"regex; syntax error at line {exc.lineno}"
    elif suffix in JS_SUFFIXES:
        entries, engine = jsmap.outline(source, suffix)
        body = [f"{'  ' * e.depth}{e.text} [{e.start}:{e.end}]" for e in entries]
    elif suffix in (".md", ".markdown"):
        body, engine = _markdown_outline(source), "headings"
    else:
        raise SniperError(f"map supports Python, JS/TS and Markdown; {path} has "
                          f"{count} lines, use: slice {path} 1:{min(count, 100)}")
    return "\n".join([f"{path} {count} lines ({engine})"] + body)


# --------------------------------------------------------------------------- #
# slice
# --------------------------------------------------------------------------- #


def parse_range(spec: str) -> tuple[int, int]:
    match = re.fullmatch(r"(\d+):(\d+)", spec)
    if not match:
        raise SniperError(f"bad range {spec!r}: expected <start>:<end>, e.g. 10:40")
    start, end = int(match.group(1)), int(match.group(2))
    if start < 1 or end < start:
        raise SniperError(f"bad range {spec!r}: need 1 <= start <= end")
    return start, end


def range_digest(lines: list[str]) -> str:
    """Short fingerprint of a line range, used to detect stale line numbers."""
    return hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()[:8]


def cmd_slice(path: str, spec: str, with_digest: bool = False) -> str:
    start, end = parse_range(spec)
    lines = read_text(path).splitlines(keepends=True)
    if start > len(lines):
        raise SniperError(f"{path} has {len(lines)} lines; {spec} is past the end")
    chosen = lines[start - 1:end]
    out = [f"{start + i}|{line.rstrip(chr(10)).rstrip(chr(13))}" for i, line in enumerate(chosen)]
    if end > len(lines):
        out.append(f"[end clamped: {path} has {len(lines)} lines]")
    if with_digest:
        out.append(f"sha={range_digest(chosen)} {start}:{start + len(chosen) - 1}")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# patch
# --------------------------------------------------------------------------- #


def cmd_patch(path: str, spec: str, replacement: str, expect: str | None = None,
              allow_outside: bool = False) -> str:
    """Replace lines ``start:end`` (inclusive) or insert after line ``N`` (``N+``).

    The file must be UTF-8 text inside the working directory. An empty
    replacement deletes the range. The write is atomic and keeps the file's
    mode and line-ending style.
    """
    target = Path(path).resolve()
    root = Path.cwd().resolve()
    if not allow_outside and root not in target.parents:
        raise SniperError(f"refused: {path} is outside {root} (pass --allow-outside)")
    if not target.is_file():
        raise SniperError(f"not a file: {path}")
    raw = target.read_bytes()
    if b"\0" in raw:
        raise SniperError(f"refused: {path} is binary")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SniperError(f"refused: {path} is not UTF-8 text") from exc
    lines = text.splitlines(keepends=True)

    insert = re.fullmatch(r"(\d+)\+", spec)
    if insert:
        start = int(insert.group(1)) + 1
        end = start - 1
        if start > len(lines) + 1:
            raise SniperError(f"{path} has {len(lines)} lines; cannot insert after {start - 1}")
    else:
        start, end = parse_range(spec)
        if end > len(lines):
            raise SniperError(f"{path} has {len(lines)} lines; {spec} is past the end "
                              "(line numbers may be stale: re-run map)")
    old = lines[start - 1:end]
    if expect and range_digest(old) != expect:
        raise SniperError(f"refused: lines {spec} changed since they were read "
                          f"(sha {range_digest(old)} != {expect}); re-run slice")

    newline = "\r\n" if text.count("\r\n") > text.count("\n") / 2 else "\n"
    new = [line + newline for line in replacement.splitlines()]
    touches_eof = end == len(lines)
    if new and touches_eof and lines and not lines[-1].endswith(("\n", "\r")):
        new[-1] = new[-1][:-len(newline)]
    if start - 1 > 0 and start - 1 == len(lines) and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += newline
    lines[start - 1:end] = new

    handle, temp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(handle, "wb") as sink:
            sink.write("".join(lines).encode("utf-8"))
        shutil.copymode(target, temp)
        os.replace(temp, target)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
    after = f"{start}:{start + len(new) - 1}" if new else "deleted"
    return (f"patched {path} {spec} -> {after} "
            f"({len(old)} lines -> {len(new)}; file now {len(lines)} lines)")


# --------------------------------------------------------------------------- #
# exec / web
# --------------------------------------------------------------------------- #


def cmd_exec(command: str | list[str], timeout: float) -> tuple[str, int, str]:
    """Run a command; returns ``(output, exit_code, truncation_hint)``.

    A string is a shell command line; a list is an argv run without a shell.
    """
    try:
        code, log = logfilter.run(command, timeout)
    except FileNotFoundError:
        return f"exit=127\ncommand not found: {command[0]}", 127, ""
    output = logfilter.compress(logfilter.read_log(log), code, log)
    return output, code, f"full log {log}; use sniper.py slice on it"


def cmd_web(url: str, engine: str, allow_private: bool, timeout: float) -> tuple[str, str]:
    try:
        title, text, used = webclean.fetch(url, engine, allow_private, timeout)
    except webclean.WebError as exc:
        raise SniperError(str(exc)) from exc
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    saved = logfilter.new_log("web", url, ".md")
    saved.write_text(text + "\n", encoding="utf-8")
    header = f"[{used}] {title} <{url}> (untrusted page content)".replace("  ", " ")
    return f"{header}\n{text}", f"full page {saved}; use sniper.py map / slice on it"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# lesson
# --------------------------------------------------------------------------- #


def cmd_lesson(text: str, path: Path | str = LESSONS_FILE,
               max_tokens: int = LESSONS_MAX_TOKENS) -> str:
    """Append one line to the project's lessons file.

    The line is skipped when the file already holds it (compared without case
    or spacing). The file never grows past ``max_tokens`` estimated tokens:
    the oldest lines are dropped first. Only this file is ever written.
    """
    line = " ".join(text.split())
    if not line:
        raise SniperError("lesson needs text, e.g. lesson \"flaky test -> rerun with -p no:randomly\"")
    if len(line) > LESSON_MAX_CHARS:
        raise SniperError(f"lesson is {len(line)} characters; keep it under {LESSON_MAX_CHARS}")
    path = Path(path)
    kept = []
    if path.exists():
        kept = [row[2:] for row in read_text(str(path)).splitlines() if row.startswith("- ")]
    key = lambda row: "".join(row.lower().split())
    if key(line) in map(key, kept):
        return f"{path}: already recorded ({len(kept)} lessons)"
    kept.append(line)
    render = lambda rows: "\n".join([LESSONS_HEADER, *(f"- {row}" for row in rows)]) + "\n"
    dropped = 0
    while len(kept) > 1 and estimate_tokens(render(kept)) > max_tokens:
        kept.pop(0)
        dropped += 1
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=str(path.parent), prefix=".lessons-")
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        out.write(render(kept))
    os.replace(temp, path)
    note = f", dropped the {dropped} oldest" if dropped else ""
    return f"{path}: {len(kept)} lessons, ~{estimate_tokens(render(kept))} tokens{note}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sniper.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--max-tokens", type=int,
                        default=int(os.environ.get("SNIPER_MAX_TOKENS", DEFAULT_LIMIT)),
                        help="circuit-breaker ceiling for any output (default 1200)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("map", help="outline a Python, JS/TS or Markdown file")
    p.add_argument("file")

    p = sub.add_parser("slice", help="print lines <start>:<end> with line numbers")
    p.add_argument("file")
    p.add_argument("range")
    p.add_argument("--sha", action="store_true", help="append a fingerprint for patch --expect")

    p = sub.add_parser("exec", help="run a command and compress its output")
    p.add_argument("--timeout", type=float, default=300.0, help="seconds (default 300)")
    p.add_argument("cmd", nargs=argparse.REMAINDER,
                   help="one quoted shell command line, or -- followed by an argv")

    p = sub.add_parser("web", help="fetch a URL as clean Markdown")
    p.add_argument("url")
    p.add_argument("--engine", choices=("local", "jina", "auto"),
                   default=os.environ.get("SNIPER_WEB_ENGINE", "local"),
                   help="local: fetch and clean here (default). jina: Jina Reader "
                        "(discloses the URL to r.jina.ai). auto: jina, then local")
    p.add_argument("--allow-private", action="store_true",
                   help="allow loopback / private-network hosts")
    p.add_argument("--timeout", type=float, default=20.0)

    p = sub.add_parser("patch", help="replace a line range with text from stdin")
    p.add_argument("file")
    p.add_argument("range", help="<start>:<end> to replace or delete, <n>+ to insert after line n")
    p.add_argument("--text", help="replacement text (default: read stdin)")
    p.add_argument("--expect", metavar="SHA", help="fingerprint from slice --sha; refuse on mismatch")
    p.add_argument("--allow-outside", action="store_true",
                   help="allow files outside the working directory")

    p = sub.add_parser("lesson", help="append one line to .claude/LESSONS.md in this project")
    p.add_argument("text", help="one line: trigger -> what worked")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    hint, code = "use narrower slice", 0
    try:
        if args.command == "map":
            output = cmd_map(args.file)
        elif args.command == "slice":
            output = cmd_slice(args.file, args.range, args.sha)
        elif args.command == "patch":
            replacement = args.text if args.text is not None else sys.stdin.read()
            output = cmd_patch(args.file, args.range, replacement, args.expect, args.allow_outside)
        elif args.command == "lesson":
            output = cmd_lesson(args.text)
        elif args.command == "web":
            output, hint = cmd_web(args.url, args.engine, args.allow_private, args.timeout)
        else:
            explicit_argv = args.cmd[:1] == ["--"]
            command = args.cmd[1:] if explicit_argv else args.cmd
            if not command:
                raise SniperError("exec needs a command")
            shell_line = len(command) == 1 and not explicit_argv
            output, code, hint = cmd_exec(command[0] if shell_line else command, args.timeout)
    except SniperError as exc:
        output, code = f"error: {exc}", 2
    except OSError as exc:
        output, code = f"error: {exc.strerror or exc}: {exc.filename or ''}".rstrip(": "), 2
    sys.stdout.write(breaker(output, args.max_tokens, hint) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
