#!/usr/bin/env python3
"""Poll structured experiment events over SSH and relay terminal events locally."""

import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time
from uuid import UUID

TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}")
MAX_RECORD = 8192
COMMAND_TIMEOUT = 45
ATTEMPT_INCOMPLETE = "check_delivery"


def token(value):
    return isinstance(value, str) and TOKEN.fullmatch(value) is not None


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def checked_thread(value):
    if not isinstance(value, str) or UUID(value).int == 0 or str(UUID(value)) != value:
        raise ValueError("Set thread to the authorized session's UUID.")
    return value


def load_profile(path):
    profile = json.loads(path.read_text())
    if not token(profile["project"]):
        raise ValueError("Project must be a short identifier.")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@-]*", profile["ssh_host"]):
        raise ValueError("Use an SSH config alias or user@host.")
    if not profile["remote_root"].startswith("/"):
        raise ValueError("Set an absolute remote_root.")
    if not profile["logs"] or not all(isinstance(log, str) for log in profile["logs"]):
        raise ValueError("Configure at least one existing JSONL log.")
    for name in ("job_terminal_statuses", "queue_terminal_statuses"):
        statuses = profile[name]
        if not isinstance(statuses, list) or not all(token(status) for status in statuses):
            raise ValueError(f"{name} must be a list of explicit status names.")
    interval = profile.get("poll_seconds", 60)
    if type(interval) is not int or interval <= 0:
        raise ValueError("poll_seconds must be a positive integer.")
    if bool(profile.get("owner_file")) != bool(profile.get("process_arg")):
        raise ValueError("Set owner_file and process_arg together.")
    success = profile.get("success_statuses", ["COMPLETED"])
    if not isinstance(success, list) or not all(token(item) for item in success):
        raise ValueError("success_statuses must be an explicit list.")
    for setting, minimum in (("batch_seconds", 0), ("filter_timeout_seconds", 1),
                             ("owner_timeout_seconds", 1)):
        if setting in profile and (type(profile[setting]) is not int or profile[setting] < minimum):
            raise ValueError(f"Invalid {setting}.")
    if profile.get("filter_thread"):
        if checked_thread(profile["filter_thread"]) == profile["thread"]:
            raise ValueError("The filter and owner must be different sessions.")
    return profile


def within_root(root, name):
    path = (root / name).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"Path is outside remote_root: {name}")
    return path


def terminal_record(row, source):
    if not isinstance(row, dict) or not token(row.get("event_id")):
        return None
    event = row.get("event")
    status = row.get("status")
    result = {"event_id": row["event_id"], "event": event}
    if event == "job_terminal" and token(status) and status in source["job_terminal_statuses"]:
        result["status"] = status
    elif event == "queue_terminal" and token(status) and status in source["queue_terminal_statuses"]:
        if not token(row.get("queue_id")):
            return None
        result["status"] = status
    elif event == "evaluation_returned" and type(row.get("returncode")) is int:
        result["returncode"] = row["returncode"]
        if type(row.get("completed")) is int and type(row.get("total")) is int:
            if 0 <= row["completed"] <= row["total"]:
                result.update(completed=row["completed"], total=row["total"])
    else:
        return None
    for field in ("queue_id", "job_id"):
        if token(row.get(field)):
            result[field] = row[field]
    return result


def read_events(path, cursor, source):
    with path.open("rb") as log:
        stat = os.fstat(log.fileno())
        file_id = [stat.st_dev, stat.st_ino]
        size = stat.st_size
        if cursor is None:
            # Begin after the last complete record, retaining an in-flight tail.
            log.seek(max(0, size - MAX_RECORD))
            tail = log.read(size - log.tell())
            offset = size - len(tail) + tail.rfind(b"\n") + 1
            return {"file": file_id, "offset": offset}, [], 0
        if cursor["file"] != file_id or cursor["offset"] > size:
            offset = 0
        else:
            offset = cursor["offset"]
        log.seek(offset)
        events = []
        ignored = 0
        while log.tell() < size:
            raw = log.readline(size - log.tell())
            if not raw.endswith(b"\n"):
                break
            offset = log.tell()
            if len(raw) > MAX_RECORD:
                ignored += 1
                continue
            try:
                row = json.loads(raw)
            except (ValueError, UnicodeError):
                ignored += 1
                continue
            if record := terminal_record(row, source):
                events.append(record)
        return {"file": file_id, "offset": offset}, events, ignored


