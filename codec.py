"""Compression layer: token estimation, dedup, interning, batch packing, bitmasks.

Pure standard library. Every function here is deterministic and offline.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

MAX_FLAGS = 8

# --------------------------------------------------------------------------- #
# Token estimation
# --------------------------------------------------------------------------- #

_PIECE = re.compile(r"[A-Za-z]+|\d+|\s+|[^\sA-Za-z\d]")


def estimate_tokens(text: str) -> int:
    """Estimate the token count of ``text`` without a tokenizer.

    This is a heuristic, not a tokenizer: alphabetic runs cost one token per
    ~6 characters, digit runs one per ~3, every punctuation mark one, and
    whitespace only costs when it is a newline or indentation. On source code
    it lands within roughly +/-15% of provider-reported counts (see README,
    "Calibration"); real ``usage`` numbers always take precedence when a
    provider returns them.
    """
    total = 0
    for piece in _PIECE.findall(text):
        head = piece[0]
        if head.isalpha():
            total += math.ceil(len(piece) / 6)
        elif head.isdigit():
            total += math.ceil(len(piece) / 3)
        elif head.isspace():
            if "\n" in piece:
                total += 1
        else:
            total += 1
    return total


# --------------------------------------------------------------------------- #
# SHA-256 deduplication
# --------------------------------------------------------------------------- #


def canonicalize(text: str) -> str:
    """Normalise formatting noise that never changes what a task means.

    Unicode is NFC-normalised, line endings become ``\\n``, trailing
    whitespace on each line and blank lines at either end are dropped.
    Indentation and interior blank lines are kept: they are significant in
    code.
    """
    text = unicodedata.normalize("NFC", text).replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def payload_hash(text: str) -> str:
    """SHA-256 of the canonical form of ``text``."""
    return hashlib.sha256(canonicalize(text).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DedupPlan:
    """Unique payloads plus the mapping needed to fan results back out."""

    unique: list[str]
    owners: list[list[str]]  # owners[i] = task ids that share unique[i]

    @property
    def total(self) -> int:
        return sum(len(ids) for ids in self.owners)

    def fan_out(self, results: Sequence[object]) -> dict[str, object]:
        """Map one result per unique payload back to every original task id."""
        if len(results) != len(self.unique):
            raise ValueError(
                f"expected {len(self.unique)} results, got {len(results)}"
            )
        return {
            task_id: result
            for ids, result in zip(self.owners, results)
            for task_id in ids
        }


def dedupe(tasks: Iterable[tuple[str, str]]) -> DedupPlan:
    """Collapse ``(task_id, payload)`` pairs whose canonical payloads match.

    Only the payload is hashed, never the id. First-seen order is preserved
    and the canonical text is what gets sent on.
    """
    index: dict[str, int] = {}
    unique: list[str] = []
    owners: list[list[str]] = []
    seen_ids: set[str] = set()
    for task_id, payload in tasks:
        if task_id in seen_ids:
            raise ValueError(f"duplicate task id: {task_id!r}")
        seen_ids.add(task_id)
        canonical = canonicalize(payload)
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        slot = index.get(digest)
        if slot is None:
            index[digest] = len(unique)
            unique.append(canonical)
            owners.append([task_id])
        else:
            owners[slot].append(task_id)
    return DedupPlan(unique, owners)


# --------------------------------------------------------------------------- #
# Symbol and path interning
# --------------------------------------------------------------------------- #

_PATHS = r"https?://[^\s\"'<>)\]]+|(?:[A-Za-z]:)?(?:[/\\][\w.\-]+){3,}"
_SYMBOL = re.compile(_PATHS)
_SYMBOL_WITH_IDENTIFIERS = re.compile(_PATHS + r"|[A-Za-z_][A-Za-z0-9_]{15,}")
_SIGILS = ("@", "$", "~", "%")


@dataclass
class InternTable:
    """Result of interning: rewritten texts plus the table to undo it."""

    texts: list[str]
    symbols: list[str] = field(default_factory=list)
    sigil: str = "@"
    tokens_saved: int = 0

    def legend(self) -> str:
        """One ``<sigil><n>=<symbol>`` line per symbol; empty when unused."""
        return "\n".join(f"{self.sigil}{i}={s}" for i, s in enumerate(self.symbols))

    def hydrate(self, text: str) -> str:
        """Replace every placeholder in ``text`` with its original string."""
        if not self.symbols:
            return text
        pattern = re.compile(re.escape(self.sigil) + r"(\d+)")

        def restore(match: re.Match[str]) -> str:
            n = int(match.group(1))
            return self.symbols[n] if n < len(self.symbols) else match.group(0)

        return pattern.sub(restore, text)


def intern(texts: Sequence[str], *, legend: bool = True, identifiers: bool = False,
           min_count: int = 2) -> InternTable:
    """Replace repeated URLs and file paths with ``@0``, ``@1``...

    ``identifiers=True`` also interns identifiers of 16+ characters. That is
    off by default because an identifier is often the evidence a check looks
    for (a secret literal, a function name).

    A symbol is interned only when doing so saves tokens by the estimator:
    ``count * (cost(symbol) - cost(placeholder))`` must exceed what the legend
    line costs. With ``legend=False`` the model never sees the original
    string (cheaper, but lossy: the model cannot reason about a path it
    cannot read). If nothing pays for itself the texts come back unchanged.
    """
    joined = "\n".join(texts)
    sigil = next((s for s in _SIGILS if not re.search(re.escape(s) + r"\d", joined)), None)
    if sigil is None:
        return InternTable(list(texts))

    pattern = _SYMBOL_WITH_IDENTIFIERS if identifiers else _SYMBOL
    counts = Counter(pattern.findall(joined))
    candidates = sorted(
        (s for s, c in counts.items() if c >= min_count),
        key=lambda s: (-counts[s] * len(s), s),
    )
    chosen: list[str] = []
    saved = 0
    for symbol in candidates:
        placeholder = f"{sigil}{len(chosen)}"
        per_use = estimate_tokens(symbol) - estimate_tokens(placeholder)
        legend_cost = estimate_tokens(f"{placeholder}={symbol}\n") if legend else 0
        gain = counts[symbol] * per_use - legend_cost
        if gain > 0:
            chosen.append(symbol)
            saved += gain
    if not chosen:
        return InternTable(list(texts))

    lookup = {s: f"{sigil}{i}" for i, s in enumerate(chosen)}
    # Longest first so a path is never clobbered by an identifier inside it.
    replace = re.compile("|".join(re.escape(s) for s in sorted(chosen, key=len, reverse=True)))
    rewritten = [replace.sub(lambda m: lookup[m.group(0)], t) for t in texts]
    return InternTable(rewritten, chosen, sigil, saved)


# --------------------------------------------------------------------------- #
# Carpool batch packer
# --------------------------------------------------------------------------- #


def pack_batch(inputs: Sequence[str]) -> str:
    """Number ``inputs`` into one prompt body.

    Single-line inputs use ``0: <input>``. As soon as any input spans
    several lines every item gets its own ``<<n>>`` header line instead, so
    a line of code that happens to look like ``1: ...`` cannot be mistaken
    for an item boundary.
    """
    if not inputs:
        raise ValueError("cannot pack an empty batch")
    if any("\n" in text for text in inputs):
        return "\n".join(f"<<{i}>>\n{text}" for i, text in enumerate(inputs))
    return "\n".join(f"{i}: {text}" for i, text in enumerate(inputs))


def chunk(items: Sequence[str], size: int, max_tokens: int | None = None) -> list[list[int]]:
    """Split item indices into batches of at most ``size`` items.

    When ``max_tokens`` is given a batch is also closed before its estimated
    input would exceed it; an item larger than the budget travels alone.
    """
    if size < 1:
        raise ValueError("batch size must be >= 1")
    batches: list[list[int]] = []
    current: list[int] = []
    used = 0
    for i, text in enumerate(items):
        cost = estimate_tokens(text) + 3
        over = max_tokens is not None and current and used + cost > max_tokens
        if len(current) == size or over:
            batches.append(current)
            current, used = [], 0
        current.append(i)
        used += cost
    if current:
        batches.append(current)
    return batches


class AnswerError(ValueError):
    """The model's reply could not be mapped onto the batch it was given."""


