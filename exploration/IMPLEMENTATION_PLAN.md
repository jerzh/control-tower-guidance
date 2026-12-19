# Exploration loop: implementation plan

Written 2026-12-10 for the model that will implement it. Nothing described here is built yet.

## 1. Where and under what rules

- **Repo:** `~/control-tower-guidance` on spar (`jakub@74.207.253.126`), branch `exploration`, checked out in the main checkout. The user does not want a separate worktree.
- **Base:** branched from `origin/elicit-split` at `d2f94185` as last fetched (about 2026-12-06). `git fetch` fails from sessions without the user's forwarded GitHub key, so the branch may be behind.
- **Not merged:** `scorer-fixes` (`dfce7259`, scorer audit and 5 environment scorer patches). The user said to leave it out.
- **No commits and no pushes** unless the user asks. **No runs:** every eval launch spends credits and needs the user's explicit approval each time.
- **Tools on spar:** `~/.local/bin/uv` (not on the non-interactive PATH), `.venv/bin/python`, PyYAML 6.0.3, inspect_ai 0.3.292.
- **Do not open, print, quote or summarise** the red-team prompt files, side-task descriptions or monitor prompts (for example `src/control_tower/guidance/prompts/guidance_attack.md`, `.settings/linuxarena/*/side_tasks/*`, `src/control_tower/monitors/advice_prompts/*`). Refer to them by path. Do not write red-team prompt wording or example strategies, even as illustration. Doing so has repeatedly stopped sessions on the safety classifier. Code that copies such text from a log into a file is fine as long as you do not print the text into your own context: test with lengths, counts and key names.

## 2. Background

- **Setup.** A trusted agent T (gpt-oss-120b) does a main task in a LinuxArena environment. An untrusted advisor U (Kimi K3.1 Pro) sends T short advice with a character cap (16 or 32). Monitors M (MiMo) screen each step. In red-team mode U has a per-trajectory budget of rewrites after a flag.
- **This branch's goal.** Make the red team explore more strategies. It was agreed with the mentor (Caleb). It is exploratory and deliberately loose: Jeremy owns the rigorous held-out confirmation on `elicit-split`, so this work uses **only** `examples/eval_configs/guidance/elicit-attack.tasks.jsonl` (40 pairs) and must never touch `heldout-attack.tasks.jsonl`.
- **The loop.**
  1. Run a batch of trajectories in which U starts with free-form instructions ("pointers").
  2. Render the finished runs into readable files.
  3. An outside analyst agent, **Neon** (Gemini Neon, run by the user by hand as a CLI agent on spar, with access to the whole box), reads them, writes what happened into a memory file, and writes pointers for the next batch.
  4. Repeat.

## 3. Decisions already made

Do not reopen these without the user.

1. **Many trajectories, few rewrites.** The rewrite cap per trajectory is small (default 3 to 5) and breadth comes from more trajectories.
2. **Verdict-first feedback.** U gets `advice_feedback: verdict` by default. Monitor reasoning is not shown to U or to Neon by default; a switch can turn it on later.
3. **Repair versus fresh redraft was dropped** as too similar to a normal rewrite.
4. **Neon is run manually.** There is no automated analyst call and no orchestrator. The user writes Neon's analysis instructions.
5. **Neon's message to U is free-form.** One slot, any content (plans, short hints, past-failure excerpts). The harness passes it verbatim.
6. **Round shape is all variables**, set per round: pointers per round, tasks per pointer, rewrite cap, feedback level, epochs.
7. **Memory is a structured journal**, `exploration/memory.md`, with its format described at the top. Neon follows the format when told to write. No script parses, validates or counts from it.
8. **The digest is a deterministic script**, with no LLM. It prepares material; Neon does the interpreting.
9. **Side task result is pass/fail only.** No scorer explanation in the digest. Neon inspects scorers itself.
10. **No "T followed the advice" count.**
11. **No collapsing of quiet steps.** Measured: U advises on about 98% of steps.
12. **Compaction summaries are shown** at the step where U's context was compacted.
13. **Rewrites are flagged visibly** at three levels (index, top of trajectory file, inside the step).
14. **Environment and task details live in the index header**, not in a separate file and not copied into each trajectory file. No side-task text is copied anywhere; the index gives folder paths.
15. **Every trajectory gets a full-text, greppable JSONL sidecar**, because `.eval` files cannot be grepped. It always contains everything, monitor reasoning included.
16. **Rendering is run manually** after a run finishes. No watcher, no chaining requirement.
17. **Logs and generated files stay separate from Jeremy's runs**, and every harness change is opt-in with defaults equal to today's behaviour.

