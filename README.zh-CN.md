# Codex 远程任务监控

[English](README.md) · **简体中文**

这个 Codex 技能通过 SSH 监控远程训练、仿真和评估任务。本机的 Python 进程定期读取远端结构化日志，任务结束时向负责该任务的 Codex 会话发送简短提醒。也可以让独立的轻量模型会话先筛选常规结果。

**每个收件箱最多有一条待确认提醒，每个独立终态都保存在本机。** 会话忙完后读取最新摘要，每次回执只覆盖当前页展示的事件。作业失败和队列退出直接通知负责人。

[技能说明](skills/academic-zero-token-polling-notification/SKILL.md) · [日志格式](skills/academic-zero-token-polling-notification/references/setup.md) · [收件箱与回执](skills/academic-zero-token-polling-notification/references/inbox.md) · [后台托管](skills/academic-zero-token-polling-notification/references/services.md)

## 环境要求

- **本机**使用 macOS 或 Linux，安装 Python 3.9 或更高版本、OpenSSH 和支持 `codex queue --thread … --resume` 的 Codex CLI。可用 `codex queue --help` 核对。要自动唤醒空闲会话，本机还需有可正常恢复该会话的 Codex 接收端。
- **远程服务器**安装 Python 3.9 或更高版本，SSH 账号需有权读取任务日志。可选的队列主进程检查要求远端运行 Linux 或 WSL，且 SSH 命令与调度器位于同一 PID 命名空间。
- **事件日志**采用 JSONL 格式，每行追加一个 JSON 对象。每次队列运行使用唯一的 `queue_id`，每次作业尝试或评估窗口使用独立的 `job_id`，每个终态事件使用项目内唯一的 `event_id`。仅在重复记录同一事件时复用其事件 ID。每行以换行符结束，长度不超过 8 KiB。

## 快速开始

克隆仓库后，在仓库根目录运行以下命令，将技能复制到 Codex 技能目录。如果目标目录已存在，请先核对已安装的版本再升级。

```sh
skill=academic-zero-token-polling-notification
dest="${CODEX_HOME:-$HOME/.codex}/skills/$skill"
mkdir -p "$(dirname "$dest")"
test ! -e "$dest" && cp -R "skills/$skill" "$dest"
```

在 Codex 中调用 `$academic-zero-token-polling-notification`，指定远程项目、日志和获准接收通知的会话。若手动配置，请将项目配置和运行状态保存在仓库之外。

1. 将技能目录中的 `scripts/poll_terminal.py` 复制到远程项目的 `tools/poll_terminal.py`，并在轮询前创建远程日志文件。把[配置模板](skills/academic-zero-token-polling-notification/references/profile.example.json)复制到本机工作目录，命名为 `monitor.json`。
2. 填写 SSH 主机别名、远程项目根目录、日志相对路径、终态列表和接收会话 UUID。保留 `filter_thread` 为 `null` 即可直接通知负责人。若启用独立过滤会话，在该会话中配置模型。先选择能胜任筛选的最轻量档，再选该档当前可用的最新版本。
3. 在同一终端中切换到存放 `monitor.json` 的本机工作目录，运行一次预览以检查连接。预览不会发送通知。确认 `last_success` 有时间记录，且 `poll_error` 为空。

```sh
python3 "$dest/scripts/poll_terminal.py" --profile monitor.json --state-dir monitor-state --once
python3 "$dest/scripts/poll_terminal.py" --state-dir monitor-state --status --preview
```

4. 启用正式投递，等首次轮询成功后再启动任务。预览和正式模式分别从首次成功查询时已有完整记录的末尾开始读取。重启后从各自保存的位置继续。长期运行时，建议使用 [launchd 或 systemd 用户服务](skills/academic-zero-token-polling-notification/references/services.md)托管，下面的命令适合在前台运行。

```sh
python3 "$dest/scripts/poll_terminal.py" --profile monitor.json --state-dir monitor-state --deliver
```

## 远程事件

调度器在事件发生时逐行追加日志。下例依次记录训练完成、评估处理完 8 项中的 7 项后异常返回，以及队列停止。

```jsonl
{"event":"job_terminal","event_id":"run-1/train-1/end","queue_id":"run-1","job_id":"train-1","status":"COMPLETED"}
{"event":"evaluation_returned","event_id":"run-1/eval-1/end","queue_id":"run-1","job_id":"eval-1","returncode":1,"completed":7,"total":8}
{"event":"queue_terminal","event_id":"run-1/end","queue_id":"run-1","status":"STOPPED"}
```

默认每轮查询结束后等待 60 秒，常规结果合并 120 秒后投递。作业失败、评估退出码非零、评估计数不齐和队列退出直接通知负责人。启用进程检查后，只有连续两次成功查询都确认同一队列主进程已消失，且查不到队列终态记录时，才会报告异常退出。

## 收到通知后

1. 运行提醒中的命令，读取最新收件箱。每页最多展示 8 条事件。先核对远端状态和实际产物，再决定如何接续。
2. 处理完本页事件后，将命令中的 `--inbox owner` 替换为 `--ack <receipt>`，使用本页返回的完整回执。若 `read_inbox_again` 为 `true`，在当前回合继续读取第一页。
3. 独立过滤会话可以按序号转交选中的事件，其余记录继续待处理。核实整页均无需转交后，可显式确认略过该页。过滤会话默认超过 15 分钟未确认时，未处理事件会转交负责人。

轮询、合并和通知入队不调用模型。筛选和后续处理产生的模型回合正常计入用量。入队成功后，会话可能仍在等待唤醒。投递结果不确定时，先核对接收情况再补发。本机需保持唤醒才能及时轮询，断线期间请保留尚未读取的远程日志。

## 离线测试

```sh
python3 -B -m unittest discover -s tests -v
```

测试使用合成事件和模拟队列，可在离线环境运行，无需启动 Codex 会话。