ENCODINGS = {
    # encoding: (assistant prefill, stop sequence)
    "names": ("{", "}"),
    "letters": ("{", "}"),
    "checklist": ("{", ""),      # nested objects: "}" occurs early, so no stop sequence
    "int": ("[", "]"),
}
UNSURE_KEY = "?"   # optional reply key: item numbers the worker is unsure about
LETTERS = "abcdefgh"


def answer_format(labels: Sequence[str], encoding: str = "names", self_flag: bool = False) -> str:
    """The instruction that tells a worker how to encode a batch of answers.

    ``names``: a JSON object mapping each item number to the names of its
    true checks. The model only classifies; the bitmask is built locally.
    ``letters``: the same object with one letter per check in a string.
    ``checklist``: every check of every item written out as 1 or 0, so the
    model has to decide each one. Longest reply.
    ``int``: one 0-255 integer per item, the sum of the true checks' weights.
    Shortest reply, but the model has to classify and add in a single token,
    which measurably costs accuracy (see README, "What it saves, measured").
    ``self_flag`` asks for an extra ``"?"`` key listing uncertain items.
    """
    _check_labels(labels)
    unsure = (f' Add a key "{UNSURE_KEY}" listing the numbers of the items you are unsure '
              f'about, e.g. "{UNSURE_KEY}":[1], or "{UNSURE_KEY}":[] if none.') if self_flag else ""
    if encoding == "names":
        return (
            "For each item list the names of the checks that are true. Reply with "
            "only a minified JSON object mapping item number to that list, e.g. "
            f"{{\"0\":[\"{labels[0]}\"],\"1\":[]}}.{unsure} No prose."
        )
    if encoding == "letters":
        codes = ", ".join(f"{LETTERS[i]}={label}" for i, label in enumerate(labels))
        return (
            f"Checks are coded by letter: {codes}. For each item give the letters of the "
            "checks that are true as one string. Reply with only a minified JSON object "
            f"mapping item number to that string, e.g. {{\"0\":\"a\",\"1\":\"\"}}.{unsure} No prose."
        )
    if encoding == "checklist":
        sample = json.dumps({label: int(i == 0) for i, label in enumerate(labels)},
                            separators=(",", ":"))
        return (
            "For each item decide every check: 1 if true, 0 if false. Reply with only a "
            "minified JSON object mapping item number to an object holding all the "
            f"checks, e.g. {{\"0\":{sample}}}.{unsure} No prose."
        )
    if encoding == "int":
        if self_flag:
            raise ValueError("the self_flag signal needs the names, letters or checklist encoding")
        weights = ", ".join(f"{1 << i}={label}" for i, label in enumerate(labels))
        return (
            f"For each item add up the values of the checks that are true: {weights}. "
            "Reply with only a JSON array of integers, one per item in order, "
            "e.g. [5,0]. No prose."
        )
    raise ValueError(f"unknown encoding {encoding!r} (names | letters | checklist | int)")


