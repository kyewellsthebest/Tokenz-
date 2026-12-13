# claude-token-floor

Tools that cut the tokens an agent spends on code work:

- `sniper.py` runs locally and shrinks what the agent has to read: file outlines, line slices, compressed command output, cleaned web pages, line-range patches.
- `swarm.py` runs many yes/no checks over many inputs as a few batched, single-turn model calls instead of one agent per input.
- `SKILL.md` tells Claude Code when to use them. `THINKING.md` is a short playbook for hard tasks that the skill reads only when it is stuck.

`PROMPT.md` is the build prompt this repo was generated and verified against; `PROMPT_CHANGELOG.md` explains each change from the original prompt.

## What it saves, measured

Measured on 2026-12-12 with `bench/live_bench.py`. Thirty code-audit tasks (twenty distinct snippets, four checks each) were run against real models through two pipelines. "Naive" is one single-turn call per task with a conversational system prompt and a JSON-object answer. Token counts are the providers' own `usage` numbers; accuracy is the share of tasks whose four flags all matched ground truth.

| Model (provider) | Naive tokens | Naive accuracy | Token-floor tokens | Token-floor accuracy | Reduction |
|---|---|---|---|---|---|
| claude-haiku-4.5 (OpenRouter) | 10,389 | 30/30 | 3,734 | 30/30 | 64% |
| claude-haiku-5.5 (OpenRouter), reasoning off | 13,325 | 30/30 | 5,011 | 30/30 | 62% |
| qwen3.8-27b (Groq) | 9,223 | 29/30 | 3,226 to 4,957 (4 runs) | 30/30 (4 runs) | 46% to 65% |
| gpt-oss-20b (Groq), reasoning low | 12,282 | 30/30 | 3,700 to 5,958 (5 runs) | 13/30 to 29/30 | 51% to 70%, not usable |

These rows use check-name answers, no prefill, interning off, ten items per call and no thinking, one run per row unless a range is given. Since 2026-12-13 the shipped Haiku 5.5 profile thinks at low effort and batches twenty per call (see "Reasoning tactics, measured"); on this easy set that default measured 5,736 to 6,481 tokens (29/30, 30/30, 30/30) against 14,348 to 14,482 for one call per task with the same thinking setting (30/30 three times), a 55% to 60% reduction and no accuracy gain over the 5,011-token row. A second Haiku 5.5 run after the last code change reproduced its row exactly (13,325 and 5,011 tokens, 30/30 both). On Haiku 4.5 three more runs of the same configuration scored 30/30, 30/30 and 28/30. The qwen range is one run in which a reply failed to parse and the batch was split and re-sent (4,957 tokens), and three runs without that (3,226 to 3,285). gpt-oss-20b is accurate one task per call and unreliable ten per call: it often returned eleven answers for ten items and its batched accuracy varied from run to run. Measure your own model with `bench/live_bench.py` before trusting batched results, and lower `batching.batch_size` if it scores below the naive column.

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

Two more opt-in encodings exist, `letters` (`{"0":"ac"}`, one letter per true check) and `checklist` (`{"0":{"check_a":1,"check_b":0}}`, every check answered). Neither beat `names` where it matters; the numbers are in the next section.

## Reasoning tactics, measured

Measured on 2026-12-13 with `bench/live_bench.py --set hard`: 64 distinct Python snippets, six checks each, no duplicates, built by `bench/hard_set.py` so that most snippets contain a near miss (`except Exception:` beside a bare `except:`, `ast.literal_eval` beside `eval`, a parameterised query beside a formatted one). Ground truth comes from the generator. "Exact" is the number of snippets out of 64 with all six flags right. Three runs per cell unless stated; tokens are provider `usage` totals, thinking included.

