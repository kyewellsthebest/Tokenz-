# What changed from the original prompt, and why

`PROMPT.md` is the rewritten build prompt. This file lists each change from the original and the evidence for it. Two kinds of evidence are used:

- **Docs**: checked against the Anthropic platform docs, the Claude Code skills docs, the Jina Reader README and PyPI on 2026-12-12.
- **Measured**: found by building the original prompt and running it, including live calls to Claude Haiku 4.5 and Haiku 5.5 (through OpenRouter) and two open models (through Groq). Live runs used 30 tasks (20 distinct, 4 checks each), 1 to 5 runs per cell, so one-task differences are noise.

## Changes that fix wrong answers or failed requests

| Original prompt | Problem | Evidence | Now |
|---|---|---|---|
| Workers "return a single integer `0–255`" | Models classify several checks and add their weights badly in one step. Accuracy collapsed. | Measured: all four flags right on 10–17 of 30 tasks (Haiku 4.5) and 1–9 of 30 (Haiku 5.5), against 30 of 30 one task per call. | Workers list the names of the true checks; the bitmask is built locally. Integer replies are opt-in. |
| "Prefill the assistant message with `[`" | Claude 4.6 and later reject a trailing assistant message with a 400. That includes the original prompt's own synthesis model. | Docs, and measured: HTTP 400 on Haiku 5.5. On Haiku 4.5 it was accepted but saved nothing and scored 18–29 of 30 against a steady 29 without it. | No prefill by default; a tolerant reply parser instead. Prefill is a per-model flag, off everywhere. |
| "`max_tokens` … `batch_size * 6`" | Models that think by default spend the whole cap on reasoning and return an empty, billed reply. | Docs, and measured: empty reply with all 64 tokens spent on Haiku 5.5 at default settings. | Cap is the worst-case valid reply times a margin. The Haiku 5.5 profile disables thinking. A reply cut off at the cap is never parsed. |
| "`stop_sequences=["]"]`" | Only fits a flat array, and only with the prefill. | Design review. | Stop sequence is derived from the reply format, and used only when the character cannot occur earlier. |
| "`https://jina.ai<url>`" | Wrong endpoint. | Docs: the Reader is `https://r.jina.ai/<url>`. | Corrected. Jina is also no longer the default engine (see security below). |
| `0: <input>\n1: <input>` with no reply checks | Multi-line code inputs break the framing, and real models returned the wrong number of answers. | Measured: one open model repeatedly returned 11 answers for 10 items; Haiku 4.5 once returned 9. | Header-line framing for multi-line inputs; every reply is validated; a bad batch is split in half and retried until the failing item stands alone. |
| Drop `SKILL.md` into the skills folder; commands written `python sniper.py …` | Only `SKILL.md` would be installed, so the scripts would not be found from the user's project. No frontmatter was specified. | Docs: skills need frontmatter, and `${CLAUDE_SKILL_DIR}` is the supported way to address bundled scripts. | The whole repository is the skill directory; commands address that directory; frontmatter is required. |

## Changes that make the claims honest

| Original prompt | Problem | Evidence | Now |
|---|---|---|---|
| "reduce LLM token consumption by 85%–95%" | Not reproducible against the baseline the prompt implies. | Measured: 62–64% on the Claude models with one third duplicates, about 45% with none. The offline demo reaches 84% only because 70 of its 100 tasks are duplicates. | No fixed percentage anywhere. The demo prints the reduction with and without duplicates and defines its baseline in words. |
| Demo prints "actual tokens used" | A simulation has no actual tokens. | Design review. | Demo is labelled an offline estimate. A separate live benchmark reports provider token counts and accuracy. |
| Caching gives "up to 90% input reduction" for 100 parallel workers | Caching changes price, not token count. A terse prefix is too short to cache at all, and parallel first requests all miss. | Docs: minimum cacheable prefix is 512 tokens on Haiku 5.5 and 4,096 on Haiku 4.5; a cache entry is usable only after the first response starts. Measured: prefix about 150 tokens; no cache read observed. | Prefix is marked cacheable but never padded; one batch runs alone first when the prefix qualifies; caching is reported only from the API's cache fields. |
| "1,200 tokens (~4,800 chars)" and `tiktoken` | 4 characters per token is wrong for Claude on code, and `tiktoken` is OpenAI's tokenizer. | Measured: 2.2–3.0 characters per token; the same `SKILL.md` is 334 tokens on Haiku 4.5 and 441 on Haiku 5.5. `tiktoken` also failed offline because it downloads its vocabulary. | A built-in estimator, calibrated against provider counts; exact counts where a limit must hold. |
| "`SKILL.md` under 450 tokens" | No tokenizer was named, so the limit could not be checked. | Same measurement. | Measured on the newest Claude tokenizer, number recorded in the README. |

