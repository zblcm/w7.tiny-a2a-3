"""a2a 命令行入口."""

import argparse
from functools import partial
import json
import sys
import time

from .client import A2AError, Client
from .identity import HARNESSES
from .meter import format_pct, quota_windows


def _spawn_options(parser, twin=False):
    parser.add_argument("--harness", choices=HARNESSES, required=not twin)
    parser.add_argument("-m", "--message", dest="prompt", help="首条消息, - 表示 stdin")
    for option in ("model", "effort", "name", "cwd"):
        parser.add_argument("--" + option)
    if twin:
        parser.add_argument("--replace", action="store_true")
    else:
        parser.add_argument("--twin", dest="as_twin", action="store_true")
        parser.add_argument("--replace-twin", action="store_true")


def _parser():
    # 各级子命令共享全局参数, 未传入的选项不覆盖上一级已解析的值.
    common = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
    common.add_argument("--socket")
    common.add_argument("--as", dest="caller", metavar="ENDPOINT")
    common.add_argument("--json", action="store_true")
    make_parser = partial(argparse.ArgumentParser, parents=[common])
    parser = make_parser(prog="a2a", description="本机多宿主 Agent 协作")
    commands = parser.add_subparsers(dest="command", required=True, parser_class=make_parser)
    who = commands.add_parser("whoami", help="查看身份")
    who.add_argument("--local", action="store_true")
    who.add_argument("--endpoint", action="store_true")

    name = commands.add_parser("name", help="查询或设置名字")
    name.add_argument("--raw", action="store_true")
    names = name.add_subparsers(dest="action", parser_class=make_parser)
    get = names.add_parser("get")
    get.add_argument("target", nargs="?", default="self")
    get.add_argument("--raw", action="store_true", default=argparse.SUPPRESS)
    put = names.add_parser("set")
    put.add_argument("handle")
    put.add_argument("target", nargs="?")
    put.add_argument("--force", action="store_true")
    names.add_parser("rm").add_argument("target", nargs="?")

    twin = commands.add_parser("twin", help="查看或管理结对")
    twin.add_argument("--endpoint", action="store_true")
    twins = twin.add_subparsers(dest="action", parser_class=make_parser)
    _spawn_options(twins.add_parser("spawn"), twin=True)
    bind = twins.add_parser("bind")
    bind.add_argument("target")
    bind.add_argument("--replace", action="store_true")
    twins.add_parser("unbind")
    twins.add_parser("archive").add_argument("--force", action="store_true")

    group = commands.add_parser("group", help="管理群组").add_subparsers(dest="action", parser_class=make_parser)
    group.add_parser("ls")
    put = group.add_parser("set")
    put.add_argument("group_id")
    put.add_argument("members", nargs="+")
    group.add_parser("rm").add_argument("group_id")

    _spawn_options(commands.add_parser("spawn", help="创建顶层会话"))
    send = commands.add_parser("send", help="投递消息, 缺省唤醒自身")
    send.add_argument("-t", "--to", action="extend", nargs="+")
    send.add_argument("--cc", action="extend", nargs="+")
    send.add_argument("-m", "--message", required=True)
    commands.add_parser("resolve", help="将选择器解析为物理端点").add_argument("selector")
    commands.add_parser("status", help="查看实时状态").add_argument("targets", nargs="*")
    commands.add_parser("models", help="查看模型和配对表").add_argument("--harness", choices=HARNESSES)
    meter = commands.add_parser("meter", help="查看双宿主额度与本机资源")
    meter.add_argument("--refresh", action="store_true", help="立即刷新两端额度")
    archive = commands.add_parser("archive", help="归档会话, 默认包含伙伴")
    archive.add_argument("targets", nargs="+")
    archive.add_argument("--force", action="store_true")
    archive.add_argument("--alone", action="store_true")
    commands.add_parser("gc", help="清理失效关系")

    alarm = commands.add_parser("alarm", help="定时与有界周期唤醒")
    alarm.add_argument("--all", dest="all_alarms", action="store_true")
    alarm.add_argument("-t", "--to", dest="target")
    alarms = alarm.add_subparsers(dest="action", parser_class=make_parser)
    ls = alarms.add_parser("ls", help="查看活跃闹钟")
    ls.add_argument("--all", dest="all_alarms", action="store_true", default=argparse.SUPPRESS)
    ls.add_argument("-t", "--to", dest="target", default=argparse.SUPPRESS)
    put = alarms.add_parser("set", help="设置单次 (--in/--at) 或有界周期 (--every) 唤醒")
    put.add_argument("-t", "--to", dest="target", default=argparse.SUPPRESS)
    put.add_argument("--every", help="周期间隔, 如 30m, 2h")
    put.add_argument("--wild", action="store_true", help="唤醒时附上目标宿主额度和 wild mode 行动建议")
    put.add_argument("--count", type=int, help="最大成功触发次数")
    put.add_argument("--until", help="带时区的 ISO 8601 截止时间")
    put.add_argument("--in", dest="delay", help="单次延时, 如 15m, 10s")
    put.add_argument("--at", help="单次触发的带时区 ISO 8601 时间")
    put.add_argument("-m", "--message", help="唤醒正文, - 表示 stdin")
    cancel = alarms.add_parser("cancel", help="按 ID 或 --all 取消闹钟")
    cancel.add_argument("ids", nargs="*")
    cancel.add_argument("--all", dest="all_alarms", action="store_true", default=argparse.SUPPRESS)
    cancel.add_argument("-t", "--to", dest="target", default=argparse.SUPPRESS)

    commands.add_parser("agy-sync", help="刷新 AGY 凭证").add_argument("--interval", type=float)
    return parser