| Configuration | claude-haiku-5.5 (OpenRouter) | claude-haiku-4.5 (OpenRouter) | gpt-oss-20b (Groq), reasoning low |
|---|---|---|---|
| Naive, one call per task, no thinking | 62-64, 37.2k | 50-52, 29.0k | 58, 33.7k (1 run; reasoning cannot be switched off) |
| Naive, thinking at low effort | 64, 64, 64, 44.3k | not run | as above |
| Batches of 10, no thinking (the previous default) | 36-40, 11.9k | 52-55, 9.0k | 35-37, 29.2k-38.6k (11 to 18 batch splits) |
| Batches of 5, no thinking | 44-47, 14.0k | 52-54, 10.6k | 37 and 43, 38.6k-41.3k (2 runs) |
| Batches of 20, no thinking | 25-32, 10.9k | 50-53, 8.2k-10.9k | not run |
| One per call, terse prompt, no thinking | 54-58, 32.4k | 46-48, 24.5k | not run |
| `letters` reply encoding | 20-21, 11.5k-15.9k | 41-43, 8.6k | not run |
| `checklist` reply encoding, batches of 10 | 50-52, 14.9k | 48-52, 12.1k | not run |
| Three worked `examples` | 33-35, 15.1k | 56-57, 11.2k | not run |
| Thinking, batches of 10 | 64, 64, 64, 18.6k | 62-64, 18.2k | n/a |
| **Thinking, batches of 20** | **64, 64, 64, 17.2k** (shipped profile, re-run: 16.8k-17.4k) | 59-64, 15.8k | n/a |
| Thinking, batches of 25 | 64, 64, 64, 16.8k | not run | n/a |
| Cascade: second pass, then re-ask disagreements one at a time with reasoning | 59-60, 46.5k-48.1k (36-38 escalated) | 59-60, 25.1k (12-13 escalated) | not run |
| Cascade, same but plain re-ask | 54-57, 42.5k-44.3k | 56-59, 22.8k | not run |
| Cascade, plain re-ask, 3 votes | 56-57, 82k | 56-57, 29.6k-36.3k | not run |

Thinking on Haiku 5.5 is OpenRouter `reasoning: {effort: low}`; on Haiku 4.5 it is `reasoning: {max_tokens: 1024}`. The cascade rows cap escalation at 60% of items on Haiku 5.5 and 25% on Haiku 4.5; with the 25% cap Haiku 5.5 scored 46-49 at 33.8k.

What was adopted, and the number that decided it:

- **Thinking at low effort is the default for Haiku 5.5.** Without it, batched answers lost 24 to 28 of 64 hard snippets; with it all 64 were right in every run, at 17k tokens against 37k for one call per task. This is a token reduction of 54%, not a matching cost reduction: thinking is billed as output. At $0.10 in and $0.50 out per million tokens the three shipped-profile runs cost 15% less than one call per task without thinking (which scored 62-64) and 48% less than one call per task with thinking. On easy checks thinking buys nothing; the comment in `config.yaml` shows the two lines to change.
- **Twenty items per call for Haiku 5.5, as a per-profile `batch_size`.** With thinking, 10, 20 and 25 per call all scored 64/64 three times, and 20 used 8% fewer tokens than 10. Without thinking, 20 per call scored 25-32, so `batching.batch_size` stays 10 for every other model.
- **Haiku 4.5 keeps thinking off.** Thinking raised it from 52-55 to 62-64 for twice the tokens; that is left as a documented opt-in. Its plain batches already beat its own one-call-per-task baseline (52-55 against 50-52).
- **Worked examples stay opt-in.** They added two to three snippets on Haiku 4.5 and nothing on Haiku 5.5, for 25% more tokens. With `cache_control` the examples prefix was cached on Haiku 5.5: 5,663 tokens written on the first run, 5,663 of 13,914 input tokens read from cache on each of the next two. On Haiku 4.5 the prefix is under the 4,096-token minimum and nothing is cached.
- **The cascade stays opt-in, off.** Only one uncertainty signal works. A worker asked to flag its own doubtful answers flagged 0 or 1 items while 25 were wrong. Items that went through split-and-retry: none on either Haiku. Disagreement between two passes with different batch order caught 21-23 of 25-26 errors on Haiku 5.5 and 7-9 of 8-10 on Haiku 4.5, and re-asking those items one at a time with a reasoning line fixed 18-23 answers and broke none on Haiku 5.5 (60% cap, 3 runs; 10 fixed, none broken at the 25% cap) and fixed 5-7 and broke 1-2 on Haiku 4.5. But on both models the thinking batch scored higher for fewer tokens, so the cascade is for models that cannot think.
- **Single-letter codes, the checklist encoding and the integer bitmask stay opt-in.** Letters halved accuracy on Haiku 5.5. The checklist (every check listed with 0 or 1) helped Haiku 5.5 without thinking (50-52 against 36-40) for 25% more tokens and hurt Haiku 4.5; thinking makes it unnecessary.
- **gpt-oss-20b is still not usable batched**: 35-37 against 58 one per call, with no token saving.

