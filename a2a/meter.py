"""双宿主额度快照, 按当前时间计算的额度建议及本机资源采集."""

import asyncio
import csv
import math
import os
from pathlib import Path
import re
import shutil
import time

from .alarm import iso_time
from .identity import HARNESSES

NORMAL_LOW_WEEKLY_PCT = 5.0
WILD_EXIT_WEEKLY_PCT = 10.0
WILD_DAILY_RESERVE_PCT = {"agy": 5.0, "codex": 10.0}
WILD_HOURLY_5H_RESERVE_PCT = {"agy": 10.0, "codex": 10.0}
WINDOWS = {"weekly": "周", "fiveHour": "5h"}
MAX_STALE_SECONDS = 3600.0


def checked_number(value, maximum):
    if type(value) not in (int, float) or not 0 <= value <= maximum or not math.isfinite(value):
        raise ValueError("额度数值无效")
    return float(value)


def make_window(remaining_pct, resets_at):
    # 保留原始精度用于阈值判定, 只在展示时舍入.
    reset = None if resets_at is None else checked_number(resets_at, math.inf)
    return {"remainingPct": checked_number(remaining_pct, 100), "resetsAt": reset,
            "resetAt": iso_time(reset) if reset is not None else None}


def make_quota(harness, *, weekly=None, fiveHour=None, fetched_at=None, reason=None):
    if weekly is None and fiveHour is None and not reason:
        reason = "未找到周或 5h 额度窗口"
    fetched = time.time() if fetched_at is None else fetched_at
    return {"harness": harness, "available": reason is None, "weekly": weekly, "fiveHour": fiveHour,
            "fetchedAt": fetched, "lastAttemptAt": fetched, "reason": reason, "stale": False, "refreshError": None}


def expired_windows(quota, now):
    # 即使刷新仍在进行或失败冷却尚未结束, 旧窗口也不能跨过重置点或缓存上限.
    too_old = not 0 <= now - quota["fetchedAt"] < MAX_STALE_SECONDS
    return [kind for kind in WINDOWS if (window := quota[kind])
            and (too_old or (window["resetsAt"] is not None and window["resetsAt"] <= now))]


def window_safety(harness, kind, window, now):
    if window is None or window["resetsAt"] is None:
        return None
    if kind == "weekly":
        seconds_per_pct = 86400 / WILD_DAILY_RESERVE_PCT[harness]
    elif kind == "fiveHour":
        seconds_per_pct = 3600 / WILD_HOURLY_5H_RESERVE_PCT[harness]
    else:
        raise ValueError(f"未知窗口: {kind}")
    delta = max(0.0, window["resetsAt"] - now)
    safe = min(100.0, delta / seconds_per_pct)
    below = window["remainingPct"] < safe
    # 直接在秒域求交点, 避免百分比相减后放大舍入误差, 把整分钟多算一分钟.
    wait = delta - window["remainingPct"] * seconds_per_pct
    return {"safePct": round(safe, 2), "belowSafety": below,
            "waitMinutes": math.ceil(max(0.0, wait) / 60) if below else 0, "remainingSec": round(delta, 1)}


def quota_view(quota, now):
    view = {**quota, "ageSec": round(max(0.0, now - quota["fetchedAt"]), 1)}
    for kind in WINDOWS:
        if window := quota[kind]:
            view[kind] = {**window, "safety": window_safety(quota["harness"], kind, window, now)}
    return view


def stale_note(quota, age):
    elapsed = f"{int(age)}s" if age < 60 else f"{int(age // 60)}m"
    return f"(缓存 {elapsed} 前, 刷新失败: {quota['refreshError']})"


def quota_windows(quota):
    # 允许套餐仅提供周窗口. 缺周窗口或已有窗口缺重置时间仍需明确提示.
    for kind, label in WINDOWS.items():
        window = quota[kind]
        if kind == "fiveHour" and quota["available"] and window is None:
            continue
        yield kind, label, window


def format_pct(value):
    # 接近红线时避免舍入到红线本身, 以免出现 "5.00% 低于 5%".
    for limit in (NORMAL_LOW_WEEKLY_PCT, WILD_EXIT_WEEKLY_PCT):
        if value < limit and round(value, 2) == limit:
            return f"<{limit:g}%"
    return f"{value:.2f}%"


