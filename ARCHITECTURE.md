# Architecture: who holds what, and how a change reaches a host

Approved by Tom on 2026-11-23. BRIEF.md says what the staff must do; this
file says how the pieces are separated. Where they disagree, BRIEF.md wins.

## The principle

Members can read everything and change nothing. Every change to the world
goes through one door, and the door's caller (the front desk) checks Tom's
yes itself. A member never holds a credential that can change anything.

## Processes on Suzuka

| Unit | User | Holds | Has a model inside |
|---|---|---|---|
| `home-staff-frontdesk` | `home-staff` | item list, Matrix tokens, memory checkout | only the tool-less router call |
| `home-staff-member-<name>@` (socket-started, one per run) | `home-staff-<name>` | its own work folder; fleet also holds a read-only SSH key | yes |
| `home-staff-relay` | `home-staff-relay` | the Anthropic key, its own spend count | no |
| `home-staff-door` | `home-staff-door` | deploy SSH key, git write access to the flake repo | no |

Paths:

- `/var/lib/home-staff/desk/` (front desk only): `items.db`, `memory/`
- `/var/lib/home-staff/members/<name>/` (that member only): `work/`, `claude/`
- `/var/lib/home-staff/relay/` (relay only): `spend.json`
- `/var/lib/home-staff/door/` (door only): `flake/` (clean clone), `state.json`
- `/run/home-staff/members/<name>.sock` (connect: front desk only)
- `/run/home-staff-door/door.sock` (the door's own directory; connect: front desk only, through the door's group)
- `/run/home-staff/relay-tokens/<name>` (read: that member only; `desk` for the front desk)

## What is public and what stays in the house

This repo is public and holds code only. The hosts take it as a flake
input; removing the input and the imports removes every declared piece.

The item list, the lessons (`desk/memory`, its own local git repo, created
on first start), and the inventory never leave the house. Lessons are
backed up by the hosts' existing snapshots, not pushed anywhere. No member
has write access to this repo, so the staff's own code changes only when
Tom pushes.

## Wire 1: front desk to member worker

The front desk connects to `/run/home-staff/members/<name>.sock`. systemd
starts `staff-worker` as the member's user with the connection as stdin and
stdout. Both sides speak JSON, one object per line, UTF-8.

Front desk sends first, exactly one job:

```json
{"job": {"member": "fleet", "item_id": 7, "prompt": "...", "system_prompt": "...",
         "model": "claude-sonnet-5-5", "builtin_tools": ["Bash", "Read"],
         "tools": [{"name": "say", "description": "...", "schema": {"kind": "str", "text": "str"}}],
         "hook_matchers": ["Bash", "Edit|Write", "Read|Grep|Glob"],
         "resume": null, "max_turns": 40, "budget_usd": 0.75}}
```

Schema values are the type names `str`, `int`, `float`, `bool`.

Worker to front desk:

- `{"call": 3, "tool": "say", "args": {...}}` a member tool call. Reply:
  `{"reply": 3, "result": {"content": [...], "is_error": false}}`.
- `{"call": 4, "hook": "Bash", "input": {...}}` a PreToolUse hook; `input` is
  the SDK's hook input. Reply: `{"reply": 4, "result": {}}` or the deny object.
- `{"event": "session", "session_id": "..."}`
- `{"event": "assistant", "text": "..."}` (text may be empty; the event still
  matters: it means the API was called)
- `{"event": "result", "session_id": "...", "total_cost_usd": 0.12, "num_turns": 5,
   "is_error": false, "subtype": "success", "errors": [], "result": "..."}`
- `{"event": "error", "error": "..."}` then the worker exits.

The worker owns nothing but the SDK call: every tool and every hook decision
is made by the front desk. The worker's working directory, `HOME`,
`CLAUDE_CONFIG_DIR`, `ANTHROPIC_BASE_URL`, and `ANTHROPIC_API_KEY` (its relay
token, never the real key) come from its unit, not from the job. A worker
that gets a job for a member other than `STAFF_MEMBER` in its environment
refuses it.

## Wire 2: the relay