def read_owner(root, source):
    if not source.get("owner_file"):
        return None
    ledger = json.loads(within_root(root, source["owner_file"]).read_text())
    queue_id, pid, start_ticks, status = (
        ledger["queue_id"], ledger["pid"], ledger["start_ticks"], ledger["status"]
    )
    if (not token(queue_id) or not token(status) or type(pid) is not int or pid <= 0
            or type(start_ticks) is not int or start_ticks <= 0):
        raise ValueError("Invalid queue owner ledger.")
    owner = {"queue_id": queue_id, "pid": pid, "start_ticks": start_ticks,
             "terminal": status in source["queue_terminal_statuses"], "presence": "unknown"}
    process = Path("/proc") / str(pid)
    if not Path("/proc/self/stat").is_file():
        raise OSError("Owner checks require Linux /proc in the scheduler's PID namespace.")
    try:
        info = (process / "stat").read_text().rsplit(") ", 1)[1].split()
        if info[0] == "Z" or int(info[19]) != start_ticks:
            owner["presence"] = "absent"
        else:
            args = (process / "cmdline").read_bytes().split(b"\0")
            if os.fsencode(source["process_arg"]) in args:
                owner["presence"] = "present"
    except (FileNotFoundError, ProcessLookupError):
        owner["presence"] = "absent"
    except PermissionError:
        pass
    return owner


def snapshot(source, cursors):
    root = Path(source["remote_root"]).resolve(strict=True)
    owner = read_owner(root, source)
    result = {"cursors": {}, "events": [], "ignored_records": 0, "owner": owner}
    for name in source["logs"]:
        cursor, events, ignored = read_events(within_root(root, name), cursors.get(name), source)
        result["cursors"][name] = cursor
        result["events"].extend(events)
        result["ignored_records"] += ignored
    return result


def fetch_snapshot(profile, cursors):
    remote_script = str(Path(profile["remote_root"]) / profile["remote_script"])
    command = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
               profile["ssh_host"], shlex.join(["python3", remote_script, "--snapshot"])]
    source_keys = ("remote_root", "logs", "job_terminal_statuses", "queue_terminal_statuses",
                   "owner_file", "process_arg")
    source = {key: profile.get(key) for key in source_keys}
    result = subprocess.run(command, input=json.dumps([source, cursors]), text=True,
                            capture_output=True, timeout=COMMAND_TIMEOUT)
    if result.returncode:
        raise RuntimeError(result.stderr.strip()[-300:] or f"SSH exit {result.returncode}")
    return json.loads(result.stdout)


def apply_snapshot(state, result):
    state["cursors"] = result["cursors"]
    state["last_success"] = now()
    state["poll_error"] = None
    state["ignored_records"] += result["ignored_records"]
    state["owner"] = owner = result["owner"]
    events = state["events"]
    for row in result["events"]:
        events.setdefault("log:" + row["event_id"], {"event": row, "delivery": "ready"})
    if owner and owner["presence"] == "absent" and not owner["terminal"]:
        queue_id = owner["queue_id"]
        logged = any(entry["event"]["event"] == "queue_terminal"
                     and entry["event"]["queue_id"] == queue_id for entry in events.values())
        if not logged:
            identity = [queue_id, owner["pid"], owner["start_ticks"]]
            if state["previous_absence"] == identity:
                row = {"event": "owner_exit_without_terminal_record", "queue_id": queue_id,
                       "pid": owner["pid"]}
                events.setdefault("owner:" + queue_id, {"event": row, "delivery": "ready"})
            state["previous_absence"] = identity
            return
    state["previous_absence"] = None


