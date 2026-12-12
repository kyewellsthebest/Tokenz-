"""JavaScript / TypeScript outline: imports, classes, functions, line ranges.

Uses tree-sitter when ``tree_sitter`` and the matching grammar package are
installed, otherwise a dependency-free scanner. Both return the same
``Entry`` list so callers never care which one ran.
"""
from __future__ import annotations

import bisect
import re
from typing import NamedTuple


class Entry(NamedTuple):
    depth: int
    text: str
    start: int  # 1-based, inclusive
    end: int


def outline(source: str, suffix: str) -> tuple[list[Entry], str]:
    """Outline ``source``; returns the entries and the engine that produced them."""
    entries = _tree_sitter_outline(source, suffix)
    if entries is not None:
        return entries, "tree-sitter"
    return _scan_outline(source), "scanner"


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().rstrip("{").strip()


# --------------------------------------------------------------------------- #
# tree-sitter engine (optional)
# --------------------------------------------------------------------------- #

_DECLS = {
    "class_declaration", "abstract_class_declaration", "class",
    "function_declaration", "generator_function_declaration", "method_definition",
    "interface_declaration", "type_alias_declaration", "enum_declaration",
    "abstract_method_signature", "function_signature",
}
_FUNCTION_VALUES = {"arrow_function", "function_expression", "function", "generator_function"}
_WRAPPERS = {"export_statement", "ambient_declaration"}


def _language(suffix: str):
    from tree_sitter import Language
    if suffix in (".ts", ".mts", ".cts"):
        import tree_sitter_typescript
        return Language(tree_sitter_typescript.language_typescript())
    if suffix == ".tsx":
        import tree_sitter_typescript
        return Language(tree_sitter_typescript.language_tsx())
    import tree_sitter_javascript
    return Language(tree_sitter_javascript.language())


def _tree_sitter_outline(source: str, suffix: str) -> list[Entry] | None:
    try:
        from tree_sitter import Parser
        parser = Parser(_language(suffix))
    except Exception:  # missing package or an incompatible grammar ABI
        return None
    data = source.encode("utf-8")
    entries: list[Entry] = []

    def text(a: int, b: int) -> str:
        return data[a:b].decode("utf-8", "replace")

    def add(span, label: str) -> None:
        entries.append(Entry(0, label, span.start_point[0] + 1, span.end_point[0] + 1))

    def visit(node, depth: int, outer=None) -> None:
        kind = node.type
        span = outer or node
        before = len(entries)
        body = None
        if kind == "import_statement":
            add(node, _squash(node.text.decode("utf-8", "replace")).rstrip(";"))
            return
        if kind in _WRAPPERS:
            for child in node.named_children:
                visit(child, depth, outer or node)
            return
        if kind in ("lexical_declaration", "variable_declaration"):
            for declarator in node.named_children:
                value = declarator.child_by_field_name("value")
                if value is not None and value.type in _FUNCTION_VALUES:
                    body = value.child_by_field_name("body")
                    label = _squash(text(span.start_byte, body.start_byte))
                    if value.type == "arrow_function":
                        label = label[:label.rindex("=>")].rstrip() + " =>"
                    add(span, label)
        elif kind == "type_alias_declaration":
            name = node.child_by_field_name("name")
            add(span, _squash(text(span.start_byte, name.end_byte)))
        elif kind in _DECLS:
            body = node.child_by_field_name("body")
            stop = body.start_byte if body is not None else span.end_byte
            add(span, _squash(text(span.start_byte, stop)).rstrip(";"))
        inner = depth + (len(entries) > before)
        for index in range(before, len(entries)):
            entries[index] = entries[index]._replace(depth=depth)
        for child in (body.named_children if body is not None else node.named_children):
            visit(child, inner)

    visit(parser.parse(data).root_node, 0)
    return entries


# --------------------------------------------------------------------------- #
# Dependency-free scanner
# --------------------------------------------------------------------------- #

