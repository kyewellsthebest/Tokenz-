# claude-token-floor

Tools that cut the tokens an agent spends on code work:

- `sniper.py` runs locally and shrinks what the agent has to read: file outlines, line slices, compressed command output, cleaned web pages, line-range patches.
- `swarm.py` runs many yes/no checks over many inputs as a few batched, single-turn model calls instead of one agent per input.
- `SKILL.md` tells Claude Code when to use them.

`PROMPT.md` is the build prompt this repo was generated and verified against; `PROMPT_CHANGELOG.md` explains each change from the original prompt.

## What it saves, measured

Measured on 2026-12-12 with `bench/live_bench.py`. Thirty code-audit tasks (twenty distinct snippets, four checks each) were run against real models through two pipelines. "Naive" is one single-turn call per task with a conversational system prompt and a JSON-object answer. Token counts are the providers' own `usage` numbers; accuracy is the share of tasks whose four flags all matched ground truth.

| Model (provider) | Naive tokens | Naive accuracy | Token-floor tokens | Token-floor accuracy | Reduction |
|---|---|---|---|---|---|
| claude-haiku-4.5 (OpenRouter) | 10,389 | 30/30 | 3,734 | 30/30 | 64% |
| claude-haiku-5.5 (OpenRouter), reasoning off | 13,325 | 30/30 | 5,011 | 30/30 | 62% |
| qwen3.8-27b (Groq) | 9,223 | 29/30 | 3,226 to 4,957 (4 runs) | 30/30 (4 runs) | 46% to 65% |
| gpt-oss-20b (Groq), reasoning low | 12,282 | 30/30 | 3,700 to 5,958 (5 runs) | 13/30 to 29/30 | 51% to 70%, not usable |

These are the shipped defaults (check-name answers, no prefill, interning off), one run per row unless a range is given. A second Haiku 5.5 run after the last code change reproduced its row exactly (13,325 and 5,011 tokens, 30/30 both). On Haiku 4.5 three more runs of the same configuration scored 30/30, 30/30 and 28/30. The qwen range is one run in which a reply failed to parse and the batch was split and re-sent (4,957 tokens), and three runs without that (3,226 to 3,285). gpt-oss-20b is accurate one task per call and unreliable ten per call: it often returned eleven answers for ten items and its batched accuracy varied from run to run. Measure your own model with `bench/live_bench.py` before trusting batched results, and lower `batching.batch_size` if it scores below the naive column.

What produced the saving, and what did not:

- A third of those tasks were duplicates. With no duplicates the reduction on the same runs is about 45%; that part comes from batching ten items per call and from short answers. Deduplication saves in proportion to your duplicate rate and nothing otherwise.
- Token reduction is not cost reduction. Output tokens cost five times input tokens on the Claude models. On the Haiku 5.5 row the token reduction is 62.4% and the cost reduction, at $0.10 input and $0.50 output per million tokens, is 64.6% (12,106 in / 1,219 out against 4,652 in / 359 out). `config.yaml` holds the prices; the demo prints cost on its own line.
- The offline demo reports 84% because 70 of its 100 tasks are duplicates. Reductions of 85–95% need that kind of duplicate rate, or a baseline of multi-turn tool-using subagents, which this project does not measure.
- Prompt caching contributed nothing. The shared prefix of a terse job is a few hundred tokens and Anthropic caches only prefixes of 512 tokens or more (4,096 on Haiku 4.5). It starts paying when a job carries a large shared `context`.

### Why workers answer with check names, not a bitmask integer

Asking each worker for one integer 0–255 per item is the shortest possible reply, and it is available as `output.encoding: int`. On the runs above it was not usable:

| Model | Names (default) | Integer bitmask |
|---|---|---|
| claude-haiku-4.5 | 30/30 | 10/30 to 17/30 (5 runs) |
| claude-haiku-5.5 | 30/30 | 1/30 to 11/30 (5 runs) |
| qwen3.8-27b | 30/30 | 22/30 to 26/30 (4 runs) |
| gpt-oss-20b | 13/30 to 29/30 | 0/30 (every reply truncated by reasoning) |

A model without reasoning tokens cannot classify several checks and add their weights in one step. Listing the names of the true checks costs about 17 output tokens per item instead of 3, keeps accuracy at the naive level on the first three models, and still totals within 6% of the integer format because input dominates. The bitmask is built locally from the names (`codec.encode_bitmask`), which is where it belongs.

## Install

```bash
git clone <this repo> ~/.claude/skills/claude-token-floor
pip install pyyaml                      # all swarm.py needs
pip install -r ~/.claude/skills/claude-token-floor/requirements.txt   # optional extras
```