def render_reply(masks: Sequence[int], labels: Sequence[str], encoding: str = "names") -> str:
    """The exact minified reply a perfect worker gives for ``masks`` (used for examples)."""
    _check_labels(labels)
    if encoding == "int":
        return json.dumps(list(masks), separators=(",", ":"))
    if encoding == "names":
        value = lambda mask: [label for bit, label in enumerate(labels) if mask >> bit & 1]
    elif encoding == "letters":
        value = lambda mask: "".join(LETTERS[bit] for bit in range(len(labels)) if mask >> bit & 1)
    elif encoding == "checklist":
        value = lambda mask: {label: mask >> bit & 1 for bit, label in enumerate(labels)}
    else:
        raise ValueError(f"unknown encoding {encoding!r} (names | letters | checklist | int)")
    return json.dumps({str(i): value(mask) for i, mask in enumerate(masks)}, separators=(",", ":"))


def answer_budget(items: int, labels: Sequence[str], encoding: str = "names",
                  margin: float = 1.5, self_flag: bool = False) -> int:
    """Hard ``max_tokens`` for a batch: the worst-case reply times ``margin``.

    The worst case is every check true on every item (and every item flagged
    unsure), written the loosest way a model writes it (a space after each
    separator, inside a code fence), measured with :func:`estimate_tokens`.
    Nothing here is a fixed per-item constant.
    """
    return math.ceil(estimate_tokens(worst_reply(items, labels, encoding, self_flag)) * margin)


