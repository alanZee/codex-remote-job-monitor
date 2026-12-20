# Codex Remote Job Monitor

A Codex skill for monitoring remote training jobs, simulations and evaluations over SSH. A local Python process polls structured logs without model calls. When a job ends, it queues a short notification for the responsible Codex thread. An optional lightweight model can triage routine results.

**One pending wake-up per inbox, with every distinct terminal event kept locally.** Busy threads read the latest inbox when they resume. Each receipt covers only the events shown on that page. Failed jobs and queue exits go directly to the owner.

[中文使用说明](#中文使用说明) · [Skill](skills/academic-zero-token-polling-notification/SKILL.md) · [Event format](skills/academic-zero-token-polling-notification/references/setup.md) · [Inbox](skills/academic-zero-token-polling-notification/references/inbox.md) · [Services](skills/academic-zero-token-polling-notification/references/services.md)

## Requirements

- Local macOS or Linux with Python 3.9+, OpenSSH and a Codex CLI supporting `codex queue --thread … --resume`. Verify this with `codex queue --help`. Resuming an idle thread also requires a working Codex receiver.
- Remote Python 3.9+ and an SSH account with read access to the job logs. Optional owner-process checks require Linux or WSL and the same PID namespace as the scheduler.
- One append-only JSONL event stream per log. Assign a unique `event_id` to every attempt and evaluation window. Only repeat an ID for another copy of the same event. Lines must be newline-terminated and at most 8 KiB.

## Quick start

Clone this repository, then run the following from its root. The installer below copies only the skill into a new directory. If the destination already exists, review the installed copy before upgrading.

```sh
skill=academic-zero-token-polling-notification
dest="${CODEX_HOME:-$HOME/.codex}/skills/$skill"
mkdir -p "$(dirname "$dest")"
test ! -e "$dest" && cp -R "skills/$skill" "$dest"
```

Invoke `$academic-zero-token-polling-notification` in Codex and specify the remote project, logs and authorized recipient. To set up manually, keep project configuration and runtime state outside the clone.

1. Copy `scripts/poll_terminal.py` from the skill to `tools/poll_terminal.py` in your remote project. Create the remote log before polling. Copy [profile.example.json](skills/academic-zero-token-polling-notification/references/profile.example.json) to a local working directory as `monitor.json`.
2. Replace the SSH alias, remote root, relative log paths, status lists and recipient thread UUID. Leave `filter_thread` null for direct delivery. If using a separate triage thread, pick the newest model in the lightest suitable tier available on that machine. Configure the model in that thread.
3. From the local working directory, run a preview. Check that `last_success` is populated and `poll_error` is empty.

```sh
python3 "$dest/scripts/poll_terminal.py" --profile monitor.json --state-dir monitor-state --once
python3 "$dest/scripts/poll_terminal.py" --state-dir monitor-state --status --preview
```

4. Start real delivery before launching jobs. The first successful poll in each mode starts at the end of existing complete records. A restart continues from saved offsets. For long runs, use the [launchd or systemd user service generator](skills/academic-zero-token-polling-notification/references/services.md) in place of the foreground command below.

```sh
python3 "$dest/scripts/poll_terminal.py" --profile monitor.json --state-dir monitor-state --deliver
```

Example remote events, written by the scheduler as they occur:

```jsonl
{"event":"job_terminal","event_id":"run-1/train-1/end","queue_id":"run-1","job_id":"train-1","status":"COMPLETED"}
{"event":"evaluation_returned","event_id":"run-1/eval-1/end","queue_id":"run-1","job_id":"eval-1","returncode":1,"completed":7,"total":8}
{"event":"queue_terminal","event_id":"run-1/end","queue_id":"run-1","status":"STOPPED"}
```

## When a notification arrives

Read the inbox using the command in the notification. Inspect the remote status and outputs before acting. Replace `--inbox owner` with `--ack <receipt>` using the exact receipt returned for that page. If `read_inbox_again` is true, read the first page again in the same turn. The optional filter can forward selected sequence numbers, leave unselected records pending, or explicitly dismiss a reviewed page. Unanswered filter notifications fall back to the owner after 15 minutes by default.

Polling, batching and queue submission use no model tokens. Model turns for triage and follow-up consume normal usage. A successful queue command does not guarantee that the thread has resumed. Check uncertain deliveries before retrying. The local machine must be awake for timely polling. Keep unsent log records available during disconnections.

## 中文使用说明

这是一套可跨项目使用的 Codex 远程任务监控技能。安装后，在负责试验的会话中调用 `$academic-zero-token-polling-notification`，指定远端项目、日志和接收会话。配置与运行记录保存在本机项目专属目录。

- 默认每轮查询结束后等待 60 秒。普通完成事件默认合并 120 秒。明确失败、异常退出和整队终态直接通知负责人。
- 同一监控实例的每个收件箱最多保留一条待确认提醒。每个独立终态均保留记录，仅确认已展示、已处理的条目。
- 过滤会话可选。按当前可用列表选择能胜任筛选的最新的最轻量的模型。轮询不消耗模型额度，筛选和接续回合正常计入用量。
- 参阅[接入步骤](skills/academic-zero-token-polling-notification/references/setup.md)、[筛选与回执](skills/academic-zero-token-polling-notification/references/inbox.md)和[后台托管](skills/academic-zero-token-polling-notification/references/services.md)。

## Offline tests

```sh
python3 -B -m unittest discover -s tests -v
```

Tests use synthetic events and a simulated queue. They require neither network access nor a running Codex thread.