None of this is training. See "Named techniques, and what this repo does about them".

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
python sniper.py lesson "pytest hangs on test_io -> run with -p no:cacheprovider"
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

**lesson** appends one line to `.claude/LESSONS.md` in the current project, creating it if needed. A line already present (ignoring case and spacing) is not added again. The file is capped at 400 estimated tokens: the oldest lines are dropped first, and a single lesson is limited to 240 characters. `--file` and `--max-tokens` override the path and the cap. It writes that one file and nothing else; the skill's own files are never edited.

**Circuit breaker.** Everything sniper prints passes through one check: output over 1,200 estimated tokens (`--max-tokens N` before the subcommand, or `SNIPER_MAX_TOKENS`) keeps its head and tail, drops the middle, and ends with `[TRUNCATED: <what to do next>]`.

## swarm.py

```bash
python swarm.py tasks.json                      # prints a compact JSON summary
python swarm.py tasks.json --out r.json         # also writes per-task flags
python swarm.py tasks.json --config other.yaml  # another config file
python swarm.py tasks.json --dry-run            # plan and estimate; no API call
python swarm.py tasks.json --resume done.jsonl  # result cache: skip inputs answered before
python swarm.py --demo                          # offline simulation, no key needed
```

| Flag | Effect |
|---|---|
| `--out FILE` | Write per-task decoded flags, errors and the synthesis text to FILE |
| `--config FILE` | Use FILE instead of the `config.yaml` next to `swarm.py` |
| `--dry-run` | Print `tasks`, `unique`, `batches`, `estimated_in`, `estimated_out_max` (the sum of the `max_tokens` caps), whether the prefix can be cached, and with the cascade on `cascade_second_pass_batches` and `cascade_max_escalation_calls`. Estimates come from `codec.estimate_tokens`. No transport is built and no key is needed |
| `--resume FILE` | Append each answered distinct input to FILE (JSON lines) when its batch finishes. A later run with the same FILE skips those inputs, so an interrupted job costs nothing twice. Failed inputs are not recorded and are retried. Entries are tied to the instruction, labels, context, examples, worker model and reply encoding, so a changed job starts fresh. The file works across jobs and runs: `cache.results_file` in `config.yaml` names one to use on every run without the flag. A repeated input then costs zero tokens (not measured live: it makes no call) |
| `--demo` | Offline simulation and Token Savings Report |

`tasks.json`:

```json
{
  "instruction": "Audit each Python snippet. bare_except: an except clause with no exception type. eval_call: calls eval().",
  "labels": ["bare_except", "eval_call"],
  "context": "optional text shared by every task; it goes in the cached prefix",
  "synthesize": false,
  "examples": [{"input": "try:\n    go()\nexcept Exception:\n    pass", "true": []}],
  "tasks": [
    {"id": "a.py", "input": "try:\n    run()\nexcept:\n    pass"},
    {"id": "b.py", "input": "print(eval(expr))"}
  ]
}
```

One to eight labels. `examples` is optional: worked inputs with the checks that are true for each, rendered once in the shared prefix as an example message and the exact reply expected for it. Labels in `true` must be in `labels`. Output:

```json
{"tasks":2,"unique":2,"true":{"bare_except":["a.py"],"eval_call":["b.py"]},"usage":{"calls":1,"in":212,"out":19,"cached":0,"retries":0},"errors":{}}
```

`true` lists, per label, the task ids for which that check is true, in job order. `usage.in` is total input including cached tokens; `cached` is the part read from the prompt cache. `errors` maps a task id to the reason it has no answer. `resumed` (with a result cache) counts distinct inputs taken from the file, and `synthesis` holds the prose when the job asked for it. With the cascade on, `cascade` holds `flagged`, `escalated`, `changed` (answers the escalation altered) and its own `calls`, `in` and `out`, which are not included in `usage`. Logs go to stderr.