_REGEX_PREFIX = set("(,=:[!&|?{};+-*%<>~^")


def mask(source: str) -> str:
    """Blank out comments, strings, template text and regex literals.

    Newlines and overall length are preserved, so offsets and line numbers in
    the result line up with the original. Braces inside the blanked regions
    can then no longer confuse bracket matching.
    """
    out = list(source)
    i, n = 0, len(source)
    template_depth: list[int] = []  # brace depth at which each `${` was opened
    depth = 0
    last = ""  # last significant character emitted

    def blank(a: int, b: int) -> None:
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    def skip_template(start: int) -> int:
        k = start
        while k < n:
            if source[k] == "\\":
                k += 2
            elif source[k] == "`":
                blank(start, k)
                return k + 1
            elif source.startswith("${", k):
                blank(start, k + 2)
                template_depth.append(depth)
                return k + 2
            else:
                k += 1
        blank(start, n)
        return n

    while i < n:
        ch = source[i]
        if source.startswith("//", i):
            j = source.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
        elif source.startswith("/*", i):
            j = source.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
        elif ch in "'\"":
            j = i + 1
            while j < n and source[j] != ch and source[j] != "\n":
                j += 2 if source[j] == "\\" else 1
            blank(i + 1, min(j, n))
            i = min(j + 1, n)
            last = ch
        elif ch == "`":
            i = skip_template(i + 1)
            last = "`"
        elif ch == "/" and (last == "" or last in _REGEX_PREFIX):
            j, in_class = i + 1, False
            while j < n and source[j] != "\n" and (in_class or source[j] != "/"):
                if source[j] == "\\":
                    j += 1
                elif source[j] == "[":
                    in_class = True
                elif source[j] == "]":
                    in_class = False
                j += 1
            blank(i + 1, min(j, n))
            i = min(j + 1, n)
            last = "/"
        else:
            if ch == "{":
                depth += 1
            elif ch == "}":
                if template_depth and template_depth[-1] == depth:
                    template_depth.pop()
                    out[i] = " "
                    i = skip_template(i + 1)
                    continue
                depth -= 1
            if not ch.isspace():
                last = ch
            i += 1
    return "".join(out)


_KEYWORDS = {"if", "for", "while", "switch", "catch", "return", "function", "else",
             "do", "try", "new", "typeof", "await", "super"}
_MODS = r"(?:(?:export|default|declare|abstract|async)\s+)*"
_TOP = re.compile(
    r"^[ \t]*(?P<head>" + _MODS + r"(?:"
    r"(?P<cls>class)\s+[\w$]+"
    r"|function\s*\*?\s*[\w$]+"
    r"|(?P<iface>interface|enum|namespace)\s+[\w$]+"
    r"|(?P<type>type)\s+[\w$]+(?=\s*[=<])"
    r"|(?:const|let|var)\s+[\w$]+\s*(?::[^=\n]+)?=\s*(?:async\s+)?"
    r"(?:function\b|(?:\([^()]*(?:\([^()]*\)[^()]*)*\)|[\w$]+)\s*(?::[^=\n{]+)?=>)"
    r"))",
    re.M,
)
_MEMBER = re.compile(
    r"^[ \t]*(?P<head>(?:(?:public|private|protected|static|async|get|set|readonly|"
    r"override|abstract)[ \t]+)*\*?[ \t]*(?P<name>#?[\w$]+|\[[^\]\n]+\])[ \t]*(?:<[^\n]*>)?[ \t]*\()",
    re.M,
)
_CONTINUES = ("=", "=>", ",", "(", ":", "|", "&", "?", "<")
_IMPORT = re.compile(r"^[ \t]*import\b[^;]*?['\"][^'\"\n]+['\"]", re.M)