def low_warnings(quotas, harnesses, now=None):
    now = time.time() if now is None else now
    warnings = []
    for h in dict.fromkeys(harnesses):
        if h is None:
            continue
        weekly = quotas[h]["weekly"]
        if (quotas[h]["available"] and weekly and weekly["remainingPct"] < NORMAL_LOW_WEEKLY_PCT
                and "weekly" not in expired_windows(quotas[h], now)):
            reset = weekly["resetAt"] or "未知"
            pct = format_pct(weekly["remainingPct"])
            warnings.append(f"{h} 周额度剩余 {pct} (低于 5%, 重置时间 {reset}).")
    return warnings


def _safety_fact(label, remaining, safety):
    safe = safety["safePct"]
    if not safety["belowSafety"]:
        # 安全线向上舍入时, 避免出现 "剩余 <10%, 达到安全线 10.00%".
        if remaining < safe:
            return f"{label}额度剩余 {format_pct(remaining)}, 达到安全线 (约 {safe:.2f}%)"
        relation = "高于" if round(remaining, 2) > safe else "达到"
        return f"{label}额度剩余 {format_pct(remaining)}, {relation}安全线 {safe:.2f}%"
    # 安全线本身也可能向下舍入, 此时不能把舍入值当作剩余额度的严格上界.
    if remaining >= safe:
        return f"{label}额度剩余约 {remaining:.2f}%, 略低于安全线 (约 {safe:.2f}%)"
    pct = f"<{safe:.2f}%" if round(remaining, 2) == safe else format_pct(remaining)
    return f"{label}额度剩余 {pct}, 低于安全线 {safe:.2f}%"


def _wild_advice(quota, now):
    if not quota["available"]:
        return f"无法读取额度 ({quota['reason']}), 本轮请控制重任务规模."
    unknown, low = [], []
    wait = 0
    for kind, label, window in quota_windows(quota):
        safety = window_safety(quota["harness"], kind, window, now)
        if safety is None:
            unknown.append(label + ("额度" if window is None else "重置时间"))
        elif safety["belowSafety"]:
            low.append(_safety_fact(label, window["remainingPct"], safety))
            wait = max(wait, safety["waitMinutes"])

    suffix = f" {', '.join(unknown)}未知." if unknown else ""
    weekly = quota["weekly"]
    if weekly and weekly["remainingPct"] < WILD_EXIT_WEEKLY_PCT:
        pct = format_pct(weekly["remainingPct"])
        return (f"周额度仅剩 {pct} (低于 10%). 立即收束工作, 用 a2a alarm ls 查看,"
                " 仅用 a2a alarm cancel <ID...> 取消仍活跃的 wild 闹钟, 退出 wild mode, 等待用户唤醒." + suffix)
    if low:
        return (", ".join(low) + f". 本轮只做轻量检查, 额度不变时预计等待 {wait} 分钟后回到安全线." + suffix)
    if unknown:
        return "已知窗口未触发收束或等待条件." + suffix
    return "当前额度达到连续安全线, 可自由推进探索."


def evaluate_quota_advice(*, wild, quotas, source_harness=None, target_harness=None, query=False, now=None):
    if not wild and not query:
        return "\n".join(low_warnings(quotas, (source_harness, target_harness), now)) or None
    current = time.time() if now is None else now
    if target_harness is not None:
        prefix = "如果你当前处于 wild mode, " if query else "行动建议: "
        return prefix + _wild_advice(quotas[target_harness], current)
    if wild:
        raise ValueError("wild 闹钟必须指定目标宿主")
    return "\n".join(f"如果 {h} 会话处于 wild mode, {_wild_advice(quotas[h], current)}" for h in HARNESSES)


def _wild_quota_line(role, quota, now):
    harness = quota["harness"]
    title = f"{role} ({harness})"
    if not quota["available"]:
        return f"{title}  无法读取额度 ({quota['reason']})"
    parts = [title]
    if quota["stale"]:
        parts.append(stale_note(quota, now - quota["fetchedAt"]))
    for kind, label, window in quota_windows(quota):
        if window is None:
            parts.append(f"{label}额度未知")
            continue
        remaining = window["remainingPct"]
        safety = window_safety(harness, kind, window, now)
        if kind == "weekly" and remaining < WILD_EXIT_WEEKLY_PCT:
            fact = f"{label}额度剩余 {format_pct(remaining)}, 低于 {WILD_EXIT_WEEKLY_PCT:g}% 周额度红线"
        elif safety is not None:
            fact = _safety_fact(label, remaining, safety)
        else:
            fact = f"{label}额度剩余 {format_pct(remaining)}"
        reset = window["resetsAt"]
        countdown = "重置时间未知" if reset is None else f"约 {math.ceil(max(0, reset - now) / 60)} 分钟后重置"
        parts.append(f"{fact} ({countdown})")
    return "  ".join(parts)