The exit code is 0 when every task was answered, 1 when some are listed under `errors`, 2 for a bad job file or configuration.

### How a job runs

1. **Ceiling.** A task whose input exceeds `batching.max_task_input_tokens` is reported as an error. Inputs are never truncated.
2. **Dedup.** Inputs are canonicalised (Unicode NFC, line endings, trailing whitespace, blank lines at the ends) and hashed with SHA-256. Each distinct input is sent once and its answer is copied to every task id that shares it.
3. **Batch.** Distinct inputs are packed ten to a call (twenty for the Haiku 5.5 profile) (`<<n>>` headers for multi-line inputs), closing a batch early at `max_batch_input_tokens`.
4. **Intern (opt-in).** With `interning.enabled: true`, within a batch, URLs and file paths that repeat are replaced by `@0`, `@1`, … with a legend, when the estimator says that saves tokens.
5. **Call.** Each batch is one stateless call: a system prompt, one user message, no tools, no history. The system prompt is identical for every batch and marked `cache_control: ephemeral` on the Anthropic path. `max_tokens` is the worst-case valid reply for the batch (every check true on every item), measured with the estimator, times `output.max_tokens_margin`. The reply is cut at a stop sequence. If the prefix is too short to cache, a line on stderr says so; it is never padded.
6. **Check.** A reply that is truncated, refused, missing an item, has an extra item or names an unknown check is not trusted: the batch is split in half and retried until the bad item stands alone and is reported as an error.
7. **Retry.** 408, 409, 429, 5xx and network errors are retried with full-jitter exponential backoff, honouring `Retry-After`. A 429 also pauses every worker until the retry time, so queued calls do not each spend a retry on the same rate-limit window.
8. **Cascade (opt-in).** With `cascade.enabled: true`, items marked uncertain are asked again, one per call, and only those. Signals: `disagree` (a second cheap pass in reverse order with different batch boundaries; an item whose two answers differ is uncertain), `self_flag` (the worker lists doubtful items under a `"?"` key) and `split` (the item went through split-and-retry). `mode: reason` asks for a few lines of reasoning ending in `ANSWER: [...]`, which is parsed locally and discarded; `mode: direct` repeats the plain question. `model` is `worker` or `orchestrator`, `votes` asks several times and takes the majority per check (a tie keeps the first answer), and `max_share` is a hard cap on the share of distinct inputs escalated, most-signalled first.
9. **Synthesis.** With `"synthesize": true`, one call to the orchestrator model turns the result table into prose.

`concurrency.max_in_flight` (default 20) caps simultaneous calls. After dedup and batching, 100 tasks are usually three to ten calls, so the cap matters mainly for large jobs.

### Providers and model profiles

`provider: anthropic` uses the official SDK and its credential chain. `provider: openai_compatible` posts to `<base_url>/chat/completions` for OpenRouter, Groq, vLLM or SGLang, with the key read from the environment variable named in `api_key_env`.

Models differ in what a request may contain, so `config.yaml` has a `model_profiles` table matched by name prefix:

| Behaviour | Where it applies | Profile setting |
|---|---|---|
| A trailing assistant message (prefill) is rejected with a 400 | Claude Haiku 5.5, Sonnet 4.6 and later | `prefill: false` |
| Prefill is accepted, but measured worse: no token saving (the model continues in pretty-printed JSON) and 18/30 exact in two of four runs against 29/30 in four of four without it | Claude Haiku 4.5 | `prefill: false` (set `true` to opt in) |
| Thinking is on by default and consumes `max_tokens` before any answer | Claude Haiku 5.5; reasoning models such as gpt-oss | Shipped: `thinking: adaptive` + `effort: low` with `max_tokens_margin: 8` so the cap leaves room to think (`extra_body` on OpenAI-compatible endpoints). `thinking: disabled` switches it off |
| Thinking needs a fixed budget | Claude Haiku 4.5 (opt-in) | `thinking: enabled` + `thinking_budget: 1024`; the budget is added to `max_tokens` |
| Items per call | Haiku 5.5 handles 20 when thinking | `batch_size` (overrides `batching.batch_size`) |
| Prompt caching through OpenRouter | Claude models | `cache_control: true` marks the system block |
| Smallest cacheable prefix | 512 tokens on current models, 4,096 on Haiku 4.5 | `cache_min_tokens` |