Cloning into `~/.claude/skills/claude-token-floor/` puts `SKILL.md` where Claude Code discovers it and keeps the scripts next to it; the skill refers to them by that directory. Python 3.11 or newer (the suite was run on 3.11 and 3.13).

| Dependency | Needed for | Without it |
|---|---|---|
| PyYAML | `swarm.py` (reads `config.yaml`) | `swarm.py` exits with an install hint |
| anthropic | `provider: anthropic` | use `provider: openai_compatible`; `--demo` is unaffected |
| trafilatura | `sniper.py web` article extraction | built-in HTML cleaner |
| tree-sitter + grammars | `sniper.py map` on JS/TS | built-in scanner |

`sniper.py map`, `slice`, `exec` and `patch` use only the standard library.

## sniper.py

```bash
python sniper.py map src/app.py                # outline with [start:end] ranges
python sniper.py slice src/app.py 120:160      # those lines, numbered
python sniper.py exec "pytest -q"              # run, compress, keep the exit code
python sniper.py web "https://example.org/doc" # page as Markdown
python sniper.py patch src/app.py 130:134 <<'EOF'
    return compute(x)
EOF
```

**map** prints imports, classes and function signatures with exact line ranges for Python (`ast`), JavaScript and TypeScript (tree-sitter when installed, a built-in scanner otherwise), and the heading tree of Markdown files. Other file types are refused with the `slice` command to use instead.

**slice** prints `<n>|<text>` for the requested lines (1-based, inclusive). An end past the last line is clamped and a note says how many lines the file has; a start past the last line is an error that says the same. `--sha` appends an 8-hex fingerprint of the range for `patch --expect`.

**exec** takes one quoted shell command line, or `--` followed by an argv that runs without a shell. It closes stdin, enforces `--timeout` (default 300 s, exit code 124), strips ANSI codes and progress redraws, folds repeated lines and blocks, and hides passing-test lines. On success it prints the remaining output. On failure it prints the first failure block with five lines of context and the final summary line, says how many failures there were, and gives the path of the full log so the rest can be sliced. The command's exit code is returned unchanged (a signal becomes 128+n, a missing program 127). Logs live in a private temp directory and the newest 20 are kept.

`exec` runs whatever it is given with your privileges, exactly like a shell. Do not pre-approve `sniper.py exec` in Claude Code permission settings: that would pre-approve every command.

**web** fetches a page and reduces it to Markdown. `--engine local|jina|auto` (or `SNIPER_WEB_ENGINE`) selects the engine and `--timeout` bounds the fetch:

- `local` (default): fetch here, extract with trafilatura or the built-in cleaner. Nothing is sent to a third party.
- `jina`: Jina Reader at `https://r.jina.ai/<url>`, with `Authorization: Bearer $JINA_API_KEY` when that variable is set. Better on JavaScript-heavy pages. This engine discloses the URL to a third party (Jina).
- `auto`: Jina first, local on failure.

Only `http` and `https` URLs without embedded credentials are fetched, up to 3 MB. Loopback, private-network and link-local hosts (including cloud metadata addresses) are refused on the first request and on every redirect unless `--allow-private` is given, and are never sent to Jina. Output is labelled untrusted. The full page is saved to a temp file so it can be mapped and sliced.

**patch** replaces lines `<start>:<end>` with stdin (or `--text`); empty input deletes; `<n>+` inserts after line n (`0+` is the top of the file). A range past the end of the file is refused, because the line numbers are probably stale. It refuses files outside the working directory (`--allow-outside` to override), binary files and non-UTF-8 text, writes atomically, and keeps the file's mode and line endings. `--expect <sha>` refuses the patch if the range changed since `slice --sha` read it.

**Circuit breaker.** Everything sniper prints passes through one check: output over 1,200 estimated tokens (`--max-tokens N` before the subcommand, or `SNIPER_MAX_TOKENS`) keeps its head and tail, drops the middle, and ends with `[TRUNCATED: <what to do next>]`.

## swarm.py

```bash
python swarm.py tasks.json                      # prints a compact JSON summary
python swarm.py tasks.json --out r.json         # also writes per-task flags
python swarm.py tasks.json --config other.yaml  # another config file
python swarm.py tasks.json --dry-run            # plan and estimate; no API call
python swarm.py tasks.json --resume done.jsonl  # record finished inputs, skip them next time
python swarm.py --demo                          # offline simulation, no key needed
```