def _message(value):
    return sys.stdin.read() if value == "-" else value


def _execute(c, a):
    match a.command:
        case "whoami":
            info = c.whoami(local_only=a.local or a.endpoint)
            return info["endpoint"] if a.endpoint else info
        case "name":
            if a.action == "set":
                return c.set_name(a.handle, a.target, force=a.force)
            if a.action == "rm":
                return c.remove_name(a.target)
            return c.get_name(a.target) if a.action == "get" else c.my_name()
        case "group":
            if a.action == "set":
                return c.set_group(a.group_id, a.members)
            if a.action == "rm":
                return c.remove_group(a.group_id)
            return c.groups()
        case "twin" if a.action != "spawn":
            if a.action == "bind":
                return c.bind_twin(a.target, replace=a.replace)
            if a.action == "unbind":
                return c.unbind_twin()
            if a.action == "archive":
                return c.archive_twin(force=a.force)
            return c.twin_endpoint() if a.endpoint else c.my_twin()
        case "spawn" | "twin":
            options = dict(harness=a.harness, prompt=_message(a.prompt), model=a.model,
                           effort=a.effort, cwd=a.cwd, name=a.name)
            if a.command == "twin":
                return c.spawn_twin(**options, replace=a.replace)
            return c.spawn(**options, as_twin=a.as_twin, replace_twin=a.replace_twin)
        case "send":
            return c.send(_message(a.message), to=a.to, cc=a.cc)
        case "resolve":
            return c.resolve(a.selector)
        case "archive":
            return c.archive(*a.targets, force=a.force, alone=a.alone)
        case "status":
            return c.status(*a.targets)
        case "models":
            return c.models(harness=a.harness)
        case "meter":
            return c.meter(refresh=a.refresh)
        case "gc":
            return c.gc()
        case "alarm":
            if a.action == "set":
                body = None if a.message is None else _message(a.message)
                return c.set_alarm(every=a.every, count=a.count, until=a.until,
                                   delay=a.delay, at=a.at, message=body, to=a.target, wild=a.wild)
            if a.action == "cancel":
                return c.cancel_alarm(*a.ids, to=a.target, all=a.all_alarms)
            return c.alarms(to=a.target, all=a.all_alarms)
        case "agy-sync":
            if a.interval is None:
                return c.sync_agy_credentials()
            if a.interval <= 0:
                raise ValueError("--interval 必须大于 0")
            while True:
                c.sync_agy_credentials()
                time.sleep(a.interval)


def _print_status(result):
    names = {ep: name for name, ep in result["names"].items()}
    if not result["sessions"]:
        print("无")
        return
    for ep, row in result["sessions"].items():
        fields = [ep, names.get(ep), row["status"], row.get("model"), row.get("effort")]
        summary = row.get("reason") or row.get("replyError") or row.get("lastReply") or row.get("title")
        if summary:
            line = " ".join(summary.split())
            fields.append(line if len(line) <= 80 else line[:77] + "...")
        print("  ".join(field for field in fields if field))
    for a, b in result["twins"]:
        print("twin", a, "<->", b)
    for group, members in result["groups"].items():
        print("@" + group, *members)


