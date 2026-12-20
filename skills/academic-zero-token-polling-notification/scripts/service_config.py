#!/usr/bin/env python3
"""按本机平台生成用户级服务配置。仅生成，不加载或停止服务。"""
import argparse
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import sys

from poll_terminal import checked_thread, load_profile


def unit_quote(value, command=False):
    text = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if command:
        text = text.replace("$", "$$")
    return '"' + text + '"'


def render(backend, label, command, search_path, directory):
    if backend == "launchd":
        return plistlib.dumps({
            "Label": label,
            "ProgramArguments": command,
            "EnvironmentVariables": {"PATH": search_path},
            "RunAtLoad": True,
            "KeepAlive": True,
            "ThrottleInterval": 30,
            "StandardErrorPath": str(directory / "monitor.log"),
        }).decode()
    if backend == "systemd":
        start = " ".join(unit_quote(arg, command=True) for arg in command)
        return f"""[Unit]
Description=Research terminal notifications ({label})

[Service]
Type=simple
Environment={unit_quote("PATH=" + search_path)}
ExecStart={start}
Restart=always
RestartSec=30s

[Install]
WantedBy=default.target
"""
    return f'nohup {shlex.join(command)} > {shlex.quote(str(directory / "monitor.log"))} 2>&1 < /dev/null &\n'


def main():
    default = {"darwin": "launchd", "linux": "systemd"}.get(sys.platform, "nohup")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--backend", choices=["launchd", "systemd", "nohup"], default=default)
    args = parser.parse_args()
    profile = load_profile(args.profile)
    checked_thread(profile["thread"])
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", profile["project"]):
        parser.error("服务名中的项目标识仅允许字母、数字、点、下划线及连字符。")
    directory = args.state_dir.resolve(strict=True)
    if not directory.is_dir():
        parser.error("请先运行 --once 检查状态目录。")
    label = "local.academic.poll." + profile["project"]
    command = [sys.executable, str(Path(__file__).resolve().with_name("poll_terminal.py")),
               "--profile", str(args.profile.resolve()), "--state-dir", str(directory), "--deliver"]
    search_dirs = []
    for program in ("ssh", "codex"):
        found = shutil.which(program)
        if not found:
            parser.error(f"找不到 {program}")
        search_dirs.append(str(Path(found).absolute().parent))
    search_path = os.pathsep.join(dict.fromkeys(search_dirs + os.defpath.split(os.pathsep)))
    if any("\n" in text or "\r" in text for text in [*command, search_path]):
        parser.error("服务路径不能包含换行符。")
    print(render(args.backend, label, command, search_path, directory), end="")


if __name__ == "__main__":
    main()