`staff-relay` listens on `127.0.0.1:8377` and forwards to
`https://api.anthropic.com`. The caller's `x-api-key` (or `Authorization:
Bearer`) is a relay token that names a member; the relay swaps in the real
key. Only `POST /v1/messages` and `POST /v1/messages/count_tokens` are
forwarded; anything else is 404 and logged.

The relay counts spend itself from the `usage` in each response, at list
prices (an unknown model is charged at the highest price it knows), into
`spend.json`. When the day's or month's cap is reached it answers 429 with
an Anthropic-shaped error body and forwards nothing. This is the hard stop;
the item list's own spend records are for reporting and for not starting
runs.

Config: a JSON file named by `RELAY_CONFIG` with `listen_host`, `port`,
`upstream`, `key_file` (a file with the real key, or an env file line
`ANTHROPIC_API_KEY=...`), `tokens_dir` (one file per caller, file name is
the caller, content is the token), `state_path`, `daily_cap_usd`,
`monthly_cap_usd`.

## Wire 3: the door

`staff-door` listens on `/run/home-staff-door/door.sock`. One JSON request per
connection, one JSON reply, then close. Every reply has `ok` (bool) and, on
failure, `error` (a sentence a member can relay to Tom).

| Request | What the door does |
|---|---|
| `{"op": "prepare", "item_id": 7, "patch": "<git format-patch text>"}` | Fetch origin, make branch `staff/item-7` from `origin/main`, apply the patch with `git am`. A patch that changes a `flake.lock` or a `.gitattributes` is refused. Then evaluate every served host's system (`nix eval` of `nixosConfigurations.<host>.config.system.build.toplevel.drvPath`, on the commit's tree unpacked, as the host builds it) at main and at the commit, outside the repo lock, each under `eval_timeout_s`; main's results are kept until main moves. A host the commit does not evaluate for refuses the prepare with nix's error, and the branch is not made. Reply `rev`, `files` (a list of `{"path", "added", "removed"}`, counts null for a binary file), `touches_flake`, `diff` (the commit against main, cut at 200 KB, with `diff_truncated`), `evaluated` (the hosts, in roll order), and `changes` (those whose drvPath differs from main's; empty for a patch that changes no system). Nothing is built and nothing is pushed. |
| `{"op": "deploy", "host": "suzuka", "action": "dry-activate"\|"switch", "rev": "<40 hex>", "item_id": 7, "urgent": false, "approved_ts": 1700000000}` | Refuse unless `rev` is the tip of `staff/item-7`. Send that commit's source to the host and run the action. For `switch`: wait for the host's health check, then confirm; if health fails or the host never answers, the host reverts by itself. Reply `log` (tail). |
| `{"op": "flake_update", "host": "suzuka", "item_id": 7, "urgent": false}` | For the first host (always suzuka): fetch origin, branch `staff/flake-update` from `origin/main`, run `nix flake update`, commit. Refuse if anything but `flake.lock` changed. Then switch that host. For later hosts: same commit, only in roll order, only if every earlier host is on it and healthy. |
| `{"op": "restart", "host": "spa", "unit": "matrix-synapse.service", "item_id": 7, "urgent": false, "approved_ts": ...}` | Restart one unit on the host. |
| `{"op": "reboot", "host": "monza", "item_id": 7, "urgent": false, "approved_ts": ...}` | Reboot the host. |
| `{"op": "finish", "item_id": 7, "rev": "...", "hosts": [...]}` or `{"op": "finish", "flake_update": true, "hosts": [...]}` | Refuse unless every host in the request's `hosts` list is confirmed on `rev`. Push the branch, fast-forward `main` to it, push `main`. |
| `{"op": "status", "host": "suzuka"}` | Deployed revision and whether a revert is pending. |
| `{"op": "source"}` | Fetch origin and write `origin/main` as a git bundle to `source_bundle`, if main moved since the last one. Reply `rev`. Changes no host and nothing in the repository; needs no approval. The front desk asks before each run of a member that has a flake copy, and that member's worker fetches from the file into `flake/` in its work folder. |

Rules the door enforces on its own, whatever the front desk says:

- Hosts are an allowlist: `suzuka spa silverstone monza`, in that roll order.
  `miami` is refused in this version (it cannot build itself).
- `deploy` (both actions), `restart`, and `reboot` need an `approved_ts`
  that is at most 24 hours old (`approval_max_age_s`). A dry-activate is
  gated like a switch because it runs the new system's activation script
  as root. `flake_update` needs no approval.
- Night window, default 00:00 to 07:00 local: `dry-activate`, `switch`,
  `restart`, and `reboot` are refused unless `urgent` is true, and
  `flake_update` is refused always. On `monza`
  they are refused at night even when urgent, unless `approved_ts` falls
  inside the same night window (Tom is awake and said yes just now).
- One operation per host at a time.
- Unit names match `^[A-Za-z0-9@_.:-]+\.(service|timer|socket)$`. Refused
  by name or alias: `staff-deploy-*`, `home-staff-*`, `systemd-*`, `sshd*`,
  `dbus*`, and anything that names a reboot, poweroff, halt, kexec, or
  shutdown.
- A tree that contains a `.gitattributes` is never sent to a host.

Config: a JSON file named by `DOOR_CONFIG` with `socket`, `repo_url`,
`checkout`, `state_path`, `source_bundle` (optional), `ssh_key`, `hosts` (name to address),
`night_start_hour`, `night_end_hour`, `revert_after_s` (default 300),
`build_timeout_s` (default 3600), `approval_max_age_s` (default 86400),
`eval_timeout_s` (default 600, per host evaluation).

## On each host

Two users, added by this repo's `nixosModules.host`:

- `staff-read`: the fleet member's read-only login. In `systemd-journal`. No
  sudo.
- `staff-deploy`: accepts only the door's key, with a forced command
  (`staff-deploy-host`). One sudo rule lets it run `staff-deploy-root`, a
  root-owned script from the Nix store, without a password.

Forced-command verbs (from `SSH_ORIGINAL_COMMAND`, strictly parsed):
`status`, `dry-activate <rev>`, `switch <rev>`, `confirm <rev>`,
`restart <unit>`, `reboot`. `dry-activate` and `switch` read a tar archive of
the flake source on stdin.

`switch` runs in a transient systemd unit, so it survives the SSH session
and a restart of the staff itself. In order:

1. Record the current system, then build the new one (`nixos-rebuild build`,
   limited to `BUILD_TIMEOUT_S`). A failed build changes nothing.
2. Arm the revert: a transient timer that re-activates the recorded system
   after `REVERT_AFTER_S`.
3. Activate with the new system's `switch-to-configuration test`. The
   running system changes; the system profile and the boot default do not.

`confirm` stops the timer, then sets the system profile and the boot
default to the new system. Until then a reboot lands on the old system with
nothing to undo. Logs go to `/var/log/fleet-deploy/`.

`status` prints nine `key=value` lines: `current_system`, `rev`,
`active_rev`, `switch` (`none`, `building`, `activating`, `succeeded`,
`failed`, or `lost`, the last meaning the host rebooted before a confirm),
`revert_pending`, `system_running`, `failed_units`, `log`, `failed_list`.

The door confirms only when `active_rev` is the requested commit, `switch`
is `succeeded`, the revert is still pending, the system is `running` or
`degraded`, and every unit failed now was already failed before the
switch. It waits out the build (up to `build_timeout_s`), then gives the
host `revert_after_s` minus a 30 second margin to become healthy.

Host settings live in `/etc/staff-deploy.conf`: `REVERT_AFTER_S` (default
300), `BUILD_TIMEOUT_S` (default 3600), `NIGHT_START_HOUR`,
`NIGHT_END_HOUR`. The first two must equal the door's values.

## What a yes covers

A proposal fixes a scope on the item: the commit (or the unit and verb) and
the hosts. Under the member's text the front desk writes its own block from
the door's `prepare` reply: the commit, the files, the diff itself (up to 12
changed lines; past that Tom replies "diff" to read it), which hosts it evaluates on and which of them it changes (and
any proposed host it leaves alone, or changed host it leaves out), and a
warning when `flake.nix` changes. Member text may not
contain the block's heading and is capped at 400 characters, so the block
is always the last thing in the message. Every other message has a cap
too (`MAX_SAY` in `staff/runner.py`); a member may run to 1500 characters
only when Tom wrote last on the item, which is how "why" and "more" work.

The yes is stored on the scope, not on the item. It is set only when Tom's
thumbs-up or yes-reply targets that proposal message. A bare "ok" counts
only when that proposal is the newest staff message in the room. The yes is
cleared by a new proposal, a no, a steer, or any reply on the proposal that
is not a yes, and it stops counting after 24 hours. A member cannot move an
item with a scope into `proposed` or `approved` by itself.

Every tool that reaches the door with a change (`deploy` with either action,
`act`, `finish`) checks that yes when it is used. Under one yes each host is
switched once, in roll order, and a restart or reboot runs once. Before the
yes only `host_status` and `flake_update` reach a host.

Flake updates need no yes: the lock file is produced by the door, never by a
member.

## The clock

The clock may start silent work. It may never start a message. It is one
loop in the front desk (`FrontDesk.tick`, once a minute) with its state in
`items.db`, so a restart forgets nothing and runs nothing twice. It starts
three kinds of run, in this order of claim:

1. **Follow-through.** A member that tells Tom it will check something
   later calls `wake_me(at, check)`. The clock runs the item at that time
   (or at its first chance after it) with a prompt that repeats what was
   promised. One pending check per item; a new one replaces it. A check on
   an item Tom dropped, or that was shelved, lapses.
2. **Rounds.** At each local time in the member's `rounds` (option
   `members.<name>.rounds`), if its definition has a `## Rounds` checklist,
   the member walks it on an item of its own (`alert_key`
   `clock/round/<member>/<day time>`). Nothing can be said on that item:
   `check_send` refuses every message on it. Each real finding is one
   `open_item()`, matched against open items like an alert (same title, or
   the embedding match), and goes onto the member's backlog. The round's
   item is closed when the run ends, so a round that finds nothing leaves
   nothing behind. A round left open by a restart is closed by the next tick.
