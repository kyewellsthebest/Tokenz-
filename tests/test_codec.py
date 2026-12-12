import pytest

import codec


# -- token estimation ------------------------------------------------------- #

def test_estimate_tokens_basics():
    assert codec.estimate_tokens("") == 0
    assert codec.estimate_tokens("hello") == 1
    assert codec.estimate_tokens("a b c") == 3
    assert codec.estimate_tokens("x = 1\n") == 4  # x, =, 1, newline
    assert codec.estimate_tokens("a" * 60) == 10


# -- dedup ------------------------------------------------------------------ #

def test_dedupe_100_tasks_with_70_duplicates_runs_30_and_fans_out_to_100():
    tasks = [(f"t{i}", f"payload {i % 30}") for i in range(100)]
    plan = codec.dedupe(tasks)
    assert len(plan.unique) == 30
    assert plan.total == 100
    results = [f"r:{text}" for text in plan.unique]
    fanned = plan.fan_out(results)
    assert len(fanned) == 100
    assert all(fanned[f"t{i}"] == f"r:payload {i % 30}" for i in range(100))


def test_dedupe_canonicalises_formatting_noise_only():
    base = "def f():\n    return 1"
    variants = [base, base.replace("\n", "\r\n"), base + "   \n\n", "\n\n" + base,
                "def f():   \n    return 1"]
    plan = codec.dedupe([(str(i), v) for i, v in enumerate(variants)])
    assert plan.unique == [base]
    assert plan.owners == [["0", "1", "2", "3", "4"]]


def test_dedupe_keeps_meaningful_whitespace_and_case_apart():
    plan = codec.dedupe([("a", "if x:\n    y()"), ("b", "if x:\n        y()"),
                         ("c", "if X:\n    y()"), ("d", "if x:\n\n    y()")])
    assert len(plan.unique) == 4


def test_dedupe_unicode_normalisation():
    plan = codec.dedupe([("a", "caf\u00e9"), ("b", "cafe\u0301")])
    assert len(plan.unique) == 1


def test_dedupe_ignores_ids_but_rejects_duplicate_ids():
    assert len(codec.dedupe([("a", "x"), ("b", "x")]).unique) == 1
    with pytest.raises(ValueError, match="duplicate task id"):
        codec.dedupe([("a", "x"), ("a", "y")])


def test_fan_out_rejects_wrong_result_count():
    plan = codec.dedupe([("a", "x"), ("b", "y")])
    with pytest.raises(ValueError):
        plan.fan_out(["only one"])


def test_payload_hash_is_sha256_of_canonical_text():
    assert codec.payload_hash("x \r\n") == codec.payload_hash("x")
    assert len(codec.payload_hash("x")) == 64


# -- interning -------------------------------------------------------------- #

LONG = "/srv/monorepo/services/payments-gateway/config/production/settings.yaml"


def test_intern_round_trip_with_legend():
    texts = [f"open('{LONG}')", f"read {LONG} twice: {LONG}", "no symbols here"]
    table = codec.intern(texts)
    assert table.symbols == [LONG]
    assert LONG not in "".join(table.texts)
    assert table.texts[2] == "no symbols here"
    assert [table.hydrate(t) for t in table.texts] == texts
    assert table.legend() == f"@0={LONG}"
    assert table.tokens_saved > 0
    before = sum(map(codec.estimate_tokens, texts))
    after = sum(map(codec.estimate_tokens, table.texts)) + codec.estimate_tokens(table.legend() + "\n")
    assert before - after == table.tokens_saved


def test_intern_skips_symbols_that_do_not_pay_for_themselves():
    # A single occurrence can never beat the cost of its legend line.
    texts = [f"open('{LONG}')", "something else"]
    table = codec.intern(texts)
    assert table.symbols == [] and table.texts == texts and table.legend() == ""
    assert table.hydrate("@0 stays") == "@0 stays"
    # A short path used twice costs less than alias + legend.
    short = ["cd /a/b/c", "ls /a/b/c"]
    assert codec.intern(short).texts == short


def test_intern_without_legend_pays_off_sooner_and_is_lossy():
    texts = [f"x {LONG}", f"y {LONG}"]
    table = codec.intern(texts, legend=False)
    assert table.symbols == [LONG]
    assert table.tokens_saved > codec.intern(texts).tokens_saved


