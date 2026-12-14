"""双宿主定时与有界周期唤醒的纯状态存储与时间解析."""

from copy import copy
from datetime import datetime
import json
import math
from pathlib import Path
import re
import time
import uuid

from .identity import Endpoint
from .registry import _unique_object, atomic_json

_UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_TOKEN = re.compile(r"(\d+(?:\.\d+)?|\.\d+)(ms|s|m|h|d)")
_KEYS = {"id", "target", "creator", "body", "every", "count", "until", "fired",
         "createdAt", "nextFireAt", "lastError"}


def iso_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


def parse_duration(text: str) -> float:
    if not isinstance(text, str) or not text:
        raise ValueError("时长必须是非空字符串, 例如 30s, 15m, 2h")
    pos = 0
    total = 0.0
    for match in _TOKEN.finditer(text):
        if match.start() != pos:
            raise ValueError(f"无效时长格式: {text!r}")
        pos = match.end()
        total += float(match.group(1)) * _UNITS[match.group(2)]
    if pos != len(text) or not math.isfinite(total) or total <= 0:
        raise ValueError(f"时长必须带单位且大于 0 (支持 ms/s/m/h/d): {text!r}")
    return total


def parse_timestamp(text: str) -> tuple[str, float]:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("时间必须是非空 ISO 8601 字符串")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"无效 ISO 8601 时间: {text!r}") from exc
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError(f"时间必须包含时区偏移: {text!r}")
    return moment.isoformat(), moment.timestamp()