3. **Backlog.** Work that is not on fire, put on a member's backlog with
   `add_backlog(title, body, owner)` (any member has it; the chief uses it
   when Tom says "put X on the backlog"). An item added while the member is
   working an item Tom opened is Tom's (`origin = tom`): working it is a
   reply and never counts against the one unprompted item a day. Any other
   is the staff's (`origin = staff`) and counts like anything else the
   staff starts. Tom's come first, then the oldest. An item waiting on Tom
   (`pitched`, `proposed`, `waiting`, or answered by the member and not yet
   by him) is not picked up, nor one whose message was held today, nor one
   the clock already ran twice today. A backlog run carries its item as far
   as it can (to a proposal, if a fix is in reach), not one step. `tend` never wakes a backlog item as
   stale; only the clock does, so all its work stays under these limits.

What the clock checks before it starts anything:

| Rule | Default | Where |
|---|---|---|
| Only between `clock.startHour` and `clock.endHour`, local time | 08:00 to 21:00 | `FrontDesk.tick` |
| A run it started posts nothing after `endHour` | | `speak_until` in `Runner.tools` (`quiet_now`) |
| One clock run at a time, and never for a member with a run queued or in flight | | `clock_busy`, `FrontDesk._idle` |
| Spent today, plus runs in flight at their budgets, plus this run's budget, at most `clock.shareOfDailyCap` of the daily cap; and the month must cover the budget | 60% of $3.00 | `FrontDesk._affords` |
| Its own budget per run, in place of `per_run_cap_usd` | backlog $1.00, round $0.50, follow-through $0.50 | `Runner.run(budget_usd=)` |
| Backlog and follow-through runs per member per day (rounds are separate) | 6 | `clock_runs` table |
| Each backlog item at most twice a day, an hour apart | | `clock_runs` table, `FrontDesk._backlog_ready` |