def save(path, state):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def urgent(row, profile):
    if row["event"] == "job_terminal":
        return row["status"] not in profile.get("success_statuses", ["COMPLETED"])
    if row["event"] == "evaluation_returned":
        return row["returncode"] != 0 or row.get("completed") != row.get("total")
    return True


def assign(state, entry, lane):
    state["sequence"] = state.get("sequence", 0) + 1
    entry.pop("read_at", None)
    entry.pop("read_ticket", None)
    entry.update(lane=lane, seq=state["sequence"], added=time.time())


def route(state, profile):
    wakes = state.setdefault("wakes", {})
    late = wakes.get("filter")
    fallback = late and time.time() - late["since"] >= profile.get("filter_timeout_seconds", 900)
    # apply_snapshot 已按事件 ID 去重。相同结果和整队结束均不能代替单项回执。
    for entry in state["events"].values():
        if entry["delivery"] != "ready":
            continue
        critical = urgent(entry["event"], profile)
        if entry.get("lane") == "filter" and fallback:
            assign(state, entry, "owner")
            entry["escalated"] = True
        if "lane" not in entry:
            lane = "filter" if profile.get("filter_thread") and not critical and not fallback else "owner"
            assign(state, entry, lane)
            entry["critical"] = critical


def pending(state, lane):
    return [e for e in state["events"].values() if e["delivery"] == "ready" and e.get("lane") == lane]


def inbox(state, lane, page):
    items = pending(state, lane)
    items.sort(key=lambda e: (not e["critical"], e["seq"]))
    wake = state.get("wakes", {}).get(lane)
    end = max((entry["seq"] for entry in items), default=0)
    start = (page - 1) * 8
    visible = items[start:start+8]
    receipt = None
    if wake and (visible or (not items and page == 1)):
        numbers = ",".join(str(e["seq"]) for e in visible) or "empty"
        receipt = f"{lane}:{wake['ticket']}:{end}:{numbers}"
        if any(e.get("read_ticket") != wake["ticket"] for e in visible) or "read_at" not in wake:
            wake.update(stage="read", read_at=now(), progress=time.time())
            wake.pop("recovery", None)
        if not visible:
            wake["empty_read"] = True
        for entry in visible:
            if entry.get("read_ticket") != wake["ticket"]:
                entry.update(read_ticket=wake["ticket"], read_at=wake["read_at"])
    totals = Counter(e["event"].get("status") or e["event"]["event"] for e in items)
    return {"count": len(items), "by_status": dict(totals.most_common(8)),
            "receipt": receipt, "page": page, "pages": (len(items) + 7) // 8,
            "items": [dict(seq=e["seq"], **e["event"]) for e in visible]}


def acknowledge(state, receipt, forward):
    lane, ticket, high, numbers = receipt.split(":")
    wake = state.get("wakes", {}).get(lane)
    if not wake or str(wake["ticket"]) != ticket:
        raise ValueError("已失效的回执，请重读收件箱。")
    end = int(high)
    visible = set() if numbers == "empty" else {int(n) for n in numbers.split(",")}
    items = [e for e in pending(state, lane) if e["seq"] in visible]
    if (len(visible) > 8 or len(items) != len(visible) or max(visible, default=0) > end
            or (not visible and end != 0) or end > state.get("sequence", 0)):
        raise ValueError("回执已过期或编号无效，请重新查询。")
    if (wake.get("stage") != "read" or (not visible and not wake.get("empty_read"))
            or any(e.get("read_ticket") != wake["ticket"] for e in items)):
        raise ValueError("请先用 --inbox 读取待接手的这一页。")
    if lane == "owner" and forward is not None:
        raise ValueError("负责人只需确认，无须转发。")
    if lane == "filter" and forward is None:
        raise ValueError("请明确 --forward all、none 或选定的序号。")
    selected = set()
    if forward == "all":
        selected = visible
    elif forward not in (None, "none"):
        selected = {int(n) for n in forward.split(",")}
        if not selected.issubset(visible):
            raise ValueError("所选序号不属于本页。")
    accepted = now()
    for entry in items:
        if entry["seq"] in selected:
            assign(state, entry, "owner")
            entry["forwarded"] = True
        elif lane == "owner":
            entry.update(delivery="handled", accepted_at=accepted)
        elif forward == "none":
            entry["delivery"] = "filtered"
    # 已有分页待办时复用本次唤醒。读后才新增的事件由下一轮单独提醒。
    remaining = pending(state, lane)
    more = any(e["seq"] <= end for e in remaining)
    state.setdefault("last_ack", {})[lane] = {
        "ticket": wake["ticket"], "queued_at": wake.get("queued_at"),
        "read_at": wake["read_at"], "at": accepted, "count": len(visible),
        "stage": "accepted" if lane == "owner" else "reviewed"}
    if not more:
        del state["wakes"][lane]
    else:
        wake["progress"] = time.time()
        wake.pop("recovery", None)
    return {"acknowledged": receipt, "pending": len(remaining), "read_inbox_again": more}