## Changes to models and rate limits

| Original prompt | Problem | Evidence | Now |
|---|---|---|---|
| `claude-haiku-4-5` and `claude-sonnet-4-6` hardcoded | Stale. Current Haiku is a tenth of the price, and each generation needs a different request shape. | Docs: Haiku 5.5 is $0.10/$0.50 per million tokens against $1/$5 for Haiku 4.5. | Model ids and a per-model profile table live in `config.yaml`; defaults are `claude-haiku-5-5` and `claude-sonnet-5-5`. |
| "`Semaphore(20)` with exponential backoff jitter on `429`" | Per-call backoff is not enough under a tokens-per-minute limit, and the SDK already retries, so a hand-rolled loop retries twice. | Measured on Groq with a real `Retry-After`: 10 of 30 calls failed with per-call backoff only. | One retry layer; `Retry-After` honoured; a 429 pauses every worker; the retry budget outlasts a one-minute window; 5xx and connection errors are retried too. |

## Changes for safety

| Original prompt | Problem | Now |
|---|---|---|
| Jina Reader first for every URL | Every fetched URL, including internal ones, is disclosed to a third party; nothing stops a fetch of a cloud metadata address. | Local fetch is the default; private, loopback and link-local hosts are refused on every redirect; page text is labelled untrusted. |
| "pass only the integers to Claude" (interning) | Bare integers collide with numbers in code and hide the string a check may need. An early version replaced a hardcoded secret with an alias under a "hardcoded secret" check. | Aliases use a sigil and come with a legend; identifiers are never interned by default; interning is off by default (it saved about 7% and cost one task in 30 on Haiku 4.5). |
| `exec "<command>"` with no further rules | No exit code, timeout or success behaviour was specified. An agent that sees exit 0 after a failing test run is worse off than with no tool. | Exit code preserved, timeout, full log always saved, defined output for success and failure. |
| `sniper.py patch` named but never specified | No arguments, and line numbers go stale after the first patch. | Fully specified, with a fingerprint check and path confinement. The skill prefers the harness's own edit tool. |

## Things the original never specified

The `tasks.json` schema, the swarm's output and exit codes, the dedup canonical form, what triggers the synthesis call, dependency fallbacks, and any tests. All are now defined, and the prompt ends with acceptance criteria. `--dry-run` and `--resume` were added.

## Rules softened in `SKILL.md`

- "Output only tool calls or minified JSON" became "no narration between tool calls". Nothing reads JSON emitted between steps.
- "Never read files >100 lines" and "wrap all CLI commands" became rules with a threshold, because wrapping `git status` costs more than it saves.

## Not verified

- The native Anthropic API success path. No Anthropic credentials were available in the test environment, so the request shape is covered by tests against a mocked SDK client, and the live runs went through OpenRouter.
- A prompt cache read. None was ever observed.
- The Jina Reader success path. The host was blocked in the test environment.
- A baseline of multi-turn, tool-using subagents. This is the one scenario where a reduction of 85–95% is plausible, and it was not measured.

## Round 3: reasoning tactics, each measured before becoming a default (2026-12-13)

- **Thinking on, not off, for Haiku 5.5 workers.** v2 disabled thinking to stop it eating `max_tokens`. On a 64-snippet near-miss set that cost 24 to 28 wrong answers per run; low-effort thinking with a wider cap scored 64/64 in all twelve batched runs at 10, 20 and 25 per call for 17k tokens against 37k naive. The saving in dollars against naive without thinking is 15%, because thinking is output.
- **Per-profile `batch_size`, 20 for Haiku 5.5.** 64/64 three times at 10, 20 and 25 per call with thinking; 20 used 8% fewer tokens than 10. Without thinking 20 per call scored 25-32, so the global default stays 10.
- **Added opt-in, not default:** job `examples` (+2 to 3 of 64 on Haiku 4.5 only), `letters` and `checklist` encodings (worse or dearer than `names`), the cascade (59-60 of 64, below thinking batches, more tokens), Haiku 4.5 thinking (62-64 against 52-55, twice the tokens), a cross-run result cache.
- **Measured useless:** worker self-flagging (0-1 flags for 25 errors) and split-and-retry as uncertainty signals; three-vote majority over one re-ask.
- **`THINKING.md` and `sniper.py lesson` added;** `SKILL.md` reworded to fit the pointer under 450 tokens (449): "Read smaller files directly" became "Files over 100 lines only", and the reason after "bottom-up" was dropped.
- **Not verified in round 3:** the playbook's effect on a live session; native Anthropic `thinking` parameters (only the OpenRouter `reasoning` equivalents ran live); the result cache and `lesson` live (offline tests only); gpt-oss-20b beyond floor, batches of 5 and one naive run.