def format_duration(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    for unit, scale in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if seconds >= scale and math.isclose(seconds % scale, 0, abs_tol=1e-9):
            return f"{int(round(seconds / scale))}{unit}"
    return f"{seconds:g}s"


def alarm_view(item: dict) -> dict:
    return {
        "id": item["id"],
        "target": item["target"],
        "creator": item["creator"],
        "body": item["body"],
        "wild": item["wild"],
        "every": item["every"],
        "everyText": format_duration(item["every"]),
        "count": item["count"],
        "until": item["until"],
        "fired": item["fired"],
        "createdAt": item["createdAt"],
        "nextFireAt": item["nextFireAt"],
        "nextAt": iso_time(item["nextFireAt"]),
        "lastError": item["lastError"],
    }


def _next_future(next_fire: float, every: float, now: float) -> float:
    if next_fire > now:
        return next_fire
    steps = int((now - next_fire) // every) + 1
    return next_fire + steps * every


def build_alarm(*, target: str, creator: str | None, body: str | None = None, wild: bool = False,
                every: str | None = None, count: int | None = None, until: str | None = None,
                delay: str | None = None, at: str | None = None, now: float | None = None) -> dict:
    Endpoint.parse(target)
    if type(wild) is not bool:
        raise ValueError("wild 必须是布尔值")
    if creator is not None:
        Endpoint.parse(creator)
    text = "定时唤醒" if body is None else body
    if not isinstance(text, str) or not text.strip():
        raise ValueError("消息必须是非空字符串")
    current = time.time() if now is None else now

    # 单次唤醒 (--in / --at) 与有界周期唤醒 (--every) 严格互斥, 禁止无界周期循环.
    oneshot = delay is not None or at is not None
    if oneshot:
        if delay is not None and at is not None:
            raise ValueError("--in 与 --at 不能同时指定")
        if any(x is not None for x in (every, count, until)):
            raise ValueError("--in / --at 单次模式不能与 --every, --count, --until 同用")
        if delay is not None:
            next_fire = current + parse_duration(delay)
            until_iso = None
        else:
            until_iso, next_fire = parse_timestamp(at)
            if next_fire <= current:
                raise ValueError("--at 必须是未来时间")
        interval, max_count = None, 1
    else:
        if every is None:
            raise ValueError("请指定周期 --every, 或单次 --in / --at")
        if count is None and until is None:
            raise ValueError("周期唤醒必须指定 --count 或 --until 上界")
        interval = parse_duration(every)
        if count is not None and (type(count) is not int or count <= 0):
            raise ValueError("--count 必须是正整数")
        until_iso = None
        if until is not None:
            until_iso, until_ts = parse_timestamp(until)
            if until_ts <= current:
                raise ValueError("--until 必须是未来时间")
            if current + interval > until_ts:
                raise ValueError("首次触发时间已晚于 --until")
        max_count = count
        next_fire = current + interval

    return {
        "id": uuid.uuid4().hex[:8],
        "target": target,
        "creator": creator,
        "body": text,
        "wild": wild,
        "every": interval,
        "count": max_count,
        "until": until_iso,
        "fired": 0,
        "createdAt": iso_time(current),
        "nextFireAt": next_fire,
        "lastError": None,
    }


class AlarmStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.items: dict[str, dict] = {}
        if self.path.exists():
            data = json.loads(self.path.read_bytes(), object_pairs_hook=_unique_object)
            self._load(data)

    def _load(self, data):
        if (not isinstance(data, dict) or set(data) != {"version", "alarms"}
                or type(data["version"]) is not int or data["version"] != 1
                or not isinstance(data["alarms"], list)):
            raise ValueError("alarms.json 格式或版本错误")
        for raw in data["alarms"]:
            if not isinstance(raw, dict) or set(raw) - {"wild"} != _KEYS:
                raise ValueError("alarms.json 条目字段错误")
            # 旧版 v1 条目均为普通闹钟.
            raw = {"wild": False, **raw}
            if type(raw["wild"]) is not bool:
                raise ValueError("alarm wild 必须是布尔值")
            ident = raw["id"]
            if not isinstance(ident, str) or not re.fullmatch(r"[0-9a-f]{8,32}", ident) or ident in self.items:
                raise ValueError(f"无效或重复的 alarm id: {ident!r}")
            Endpoint.parse(raw["target"])
            if raw["creator"] is not None:
                Endpoint.parse(raw["creator"])
            if not isinstance(raw["body"], str) or not raw["body"].strip():
                raise ValueError("alarm body 无效")
            every, count, until, fired = raw["every"], raw["count"], raw["until"], raw["fired"]
            if every is not None and (type(every) not in (int, float) or not math.isfinite(every) or every <= 0):
                raise ValueError("alarm every 无效")
            if count is not None and (type(count) is not int or count <= 0):
                raise ValueError("alarm count 无效")
            if until is not None:
                parse_timestamp(until)
            if every is None and count != 1:
                raise ValueError("单次 alarm 的 count 必须为 1")
            if every is not None and count is None and until is None:
                raise ValueError("周期 alarm 缺少上界")
            if type(fired) is not int or fired < 0 or (count is not None and fired >= count):
                raise ValueError("alarm fired 无效")
            parse_timestamp(raw["createdAt"])
            nxt = raw["nextFireAt"]
            if type(nxt) not in (int, float) or not math.isfinite(nxt):
                raise ValueError("alarm nextFireAt 无效")
            if raw["lastError"] is not None and not isinstance(raw["lastError"], str):
                raise ValueError("alarm lastError 无效")
            self.items[ident] = {**raw, "every": None if every is None else float(every), "nextFireAt": float(nxt)}

    def draft(self):
        other = copy(self)
        other.items = {k: v.copy() for k, v in self.items.items()}
        return other

    def dump(self):
        return {"version": 1, "alarms": list(self.items.values())}

    def save(self):
        atomic_json(self.path, self.dump())

    def add(self, item: dict) -> dict:
        while item["id"] in self.items:
            item = {**item, "id": uuid.uuid4().hex[:8]}
        self.items[item["id"]] = item.copy()
        return alarm_view(item)

    def list_views(self, target: str | None = None) -> list[dict]:
        rows = [v for v in self.items.values() if target is None or v["target"] == target]
        rows.sort(key=lambda r: (r["nextFireAt"], r["id"]))
        return [alarm_view(r) for r in rows]

    def cancel_ids(self, ids: list[str]) -> list[dict]:
        if not ids:
            raise ValueError("请指定要取消的 alarm ID 或 --all")
        missing = [i for i in ids if i not in self.items]
        if missing:
            raise ValueError(f"闹钟不存在: {', '.join(missing)}")
        return [alarm_view(self.items.pop(i)) for i in dict.fromkeys(ids)]

    def cancel_target(self, target: str | None) -> list[dict]:
        keys = [k for k, v in self.items.items() if target is None or v["target"] == target]
        return [alarm_view(self.items.pop(k)) for k in keys]

    def purge_endpoints(self, endpoints) -> list[dict]:
        targets = set(endpoints)
        keys = [k for k, v in self.items.items() if v["target"] in targets]
        return [alarm_view(self.items.pop(k)) for k in keys]

    def recover_after_restart(self, now: float) -> bool:
        # 遵循 Persistent=no: 重启后跳过停机期间错过的历史触发, 不补发积压唤醒.
        changed = False
        for ident, item in list(self.items.items()):
            until_ts = parse_timestamp(item["until"])[1] if item["until"] is not None else None
            if until_ts is not None and now > until_ts:
                del self.items[ident]
                changed = True
                continue
            if item["nextFireAt"] < now:
                if item["every"] is None:
                    del self.items[ident]
                    changed = True
                else:
                    nxt = _next_future(item["nextFireAt"], item["every"], now)
                    if until_ts is not None and nxt > until_ts:
                        del self.items[ident]
                    else:
                        item["nextFireAt"] = nxt
                    changed = True
        return changed

    def complete_delivery(self, ident: str, *, accepted: bool, now: float, error: str | None = None) -> None:
        item = self.items.get(ident)
        if item is None:
            return
        if item["every"] is None:
            del self.items[ident]
            return
        fired = item["fired"] + (1 if accepted else 0)
        if item["count"] is not None and fired >= item["count"]:
            del self.items[ident]
            return
        nxt = _next_future(item["nextFireAt"], item["every"], now)
        until_ts = parse_timestamp(item["until"])[1] if item["until"] is not None else None
        if until_ts is not None and nxt > until_ts:
            del self.items[ident]
            return
        item["fired"] = fired
        item["nextFireAt"] = nxt
        item["lastError"] = None if accepted else error