def test_intern_many_symbols_use_multi_digit_aliases_and_round_trip():
    paths = [f"/data/warehouse/partition-{i:02d}/part-0000{i}.parquet" for i in range(12)]
    texts = [" ".join(paths), " ".join(reversed(paths))]
    table = codec.intern(texts)
    assert len(table.symbols) == 12
    assert "@11" in table.texts[0]
    assert [table.hydrate(t) for t in table.texts] == texts  # @1 must not eat @11


def test_intern_picks_a_sigil_that_is_absent_from_the_input():
    texts = [f"user@0host {LONG}", f"{LONG}"]
    table = codec.intern(texts)
    assert table.sigil == "$"
    assert [table.hydrate(t) for t in table.texts] == texts


def test_intern_gives_up_when_every_sigil_collides():
    texts = [f"@1 $2 ~3 %4 {LONG}", LONG]
    assert codec.intern(texts).texts == texts


def test_intern_identifiers_are_opt_in():
    secret = "sk_live_9f8a7b6c5d4e3f2a1b0c"
    texts = [f'TOKEN = "{secret}"', f'KEY = "{secret}"', f'K2 = "{secret}"']
    assert codec.intern(texts).texts == texts
    table = codec.intern(texts, identifiers=True)
    assert table.symbols == [secret]
    assert [table.hydrate(t) for t in table.texts] == texts


def test_intern_urls():
    url = "https://internal.example.org/api/v2/customers/export?format=csv"
    texts = [f"GET {url}", f"POST {url}"]
    table = codec.intern(texts)
    assert table.symbols == [url]
    assert [table.hydrate(t) for t in table.texts] == texts


# -- batch packing ---------------------------------------------------------- #

def test_pack_batch_single_line_uses_numbered_lines():
    assert codec.pack_batch(["a", "b", "c"]) == "0: a\n1: b\n2: c"


def test_pack_batch_multiline_uses_header_lines():
    packed = codec.pack_batch(["x = 1\n1: not an item", "y"])
    assert packed == "<<0>>\nx = 1\n1: not an item\n<<1>>\ny"


def test_pack_batch_rejects_empty():
    with pytest.raises(ValueError):
        codec.pack_batch([])


def test_chunk_by_size_and_token_budget():
    items = ["a"] * 25
    assert [len(g) for g in codec.chunk(items, 10)] == [10, 10, 5]
    assert codec.chunk(items, 10)[2] == [20, 21, 22, 23, 24]
    big = ["word " * 100] * 4  # ~100 tokens each
    assert [len(g) for g in codec.chunk(big, 10, max_tokens=250)] == [2, 2]
    assert [len(g) for g in codec.chunk(big, 10, max_tokens=50)] == [1, 1, 1, 1]
    assert codec.chunk([], 10) == []
    with pytest.raises(ValueError):
        codec.chunk(items, 0)


# -- answer parsing --------------------------------------------------------- #

LABELS = ["a", "b", "c"]


@pytest.mark.parametrize("text", [
    '{"0":["a"],"1":[],"2":["b","c"]}',
    '"0":["a"],"1":[],"2":["b","c"]',                 # prefilled { and stopped at }
    '{"0":["a"],"1":[],"2":["b","c"]',                # stop sequence only
    '```json\n{\n  "0": ["a"],\n  "1": [],\n  "2": ["c", "b"]\n}\n```',
    '\n  "0": ["a"],\n  "1": [],\n  "2": ["b", "c", "c"]\n',
    'Here are the results:\n{"0":["a"],"1":[],"2":["b","c"]}\nLet me know if you need more.',
    'Sure. {"0":["a"],"1":[],"2":["b","c"]',          # prose, then cut by the stop sequence
])
def test_parse_names_accepts_every_shape_a_model_returns(text):
    assert codec.parse_answers(text, 3, LABELS) == [1, 0, 6]