| Flag | Effect |
|---|---|
| `--out FILE` | Write per-task decoded flags, errors and the synthesis text to FILE |
| `--config FILE` | Use FILE instead of the `config.yaml` next to `swarm.py` |
| `--dry-run` | Print `tasks`, `unique`, `batches`, `estimated_in`, `estimated_out_max` (the sum of the `max_tokens` caps) and whether the prefix can be cached. Estimates come from `codec.estimate_tokens`. No transport is built and no key is needed |
| `--resume FILE` | Append each answered distinct input to FILE (JSON lines) when its batch finishes. A later run with the same FILE skips those inputs, so an interrupted job costs nothing twice. Failed inputs are not recorded and are retried. Entries are tied to the instruction, labels, context, worker model and reply encoding, so a changed job starts fresh |
| `--demo` | Offline simulation and Token Savings Report |

`tasks.json`:

```json
{
  "instruction": "Audit each Python snippet. bare_except: an except clause with no exception type. eval_call: calls eval().",
  "labels": ["bare_except", "eval_call"],
  "context": "optional text shared by every task; it goes in the cached prefix",
  "synthesize": false,
  "tasks": [
    {"id": "a.py", "input": "try:\n    run()\nexcept:\n    pass"},
    {"id": "b.py", "input": "print(eval(expr))"}
  ]
}
```

One to eight labels. Output:

```json
{"tasks":2,"unique":2,"true":{"bare_except":["a.py"],"eval_call":["b.py"]},"usage":{"calls":1,"in":212,"out":19,"cached":0,"retries":0},"errors":{}}
```

`true` lists, per label, the task ids for which that check is true, in job order. `usage.in` is total input including cached tokens; `cached` is the part read from the prompt cache. `errors` maps a task id to the reason it has no answer. `resumed` (with `--resume`) counts distinct inputs taken from the file, and `synthesis` holds the prose when the job asked for it. Logs go to stderr.

The exit code is 0 when every task was answered, 1 when some are listed under `errors`, 2 for a bad job file or configuration.

### How a job runs

1. **Ceiling.** A task whose input exceeds `batching.max_task_input_tokens` is reported as an error. Inputs are never truncated.
2. **Dedup.** Inputs are canonicalised (Unicode NFC, line endings, trailing whitespace, blank lines at the ends) and hashed with SHA-256. Each distinct input is sent once and its answer is copied to every task id that shares it.
3. **Batch.** Distinct inputs are packed ten to a call (`<<n>>` headers for multi-line inputs), closing a batch early at `max_batch_input_tokens`.
4. **Intern (opt-in).** With `interning.enabled: true`, within a batch, URLs and file paths that repeat are replaced by `@0`, `@1`, … with a legend, when the estimator says that saves tokens.
5. **Call.** Each batch is one stateless call: a system prompt, one user message, no tools, no history. The system prompt is identical for every batch and marked `cache_control: ephemeral` on the Anthropic path. `max_tokens` is the worst-case valid reply for the batch (every check true on every item), measured with the estimator, times `output.max_tokens_margin`. The reply is cut at a stop sequence. If the prefix is too short to cache, a line on stderr says so; it is never padded.
6. **Check.** A reply that is truncated, refused, missing an item, has an extra item or names an unknown check is not trusted: the batch is split in half and retried until the bad item stands alone and is reported as an error.
7. **Retry.** 408, 409, 429, 5xx and network errors are retried with full-jitter exponential backoff, honouring `Retry-After`. A 429 also pauses every worker until the retry time, so queued calls do not each spend a retry on the same rate-limit window.
8. **Synthesis.** With `"synthesize": true`, one call to the orchestrator model turns the result table into prose.

`concurrency.max_in_flight` (default 20) caps simultaneous calls. After dedup and batching, 100 tasks are usually three to ten calls, so the cap matters mainly for large jobs.

### Providers and model profiles

`provider: anthropic` uses the official SDK and its credential chain. `provider: openai_compatible` posts to `<base_url>/chat/completions` for OpenRouter, Groq, vLLM or SGLang, with the key read from the environment variable named in `api_key_env`.

Models differ in what a request may contain, so `config.yaml` has a `model_profiles` table matched by name prefix:

| Behaviour | Where it applies | Profile setting |
|---|---|---|
| A trailing assistant message (prefill) is rejected with a 400 | Claude Haiku 5.5, Sonnet 4.6 and later | `prefill: false` |
| Prefill is accepted, but measured worse: no token saving (the model continues in pretty-printed JSON) and 18/30 exact in two of four runs against 29/30 in four of four without it | Claude Haiku 4.5 | `prefill: false` (set `true` to opt in) |
| Thinking is on by default and consumes `max_tokens` before any answer | Claude Haiku 5.5; reasoning models such as gpt-oss | `thinking: disabled` + `effort: low`, or `extra_body` on OpenAI-compatible endpoints |
| Smallest cacheable prefix | 512 tokens on current models, 4,096 on Haiku 4.5 | `cache_min_tokens` |