def _print_meter(result):
    resources = result["resources"]
    cpu, mem = resources["cpu"], resources["memory"]
    print(f"CPU  {cpu['cores']} 核  load", *cpu["loadAvg"])
    print(f"RAM  可用 {mem['availableBytes']/2**30:.1f} / {mem['totalBytes']/2**30:.1f} GiB")
    for disk in resources["disks"]:
        print(f"Disk {disk['path']}  可用 {disk['freeBytes']/2**30:.1f} / {disk['totalBytes']/2**30:.1f} GiB")
    for gpu in resources["gpus"]:
        print(f"GPU {gpu['index']}  {gpu['name']}  {gpu['usedMiB']} / {gpu['totalMiB']} MiB"
              f"  利用率 {gpu['utilizationPct']}%")
    if not resources["gpus"]:
        print("GPU ", resources.get("gpuError", "未检测到 NVIDIA GPU"))
    for h, quota in result["quotas"].items():
        if not quota["available"]:
            print(h, quota["reason"])
            continue
        for _, label, window in quota_windows(quota):
            if window is None:
                print(h, label, "额度未知")
                continue
            safe = f"{window['safety']['safePct']:.2f}%" if window["safety"] else "未知"
            pct = format_pct(window["remainingPct"])
            print(f"{h} {label}  剩余 {pct}  重置 {window['resetAt'] or '未知'}  安全线 {safe}")
    print(result["advice"])


def _print_alarms(rows):
    if not rows:
        print("无")
        return
    for row in rows:
        mode = f"every={row['everyText']}" if row["everyText"] else "once"
        fired = f"{row['fired']}/{row['count']}" if row["count"] is not None else str(row["fired"])
        fields = [row["id"], row["target"], mode, f"fired={fired}", f"next={row['nextAt']}"]
        if row.get("wild"):
            fields.append("wild")
        if row["everyText"] and row["until"]:
            fields.append(f"until={row['until']}")
        line = " ".join(row["body"].split())
        fields.append(line if len(line) <= 60 else line[:57] + "...")
        if row["lastError"]:
            fields.append(f"error={row['lastError']}")
        print("  ".join(fields))


def _print(result, batch):
    if result is None or (isinstance(result, dict) and all(v is None for v in result.values())):
        print("无")
    elif isinstance(result, str):
        print(result)
    elif isinstance(result, list):
        print(*result, sep="\n")
    elif batch:
        for endpoint, row in result["receipts"].items():
            print(endpoint, row["status"], *(row[k] for k in ("route", "turnId", "reason") if k in row))
        for warning in result.get("warnings", []):
            print(warning)
        if "registryError" in result:
            print(result["registryError"], file=sys.stderr)
    else:
        for key, value in result.items():
            if value is not None:
                text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                print(key, text)


def main(argv=None):
    parser = _parser()
    a = parser.parse_args(argv, namespace=argparse.Namespace(socket=None, caller=None, json=False))
    raw = getattr(a, "raw", False) or getattr(a, "endpoint", False)
    if raw and (a.json or getattr(a, "action", None) not in (None, "get")):
        parser.error("裸值输出仅支持查询, 且不能与 --json 同用")
    try:
        result = _execute(Client(a.socket, a.caller), a)
    except (A2AError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if raw and result is None:
        return 1
    # group 的键名由用户指定, 不能用 status 或 receipts 等字段推断响应类型.
    batch = a.command in ("archive", "send") or (a.command == "twin" and a.action == "archive")
    spawn = a.command == "spawn" or (a.command == "twin" and a.action == "spawn")
    if a.json:
        print(json.dumps(result, ensure_ascii=False))
    elif a.command == "status":
        _print_status(result)
    elif a.command == "meter":
        _print_meter(result)
    elif a.command == "alarm" and a.action in (None, "ls"):
        _print_alarms(result)
    else:
        _print(result, batch)
    if spawn:
        if "delivery" in result and result["delivery"]["status"] != "accepted":
            print("会话已创建, 请先核查首条投递, 不要重复 spawn", file=sys.stderr)
            return 1
        return int(result["status"] != "accepted")
    if batch:
        return int("registryError" in result or any(r["status"] != "accepted" for r in result["receipts"].values()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