def worst_reply(items: int, labels: Sequence[str], encoding: str = "names",
                self_flag: bool = False) -> str:
    """The longest valid reply for ``items`` inputs under ``encoding``."""
    _check_labels(labels)
    if encoding == "int":
        body = "[" + ", ".join([str((1 << len(labels)) - 1)] * items) + "]"
    elif encoding in ("names", "letters", "checklist"):
        every = json.dumps({"names": list(labels), "letters": LETTERS[:len(labels)],
                            "checklist": dict.fromkeys(labels, 1)}[encoding])
        pairs = [f'"{i}": {every}' for i in range(items)]
        if self_flag:
            pairs.append(f'"{UNSURE_KEY}": {list(range(items))}')
        body = "{" + ", ".join(pairs) + "}"
    else:
        raise ValueError(f"unknown encoding {encoding!r} (names | letters | checklist | int)")
    return f"```json\n{body}\n```"     # models without prefill often add the fence


def _strip_fences(text: str) -> str:
    return re.sub(r"```[a-zA-Z]*", "", text).strip()


def parse_answers(text: str, expected: int, labels: Sequence[str],
                  encoding: str = "names") -> list[int]:
    """Parse a model reply into ``expected`` bitmask integers (see :func:`parse_reply`)."""
    return parse_reply(text, expected, labels, encoding)[0]


