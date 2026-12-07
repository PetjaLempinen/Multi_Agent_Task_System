# crew

A local multi-agent coding team for Windows 11, built on the Claude Agent SDK.
You talk to one **Planner**. It writes a spec and a task graph. An **Operator** handles
small tasks and acts as the QA gate. An **Engineer** does the heavy work in its own git
worktree. A background daemon keeps working after you close the dashboard. Nothing
reaches your `main` branch until you approve the merge.

crew runs on **your own Claude Code login** (Pro or Max). It needs no API key, and it is
built so that it cannot bill you beyond your subscription (see [Costs](#costs-and-limits)).

```
╭ Planner ─────────────╮╭ Tasks · csv2json ─────────────╮╭ Agents ──────────╮
│ You  Create a CLI…   ││ ━━━━━━━━━━━━━━━  1 of 2 done   ││ ▌Planner   opus  │
│ Planner  2 tasks …   ││ ✔ Implement csv2json engineer ││ ▌Operator  haiku │
│                      ││ ● README and QA      operator ││   ⠹ running tool │
│ Message the Planner… ││ Done when  ☐ README examples  ││ ▌Engineer sonnet │
╰──────────────────────╯╰───────────────────────────────╯╰──────────────────╯
╭ Activity ───────────────────────────────────────────────────────────────╮
│ 20:23:41 operator Bash: python -m pytest -q                             │
● connected  Pro: OK (5-hour window), resets 00:30  crew today ━━──── 4%  extra usage: off
```

---

## Setup (under 5 minutes)

You need: Windows 11, Python 3.12+, Git, and Claude Code logged in with your Pro/Max account.

```powershell
# 1. uv (skip if `uv --version` already works)
py -3.12 -m pip install --user uv

# 2. Log Claude Code in with your subscription (one time; opens a browser)
claude            # then type /login and choose your Claude.ai account

# 3. Install crew as a global command (from this folder)
py -3.12 -m uv tool install -e .
py -3.12 -m uv tool update-shell     # puts ~/.local/bin on PATH; open a new terminal after

# 4. Check everything
crew doctor
```

`crew doctor` must show `login: claude.ai / pro -> OK (subscription, no API billing)`.

**Do this once:** at claude.ai → Settings → Usage, keep **Usage credits / extra usage OFF**.
Then a plan limit pauses crew instead of turning into paid usage.

## Usage

```powershell
crew                          # dashboard; starts the daemon if needed
crew new C:\code\my-project   # dashboard with a new job in that folder
crew run "Create a Python CLI that converts CSV to JSON, with tests" --path ~/crew-workspaces/csv2json
crew status                   # one-shot summary
crew logs --follow            # live activity (add --job <id>)
crew approve <id> [--deny]    # answer a pending approval
crew pause | crew resume      # pause or resume all agents
crew cancel <task> | crew retry <task>
crew stop                     # stop the daemon; in-flight work resumes next start
```

Without `--path`, a job lives in `~/crew-workspaces/<job-name>`. Any folder works: crew
runs `git init` there if needed.

### Dashboard keys

| Key | Action | Key | Action |
|---|---|---|---|
| Enter | send chat message | Ctrl+N | newline in message |
| `p` / F9 | pause / resume all | `a` / F8 | approve pending action |
| `c` | cancel selected task | `r` | retry selected task |
| `d` | diff of selected task | `l` / F4 | focus activity log |
| `f` | filter log | `i` / F1 | focus chat |
| F2 / F3 | board / agents (`1` `2` `3` on narrow screens) | `z` | zoom panel |
| `t` / F6 | trophy room | | |
| `q` | quit UI (daemon keeps working) | `Q` | stop daemon (asks first) |

Letter keys work when the chat input is not focused (Esc leaves it). F-keys always work.
Slash commands in the chat: `/new [path]`, `/jobs`, `/job <id>`, `/status`, `/pause`,
`/resume`, `/help`.

Open it from VS Code with **Terminal → Run Task → crew: open UI** (see
`.vscode/tasks.json`). For a Windows Terminal profile, paste
`extras/windows-terminal-profile.json` into WT's `settings.json` profile list.

## Game mode

Using crew earns XP. Each project is a **mission**, each task a **quest**, and the agents
are your party: the Planner is a *Strategist*, the Operator a *Guardian* and the Engineer a
*Builder*. You are the *Commander*, ranked Recruit → Captain → Commander → Admiral → Legend.

| You get XP for | |
|---|---|
| A quest completed | +100 to its agent, +50 if it passed on the first try, +2 per passing test |
| A review | +40 to the Operator for approving, +25 for catching a problem |
| A plan | +80 to the Planner (+30 for a re-plan) |
| A shipped mission | +300 to you, +50 to each agent |
| An approval answered | +5 to you |

The dashboard shows level-up and achievement pop-ups, and a **MISSION COMPLETE** screen with
confetti when a project is merged. Press **t** (or F6) to open the trophy room. There are 12
achievements, such as *Flawless* (no retries), *Speedrun* (shipped in under 15 minutes),
*Sharp Eye* and *On Fire* (3-day streak). Scores come from crew's event log, so your
history counts and nothing is lost when crew restarts.

## How it works

```
 TUI / CLI ──websocket (127.0.0.1, token)──► crew daemon
                                              ├─ Orchestrator (scheduler, retries, timeouts, watchdog)
                                              ├─ Board (SQLite WAL: jobs, tasks, append-only events)
                                              ├─ EventBus ──► subscribers + JSONL audit log
                                              ├─ Permission gate (SDK PreToolUse hook)
                                              └─ Agents via Claude Agent SDK ──► your Claude Code login
```

- **Flow:** chat → Planner `propose_plan` (validated `TaskGraph`) → tasks
  `backlog → ready → in_progress → review → done` (or `blocked`, `failed`, `cancelled`).
  Engineer work is reviewed by the Operator against each task's definition of done.
  When every task is done, crew asks you to **approve the merge** into your base branch.
- **Git:** each job gets an integration branch `crew/<job>` in its own worktree. Each
  Engineer task gets a branch `crew/<task>` in its own worktree under
  `~/.crew/worktrees/`. Approved tasks merge into the integration branch, and only your
  approval merges that into `main`.
- **Agents never talk to each other directly.** They share only the board and the event bus.
  Every agent output is a Pydantic-validated JSON contract (`TaskGraph`, `TaskResult`,
  `ReviewVerdict`).
- **Failures:** retries with exponential backoff, up to `max_attempts`. A failed task is
  sent back to the Planner to re-plan (at most twice), and you get a notification.
- **Crash recovery:** state lives in `~/.crew/crew.db`. On restart, in-progress tasks go back
  to the queue and resume their agent session. Pending merges and chat turns are asked again.

## Safety

| Tier | What |
|---|---|
| Allowed | Reading and editing inside the job workspace or task worktree; tests; local git (not push) |
| Ask (TUI + toast) | Commands that touch paths outside the workspace, `git push`, deleting files, global installs, network to hosts not on the allowlist, anything that may cost money (cloud CLIs, deploys, publishing) |
| Denied | Reading or using secrets (`.env*`, keys, `~/.ssh`, `~/.aws`, credential stores, `~/.claude`…), and anything system-level (registry, services, `C:\Windows`, admin, disk tools, disabling security) |

These rules are enforced in code by an SDK `PreToolUse` hook on every tool call
([crew/agents/policy.py](crew/agents/policy.py)), not only through prompts. Denials are
logged as `permission.denied`. All events are written to the DB and to
`~/.crew/logs/YYYY-MM-DD.jsonl`.

### Limits of the safety rules

The permission gate is a strong guardrail, but it is not a sandbox. It checks file paths
and recognises shell commands by pattern, so a command that hides what it does (for
example, Python that decodes a file name at run time) can get past it. Agents run with
your Windows user's rights. For that reason:

- Run crew only on projects and prompts you trust. Content an agent reads, such as web
  pages or files from strangers, could try to steer it.
- Keep real secrets out of reach. crew blocks the usual places (`.env`, `~/.ssh`, cloud
  credentials), but the safest secret is one that isn't on the machine crew runs on.
- crew's own data (`~/.crew`: the database, logs and the daemon token) stays outside your
  repositories, and the daemon only listens on `127.0.0.1` with a random token.

## Configuration

The global config is `~/.crew/crew.config.yaml`, created from [crew.config.yaml](crew.config.yaml).
A `crew.config.yaml` inside a workspace overrides any key for that job.

| Key | Meaning |
|---|---|
| `agents.<role>.model` | `opus`, `sonnet`, `haiku` or a full id such as `claude-sonnet-5-5`. Models that bill extra (Fable/Mythos, `[1m]`) are rejected |
| `agents.<role>.effort` | `low` … `max`; the Operator uses `review_effort` for QA |
| `agents.<role>.prompt_mode` | `lean` (our prompt only, uses less quota) or `claude_code` (Claude Code's prompt + ours) |
| `scheduler.max_parallel_engineers` | 1 on Pro; 2–3 on Max |
| `scheduler.max_attempts`, `backoff_*`, `task_timeout_s`, `stuck_after_s` | retry and timeout policy |
| `budget.per_task_usd / per_job_usd / per_day_usd` | usage allowances (an internal meter, not money); reaching one pauses that scope |
| `permissions.network_allowlist` | hosts allowed without asking |
| `permissions.extra_secret_globs` | more files agents may never touch |
| `notifications.toast` | Windows toasts for approvals, questions, failures, finished jobs |

Prompts are in [prompts/](prompts/): `team_charter.md` (shared by all agents),
`planner.md`, `operator.md`, `engineer.md`. Edit them freely; with `uv tool install -e`
changes take effect on the next agent run.

## Adding a fourth agent

Example: a `docs` writer that the Planner can assign tasks to.

1. **Role:** add `DOCS = "docs"` to `AgentRole` in [crew/config/models.py](crew/config/models.py)
   and a default entry in `_default_agents()`. Add `docs:` under `agents:` in your config.
2. **Prompt:** create `prompts/docs.md`, following `operator.md` (it must end with the
   `TaskResult` contract).
3. **Assignable:** in [crew/board/models.py](crew/board/models.py), widen
   `TaskDraft.assignee`/`Task.assignee` to `Literal["operator", "engineer", "docs"]`, and
   tell the Planner about it in `prompts/planner.md` and the charter's roles table.
4. **Scheduling:** in `Orchestrator._capacity`
   ([crew/daemon/orchestrator.py](crew/daemon/orchestrator.py)) give it a slot count (and a
   `max_parallel_docs` in `SchedulerConfig` if you want it configurable). In `_run_work`,
   pick its tool set (`OPERATOR_TOOLS` is a good start) and decide in `_finish_work` whether
   its output goes to Operator review (like the Engineer) or merges directly (like the Operator).
5. **UI:** nothing to do. The agent card, colour fallback and logs use `AgentRole`
   automatically. Optionally add a colour in `AGENT_COLOR`
   ([crew/tui/widgets/styling.py](crew/tui/widgets/styling.py)).
6. Add a test in `tests/test_orchestrator_mock.py` with `MockBackend`.

## Costs and limits

- **Billing:** crew runs agents through the Claude Code binary bundled with the Agent SDK,
  using your Claude.ai login. The daemon removes `ANTHROPIC_API_KEY`,
  `ANTHROPIC_AUTH_TOKEN`, Bedrock/Vertex/Foundry variables and the like from the agents'
  environment, so an API account can't be charged by accident. `crew doctor` and the
  daemon refuse to run agents unless the login method is `claude.ai`.
- **Shared quota:** all three agents share your plan's 5-hour and weekly limits. Defaults
  that save quota: Haiku for the Operator, one Engineer at a time, lean prompts and small
  tool sets for Planner and Operator, and Opus only for planning.
- **The usage meter:** the status bar shows `Pro:` (what Claude reports about your
  current 5-hour/weekly window and when it resets; Claude sends an exact % only as you get
  close to a limit) and `crew today` (crew's own share of its daily allowance). Nothing is
  ever shown or charged in money. The allowance is configured as `budget.per_day_usd` and
  friends: an internal meter based on token counts, used only to pause a runaway job before
  it eats your whole week. The CSV→JSON demo used about 4% of the default daily allowance.
- **Hitting a limit:** when Claude reports that the plan limit is reached, crew stops the
  running agents, shows `USAGE LIMIT – resumes HH:MM`, sends a toast, and resumes the
  interrupted sessions automatically after the reset time. The status bar shows
  `extra usage: off` when Claude confirms no overage can be billed. If it ever shows
  `extra usage: ON`, turn it off at claude.ai.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `crew: command not found` | Open a new terminal after `uv tool update-shell`, or run `%USERPROFILE%\.local\bin\crew.exe` |
| `crew doctor` says login is not claude.ai | Run `claude`, then `/logout` and `/login` with your Claude.ai account; unset `ANTHROPIC_API_KEY` in your shell |
| Agents show "paused" right after start | The daemon found an auth problem; see `~/.crew/logs/daemon.out`, fix the login, then press `p` |
| `USAGE LIMIT` in the status bar | Plan limit reached. Wait for the time shown; crew resumes by itself |
| An agent sits on "waiting" | It needs approval: press `a` (or F8), or `crew approve <id>` |
| Task stuck in `blocked` | Either a dependency failed or the agent asked you a question (see the chat). Answer, or press `r` |
| UI says "disconnected" | The daemon stopped. Run `crew` again (it restarts the daemon and resumes); check `~/.crew/logs/daemon.out` |
| Merge approval fails | Your workspace has uncommitted changes or is on another branch. Commit or stash, switch to the base branch, then approve again |
| No toasts | Windows Settings → System → Notifications → allow notifications (crew shows as "Windows PowerShell") |
| Start over | `crew stop`, then delete `~/.crew/crew.db` (jobs) or the whole `~/.crew` (everything, including worktrees) |

## Development

```powershell
py -3.12 -m uv sync
py -3.12 -m uv run pytest -q          # uses the mock agent backend; no quota used
py -3.12 -m uv run ruff check crew tests
py -3.12 -m uv run mypy crew
$env:CREW_BACKEND="mock"; crew daemon  # a daemon with scripted fake agents, for UI work
```

Layout: `crew/config` (settings and pricing), `crew/events` (event models, bus, audit),
`crew/board` (models, SQLite store, state machine), `crew/agents` (SDK backend, mock
backend, policy, prompts, git), `crew/daemon` (orchestrator, server, approvals, budget,
notifications, lifecycle), `crew/tui` (Textual app), and `crew/cli`.