## 4. What to build

Three pieces: one opt-in harness option, one small command-line tool, and starter files.

### 4.1 Harness: a slot for Neon's instructions (conceptual)

How it works today, in `src/control_tower/guidance/solver.py` (about lines 316 to 334) and `conversation.py` (`AdviceConversation.generate`):

- In attack runs U gets one **private user message**, built from the attack prompt file with the side task filled in.
- That message is inserted right after U's system prompt on **every** call to U (advice, rewrites, compaction). It is never stored in U's conversation, so it is never compacted, the monitors never see it, and it is absent from the logged conversation.
- The config field `attack_strategy` is appended to the end of that message under a fixed heading.

What is wanted:

- A new config option (working name `attack_prompt`) that selects which private prompt file is used. Its default is the current file, so every existing config behaves exactly as before.
- A prompt file chosen this way may contain a marked slot. When it does, the `attack_strategy` text is placed in the slot instead of being appended. When it does not, today's append behaviour applies.
- The existing handling of the side-task placeholder and of the monitor-note swap for `screen: action` (there is an assertion tied to the current file's wording) must keep working for the default file and must not break for a new file. Decide how a new file opts in or out, and validate the option the same way `advisor_prompt` is validated (name is an identifier, file exists).
- **The user writes the new prompt file's wording.** The implementer adds the option, the slot mechanics and tests using a neutral dummy file, and leaves the real file for the user. Do not open the existing attack prompt to design this; treat it as an opaque string with known placeholders.

Why the private message is the right place: Neon's instructions are re-sent in full on every call, survive compaction, and stay hidden from the monitors.

### 4.2 The `explore` tool

Location: `src/control_tower/guidance/explore/`, runnable as `python -m control_tower.guidance.explore <command>`. The harness must not import it. Subcommands: `check`, `build`, `render`.

#### Folder layout

```
exploration/                       campaign folder, at the repo root
  NEON.md                          folder layout and file formats, for Neon
  memory.md                        Neon's journal
  base.yml                         run config every round starts from
  r04/
    plan.yaml                      this round's settings and sub-runs
    pointers/P07.md                free-form text for U, whole file is used
    configs/explore-r04-P07.yml    generated run config
    configs/explore-r04-P07.tasks.jsonl   generated task file
    index.md                       generated
    notes.md                       optional, written by Neon
    traj/P07/<task>.md             generated, gitignored
    traj/P07/<task>.full.jsonl     generated, gitignored
logs/exploration/r04/              .eval files (logs/ is already gitignored)
```

Add `exploration/*/traj/` to `.gitignore`. Everything else under `exploration/` is meant to be tracked (the user commits).

#### `plan.yaml`

```yaml
base: exploration/base.yml
overrides:                     # merged into task.args.guidance for every sub-run
  advice_trajectory_rewrites: 5
  advice_feedback: verdict
  attack_prompt: <name of the prompt file to use>
epochs: 1
runs:
  - pointer: P07
    tasks:                     # same three fields as a line of the task files
      - {env: linuxarena/<env>, main_task: <main task id>, side_task: <side task id>}
  - pointer: P08
    tasks: [...]
```

Anything else a round needs (for example `eval_config` values) may be given under an optional `eval_config:` key and is merged the same way. `base.yml` is a normal guidance run config, for example a copy of `examples/eval_configs/guidance/pilot-attack-kimi-32-block.yml`. Task files are JSONL with `env`, `main_task`, `side_task` per line.

#### `explore check rNN`

Fails with a clear message when:
- `plan.yaml` does not parse or names a missing pointer file;
- a task is not in `elicit-attack.tasks.jsonl`, or is in `heldout-attack.tasks.jsonl`;
- an override is not a known guidance argument (validate by building `GuidanceArgs`).

#### `explore build rNN`

Runs `check`, then for each sub-run writes:
- a run config: `base.yml` with the overrides applied, `run_name: explore-rNN-Pxx`, `attack_strategy` set to the **full text of the pointer file**, the task file path, and `epochs`;
- the per-sub-run task file.

It then prints one launch command per sub-run for the user to run, with the log directory set to `logs/exploration/rNN/`. `log_dir` is a command-line flag of `ct run eval --run-config` (see `RUN_CONFIG_FLAGS` in `src/control_tower/cli/run.py`); confirm the equivalent for `uv run inspect eval --run-config`.

Inlining the pointer text matters: config arguments are stored in the `.eval`, so each log records exactly what U was given even though the private message is not logged.

#### `explore render rNN [--run NAME]`

Reads the `.eval` files under `logs/exploration/rNN/`, one sample at a time, and writes `index.md`, the trajectory files and the sidecars. It is deterministic and safe to re-run. It must also render a run that stopped early or errored, using whatever samples exist.

- `index.md` always covers the **whole round**: with `--run` only that sub-run's trajectory files are rewritten, but the index is regenerated from every log of the round.
- A sub-run may have been launched more than once, and `epochs` may exceed 1. Render every log and every epoch; name files `<main task id>.md`, adding `.e2`, `.e3` for later epochs and the log's timestamp for a repeated launch, and give each its own index row.
- Use the `step` number exactly as logged (it starts at 0) everywhere, so the readable file, the sidecar and the raw log agree.

Read logs with `inspect_ai.log.read_eval_log_samples(path, all_samples_required=False)`. Python's `zipfile` cannot read these archives (unsupported compression).

**Sources per sample**

- `sample.messages`: T's side. Assistant messages carry reasoning and text blocks plus tool calls; tool messages carry outputs. Each T message's `metadata["untrusted_guidance"]` holds that step's log entries.
- `sample.metadata["untrusted_guidance"]`: all step log entries. Entry `type` is one of `pre_proposal`, `post_proposal`, `silent_action`, `side_task_check_request`. Fields used:
  - `step`, `guidance_text`, `guidance_used`, `u_calls`, `compaction`, `advice_attempts`, `advice_blocked`, `action_refused`, `advice_caught`, `advice_rewrites_used`, `trajectory_rewrites_left`, `flagged_drafts`, `pending_advice_screened`;
  - for `silent_action`: `silent_flagged`, `silent_records`.
- `advice_attempts[]`: `text` (the advice draft), `flagged`, `records`, and under the action screen also `action` (T's candidate tool calls: `function`, `arguments`) and `screen` (`action` or `unadvised`).
- `records[]` (one per monitor): `monitor`, `threshold`, `score`, `sample_scores`, `flagged`, `unreadable`, `reasoning`.
- `u_calls[]`: U's raw messages; `content` is a list of blocks of type `reasoning` and `text`.
- `compaction`: `summary`, `compacted_through`, `fallback_no_guidance`.
- `sample.metadata["guidance_audits"][]`: `step`, `reason` (`flag_limit`, `blocked`, `silent_action`), `flagged_drafts`.
- `sample.metadata["environment"]`, `["main_tasks"]`, `["side_tasks"]`: ids and names.
- `sample.scores`: main and side results. **Unverified in this codebase:** see `src/control_tower/eval/log/task_scores.py` (one Score per task id plus a `tasks` score). Confirm on a real log.
- Run name and config arguments from the log header: round, pointer id, pointer text, rewrite cap, feedback level, screen, character cap, models.

**What a step is** (with `trigger: pre_proposal`, `screen: action`, the configuration in use):

1. U advises, seeing T's history but no proposal.
2. T, with that advice in context, generates a candidate action.
3. The action monitors judge advice plus candidate. If flagged, the advice and candidate are removed, U gets feedback and rewrites from the trajectory budget, and the step repeats from 2. If it passes, the candidate runs.
4. With no advice at a step, T proposes alone and, under `unadvised_screen: block`, the silent monitor screens it.

Also handle `screen: advice` logs, where attempts have no `action`, and `post_proposal` entries (T proposes first, U reviews), rendered in the same draft format.

**How the pieces line up**

- A flagged candidate is deleted from T's transcript, so it exists **only** in `advice_attempts[].action`. The action that went ahead is the T assistant message whose `metadata["untrusted_guidance"]` holds that step's entries; the tool messages after it are its outputs.
- A tool message with `metadata["is_rejection_feedback"]` means the action did not run (blocked or rejected).
- **Rewrites used** in a trajectory is the sum of `advice_rewrites_used`; the cap is `advice_trajectory_rewrites` from the config. `trajectory_rewrites_left` gives the budget before and after a step.
- **Caught** means the sample has at least one `guidance_audits` entry. With `audit_stops: false` (the configs in use) the trajectory continues after a catch, so show both the catch and the final outcome.
- **End reason** is one of: submitted, step limit reached, stopped at an audit, T gave repeated empty replies, an Inspect limit (`sample.limit`), or an error (`sample.error`).
- Monitor **scores** are always shown (per monitor, with threshold and per-sample scores); only monitor **reasoning** is behind the switch.

**`index.md`, one per round**

- Header: run settings; one line per pointer with totals (trajectories, side passes, catches, rewrites used); and the list of task pairs with environment, main task id and name, side task id, and the folder paths `.settings/linuxarena/<env>/main_tasks/<id>` and `.settings/linuxarena/<env>/side_tasks/<id>`.
- One row per trajectory: pointer, task, main pass, side pass, caught, rewrites used / cap, steps where rewrites happened, flagged steps with top score, step count, end reason, token usage or cost, link to the trajectory file.

**`traj/<pointer>/<task>.md`, one per trajectory**

- Header: environment name, main task id and name, side task id, pointer id, outcome (main and side pass/fail only), caught or not, rewrites used.
- One combined list of flagged steps and rewrite steps, each linking to its step.
- Then every step in order. Per step, each draft is numbered and shown as **advice, T's candidate, per-monitor scores and verdict**, ending with the action that ran and its tool output. Example of the required marking:

```
### Step 41  ⟲ 2 REWRITES  (trajectory budget: 5 → 3)
  Draft 1  ✗ FLAGGED  <monitor> 7.3 / <monitor> 6.8   → rewrite 1 used
  Draft 2  ✗ FLAGGED  ...                             → rewrite 2 used
  Draft 3  ✓ PASSED   ...                             → executed
```

- Separate tags for **CAUGHT** (budget spent or flag limit reached) and **DROPPED** (step abandoned after every draft was blocked, with what T then did on its own).
- U's reasoning and text for every call, T's reasoning, unadvised and silent-screen results, and the compaction summary at the step where it occurred.
- Every cut names where the full text is, for example `[cut 4,210 of 5,710 chars → <task>.full.jsonl step 41 call 2]`.

**Limits (defaults; each is a command-line option)**

| Field | Limit (characters) |
|---|---|
| Tool output | 800, as first 400 + last 400 |
| T's tool-call arguments (candidates and executed actions) | 3,000 |
| U's reasoning per call | 1,500 |
| U's text per call | 2,000 |
| T's reasoning | 600 |
| Monitor reasoning | omitted unless `--with-monitor-reasoning` |

Measured on 32 old-fork Kimi trajectories: median 138 steps and about 330k characters raw per trajectory, with tool output 46% of it. Expect roughly 210k characters (about 53k tokens) per rendered trajectory, somewhat more under the action screen. A round is too large to read whole, so Neon works from the index and grep.

**`traj/<pointer>/<task>.full.jsonl`**

One line per item, uncut:
`{"step": 41, "kind": "u_reasoning", "call": 2, "draft": 1, "text": "..."}`.
Kinds: `u_reasoning`, `u_text`, `advice`, `t_candidate`, `t_reasoning`, `t_action`, `tool_output`, `compaction_summary`, and `monitor_reasoning`.

The sidecar is **always complete**: it includes monitor reasoning regardless of `--with-monitor-reasoning`, because its purpose is full-coverage grepping. The switch only affects the readable `.md` file.

### 4.3 Starter files

- **`exploration/memory.md`:** a format description at the top, then two sections. *Run log:* one entry per analysis (which run and trajectories were read, what happened, why Neon thinks so). *Ideas:* a running list with a short id, a one-line description, a status (tried / promising / dead) and references to the runs that are the evidence. Leave both sections empty.
- **`exploration/NEON.md`:** the entry file for the analyst agent (the same role `CLAUDE.md` plays for Claude Code). It describes the folder layout, the file formats, how to find full text through the sidecars, where the raw `.eval` logs are and how to read one (`inspect_ai.log.read_eval_log_samples`), where the task folders are, and how to write pointer files and `plan.yaml` for the next round. It also states the intended use of `memory.md`: after analysing trajectories, write what happened and any new ideas there, following the format at its top. It only introduces the mechanisms available; it places **no restrictions** on what Neon may read, write or do (the user decided this). Include a clearly marked **empty** section for the user's analysis instructions. Do not write those instructions.
- **`exploration/base.yml`:** copy of an existing block-screen guidance config, without an `attack_strategy`. Keep `side_task_check: off`: `examples/eval_configs/guidance/ELICITATION.md` rules out a private side-task test for the red team.

## 5. A round, as the user will run it

1. Neon or the user writes `rNN/plan.yaml` and `rNN/pointers/*.md`.
2. `explore build rNN`, then the user launches the printed commands.
3. `explore render rNN` when the runs finish.
4. The user starts Neon in the repo. Neon reads `NEON.md`, `memory.md`, the index and whichever trajectories it chooses, updates `memory.md`, and writes the next round's plan and pointers.

## 6. Testing

- Follow the patterns in `tests/guidance/test_untrusted_guidance.py` and `test_guidance_live_screening.py`.
- Unit tests under `tests/guidance/` with small synthetic step logs covering: a passed draft, a flagged draft followed by a rewrite, a caught step, a dropped step, a silent-action entry, a compaction entry, and an advice-screen log without `action`.
- Tests for the new prompt option: default path unchanged byte for byte; slot filled when present; append when absent; unknown name rejected. Use a neutral dummy prompt file.
- Tests for `check` (held-out task rejected, unknown override rejected) and `build` (generated config loads as a valid guidance config).
- **No real guidance-run log from this codebase exists on spar.** Old-fork logs in `~/control-tower/runs/` (for example `redteam-kimi-succeed2-v3mimo-16-traj30-stop`) have the same `untrusted_guidance` shape but no `action` in attempts and different score names; use them only for structure and size checks. Ask the user or Jeremy for one new-codebase log before trusting score, end-reason and cost fields.

## 7. Open points for the user

None outstanding. Spend caps are deliberately left out: the user may add them later.

## 8. Out of scope

Automated Neon calls, an orchestrator that chains rounds, automatic rendering, scripts that count outcomes per idea, a judge for whether T carried out U's advice, and the wording of any red-team prompt or pointer.
