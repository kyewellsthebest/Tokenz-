"""A harder labelled set for the live benchmark: 64 Python snippets, 6 checks.

Each snippet is assembled from independent fragments. A fragment either
triggers its check (``True``) or is a near miss that must not (``False``):
``ast.literal_eval`` next to ``eval``, ``except Exception:`` next to a bare
``except:``, a header name next to a credential, bound SQL parameters next to
string-built SQL, ``bucket=None`` next to ``bucket=[]``, ``httpx.get`` next to
``requests.get``. Ground truth is known by construction: it is the set of
checks whose chosen fragment is a positive one. The definitions in
``INSTRUCTION`` are written so that every near miss has one defensible answer.
"""
from __future__ import annotations

import random

LABELS = ["bare_except", "eval_call", "hardcoded_secret", "sql_concat",
          "mutable_default", "no_timeout"]

INSTRUCTION = (
    "Audit each Python snippet. "
    "bare_except: an `except:` clause with no exception type at all "
    "(`except Exception:` and `except BaseException:` do not count). "
    "eval_call: the code calls the builtin eval(); methods named eval, "
    "ast.literal_eval and text in comments or strings do not count. "
    "hardcoded_secret: a password, token or API key value written as a string "
    "literal, including as a fallback default; names of headers or environment "
    "variables are not secrets. "
    "sql_concat: SQL text built by putting a variable into it with +, %, an "
    "f-string or .format(); bound parameters passed separately do not count. "
    "mutable_default: a function parameter whose default is a list, dict or set "
    "(literal or constructor call); None and tuples do not count. "
    "no_timeout: a call to the requests library (requests.get, requests.post, ...) "
    "with no timeout= argument; other HTTP libraries do not count."
)

# For each check: (is_positive, code template). ``{n}`` is a per-snippet name.
FRAGMENTS: dict[str, list[tuple[bool, str]]] = {
    "bare_except": [
        (True, "try:\n    {n}_state = load_{n}()\nexcept:\n    {n}_state = None"),
        (True, "try:\n    sync_{n}()\nexcept:  # best effort\n    pass"),
        (False, "try:\n    {n}_state = load_{n}()\nexcept Exception:\n    {n}_state = None"),
        (False, "try:\n    sync_{n}()\nexcept (KeyError, ValueError):\n    pass"),
        (False, "try:\n    sync_{n}()\nexcept BaseException as err:\n    raise RuntimeError(\"{n}\") from err"),
        (False, "HELP_{n} = \"wrap the call in try/except: and retry\""),
    ],
    "eval_call": [
        (True, "{n}_value = eval({n}_expr)"),
        (True, "{n}_handler = eval(\"on_\" + {n}_kind)"),
        (False, "{n}_value = ast.literal_eval({n}_expr)"),
        (False, "{n}_model.eval()"),
        (False, "# eval({n}_expr) was removed in v2\n{n}_value = parse({n}_expr)"),
        (False, "{n}_score = evaluate({n}_expr)"),
    ],
    "hardcoded_secret": [
        (True, "{N}_API_KEY = \"sk_live_9f8a7b6c5d4e3f2a\""),
        (True, "{n}_db = connect({n}_host, password=\"Tr0ub4dor&3\")"),
        (True, "{N}_TOKEN = os.getenv(\"{N}_TOKEN\", \"ghp_x8Kq2LmN4pR7sT1v\")"),
        (False, "{N}_API_KEY = os.environ[\"{N}_API_KEY\"]"),
        (False, "{N}_AUTH_HEADER = \"X-Api-Key\""),
        (False, "{n}_password = getpass.getpass(\"Password: \")"),
    ],
    "sql_concat": [
        (True, "cur.execute(\"SELECT * FROM {n} WHERE id = \" + {n}_id)"),
        (True, "cur.execute(f\"DELETE FROM {n} WHERE id = {{{n}_id}}\")"),
        (True, "{n}_query = \"SELECT name FROM {n} WHERE code = '%s'\" % {n}_code\ncur.execute({n}_query)"),
        (False, "cur.execute(\"SELECT * FROM {n} WHERE id = %s\", ({n}_id,))"),
        (False, "cur.execute(\"SELECT * FROM {n} \" \"WHERE active = 1\")"),
        (False, "log.info(\"deleted {n} \" + str({n}_id))"),
    ],
    "mutable_default": [
        (True, "def add_{n}(item, bucket=[]):\n    bucket.append(item)\n    return bucket"),
        (True, "def configure_{n}(name, *, options={{}}):\n    return dict(options, name=name)"),
        (True, "def collect_{n}(item, seen=set()):\n    seen.add(item)\n    return seen"),
        (False, "def add_{n}(item, bucket=None):\n    bucket = bucket or []\n    bucket.append(item)\n    return bucket"),
        (False, "def add_{n}(item, bucket=()):\n    return (*bucket, item)"),
        (False, "@dataclass\nclass {N}Batch:\n    items: list = field(default_factory=list)"),
    ],
    "no_timeout": [
        (True, "{n}_resp = requests.get({n}_url)"),
        (True, "{n}_resp = requests.post({n}_url, json={n}_payload, headers=HEADERS)"),
        (False, "{n}_resp = requests.get({n}_url, timeout=10)"),
        (False, "{n}_resp = requests.post(\n    {n}_url,\n    json={n}_payload,\n    timeout=TIMEOUT,\n)"),
        (False, "{n}_resp = httpx.get({n}_url)"),
    ],
}

_NAMES = ["refund", "ledger", "invoice", "session", "webhook", "payout", "profile",
          "catalog", "receipt", "shipment", "coupon", "tenant", "audit", "quota",
          "digest", "export"]


def build(count: int = 64, seed: int = 11) -> list[tuple[str, str, int]]:
    """``count`` distinct ``(task id, code, mask)`` triples.

    Every snippet carries a fragment for four of the six checks, in random
    order; the other two checks are absent and therefore false.
    """
    rng = random.Random(seed)
    out: list[tuple[str, str, int]] = []
    seen: set[str] = set()
    while len(out) < count:
        index = len(out)
        name = f"{_NAMES[index % len(_NAMES)]}{index}"
        chosen = rng.sample(LABELS, 4)
        mask, parts = 0, []
        for label in chosen:
            positive, template = rng.choice(FRAGMENTS[label])
            parts.append(template.format(n=name, N=name.upper()))
            mask |= positive << LABELS.index(label)
        code = "\n".join(parts)
        if code not in seen:
            seen.add(code)
            out.append((f"h{index:02d}", code, mask))
    return out


def examples() -> list[dict]:
    """Three worked examples for the job's ``examples`` field, built from near misses.

    They use fragments with names that never occur in :func:`build` output.
    """
    picks = [
        (("eval_call", 2), ("bare_except", 0), ("no_timeout", 4), ("hardcoded_secret", 4)),
        (("sql_concat", 4), ("mutable_default", 2), ("hardcoded_secret", 2), ("eval_call", 3)),
        (("mutable_default", 3), ("no_timeout", 1), ("sql_concat", 1), ("bare_except", 4)),
    ]
    out = []
    for i, pick in enumerate(picks):
        name = f"sample{i}"
        code, true = [], []
        for label, variant in pick:
            positive, template = FRAGMENTS[label][variant]
            code.append(template.format(n=name, N=name.upper()))
            if positive:
                true.append(label)
        out.append({"input": "\n".join(code), "true": true})
    return out