Measured on the live endpoints: Haiku 5.5 answered a prefilled request with `400 This model does not support assistant message prefill`; with thinking left on and a 64-token cap it returned no text at all (hence the wider cap in its profile); Groq's qwen model accepted the prefill but restarted its answer with a fresh bracket. The parser accepts replies with or without the leading and trailing bracket, and inside a code fence.

Interning is off by default. It saved about 7% of tokens, and on Claude Haiku 4.5 it cost one task in thirty in four of four runs (29/30 against 30/30, 30/30, 30/30, 28/30 without it). On Haiku 5.5 accuracy was 30/30 either way. Enable it with `interning.enabled: true` when inputs repeat long paths or URLs and your model handles the alias legend.

### Reproducing the numbers

```bash
export OPENAI_API_KEY=...   # your OpenRouter or Groq key
python bench/live_bench.py --base-url https://openrouter.ai/api/v1 \
    --model anthropic/claude-haiku-4.5
python bench/count_tokens.py SKILL.md --base-url https://openrouter.ai/api/v1 \
    --model anthropic/claude-haiku-5.5 --extra-body '{"reasoning":{"enabled":false}}'
```

`live_bench.py` runs both pipelines on the labelled set from `demo.py` (`--set basic`) or the 64-snippet near-miss set (`--set hard`) and prints provider-reported usage and exact-match accuracy per configuration. `--configs` takes a comma-separated list; a configuration is parts joined by `+`: `naive`, `floor`, `letters`, `int`, `checklist`, `interning`, `bsN`, `examples`, `cachectl`, `signals` (score every uncertainty signal without escalating) and `cascade:SIGNAL:MODE:MODEL:VOTES[:SHARE]`, which also reports items escalated and answers fixed and broken. `--runs N` repeats each one, `--shipped-profile` uses the profile in `config.yaml` instead of the flags, and `--out` saves the raw results. The full hard-set study above was a few hundred calls per model. Run it on your own model before trusting batched answers.

## When this does not help

- **Few tasks.** Below about four inputs there is nothing to batch; ask directly.
- **Unique inputs.** Deduplication saves exactly your duplicate rate. With none, expect the batching share only (about 45% on the runs above).
- **Checks that need tools or other files.** Workers get one turn and no tools. A check that needs the model to read another file or run something belongs in an agent, not here. Near-miss checks need a worker that thinks: Haiku 5.5 without thinking lost four hard snippets in ten.
- **Easy checks on a thinking profile.** Thinking added about 20% to the tokens of the easy 30-task set and fixed nothing there. Switch it off for such jobs.
- **Weak models that miscount batched items.** gpt-oss-20b returned eleven answers for ten items and scored 13/30 to 29/30 batched against 30/30 one per call. Lower `batching.batch_size` (down to 1) or use a stronger model.
- **Prefixes too short to cache.** A terse job has a prefix of a few hundred tokens, under every Claude model's minimum, so prompt caching gives no discount. It pays only with a large shared `context`.
- **Small files and short commands.** `sniper.py` adds a process spawn; reading a 40-line file or running `git status` directly is cheaper.

## THINKING.md: the hard-task playbook

`SKILL.md` ends with one line: stuck twice, or high stakes, read `THINKING.md`. The file is not loaded otherwise, so it costs nothing on ordinary tasks. It is nine checkable actions, not an instruction to think harder: state the ask, the done-test, the available tools and what cannot be undone, and read `.claude/LESSONS.md`; write the check before the fix; list two or three approaches and start with the cheapest to verify; judge every change by running the check; revert after two failed revisions; bisect unknown causes; generate several candidates only when both generating and checking are cheap, and keep one that passes; stay direct unless a check fails or evidence conflicts; record what worked with `sniper.py lesson`.

Its effect on a live Claude Code session was not measured and cannot be measured from this repository: that needs many repeated agent sessions on fixed tasks with and without the file. Only its size is measured (below), and its commands are tested to exist.