def _scan_outline(source: str) -> list[Entry]:
    masked = mask(source)
    line_of = _line_index(source)
    imports: list[Entry] = []
    found: list[tuple[int, int, str]] = []  # start offset, end offset, text

    for match in _IMPORT.finditer(source):
        if masked[match.start():match.start() + 6].strip() == "import":
            imports.append(Entry(0, _squash(match.group(0)),
                                 line_of(match.start()), line_of(match.end() - 1)))

    classes: list[tuple[int, int]] = []  # body start, body end
    for match in _TOP.finditer(masked):
        start = match.start("head")
        brace = None if match.group("type") else _body_open(masked, match.end())
        if match.group("type") or source[start:match.end()].rstrip().endswith("=>"):
            end = _match_brace(masked, brace) if brace is not None \
                else _statement_end(masked, match.end())
            label = _squash(source[start:match.end()])
        elif brace is None:
            end = _statement_end(masked, match.end())
            label = _squash(source[start:end + 1]).rstrip(";")
        else:
            end = _match_brace(masked, brace)
            label = _squash(source[start:brace])
            if match.group("cls"):
                classes.append((brace, end))
        found.append((start, end, label))

    for body_start, body_end in classes:
        position = body_start + 1
        while position < body_end:
            match = _MEMBER.search(masked, position, body_end)
            if not match:
                break
            start = match.start("head")
            close = _match_paren(masked, match.end() - 1)
            brace = _body_open(masked, close + 1)
            if match.group("name") in _KEYWORDS:
                position = match.end()
            elif brace is not None and brace < body_end:
                end = _match_brace(masked, brace)
                found.append((start, end, _squash(source[start:brace])))
                position = end + 1
            else:
                end = _statement_end(masked, close + 1)
                if "abstract" in match.group("head"):
                    found.append((start, end, _squash(source[start:end + 1]).rstrip(";")))
                position = end + 1

    found.sort(key=lambda item: (item[0], -item[1]))
    entries = list(imports)
    for start, end, label in found:
        depth = sum(1 for a, b, _ in found if a <= start and end <= b and (a, b) != (start, end))
        entries.append(Entry(depth, label, line_of(start), line_of(end)))
    return sorted(entries, key=lambda e: (e.start, e.depth))


def _line_index(source: str):
    starts = [0] + [m.end() for m in re.finditer("\n", source)]
    return lambda offset: bisect.bisect_right(starts, offset)


def _body_open(masked: str, position: int) -> int | None:
    """Offset of the ``{`` opening a body, or ``None`` for expression bodies.

    Parentheses, brackets and generic angle brackets are skipped so a brace
    inside ``<T extends { id: number }>`` is not taken for the body.
    """
    depth = 0
    for k in range(position, len(masked)):
        ch = masked[k]
        if ch in "([<":
            depth += 1
        elif ch in ")]" or (ch == ">" and masked[k - 1] != "="):
            depth -= 1
        elif ch == "{" and depth <= 0:
            return k
        elif ch in ";\n" and depth <= 0 and masked[position:k].strip() \
                and not masked[position:k].rstrip().endswith(_CONTINUES):
            return None
    return None


def _match(masked: str, position: int, opener: str, closer: str) -> int:
    depth = 0
    for k in range(position, len(masked)):
        if masked[k] == opener:
            depth += 1
        elif masked[k] == closer:
            depth -= 1
            if depth == 0:
                return k
    return len(masked) - 1


def _match_brace(masked: str, position: int) -> int:
    return _match(masked, position, "{", "}")


def _match_paren(masked: str, position: int) -> int:
    return _match(masked, position, "(", ")")


def _statement_end(masked: str, position: int) -> int:
    depth = 0
    for k in range(position, len(masked)):
        ch = masked[k]
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif depth <= 0 and (ch == ";" or (ch == "\n" and masked[position:k].strip()
                                           and not masked[position:k].rstrip().endswith(
                                               _CONTINUES))):
            return k if ch == ";" else k - 1
    return len(masked) - 1