@pytest.mark.parametrize("text,reason", [
    ('{"0":["a"],"1":[]}', "expected items 0..2"),                   # missing item
    ('{"0":[],"1":[],"2":[],"3":[]}', "expected items 0..2"),        # extra item
    ('{"0":["a"],"1":[],"2":["zzz"]}', "unknown check"),
    ('{"0":"a","1":[],"2":[]}', "unknown check"),
    ('Sure! Here are the results', "not a JSON object"),
    ('{"0":["a"],"1":[],"2":["b"', "not a JSON object"),             # truncated
    ('', "expected items 0..2"),
])
def test_parse_names_rejects_bad_replies(text, reason):
    with pytest.raises(codec.AnswerError, match=reason):
        codec.parse_answers(text, 3, LABELS)


@pytest.mark.parametrize("text", ["[5,0,7]", "5, 0, 7", "[5, 0, 7", "```json\n[5,0,7]\n```", "5,0,7]"])
def test_parse_int_shapes(text):
    assert codec.parse_answers(text, 3, LABELS, "int") == [5, 0, 7]


@pytest.mark.parametrize("text", ["[5,0]", "[5,0,7,1]", "[5,0,8]", "[5,0,-1]", "[1 + 4,0,7]", "[a,b,c]", ""])
def test_parse_int_rejects_bad_replies(text):
    with pytest.raises(codec.AnswerError):
        codec.parse_answers(text, 3, LABELS, "int")


def test_answer_format_and_budget():
    names = codec.answer_format(LABELS)
    assert '{"0":["a"],"1":[]}' in names
    ints = codec.answer_format(LABELS, "int")
    assert "1=a, 2=b, 4=c" in ints
    with pytest.raises(ValueError):
        codec.answer_format(LABELS, "morse")
    for encoding in ("names", "int"):
        worst = codec.worst_reply(10, LABELS, encoding)
        assert codec.parse_answers(worst, 10, LABELS, encoding) == [7] * 10
        assert codec.answer_budget(10, LABELS, encoding, 1.0) == codec.estimate_tokens(worst)
        assert codec.answer_budget(10, LABELS, encoding, 1.5) == -(-codec.estimate_tokens(worst) * 3 // 2)
        assert codec.answer_budget(10, LABELS, encoding) > codec.answer_budget(5, LABELS, encoding)
    assert codec.answer_budget(4, EIGHT) > codec.answer_budget(4, LABELS)   # scales with the labels


# -- bitmask ---------------------------------------------------------------- #

EIGHT = [f"c{i}" for i in range(8)]


def test_bitmask_round_trip_all_256_values():
    for value in range(256):
        flags = codec.decode_bitmask(value, EIGHT)
        assert codec.encode_bitmask(flags, EIGHT) == value
    assert codec.decode_bitmask(0, EIGHT) == dict.fromkeys(EIGHT, False)
    assert codec.decode_bitmask(255, EIGHT) == dict.fromkeys(EIGHT, True)


def test_bitmask_bit_order_is_label_index():
    assert codec.decode_bitmask(5, ["x", "y", "z"]) == {"x": True, "y": False, "z": True}
    assert codec.encode_bitmask({"x": False, "y": True, "z": False}, ["x", "y", "z"]) == 2


@pytest.mark.parametrize("value", [-1, 8, 256])
def test_decode_bitmask_out_of_range(value):
    with pytest.raises(ValueError, match="out of range"):
        codec.decode_bitmask(value, ["x", "y", "z"])


@pytest.mark.parametrize("value", [True, 1.0, "3", None])
def test_decode_bitmask_rejects_non_int(value):
    with pytest.raises(TypeError):
        codec.decode_bitmask(value, ["x", "y"])


@pytest.mark.parametrize("labels", [[], [f"c{i}" for i in range(9)], ["a", "a"]])
def test_bitmask_rejects_bad_label_sets(labels):
    with pytest.raises(ValueError):
        codec.decode_bitmask(0, labels)
    with pytest.raises(ValueError):
        codec.encode_bitmask({}, labels)


def test_encode_bitmask_needs_exactly_the_labels():
    with pytest.raises(ValueError, match="missing"):
        codec.encode_bitmask({"x": True}, ["x", "y"])
    with pytest.raises(ValueError, match="unknown"):
        codec.encode_bitmask({"x": True, "y": False, "q": True}, ["x", "y"])
