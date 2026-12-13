# Hard-task playbook

`TF` is the skill directory.

1. Situate. State the ask and its done-test, your tools and permissions, and what cannot be undone. Read `.claude/LESSONS.md` if present. Ask before an irreversible step.
2. Verifier first. Write the check (failing test, repro command, assertion) before any fix. If none is possible, say what evidence would settle it.
3. Branch. List 2-3 approaches, one line each. Start with the cheapest to verify, not the likeliest.
4. Score by the verifier. After each change run the check via `python3 TF/sniper.py exec`. Judge by its result, never by how the code reads.
5. Back up. After two failed revisions of one approach, revert and take the next. If all fail, test the assumption they share.
6. Bisect unknown causes: halve the input, commits (`git bisect`) or code path until the check flips.
7. Best-of-N only if candidates and check are both cheap: make N, check each, keep a passer. Never pick by which reads best.
8. Go direct by default; go deeper only on a failed check, conflicting evidence, or an irreversible action.
9. If the task needed a retry: `python3 TF/sniper.py lesson "<trigger> -> <what worked>"`. Never edit this skill's files.