Whether a clock-started run may then speak is decided where every message
is: `Ledger.check_send`, with the same one-a-day ceiling. A handoff during
a clock run does not start the new owner at once; it waits for the
clock (backlog) or for `tend`.

Tables, in `items.db`: `backlog(item_id, added_by, ts)`,
`wakes(id, item_id, member, due_ts, note, started_ts)`, and
`clock_runs(id, ts, member, kind, item_id, slot)`. A row in `clock_runs`
(and `started_ts` on a wake) is written before the run is queued.

## The board

One message in the room shows where everything stands, so Tom never has to
scroll for it or remember it: what needs him (each line a link to the ask),
what is in progress, and what was finished in the last week
(`staff/board.py`). No model writes it; it is the item list, rendered.

`FrontDesk.show_board` looks once a minute and edits the message in place
(`m.replace`) only when its text changed. An edit is not a new message and
notifies nobody, so the rule that no message exists because a timer fired
still holds. The first board is the one new message: it is posted in the
daytime, pinned by the chief if the room lets it (otherwise Tom pins it
once), and recorded on the front desk's own closed item, so a thumbs-up on
it approves nothing. When Tom writes "board" or "status", the old one is
removed and a fresh one is posted and pinned; no member is woken. The
message's event id and last text are in the `kept` table.