## Named techniques, and what this repo does about them

| Technique | What exists here | Evidence |
|---|---|---|
| Chain-of-thought | Worker thinking at low effort (Haiku 5.5 default); `cascade.mode: reason` for models without it, parsed and discarded locally. THINKING.md does not say "think step by step" | 36-40 to 64 of 64 on Haiku 5.5; reason re-asks fixed 18-23 answers and broke 0 on Haiku 5.5, fixed 5-7 and broke 1-2 on Haiku 4.5 |
| In-context learning | `examples` in the job file, rendered once in the cached prefix | +2 to 3 of 64 on Haiku 4.5, none on Haiku 5.5; opt-in |
| Best-of-N sampling | `cascade.votes` (majority per check); THINKING.md rule 7, selection by a verifier only | 3 votes did not beat 1 (56-57 against 54-59) at up to twice the tokens; opt-in, default 1 |
| Test-time compute scaling | Thinking effort per profile; the cascade spends more only on uncertain items; THINKING.md rule 8 | Table above |
| Process reward model | Not a model. THINKING.md rules 2 and 4 use a runnable check as the score for each step | Not measured |
| MCTS | Not implemented. THINKING.md rules 3 and 5 are a plain branch-and-backtrack with a verifier, no tree statistics | Not measured |
| PPO, GRPO | Nothing. These are training algorithms that update model weights; a skill runs at inference time and cannot apply them | n/a |
| "Emergent situational awareness" | Only THINKING.md rule 1: check the task, tools, permissions and irreversible steps before acting | Not measured |
| "Recursive self-improvement" | Only the lessons file: `sniper.py lesson` appends a line to `.claude/LESSONS.md` in the project, capped at 400 tokens. The skill never edits its own `SKILL.md` or scripts | Tested offline |

## Not built (possible extensions)

- **Message Batches API.** Asynchronous, 50% price discount; it would stack with everything here for jobs that can wait.
- **Structured-output schemas** in place of the tolerant reply parser.
- **Job types other than boolean checks**, such as extraction or scoring.

## Token estimates

`codec.estimate_tokens` is a character-class heuristic used where no provider count exists: the circuit breaker, batch sizing and the offline demo. On a 5,027-character batch prompt of code it estimated 1,840 tokens where providers reported 1,457 (gpt-oss), 1,499 (qwen), 1,701 (Haiku 4.5) and 2,313 (Haiku 5.5). Treat it as accurate to about ±25%, and note that the same text costs about 30% more tokens on Claude Haiku 5.5 and Sonnet 5.5 than on Haiku 4.5. Reports from real runs always use the provider's `usage`.

`SKILL.md` measures **449 tokens** including frontmatter and `THINKING.md` **431 tokens** on Claude Haiku 5.5, Sonnet 5.5 and Opus 5.5 (the newest tokenizer; identical on all three). Method: `bench/count_tokens.py` through OpenRouter on 2026-12-13, provider `usage.prompt_tokens` for a request carrying the file minus the same request carrying one character (the API rejects an empty message). The `SKILL.md` limit is 450, so re-measure after any edit; an offline test holds the estimator at a calibrated bound.

## Files

| File | Role |
|---|---|
| `SKILL.md` | Rules loaded by Claude Code |
| `THINKING.md` | Hard-task playbook, read on demand |
| `sniper.py` | CLI: map, slice, exec, web, patch, lesson, circuit breaker |
| `jsmap.py` | JavaScript/TypeScript outline (tree-sitter and scanner) |
| `logfilter.py` | Command runner and log compression |
| `webclean.py` | URL policy, fetch, HTML to Markdown |
| `codec.py` | Token estimate, dedup, interning, batch packing, answer parsing, bitmasks |
| `swarm.py` | Async engine and CLI |
| `transports.py` | Anthropic SDK, OpenAI-compatible HTTP, simulated transport |
| `demo.py` | Demo workload, simulated model, Token Savings Report |
| `config.yaml` | Models, concurrency, batching, output, result cache, cascade and per-model profiles |
| `bench/` | Live benchmark, the near-miss labelled set and the tokenizer-based token counter |
| `tests/` | pytest suite; runs offline |

```bash
python -m pytest tests -q
```
