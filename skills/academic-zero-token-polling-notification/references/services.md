# 用户级后台托管

在本机使用 [service_config.py](../scripts/service_config.py) 生成配置。下面的命令假定当前目录含两个 Python 文件和项目配置，实际可改用其绝对路径。运行前完成[无投递检查](setup.md)，核对收件会话、已有进程与状态目录。配置生成器只打印配置。实际加载后会按该项目配置投递。

同一监控实例只选一种启动方式。升级时，先用原管理方式停止本机旧监控，再以同一配置和状态目录接续。勿结束远程训练。保留 `relay.json` 以续读日志。新版本沿用旧游标和投递记录。旧版已经入队的提醒需按真实情况核对。

## macOS

使用用户级 LaunchAgent。下例中 `example-training` 替换成配置的 `project`，同一用户下每个服务使用唯一名称。已有同名文件时先核对归属，避免覆盖其他项目。

```sh
label=local.academic.poll.example-training
agent="$HOME/Library/LaunchAgents/$label.plist"
domain="gui/$(id -u)"
mkdir -p "$HOME/Library/LaunchAgents"
python3 service_config.py --profile monitor.json --state-dir monitor-state > "$agent"
plutil -lint "$agent"
launchctl bootstrap "$domain" "$agent"
launchctl print "$domain/$label"
```

登录后启动，`KeepAlive` 在进程退出后重新拉起。停止当前实例用 `launchctl bootout "$domain/$label"`，取消以后登录时自动启动还需将该项目的 plist 移出 LaunchAgents。用户注销或本机休眠期间无法实时轮询。

## Linux

使用可用的 systemd 用户管理器。以用户服务运行，默认随用户管理器启动。注销后是否继续运行取决于该主机的用户会话设置。

```sh
unit=local.academic.poll.example-training.service
mkdir -p "$HOME/.config/systemd/user"
python3 service_config.py --profile monitor.json --state-dir monitor-state > "$HOME/.config/systemd/user/$unit"
systemctl --user daemon-reload
systemctl --user enable --now "$unit"
systemctl --user status "$unit"
```

停止及取消自动启动用 `systemctl --user disable --now "$unit"`。查看近期错误用 `journalctl --user -u "$unit" -n 20`。

## 临时任务

在支持 POSIX 文件锁的系统上，用 `python3 service_config.py --profile monitor.json --state-dir monitor-state --backend nohup` 打印启动命令。核对后执行。该模式依赖进程本身持续运行。

所有模式都使用同一个常驻循环和文件锁。服务进程需能访问项目目录、SSH 认证和 Codex 接收端。检查 `--status` 中的 `last_success` 是否持续更新，避免把服务已加载误判为轮询正常。更换脚本路径、解释器、CLI 或配置路径后重新生成相应服务配置。