Measured on the live endpoints: Haiku 5.5 answered a prefilled request with `400 This model does not support assistant message prefill`; with thinking left on and a 64-token cap it returned no text at all; Groq's qwen model accepted the prefill but restarted its answer with a fresh bracket. The parser accepts replies with or without the leading and trailing bracket, and inside a code fence.

Interning is off by default. It saved about 7% of tokens, and on Claude Haiku 4.5 it cost one task in thirty in four of four runs (29/30 against 30/30, 30/30, 30/30, 28/30 without it). On Haiku 5.5 accuracy was 30/30 either way. Enable it with `interning.enabled: true` when inputs repeat long paths or URLs and your model handles the alias legend.

### Reproducing the numbers

```bash
export OPENAI_API_KEY=...   # your OpenRouter or Groq key
python bench/live_bench.py --base-url https://openrouter.ai/api/v1 \
    --model anthropic/claude-haiku-4.5
python bench/count_tokens.py SKILL.md --base-url https://openrouter.ai/api/v1 \
    --model anthropic/claude-haiku-5.5 --extra-body '{"reasoning":{"enabled":false}}'
```

`live_bench.py` runs both pipelines on the labelled set from `demo.py` and prints provider-reported usage and exact-match accuracy for each, for both reply encodings. It costs a few cents. Run it on your own model before trusting batched answers.

## When this does not help

- **Few tasks.** Below about four inputs there is nothing to batch; ask directly.
- **Unique inputs.** Deduplication saves exactly your duplicate rate. With none, expect the batching share only (about 45% on the runs above).
- **Checks that need reasoning or tools.** Workers get one turn, no tools and no thinking. A check that needs the model to read another file, run something or reason in several steps belongs in an agent, not here.
- **Weak models that miscount batched items.** gpt-oss-20b returned eleven answers for ten items and scored 13/30 to 29/30 batched against 30/30 one per call. Lower `batching.batch_size` (down to 1) or use a stronger model.
- **Prefixes too short to cache.** A terse job has a prefix of a few hundred tokens, under every Claude model's minimum, so prompt caching gives no discount. It pays only with a large shared `context`.
- **Small files and short commands.** `sniper.py` adds a process spawn; reading a 40-line file or running `git status` directly is cheaper.

## Not built (possible extensions)

- **Message Batches API.** Asynchronous, 50% price discount; it would stack with everything here for jobs that can wait.
- **Structured-output schemas** in place of the tolerant reply parser.
- **Job types other than boolean checks**, such as extraction or scoring.

## Token estimates

`codec.estimate_tokens` is a character-class heuristic used where no provider count exists: the circuit breaker, batch sizing and the offline demo. On a 5,027-character batch prompt of code it estimated 1,840 tokens where providers reported 1,457 (gpt-oss), 1,499 (qwen), 1,701 (Haiku 4.5) and 2,313 (Haiku 5.5). Treat it as accurate to about ±25%, and note that the same text costs about 30% more tokens on Claude Haiku 5.5 and Sonnet 5.5 than on Haiku 4.5. Reports from real runs always use the provider's `usage`.

`SKILL.md` measures **448 tokens** including frontmatter on Claude Haiku 5.5, Sonnet 5.5 and Opus 5.5 (the newest tokenizer), and 340 on Claude Haiku 4.5. Method: `bench/count_tokens.py` through OpenRouter on 2026-12-12, provider `usage.prompt_tokens` for a request carrying the file minus the same request carrying one character (the API rejects an empty message). The limit is 450, so re-measure after any edit; an offline test holds the estimator at a calibrated bound.

## Files

| File | Role |
|---|---|
| `SKILL.md` | Rules loaded by Claude Code |
| `sniper.py` | CLI: map, slice, exec, web, patch, circuit breaker |
| `jsmap.py` | JavaScript/TypeScript outline (tree-sitter and scanner) |
| `logfilter.py` | Command runner and log compression |
| `webclean.py` | URL policy, fetch, HTML to Markdown |
| `codec.py` | Token estimate, dedup, interning, batch packing, answer parsing, bitmasks |
| `swarm.py` | Async engine and CLI |
| `transports.py` | Anthropic SDK, OpenAI-compatible HTTP, simulated transport |
| `demo.py` | Demo workload, simulated model, Token Savings Report |
| `config.yaml` | Models, concurrency, batching, output and per-model profiles |
| `bench/` | Live benchmark and tokenizer-based token counter |
| `tests/` | pytest suite; runs offline |

```bash
python -m pytest tests -q
```
