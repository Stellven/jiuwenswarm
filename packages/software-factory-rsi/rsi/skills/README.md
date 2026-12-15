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

The CLI pins release 4 of the nine loop skills in new workspaces. Release 3 uses [observe v3](observe.v3.md) for comparable development measurements and the five opportunity-opening conditions. Release 4 also selects diagnose v3 for metric provenance. All other release 4 skills retain their release 3 contents. Previously initialized workspaces retain their recorded release. Workspaces created before release tracking use release 1. Sessions retain exact references to their skill content. Library callers can request releases 1 through 4 with `loadSkills({version})`. The library default is release 1.

The three policy drafts `propose-contract-change`, `amend-policy`, and `improve-rsi` are included as reference material. The nine-skill loader does not dispatch them.

The [request-cc skill](request-cc.v2.md) guides the enrolled M2 capsule-request operation, including QA lookup when the capsule ID is unknown. The proposal records the skill digest. Autonomous diagnosis receives its text for an enrolled Factory run. Earlier proposals retain their [version 1](request-cc.v1.md) reference.
