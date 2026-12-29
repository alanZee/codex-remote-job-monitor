# 接入与维护

## 日志协议

本机需 macOS 或 Linux、Python 3.9+、OpenSSH 客户端和支持 `queue --resume` 的 Codex CLI。远端需 Python 3.9+。检查队列进程时，远端需 Linux 或 WSL，SSH 命令和队列必须在同一 PID 命名空间。

使用项目专用的追加式 JSONL 事件文件，单条记录最多 8 KiB，以换行结束。启动前建立文件。每次队列执行使用唯一的 `queue_id`，每次作业尝试和评估窗口使用独立的 `job_id`。每个终态必须有项目内唯一的 `event_id`，重复写入或跨日志复制同一事件时沿用同一 ID。任务和队列 ID 使用简短的 ASCII 标识。脚本只转发已知结构化字段。下列是示例数据：

```jsonl
{"event_id":"run-42/job-a/end","event":"job_terminal","queue_id":"run-42","job_id":"job-a","status":"COMPLETED"}
{"event_id":"run-42/eval-a/return","event":"evaluation_returned","queue_id":"run-42","job_id":"eval-a","returncode":0,"completed":8,"total":8}
{"event_id":"run-42/queue/end","event":"queue_terminal","queue_id":"run-42","status":"COMPLETED"}
```

- `job_terminal` 和 `queue_terminal` 的状态分别匹配配置白名单。队列终态必须携带 `queue_id`。训练失败、暂停或取消是否要投递，由项目白名单决定。
- `evaluation_returned` 要求整数退出码，零和非零都记录。`completed` 和 `total` 是可选的执行计数，产物是否有效仍需查验。
- 首次启动从历史最后一条完整记录之后开始，未写完的尾行等待换行。重启沿用同一状态目录续读。发现文件被替换或缩短时从当前文件开头读，同一事件 ID 仍去重。需要轮转时，先确认旧文件已被读到末尾，因为脚本只读配置列出的文件。

### 可选的无记录退出检测

将 `owner_file` 设为相对项目根目录的 JSON 文件。队列启动时确定唯一 `queue_id`，保存 `pid`、进程启动时间 `start_ticks`（Linux `/proc/<pid>/stat` 第 22 字段）和 `status`。状态变更时原子替换文件。正常退出时将账本写成队列终态并追加同一 `queue_id` 的事件。`process_arg` 是 `/proc/<pid>/cmdline` 中实际存在的**一个完整参数**，可用队列脚本路径。例如：

```json
{"queue_id":"run-42","pid":8341,"start_ticks":5273014,"status":"RUNNING"}
```

同一实例连续两次成功查询均确认消失，且账本和已读的新事件均无该队列终态时，发送一次异常通知。两个查询之间发生 SSH 失败、进程身份无法确认或轮询重启时重新计数。两个字段均置为 `null` 时只使用日志事件。

## 部署

把脚本复制到远程项目内 `remote_script` 指定的位置，本机也保留同一版本。使用已有 SSH 认证和主机校验。每个项目用独立的本地配置和状态目录，配置包括已授权接收通知的会话 UUID。先在本机核对 `codex queue --help`。如果希望空闲会话被自动唤醒，确认本机有能恢复该会话的 Codex 接收端。使用 Codex CLI 的本地后台服务时，可先用 `codex app-server daemon version` 查看，只有需要时才按本机 CLI 支持的方式启动服务。


配置中的 `success_statuses` 应只包含已确认属于正常完成的作业终态。按[分流与回执规则](inbox.md)配置可选过滤会话。日志路径相对于远程项目根目录。将本机项目配置和状态目录放在相应会话有读写权限的位置，避免写入共享 skill 目录。

在本机执行一次无投递检查，检查 `preview.json` 对应的查询结果，确认 SSH、日志和可选进程账本均可用。

```sh
python3 poll_terminal.py --profile monitor.json --state-dir monitor-state --once
python3 poll_terminal.py --state-dir monitor-state --status --preview
```

再按[托管说明](services.md)加载常驻实例。默认每轮结束后等待 60 秒。预览和正式实例分别使用 `preview.json` 和 `relay.json`。首次正式查询建立自己的起点，建议在试验启动前完成。已运行的任务需另外核对接入前的终态。每个实例在 SSH 恢复后从已保存的游标续读。

## 启用原消息恢复

本机执行轮询的 Python 需能导入 `websockets`（已测 15.0.1）。如需隔离安装，在本机技能根目录运行以下命令。已有兼容依赖时无需重复安装。

```sh
python3 -m pip install --target scripts/.deps 'websockets==15.0.1'
codex app-server daemon version
```

只连接本机已有的默认服务套接字。可用 `owner_timeout_seconds` 设置负责人超时时间（正整数秒）。[投递与恢复](inbox.md)说明各状态含义。按[远端接续](continuation.md)单独配置已授权作业的依赖。本机休眠期间仍可能延迟收信。

更新安装目录不会改变正在运行的进程或其他目录的脚本副本。先核实托管命令和实际导入路径。标准实例保留原状态目录并按原托管方法重新加载。自行调用 `deliver_ready` 后就退出的旧适配器需要改为持续轮询直至回执，使用同一状态锁，避免在收件箱读取后覆盖回执。不要直接覆盖不兼容的适配器或在另一目录重复启动。