def format_wild_quota_block(quotas, own, now):
    lines = [_wild_quota_line("自身", quotas[own], now)]
    lines.extend(_wild_quota_line("拍档", quota, now) for h, quota in quotas.items() if h != own)
    lines.append(evaluate_quota_advice(wild=True, quotas=quotas, target_harness=own, now=now))
    return "\n".join(lines)


def append_quota_note(body, note):
    return body + "\n\n[a2a:quota]\n" + note if note else body


def diagnostic(message, detail):
    """仅附带末行短诊断, 含凭证、结构化载荷或疑似密钥时只保留错误类别."""
    line = detail.rstrip().splitlines()[-1] if detail.strip() else ""
    line = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line)
    line = "".join(c for c in line if c.isprintable()).split("?", 1)[0].strip()
    # 冗长地址整体隐去, 保留 Post "...": EOF 等有用的故障描述.
    line = re.sub(r"""https?://[^\s"']{22,}""", "<URL>", line)
    if not line or re.search(
        r"(?i)token|secret|password|passwd|credential|private|authorization|bearer|cookie|api[_ -]?key|"
        r"\bkey\s*[:=]|\bsk-|\bbasic\s+|"
        r"密钥|密码|令牌|[{}@]|[a-z0-9_/+=.-]{24,}", line
    ):
        return message
    return f"{message}: {line[:120]}"


class CommandFailed(OSError):
    """只读命令非零退出, 错误消息已脱敏."""


async def _stderr_tail(stream):
    # 持续排空管道, 内存中只保留末尾 4 KiB. 丢弃被截断的半行, 避免漏掉敏感字段名.
    tail = b""
    truncated = False
    while chunk := await stream.read(16384):
        tail += chunk
        if len(tail) > 4096:
            tail = tail[-4096:]
            truncated = True
    if truncated:
        tail = tail.partition(b"\n")[2]
    return tail.decode(errors="replace")


async def command_output(*args, timeout, env=None, label=None):
    """额度与显卡只读命令共用超时和取消清理."""
    async with asyncio.timeout(timeout):
        process = await asyncio.create_subprocess_exec(
            *args, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        # 超时取消时仍要排空管道, 否则满缓冲区会让退出后的 wait() 一直挂起.
        io = asyncio.gather(process.stdout.read(), _stderr_tail(process.stderr), process.wait())
        try:
            out, err, code = await asyncio.shield(io)
        finally:
            if process.returncode is None:
                process.kill()
            if not io.done():
                await io
        if code:
            raise CommandFailed(diagnostic(f"{label or Path(args[0]).name} 退出码 {code}", err))
        return out


def _host_resources(cwd):
    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, _, value = line.partition(":")
        if key in ("MemTotal", "MemAvailable"):
            mem[key] = int(value.split()[0]) * 1024
    total, available = mem["MemTotal"], mem["MemAvailable"]
    disks, devices = [], set()
    for path in (Path("/"), Path.home(), Path("/mnt/data"), cwd):
        if path is None or not path.is_dir():
            continue
        device = path.stat().st_dev
        if device in devices:
            continue
        devices.add(device)
        usage = shutil.disk_usage(path)
        disks.append({"path": str(path), "totalBytes": usage.total, "freeBytes": usage.free,
                      "usedPct": round(100 * usage.used / usage.total, 2) if usage.total else None})
    return {"cpu": {"cores": os.cpu_count() or 1, "loadAvg": [round(x, 2) for x in os.getloadavg()]},
            "memory": {"totalBytes": total, "availableBytes": available,
                       "usedPct": round(100 * (1 - available / total), 2)}, "disks": disks}


async def _gpus():
    exe = shutil.which("nvidia-smi")
    if not exe:
        return {"gpus": []}
    try:
        out = await command_output(exe, "--query-gpu=index,name,memory.used,memory.total,utilization.gpu",
                                   "--format=csv,noheader,nounits", timeout=2)
        rows = csv.reader(out.decode().splitlines(), skipinitialspace=True)
        return {"gpus": [{"index": int(index), "name": name, "usedMiB": int(used),
                          "totalMiB": int(total), "utilizationPct": int(util)}
                         for index, name, used, total, util in rows]}
    except (OSError, ValueError, csv.Error) as exc:
        return {"gpus": [], "gpuError": f"nvidia-smi 查询失败: {exc!r}"}


async def collect_host_resources(cwd=None):
    host, gpu = await asyncio.gather(asyncio.to_thread(_host_resources, cwd), _gpus())
    return {**host, **gpu}
