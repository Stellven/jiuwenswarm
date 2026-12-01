# RSI skills

Each file is one skill: what RSI does in one step of its work. The policy (sections 1 to 10 in the folder above `rsi/`) is the authority; a skill is the short working version of it.

## Format

```
# RSI skill <name>

Version: <n>

Purpose: one sentence.
Policy: the sections the skill carries out.

Do:
- one rule per line

Never:
- one rule per line

Output: what the skill produces.
```

The first three lines are fixed, because the loader checks them. Everything after is plain text.

## Changing a skill

- A change is a new file, `<name>.v<n+1>.md`. The old version stays.
- Change one skill at a time, and keep it short: add, correct or remove one line where possible.
- Every line must be supported by the policy. Name the section in the `Policy:` line. If the policy does not support the line, the policy is amended first (section 10).
- RSI changes its own skills through an improver campaign (section 8). `critic` and `amend-policy` are protected: RSI may not change them.

## Skill releases

The CLI pins release 2 of the nine loop skills in new workspaces. Workspaces created before this setting existed use release 1. Sessions retain exact references to their skill content. Library callers can request either baseline with `loadSkills({version})`; its historical default is release 1.

The three policy drafts `propose-contract-change`, `amend-policy`, and `improve-rsi` are included as reference material. The nine-skill loader does not dispatch them.
