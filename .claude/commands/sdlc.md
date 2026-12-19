---
description: Run the sdlc delivery loop (requirements, design, plan, build, review, merge) with the sdlc team.
argument-hint: <request> | status | intake <need> | plan | run | auto <need> | build <ID> | approve <ID> | answer <ID> <text>
---

Drive the **sdlc** delivery loop for: $ARGUMENTS

The loop runs in the sdlc harness (`sdlc-run`, the launcher at this repo's root; put it on your PATH), which spawns each persona as its own
process with isolated worktrees, a mechanical CI gate, independent reviewers, and gated merges. Your job in
this session is to drive the harness and keep the human in the loop only where a decision is theirs. Do not
do the specialist work yourself, and use only the sdlc agents; never a namespaced plugin agent or skill.

## 1. Map the request to a harness command
Run commands from the project directory (or pass `--project PATH`). If the project has no sdlc state yet
(`sdlc-run status` says so), run `sdlc-run load PATH` first (`--light` for repos whose CLAUDE.md forbids
scaffolding, `--new` for a new application).

| The user wants | Command |
| --- | --- |
| a change built end to end | `sdlc-run task "<request>"` |
| a new application or a major change designed | `sdlc-run intake "<need>" [--seed notes.md]` |
| the design turned into a backlog | `sdlc-run plan` |
| the backlog burned down | `sdlc-run run [--parallel N] [--budget USD]` |
| everything, hands off | `sdlc-run auto "<need>"` |
| an existing app tested as a user, completed, packaged, and shipped | `sdlc-run package [--target web,ios,android]`, then `sdlc-run approve package` at each gate |
| one item | `sdlc-run build <ID>` |
| where things stand | `sdlc-run status`, `sdlc-run backlog`, `sdlc-run blockers` |

Add `--no-input` to every long-running command: the harness then parks anything that needs a human
instead of waiting on a prompt you cannot answer. Run intake, plan, build, run, task, and auto in the
background (they take minutes to hours) and check on them; do not poll in a tight loop.

## 2. When it stops, report and unblock
Read the run summary (`summary.md` in the newest `runs/` directory of the project's sdlc state, printed at
the end of the run) and `sdlc-run status`. For every item parked with a question:
- Put the question to the user (AskUserQuestion when there are real options). Never answer a product,
  security, destructive-operation, or architecture question on their behalf.
- Their answer becomes `sdlc-run answer <ID> "<answer>"`; an approval becomes `sdlc-run approve <ID>`
  (or `sdlc-run approve architecture`). Then resume with `sdlc-run run --no-input`.

## 3. Report
Summarize per item (ID -> Done / In Review / Blocked and why), spend, merge requests opened or merged, and
anything waiting on the human. State only what the harness logs show; if a step did not run, say so.
End with exactly one status: `DONE`, `DONE_WITH_CONCERNS`, `BLOCKED`, or `NEEDS_CONTEXT`.