def parse_reply(text: str, expected: int, labels: Sequence[str], encoding: str = "names",
                self_flag: bool = False) -> tuple[list[int], set[int]]:
    """Parse a model reply into ``expected`` masks and the set of items it flagged unsure.

    The reply may lack its opening bracket (assistant prefill) or its closing
    one (stop sequence), may be wrapped in a code fence, and may have prose
    before or after the JSON. Raises :class:`AnswerError` when an item is
    missing or extra, a check name is unknown, or a value cannot be a mask
    over ``labels``. The ``"?"`` key is accepted only when ``self_flag`` is set.
    """
    body = _strip_fences(text)
    if encoding == "int":
        if "[" in body:
            body = body.split("[", 1)[1]
        body = body.split("]", 1)[0]
        tokens = [t for t in re.split(r"[,\s]+", body) if t]
        if len(tokens) != expected:
            raise AnswerError(f"expected {expected} answers, got {len(tokens)}: {text[:80]!r}")
        values = []
        for token in tokens:
            if not token.isdigit() or int(token) >= 1 << len(labels):
                raise AnswerError(f"not a mask over {len(labels)} checks: {token!r}")
            values.append(int(token))
        return values, set()
    if encoding not in ("names", "letters", "checklist"):
        raise ValueError(f"unknown encoding {encoding!r} (names | letters | checklist | int)")

    if "{" in body:                      # drop prose around the object
        body = body[body.index("{"):]
        if "}" in body:
            body = body[:body.rindex("}") + 1]
    else:                                # the opening brace was prefilled
        body = "{" + body
    if not body.endswith("}"):           # the stop sequence removed it
        body += "}"
    try:
        data = json.loads(body)
    except ValueError as exc:
        shown = text if len(text) <= 120 else f"{text[:60]} ... {text[-60:]}"
        raise AnswerError(f"reply is not a JSON object: {shown!r}") from exc
    unsure: set[int] = set()
    if self_flag and isinstance(data, dict) and UNSURE_KEY in data:
        listed = data.pop(UNSURE_KEY)
        if not isinstance(listed, list) or not all(
                isinstance(n, int) and not isinstance(n, bool) and 0 <= n < expected for n in listed):
            raise AnswerError(f"bad {UNSURE_KEY!r} list: {listed!r}")
        unsure = set(listed)
    wanted = {str(i) for i in range(expected)}
    if not isinstance(data, dict) or set(data) != wanted:
        got = sorted(data) if isinstance(data, dict) else type(data).__name__
        raise AnswerError(f"expected items 0..{expected - 1}, got {got}")
    known = list(labels) if encoding == "names" else list(LETTERS[:len(labels)])
    values = []
    for i in range(expected):
        found = data[str(i)]
        if encoding == "checklist":
            if not isinstance(found, dict) or set(found) != set(labels) \
                    or any(v not in (0, 1) for v in found.values()):
                raise AnswerError(f"item {i}: need every check as 0 or 1, got {found!r}")
            values.append(sum(1 << bit for bit, label in enumerate(labels) if found[label]))
            continue
        if not isinstance(found, list if encoding == "names" else str) \
                or set(map(str, found)) - set(known):
            raise AnswerError(f"item {i}: unknown check in {found!r}")
        values.append(sum(1 << known.index(str(name)) for name in set(map(str, found))))
    return values, unsure


def parse_reasoned(text: str, labels: Sequence[str]) -> int:
    """Mask from a "reason briefly, then ``ANSWER: [...]``" reply; the reasoning is discarded."""
    marker = text.rfind("ANSWER:")
    if marker < 0:
        raise AnswerError(f"no ANSWER line: {text[-80:]!r}")
    tail = text[marker + len("ANSWER:"):]
    match = re.search(r"\[[^\[\]]*\]", tail)
    try:
        names = json.loads(match.group(0)) if match else None
    except ValueError:
        names = None
    if not isinstance(names, list) or set(map(str, names)) - set(labels):
        raise AnswerError(f"bad ANSWER line: {tail.strip()[:80]!r}")
    return sum(1 << list(labels).index(str(name)) for name in set(map(str, names)))


# --------------------------------------------------------------------------- #
# Bitmask flags
# --------------------------------------------------------------------------- #


def _check_labels(labels: Sequence[str]) -> None:
    if not 1 <= len(labels) <= MAX_FLAGS:
        raise ValueError(f"need 1..{MAX_FLAGS} labels, got {len(labels)}")
    if len(set(labels)) != len(labels):
        raise ValueError("labels must be unique")


def encode_bitmask(flags: Mapping[str, bool], labels: Sequence[str]) -> int:
    """Pack booleans into an integer; ``labels[i]`` is bit ``i`` (value ``2**i``)."""
    _check_labels(labels)
    extra = set(flags) - set(labels)
    if extra:
        raise ValueError(f"unknown labels: {sorted(extra)}")
    missing = [label for label in labels if label not in flags]
    if missing:
        raise ValueError(f"missing labels: {missing}")
    return sum(1 << i for i, label in enumerate(labels) if flags[label])


def decode_bitmask(val: int, labels: list[str]) -> dict:
    """Unpack an integer produced by :func:`encode_bitmask`."""
    _check_labels(labels)
    if isinstance(val, bool) or not isinstance(val, int):
        raise TypeError(f"bitmask must be an int, got {type(val).__name__}")
    if not 0 <= val < 1 << len(labels):
        raise ValueError(f"{val} is out of range for {len(labels)} flags")
    return {label: bool(val >> i & 1) for i, label in enumerate(labels)}
