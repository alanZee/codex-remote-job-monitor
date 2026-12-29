# Codex Remote Job Monitor

**English** · [简体中文](README.zh-CN.md)

A Codex skill for monitoring remote training jobs, simulations and evaluations over SSH. A local Python process polls structured logs without model calls. When a job ends, it queues a short notification for the responsible Codex thread. An optional lightweight model can triage routine results.

**One pending wake-up per inbox, with every distinct terminal event kept locally.** Busy threads read the latest inbox when they resume. Each receipt covers only the events shown on that page. Failed jobs and queue exits go directly to the owner.

[Skill](skills/academic-zero-token-polling-notification/SKILL.md) · [Event format](skills/academic-zero-token-polling-notification/references/setup.md) · [Inbox](skills/academic-zero-token-polling-notification/references/inbox.md) · [Services](skills/academic-zero-token-polling-notification/references/services.md)

## Requirements

- Local macOS or Linux with Python 3.9+, OpenSSH and a Codex CLI supporting `codex queue --thread … --resume`. Verify this with `codex queue --help`. Resuming an idle thread also requires a working Codex receiver.
- Remote Python 3.9+ and an SSH account with read access to the job logs. Optional owner-process checks require Linux or WSL and the same PID namespace as the scheduler.
- Append one JSON object per line to each event log. Use a unique `queue_id` per queue run, a distinct `job_id` for each job attempt or evaluation window, and a project-wide unique `event_id` for each terminal event. Reuse an event ID only for copies of the same event. End each line with a newline and keep it within 8 KiB.

## Quick start

Clone this repository, then run the following from its root. These commands copy the skill into a new directory under your Codex skills folder. If the destination already exists, review the installed copy before upgrading.

```sh
skill=academic-zero-token-polling-notification
dest="${CODEX_HOME:-$HOME/.codex}/skills/$skill"
mkdir -p "$(dirname "$dest")"
test ! -e "$dest" && cp -R "skills/$skill" "$dest"
```

Invoke `$academic-zero-token-polling-notification` in Codex and specify the remote project, logs and authorized recipient. To set up manually, keep project configuration and runtime state outside the clone.

1. Copy `scripts/poll_terminal.py` from the skill to `tools/poll_terminal.py` in your remote project. Create the remote log before polling. Copy [profile.example.json](skills/academic-zero-token-polling-notification/references/profile.example.json) to a local working directory as `monitor.json`.
2. Replace the SSH alias, remote root, relative log paths, status lists and recipient thread UUID. Leave `filter_thread` null for direct delivery. If using a separate triage thread, pick the newest model in the lightest suitable tier available on that machine. Configure the model in that thread.
3. In the same shell, switch to the local working directory containing `monitor.json` and run a preview. This checks the connection without sending a notification. Check that `last_success` is populated and `poll_error` is empty.

```sh
python3 "$dest/scripts/poll_terminal.py" --profile monitor.json --state-dir monitor-state --once
python3 "$dest/scripts/poll_terminal.py" --state-dir monitor-state --status --preview
```

4. Start delivery and wait for the first successful poll before launching jobs. The first successful poll in each mode starts at the end of existing complete records. A restart continues from saved offsets. For long runs, use the [launchd or systemd user service generator](skills/academic-zero-token-polling-notification/references/services.md) in place of the foreground command below.

```sh
python3 "$dest/scripts/poll_terminal.py" --profile monitor.json --state-dir monitor-state --deliver
```

## Remote events

The scheduler appends each event as it occurs. This example shows a completed training job, an evaluation that exited after seven of eight items, and a stopped queue.

```jsonl
{"event":"job_terminal","event_id":"run-1/train-1/end","queue_id":"run-1","job_id":"train-1","status":"COMPLETED"}
{"event":"evaluation_returned","event_id":"run-1/eval-1/end","queue_id":"run-1","job_id":"eval-1","returncode":1,"completed":7,"total":8}
{"event":"queue_terminal","event_id":"run-1/end","queue_id":"run-1","status":"STOPPED"}
```

By default, the monitor waits 60 seconds after each poll and batches routine results for 120 seconds. Failed jobs, nonzero evaluation exit codes, incomplete evaluation counts and queue exits go directly to the owner. With optional process checks enabled, two consecutive successful queries must confirm the same queue process is gone, with no terminal record, before the monitor reports an unexpected exit.

## When a notification arrives

1. Run the command in the notification to read the latest inbox. Each page shows up to eight events. Inspect the remote status and outputs before acting.
2. Once you have handled the events on that page, replace `--inbox owner` in the command with `--ack <receipt>`. Use the exact receipt for that page. If `read_inbox_again` is true, read the first page again in the same turn.
3. The optional triage thread can forward selected sequence numbers and leave the rest pending. It can explicitly dismiss a reviewed page. Unanswered triage notifications fall back to the owner after 15 minutes by default.

Polling, batching and queue submission use no model tokens. Model turns for triage and follow-up consume normal usage. A successful queue command does not guarantee that the thread has resumed. Check uncertain deliveries before retrying. The local machine must be awake for timely polling. Keep unsent log records available during disconnections.

## Delivery and recovery

Use `--status` for a read-only check. A successful submission sets `wakes.owner.stage` to `queued`, even when resume returns a warning. Reading a page with `--inbox owner` marks its entries as `read`. The owner's explicit `--ack` records `accepted` in `last_ack.owner`. Verify the actual job separately.

To enable timeout recovery, use a compatible local Codex app-server daemon and install the optional client in the local skill directory. The monitor uses the default local Unix socket.

```sh
python3 -m pip install --target "$dest/scripts/.deps" 'websockets==15.0.1'
codex app-server daemon version
```

After `owner_timeout_seconds` (default 900), the monitor checks an unread notification up to three times with increasing delays. It can resume an unloaded thread only when the exact queued message is first. It requests a start by that same ID only after checking the thread is idle and the item is still first. It never resends automatically. An unacknowledged read, missing ID or incompatible service leaves the work pending and raises a local warning. See [inbox states](skills/academic-zero-token-polling-notification/references/inbox.md). Updating the installed skill does not migrate project copies or running services.

## Continue work on the server

Use an existing remote queue whenever possible. For a single Slurm successor, copy [submit_successor.py](skills/academic-zero-token-polling-notification/scripts/submit_successor.py) to the remote project. While the predecessor is active, preview the dependency from the project root.

```sh
python3 tools/submit_successor.py --after 12345 --minutes 60 --gpus 1 \
  --partition gpu --guard bin/check-next --run bin/run-next
```

Add `--submit` only for a preauthorized step with reserved resources and no open decisions. The project must provide two executable files. The guard receives the phase (`submit` or `start`), predecessor ID, minutes, GPU count and absolute runner path. It must reject unauthorized, duplicate, over-budget or unsafe work and check the checkpoint at startup. The runner executes one fixed step in the allocation without arguments. The helper submits its own single-node batch script, ignoring inherited `SBATCH_*` options and runner directives.

Slurm enforces [afterok](https://slurm.schedmd.com/sbatch.html) independently of local sleep. The helper registers the intent under `.monitor-successors/` before submission. Reuse the same persistent project root. A lost reply triggers a lookup by job name without resubmission. Check the scheduler and project ledger before acting on any notification. See the [guard contract and limitations](skills/academic-zero-token-polling-notification/references/continuation.md).

## Offline tests

```sh
python3 -B -m unittest discover -s tests -v
```

Tests use synthetic events, a simulated Codex queue and stand-in Slurm commands. They require neither network access nor a running Codex thread.