def resume_head(rpc, thread, message_id):
    """只恢复原队首。服务端仍以原消息 ID 执行，不能改为无 ID 启动。"""
    def at_head():
        rows = rpc("thread/queue/list", {"threadId": thread, "limit": 1})["data"]
        return bool(rows) and rows[0]["id"] == message_id

    if not at_head():
        return "not_at_head"
    info = rpc("thread/read", {"threadId": thread, "includeTurns": False})["thread"]
    if info["id"] != thread:
        return "wrong_thread"
    if info["status"]["type"] == "notLoaded":
        info = rpc("thread/resume", {"threadId": thread, "excludeTurns": True})["thread"]
    if info["id"] != thread or info["status"]["type"] != "idle":
        return "busy"
    if not at_head():
        return "not_at_head"
    rpc("thread/queue/start", {"threadId": thread, "queuedSubmissionId": message_id})
    return "start_requested"


def recover_message(thread, message_id):
    """连接本机已有服务。没有兼容接口时保留原提醒，不另起模型或补发。"""
    # 可选依赖只装在本机技能目录，不改动已有 Python 环境。
    deps = str(Path(__file__).resolve().parent / ".deps")
    if Path(deps).is_dir() and deps not in sys.path:
        sys.path.insert(0, deps)
    try:
        from websockets.sync.client import unix_connect
        from websockets.exceptions import WebSocketException
    except ImportError:
        return "missing_websockets"
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    sock = home / "app-server-control/app-server-control.sock"
    try:
        with unix_connect(str(sock), open_timeout=3, close_timeout=1, proxy=None) as ws:
            deadline = time.monotonic() + 8
            serial = 0

            def rpc(method, params):
                nonlocal serial
                serial += 1
                ws.send(json.dumps(dict(id=serial, method=method, params=params)))
                while time.monotonic() < deadline:
                    response = json.loads(ws.recv(timeout=max(0, deadline - time.monotonic())))
                    if response.get("id") == serial and "method" not in response:
                        if "error" in response:
                            raise RuntimeError("Codex RPC rejected")
                        return response["result"]
                raise TimeoutError

            rpc("initialize", {"clientInfo": {"name": "remote_job_monitor", "version": "1"},
                               "capabilities": {"experimentalApi": True}})
            ws.send('{"method":"initialized"}')
            return resume_head(rpc, thread, message_id)
    except (WebSocketException, OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        return "check_service"


def recover_owner(path, state, profile):
    wake = state["wakes"]["owner"]
    timeout = profile.get("owner_timeout_seconds", 900)
    current = time.time()
    if current - wake.get("progress", wake["since"]) < timeout:
        return
    if wake.get("stage") == "read":
        reason = "ack_overdue"
    elif not wake.get("message_id"):
        reason = "check_delivery"
    elif current < wake.get("next_check", 0):
        return
    elif wake.get("recovery") in ("start_requested", "start_unconfirmed"):
        reason = "start_unconfirmed"
    elif wake.get("attempts", 0) >= 3:
        reason = "check_owner"
    else:
        # 先登记，进程在 RPC 后中断时也不立即重复操作。
        wake["attempts"] = wake.get("attempts", 0) + 1
        wake["next_check"] = current + timeout * (2 ** (wake["attempts"] - 1))
        save(path, state)
        reason = recover_message(profile["thread"], wake["message_id"])
    if wake.get("recovery") != reason:
        print(f"Owner ticket {wake['ticket']}: {reason}. Check --status.", file=sys.stderr, flush=True)
    wake["recovery"] = reason


def deliver_ready(path, state, profile, codex):
    route(state, profile)
    for lane in ("owner", "filter"):
        items = pending(state, lane)
        if not items:
            continue
        if lane in state["wakes"]:
            if lane == "owner" and codex is not None:
                recover_owner(path, state, profile)
            continue
        if codex is None:
            for page in range(1, (len(items) + 7) // 8 + 1):
                print(json.dumps(inbox(state, lane, page), ensure_ascii=False), flush=True)
            for entry in items:
                entry["delivery"] = "previewed"
            continue
        immediate = any(e["critical"] or e.get("forwarded") or e.get("escalated") for e in items)
        if not immediate and time.time() - min(e["added"] for e in items) < profile.get("batch_seconds", 120):
            continue
        state["next_ticket"] = state.get("next_ticket", 0) + 1
        ticket = state["next_ticket"]
        target = profile["thread"] if lane == "owner" else profile["filter_thread"]
        command = shlex.join([sys.executable, str(Path(__file__).resolve()), "--state-dir",
                             str(path.parent.resolve()), "--inbox", lane])
        action = ("先核对远端是否已自动接续，勿重复提交。确认接手本页后用 --ack 回执。"
                  if lane == "owner" else
                  "仅筛选仍需负责人处理的序号，用 --ack 回执 --forward 序号列表或 none。禁止操作试验。")
        message = (f"[{profile['project']} 终态摘要] 请运行 {command} 。"
                   f"{action} 将 --inbox {lane} 替换为 --ack 和返回的 receipt。回执只覆盖本页。read_inbox_again 为 true 时继续读第一页，空批次有回执也需确认。")
        wake = {"ticket": ticket, "since": time.time(), "stage": "unconfirmed",
                "delivery": ATTEMPT_INCOMPLETE}
        state["wakes"][lane] = wake
        save(path, state)
        try:
            result = subprocess.run([codex, "queue", "--thread", target, "--resume", "--message", message],
                                    capture_output=True, text=True, timeout=COMMAND_TIMEOUT)
            output = (result.stdout + "\n" + result.stderr).strip()
            if result.returncode == 0:
                wake.update(stage="queued", queued_at=now())
                match = re.search(r"Queued message ([0-9a-f-]{36}) for thread " + re.escape(target) + r"\.", output)
                if match:
                    wake["message_id"] = match[1]
                wake["delivery"] = ("queued_with_warning" if "warn" in output.lower()
                                    else "queued_resume_unconfirmed")
            wake.update(returncode=result.returncode, cli_output=output[-500:])
        except (OSError, subprocess.TimeoutExpired) as error:
            wake["cli_error"] = str(error)
    save(path, state)


@contextmanager
def state_lock(path):
    with path.with_suffix(".control.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def control(args, path):
    if args.page < 1:
        raise ValueError("页码从 1 开始。")
    with state_lock(path):
        state = json.loads(path.read_text())
        if args.inbox:
            result = inbox(state, args.inbox, args.page)
            if result["receipt"]:
                save(path, state)
        elif args.ack:
            result = acknowledge(state, args.ack, args.forward)
            save(path, state)
        elif args.retry:
            lane, ticket = args.retry.split(":")
            if lane not in ("filter", "owner") or lane not in state.get("wakes", {}):
                raise ValueError("该角色没有待核实的提醒。")
            if state["wakes"][lane].get("stage") == "read":
                raise ValueError("摘要已读取，请核对原收件箱并接手，不再重复投递。")
            if str(state["wakes"][lane]["ticket"]) != ticket:
                raise ValueError("投递编号已失效，请重新核实状态。")
            del state["wakes"][lane]
            save(path, state)
            result = {"retry_next_poll": lane}
        else:
            result = {key: state.get(key) for key in (
                "pid", "last_attempt", "last_success", "poll_error", "ignored_records", "owner", "wakes", "last_ack")}
            result["pending"] = {lane: len(pending(state, lane)) for lane in ("owner", "filter")}
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def local_main(args):
    if args.inbox or args.ack or args.retry or args.status:
        return control(args, args.state_dir / ("preview.json" if args.preview else "relay.json"))
    profile = load_profile(args.profile)
    codex = None
    if args.deliver:
        checked_thread(profile["thread"])
        codex = shutil.which("codex")
        if not codex:
            raise ValueError("codex executable was not found on PATH.")
    directory = args.state_dir
    name = "relay" if args.deliver else "preview"
    path = directory / (name + ".json")
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    binding = {key: value for key, value in profile.items()
               if key not in ("poll_seconds", "batch_seconds", "filter_timeout_seconds",
                              "success_statuses", "filter_thread", "owner_timeout_seconds")}
    with (directory / (name + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with state_lock(path):
            if path.exists():
                state = json.loads(path.read_text())
                if state["profile"] != binding:
                    raise ValueError("The project or source changed. Check the profile and state directory.")
                if (state.get("filter_thread") != profile.get("filter_thread")
                        and ("filter" in state.get("wakes", {}) or pending(state, "filter"))):
                    raise ValueError("请先核对旧过滤会话待办并完成交接。")
            else:
                state = {"profile": binding, "cursors": {}, "events": {}, "ignored_records": 0,
                         "last_success": None, "poll_error": None}
            state.update(pid=os.getpid(), previous_absence=None, filter_thread=profile.get("filter_thread"))
            save(path, state)
        while True:
            attempt = now()
            try:
                result = fetch_snapshot(profile, state["cursors"])
                error_text = None
            except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
                error_text = str(error) or type(error).__name__
            with state_lock(path):
                # SSH 等待期间可能已有回执，写入前重新读取最新收件箱。
                state = json.loads(path.read_text())
                state["last_attempt"] = attempt
                if error_text:
                    state.update(poll_error=error_text, previous_absence=None)
                else:
                    apply_snapshot(state, result)
                deliver_ready(path, state, profile, codex)
            if args.once:
                if state["poll_error"]:
                    print(state["poll_error"], file=sys.stderr)
                    return 1
                print(f"Snapshot read at {state['last_success']}; state: {path}")
                return 0
            time.sleep(profile.get("poll_seconds", 60))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, help="Local project profile in JSON")
    parser.add_argument("--state-dir", type=Path, help="Private local checkpoint directory")
    parser.add_argument("--snapshot", action="store_true", help="Remote read-only endpoint")
    parser.add_argument("--once", action="store_true", help="Read one snapshot and exit")
    parser.add_argument("--deliver", action="store_true", help="Opt in to actual Codex delivery")
    controls = parser.add_mutually_exclusive_group()
    controls.add_argument("--status", action="store_true", help="查看轮询和投递摘要")
    controls.add_argument("--inbox", choices=["owner", "filter"], help="读取最新待处理摘要")
    controls.add_argument("--ack", help="按收件箱返回的版本确认")
    controls.add_argument("--retry", help="已核实未入队后，按角色:投递编号允许补发一次")
    parser.add_argument("--page", type=int, default=1)
    parser.add_argument("--forward", help="过滤会话转交 all、none 或逗号分隔的序号")
    parser.add_argument("--preview", action="store_true", help="查看预览实例状态")
    args = parser.parse_args()
    if args.snapshot:
        source, cursors = json.load(sys.stdin)
        print(json.dumps(snapshot(source, cursors)))
        return 0
    if not args.state_dir or (not args.profile and not (args.inbox or args.status or args.ack or args.retry)):
        parser.error("需要 --state-dir，启动监控时还需要 --profile。")
    if args.forward is not None and not args.ack:
        parser.error("--forward 需与 --ack 一起使用。")
    try:
        return local_main(args)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    sys.exit(main())
