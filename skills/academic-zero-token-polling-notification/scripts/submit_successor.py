#!/usr/bin/env python3
"""在远端项目根目录预排一个已批准的 Slurm 后继作业，默认只预览。"""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from uuid import uuid4


def executable(name):
    path = Path(name).resolve(strict=True)
    if not path.is_relative_to(Path.cwd()) or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("guard 和 run 必须是项目目录内获准执行的文件。")
    return str(path)


def store(path, data):
    temp = path.with_suffix(".tmp")
    with temp.open("w") as out:
        json.dump(data, out)
        out.flush()
        os.fsync(out.fileno())
    temp.replace(path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def uncertain(name):
    # 回执可能在提交后丢失。候选 ID 仅供核对，查不到也不再次提交。
    ids = set()
    for query in (["squeue", "-h", "-o", "%i"], ["sacct", "-nX", "-o", "JobIDRaw"]):
        try:
            result = subprocess.run([*query, "--name", name], capture_output=True,
                                    text=True, timeout=10, check=True)
            ids.update(n for n in result.stdout.split() if n.isdigit())
        except (OSError, subprocess.SubprocessError):
            continue
    raise ValueError(f"提交状态不确定，禁止重投。核对作业名 {name}，候选 ID {sorted(ids)}。")


def plan(args):
    if not re.fullmatch(r"[1-9][0-9]*", args.after) or args.minutes < 1 or args.gpus < 0:
        raise ValueError("前置作业 ID 和分钟数必须为正整数，GPU 数不得为负。")
    if args.partition and not re.fullmatch(r"[A-Za-z0-9_.-]+", args.partition):
        raise ValueError("只能指定一个分区。")
    guard, run = executable(args.guard), executable(args.run)
    if guard == run:
        raise ValueError("检查程序必须与执行入口分开。")
    options = ["sbatch", "--parsable", "--no-requeue", "--nodes=1", "--ntasks=1",
               f"--dependency=afterok:{args.after}", "--kill-on-invalid-dep=yes",
               f"--time={args.minutes}"]
    if args.gpus:
        options.append(f"--gpus={args.gpus}")
    if args.partition:
        options.append(f"--partition={args.partition}")
    # 两次检查使用相同的前置作业、时限、GPU 数和固定入口。检查失败时明确非零退出。
    inputs = [args.after, str(args.minutes), str(args.gpus), run]
    check = [guard, "submit", *inputs]
    batch = ("#!/bin/sh\nset -eu\n" + shlex.join([guard, "start", *inputs])
             + "\nexec " + shlex.quote(run) + "\n")
    return {"command": options, "check": check, "batch": batch}


def submit(args, spec):
    directory = Path(".monitor-successors")
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / f"after-{args.after}.json"
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.exists():
            previous = json.loads(path.read_text())
            if previous["plan"] != spec:
                raise ValueError("此前置作业已有不同的接续计划，禁止改参重复提交。")
            if previous.get("job_id"):
                return previous
            uncertain(previous["name"])
        # 项目提供的检查程序必须核验预算、权限和重复作业。这里不从日志构造命令。
        subprocess.run(spec["check"], check=True, timeout=30, stdout=sys.stderr)
        name = f"next-{args.after}-{uuid4().hex[:12]}"
        record = {"plan": spec, "name": name, "state": "submission_unconfirmed"}
        store(path, record)
        env = {k: v for k, v in os.environ.items() if not k.startswith("SBATCH_")}
        result = subprocess.run([*spec["command"], "--job-name=" + name], env=env,
                                text=True, input=spec["batch"], stdout=subprocess.PIPE, timeout=45)
        job_id = result.stdout.strip().split(";", 1)[0]
        if result.returncode or not re.fullmatch(r"[1-9][0-9]*", job_id):
            uncertain(name)
        record.update(state="submitted", job_id=job_id)
        store(path, record)
        return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--after", required=True, help="单个 Slurm 前置作业 ID")
    parser.add_argument("--minutes", type=int, required=True, help="授权墙钟上限（分钟）")
    parser.add_argument("--gpus", type=int, required=True, help="授权 GPU 数，CPU 作业填 0")
    parser.add_argument("--partition", help="获准的 Slurm 分区")
    parser.add_argument("--guard", required=True, help="项目的提交及启动检查入口")
    parser.add_argument("--run", required=True, help="固定的前台执行入口")
    parser.add_argument("--submit", action="store_true", help="实际提交已授权后继，默认只预览")
    args = parser.parse_args()
    try:
        spec = plan(args)
        print(json.dumps(submit(args, spec) if args.submit else spec, indent=2))
    except (OSError, KeyError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
