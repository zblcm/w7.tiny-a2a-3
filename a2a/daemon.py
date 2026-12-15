"""单用户 Unix HTTP 服务. 结构写入串行化, 投递只占用各自的目标会话."""

import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager, nullcontext
from dataclasses import asdict
import fcntl
import inspect
import math
import os
from pathlib import Path
import signal
import socket
import time
from urllib.parse import unquote
from weakref import WeakValueDictionary

from aiohttp import web

from .agy import FIXED_MODELS, AgyAdapter
from .alarm import AlarmStore, build_alarm, iso_time
from .codex import CodexAdapter
from .config import PairingConfig, default_config_path
from .identity import HARNESSES, Endpoint, default_socket_path, default_state_dir, format_envelope
from .meter import (WINDOWS, append_quota_note, collect_host_resources, evaluate_quota_advice, expired_windows,
                    format_wild_quota_block, low_warnings, make_quota, quota_view)
from .registry import Registry, require_caller

_DEAD = ("archived", "missing")
_LIVE = ("idle", "notLoaded", "active")
FAILURE_RETRY_SECONDS = 60.0


def _top_level(endpoint, row):
    if row["status"] not in _LIVE:
        raise ValueError(f"{endpoint} 不可结对: {row['status']} {row.get('reason', '')}")
    if row["isSubagent"]:
        raise ValueError(f"{endpoint} 是宿主内置 sub-agent, 请用 a2a spawn 创建顶层会话")


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} 必须是非空字符串")


class Service:
    def __init__(self, registry, adapters, config_path, alarms=None, *, clock=time.time, quota_ttl=180.0):
        self.registry = registry
        self.adapters = adapters
        self.config_path = config_path
        self.alarms = alarms if alarms is not None else AlarmStore(registry.path.with_name("alarms.json"))
        self.clock = clock
        if not math.isfinite(quota_ttl) or quota_ttl <= 0:
            raise ValueError("额度缓存 TTL 必须是有限正数")
        self.quota_ttl = quota_ttl
        self.quota_cache = {}
        self.quota_tasks = {}
        self.alarm_wake = asyncio.Event()
        self.write_lock = asyncio.Lock()
        self.endpoint_locks = WeakValueDictionary()

    def lock(self, endpoint):
        return self.endpoint_locks.setdefault(endpoint, asyncio.Lock())

    def commit(self, draft):
        draft.save()
        self.registry = draft

    def commit_alarms(self, draft):
        draft.save()
        self.alarms = draft
        self.alarm_wake.set()

    def host(self, endpoint):
        ep = Endpoint.parse(endpoint)
        return self.adapters[ep.harness], ep.thread_id

    async def probe(self, endpoint, **options):
        adapter, tid = self.host(endpoint)
        return await adapter.probe(tid, **options)

    async def probes(self, endpoints, **options):
        rows = await asyncio.gather(*(self.probe(e, **options) for e in endpoints))
        return dict(zip(endpoints, rows, strict=True))

    async def whoami(self, caller):
        reg = self.registry
        return {"endpoint": caller, "name": reg.name_of(caller), "twin": reg.twins.get(caller)}

    async def twin(self, caller, inspect=True, full=False):
        reg = self.registry
        endpoint = reg.twins.get(require_caller(caller))
        if not endpoint:
            return None
        item = {"endpoint": endpoint, "name": reg.name_of(endpoint)}
        if inspect:
            item.update(await self.probe(endpoint, detail=True, full=full))
        return item

    async def get_name(self, caller, target="self"):
        reg = self.registry
        return reg.name_of(reg.one(target, caller))

    async def groups(self, caller):
        return self.registry.groups

    async def resolve(self, caller, selector):
        return self.registry.resolve(selector, caller)

    async def status(self, caller, targets):
        reg = self.registry
        endpoints = reg.expand(targets, caller) if targets else reg.endpoints()
        return {**reg.dump(), "sessions": await self.probes(endpoints, detail=True)}

    async def models(self, caller, harness=None):
        if harness is not None and harness not in HARNESSES:
            raise ValueError(f"未知宿主: {harness}")
        config = PairingConfig.load(self.config_path)
        hosts = [harness] if harness else HARNESSES
        models = await asyncio.gather(*(self.adapters[h].list_models() for h in hosts))
        return {"pairing": asdict(config), "harnesses": dict(zip(hosts, models, strict=True))}

    async def sync(self, caller, address, csrfToken, agentapiExe=None):
        return self.adapters["agy"].configure(address, csrfToken, agentapiExe)

    @staticmethod
    def _prune_quota(quota, now):
        expired = expired_windows(quota, now)
        if not expired:
            return quota
        valid = {**quota, **dict.fromkeys(expired)}
        if any(valid[k] for k in WINDOWS):
            return valid
        return make_quota(quota["harness"], fetched_at=now, reason="额度窗口已过期")

    async def _refresh_quota(self, harness):
        try:
            result = await self.adapters[harness].quota()
            now = self.clock()
            # 宿主可能仍返回上个周期的桶. 新旧快照都按本次查询完成时间检查重置点.
            result = self._prune_quota({**result, "fetchedAt": now, "lastAttemptAt": now}, now)
            if not result["available"] and (previous := self.quota_cache.get(harness)):
                previous = self._prune_quota(previous, now)
                if previous["available"]:
                    # 失败只更新尝试时间, 连续失败不能延长上一次成功快照的寿命.
                    result = {**previous, "stale": True, "refreshError": result["reason"], "lastAttemptAt": now}
            self.quota_cache[harness] = result
        finally:
            del self.quota_tasks[harness]
            self.alarm_wake.set()

    def _quota_task(self, harness):
        if harness not in self.quota_tasks:
            self.quota_tasks[harness] = asyncio.create_task(self._refresh_quota(harness))
        return self.quota_tasks[harness]

    def _cached_quota(self, harness, now):
        quota = self.quota_cache.get(harness)
        if quota is None or expired_windows(quota, now):
            return None
        if not quota["available"] or quota["stale"]:
            cooldown = min(FAILURE_RETRY_SECONDS, self.quota_ttl)
            return quota if 0 <= now - quota["lastAttemptAt"] < cooldown else None
        return quota if 0 <= now - quota["fetchedAt"] < self.quota_ttl else None

    async def quotas_for(self, harnesses, *, refresh=False, blocking=True):
        # send 允许读 TTL 过期快照并后台更新. 跨窗口重置的旧值不能触发低额度提醒.
        harnesses = tuple(dict.fromkeys(harnesses))
        pending = []
        now = self.clock()
        for h in harnesses:
            if refresh or self._cached_quota(h, now) is None:
                task = self._quota_task(h)
                if blocking or h not in self.quota_cache:
                    pending.append(asyncio.shield(task))
        if pending:
            await asyncio.gather(*pending)
        return self._quota_snapshot(harnesses, self.clock())

    def _quota_snapshot(self, harnesses, now):
        # 等待另一宿主或本机资源时也可能恰好跨过重置点.
        snapshot = {h: self.quota_cache[h] for h in harnesses}
        for h, quota in snapshot.items():
            if expired_windows(quota, now):
                self._quota_task(h)
                snapshot[h] = self._prune_quota(quota, now)
        return snapshot

    async def close_quotas(self):
        tasks = list(self.quota_tasks.values())
        for task in tasks:
            task.cancel()
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        self.quota_tasks.clear()
        for outcome in outcomes:
            if isinstance(outcome, Exception):
                raise outcome

    async def meter(self, caller, refresh=False, cwd=None):
        _, resources = await asyncio.gather(
            self.quotas_for(HARNESSES, refresh=refresh), collect_host_resources(cwd))
        now = self.clock()
        quotas = self._quota_snapshot(HARNESSES, now)
        target = Endpoint.parse(caller).harness if caller else None
        return {"quotas": {h: quota_view(quotas[h], now) for h in HARNESSES}, "resources": resources,
                "advice": evaluate_quota_advice(wild=False, query=True, quotas=quotas,
                                                target_harness=target, now=now)}

    async def edit(self, change):
        async with self.write_lock:
            draft = self.registry.draft()
            result = change(draft)
            self.commit(draft)
            return result

    async def set_name(self, caller, name, target="self", force=False):
        return await self.edit(lambda d: d.set_name(name, d.one(target, caller), force))

    async def remove_name(self, caller, target="self"):
        return await self.edit(lambda d: d.remove_name(d.one(target, caller)))

    async def set_group(self, caller, group_id, members):
        return await self.edit(lambda d: d.set_group(group_id, members))

    async def remove_group(self, caller, group_id):
        return await self.edit(lambda d: d.remove_group(group_id))

    async def unbind(self, caller):
        return await self.edit(lambda d: d.unbind(require_caller(caller)))

    async def bind(self, caller, target, replace=False):
        async with self.write_lock:
            draft = self.registry.draft()
            other = draft.one(target, caller)
            result = draft.bind(require_caller(caller), other, replace)
            for ep, row in (await self.probes([caller, other])).items():
                _top_level(ep, row)
            self.commit(draft)
            return result

    async def gc(self, caller):
        async with self.write_lock:
            draft = self.registry.draft()
            rows = await self.probes(draft.endpoints())
            dead = [e for e, r in rows.items() if r["status"] in _DEAD]
            removed = [draft.forget(e) for e in dead]
            if removed:
                self.commit(draft)
            alarms_draft = self.alarms.draft()
            if alarms_draft.purge_endpoints(dead):
                self.commit_alarms(alarms_draft)
            return {"removed": removed, "unavailable": {e: r for e, r in rows.items()
                                                        if r["status"] == "unavailable"}}

    async def _deliver(self, reg, caller, endpoint, body, to, cc, deadline, *, alarm=None):
        # 已持有目标锁. 所有信封字段取自发送时的同一份关系快照.
        text = format_envelope(body, sender=caller, name=reg.name_of(caller), twin=reg.twins.get(caller),
                               recipient=endpoint, to=to, cc=cc, alarm=alarm)
        adapter, tid = self.host(endpoint)
        return await adapter.deliver(tid, text, deadline)

    async def send(self, caller, body, to=None, cc=None):
        _text(body, "消息")
        reg = self.registry
        direct = reg.expand([] if to is None else to, caller)
        copies = [e for e in reg.expand([] if cc is None else cc, caller) if e not in direct]
        if not direct and not copies:
            direct = [require_caller(caller)]

        targets = direct + copies
        source = Endpoint.parse(caller).harness if caller else None
        hosts = {ep: Endpoint.parse(ep).harness for ep in targets}
        involved = dict.fromkeys(([source] if source else []) + list(hosts.values()))
        quotas = await self.quotas_for(involved, blocking=False)
        deadline = asyncio.get_running_loop().time() + 5

        async def deliver(endpoint):
            lock = self.lock(endpoint)
            try:
                async with asyncio.timeout_at(deadline):
                    await lock.acquire()
            except TimeoutError:
                return {"status": "failed", "reason": "等待会话锁超时"}
            try:
                note = evaluate_quota_advice(wild=False, quotas=quotas, source_harness=source,
                                              target_harness=hosts[endpoint], now=self.clock())
                return await self._deliver(reg, caller, endpoint, append_quota_note(body, note),
                                           direct, copies, deadline)
            finally:
                lock.release()

        receipts = await asyncio.gather(*(deliver(e) for e in targets))
        result = {"receipts": dict(zip(targets, receipts, strict=True))}
        if warnings := low_warnings(quotas, involved, self.clock()):
            result["warnings"] = warnings
        return result

    async def _prepare_twin(self, draft, caller, harness, model, effort, replace):
        require_caller(caller)
        source = Endpoint.parse(caller).harness
        if harness is None:
            harness = "codex" if source == "agy" else "agy"
        if harness == source and model is None:
            raise ValueError("同宿主结对需要显式指定 --model")
        row = await self.probe(caller, model=model is None)
        _top_level(caller, row)
        if old := draft.twins.get(caller):
            status = (await self.probe(old))["status"]
            if status in _DEAD:
                draft.forget(old)
            elif status not in _LIVE:
                raise ValueError(f"无法确认原 twin {old} 的状态")
            elif not replace:
                raise ValueError(f"已有 twin {old}, 请用 a2a twin archive 或 --replace")
        if model is None:
            config = PairingConfig.load(self.config_path)
            model, inferred = config.infer(source, row.get("model"), row.get("effort"), explicit_effort=effort)
            # 固定档只拒绝用户显式指定的 effort, 不向它传递推导档位.
            if harness != "agy" or model not in FIXED_MODELS:
                effort = inferred
        return harness, model, effort

    async def spawn(self, caller, cwd, harness=None, prompt=None, model=None, effort=None,
                    name=None, as_twin=False, replace_twin=False):
        for label, value in (("prompt", prompt), ("model", model), ("effort", effort), ("name", name)):
            if value is not None:
                _text(value, label)
        if not isinstance(cwd, str) or not Path(cwd).is_absolute() or not Path(cwd).is_dir():
            raise ValueError(f"需要有效的绝对目录: {cwd}")
        if replace_twin and not as_twin:
            raise ValueError("--replace-twin 必须与 --twin 同用")

        # 先持结构写锁, 提交后把新会话锁交给外层, 首投期间其他结构操作可继续.
        async with AsyncExitStack() as delivery:
            async with self.write_lock if as_twin or name else nullcontext():
                draft = self.registry.draft()
                if as_twin:
                    harness, model, effort = await self._prepare_twin(
                        draft, caller, harness, model, effort, replace_twin)
                if harness not in HARNESSES:
                    raise ValueError(f"需要有效的目标宿主: {harness}")
                if name is not None:
                    draft.check_name(name)
                adapter = self.adapters[harness]
                result = await adapter.spawn(cwd=cwd, title=name or f"a2a {harness}", model=model, effort=effort)
                if "threadId" not in result:
                    return result
                tid = result["threadId"]
                endpoint = str(Endpoint(harness, tid))
                result["endpoint"] = endpoint
                if endpoint == caller or endpoint in self.registry.endpoints():
                    raise ValueError(f"宿主返回了已有端点 {endpoint}, 已停止绑定")

                # 宿主已创建, 但尚未发布指针. 失败时仅尝试回收可确认为空闲的新会话.
                row = await self.probe(endpoint)
                try:
                    if result["status"] != "accepted":
                        raise ValueError(result["reason"])
                    _top_level(endpoint, row)
                    if row["status"] == "active":
                        raise ValueError("新会话已处于 active")
                    if as_twin:
                        _top_level(caller, await self.probe(caller))
                        result["binding"] = draft.bind(caller, endpoint, replace_twin)
                    if name:
                        draft.set_name(name, endpoint)
                    if as_twin or name:
                        self.commit(draft)
                except (OSError, ValueError) as exc:
                    result.pop("binding", None)
                    if result["status"] == "accepted":
                        result.update(status="failed", reason=f"创建后绑定失败: {exc}")
                    if row["status"] in ("idle", "notLoaded") and not row["isSubagent"]:
                        result["cleanup"] = await adapter.archive(tid, force=False)
                    return result
                if prompt is not None:
                    await delivery.enter_async_context(self.lock(endpoint))
            if prompt is not None:
                deadline = asyncio.get_running_loop().time() + 5
                result["delivery"] = await self._deliver(draft, caller, endpoint, prompt, [endpoint], [], deadline)
            return result

    async def archive(self, caller, targets=None, force=False, alone=False, twin_only=False):
        async with self.write_lock, AsyncExitStack() as locks:
            reg = self.registry
            if twin_only:
                if targets or alone:
                    raise ValueError("twin archive 不能附带其他目标或 --alone")
                endpoints = reg.resolve("twin", caller)
            else:
                if not targets:
                    raise ValueError("归档需要至少一个目标")
                endpoints = reg.expand(targets, caller)
                if not alone:
                    endpoints = list(dict.fromkeys(endpoints + [reg.twins[e] for e in endpoints if e in reg.twins]))
            if caller in endpoints:
                raise ValueError("不能归档调用方自身会话")

            # 固定锁序. 所有目标均通过预检前, 不发送任何归档或中断请求.
            for endpoint in sorted(endpoints):
                await locks.enter_async_context(self.lock(endpoint))
            rows = await self.probes(endpoints)
            allowed = (*_DEAD, "idle", "notLoaded") + (("active",) if force else ())
            blocked = [f"{e} ({r['status']})" for e, r in rows.items() if r["status"] not in allowed]
            if blocked:
                raise ValueError(f"整批归档被拒绝: {', '.join(blocked)}")

            async def execute(endpoint):
                status = rows[endpoint]["status"]
                if status in _DEAD:
                    return {"status": "accepted", "previous": status}
                adapter, tid = self.host(endpoint)
                return await adapter.archive(tid, force=force)

            # 两个宿主无法联合回滚. 按已确认的结果一次性清理, 失败端留给后续 gc.
            results = await asyncio.gather(*(execute(e) for e in endpoints))
            receipts = dict(zip(endpoints, results, strict=True))
            accepted = [e for e, r in receipts.items() if r["status"] == "accepted"]
            draft = reg.draft()
            removed = [draft.forget(e) for e in accepted]
            alarms_draft = self.alarms.draft()
            purged = alarms_draft.purge_endpoints(accepted)
            try:
                if removed:
                    self.commit(draft)
                if purged:
                    self.commit_alarms(alarms_draft)
            except OSError as exc:
                return {"receipts": receipts, "registryError": f"归档后清理失败: {exc}"}
            return {"receipts": receipts, "removed": removed}

    async def set_alarm(self, caller, to=None, body=None, every=None, count=None,
                        until=None, delay=None, at=None, wild=False):
        async with self.write_lock:
            target = self.registry.one("self" if to is None else to, caller)
            item = build_alarm(target=target, creator=caller, body=body, every=every, wild=wild,
                               count=count, until=until, delay=delay, at=at, now=self.clock())
            row = await self.probe(target)
            if row["status"] not in _LIVE or row.get("canAcceptDirectInput") is False:
                raise ValueError(f"{target} 当前无法接收唤醒: {row['status']} {row.get('reason', '')}".strip())
            draft = self.alarms.draft()
            view = draft.add(item)
            self.commit_alarms(draft)
            return view

    async def list_alarms(self, caller, to=None, all=False):
        if all and to is not None:
            raise ValueError("--all 不能与指定目标同用")
        if all or (to is None and caller is None):
            target = None
        else:
            target = self.registry.one("self" if to is None else to, caller)
        return self.alarms.list_views(target)

    async def cancel_alarm(self, caller, ids=None, to=None, all=False):
        if ids is not None and (not isinstance(ids, list) or any(not isinstance(i, str) or not i for i in ids)):
            raise ValueError("ids 必须是非空字符串列表")
        if all:
            if ids:
                raise ValueError("--all 不能与具体 alarm ID 同用")
            target = None if (to is None and caller is None) else self.registry.one("self" if to is None else to, caller)
        elif to is not None:
            raise ValueError("按目标取消需要显式传入 --all")
        async with self.write_lock:
            draft = self.alarms.draft()
            cancelled = draft.cancel_target(target) if all else draft.cancel_ids(ids or [])
            if cancelled:
                self.commit_alarms(draft)
            return {"cancelled": cancelled}

    def _wild_harnesses(self, target):
        own = Endpoint.parse(target).harness
        twin = self.registry.twins.get(target)
        peer = Endpoint.parse(twin).harness if twin else ("codex" if own == "agy" else "agy")
        return (own,) if peer == own else (own, peer)

    async def _fire_due_alarm(self, item):
        target = item["target"]
        deadline = asyncio.get_running_loop().time() + 5
        lock = self.lock(target)
        dead = False
        try:
            async with asyncio.timeout_at(deadline):
                await lock.acquire()
        except TimeoutError:
            receipt = {"status": "failed", "reason": "等待会话锁超时"}
        else:
            try:
                # 等锁期间可能已取消或归档. 在实际投递前复核本次触发, 不反向获取写锁.
                if self.alarms.items.get(item["id"]) != item:
                    return
                now = self.clock()
                meta = {"id": item["id"], "seq": item["fired"] + 1, "firedAt": iso_time(now)}
                meta.update((k, item[k]) for k in ("count", "until") if item[k] is not None)
                body = item["body"]
                if item["wild"]:
                    # 等锁期间可能换绑或跨过重置点. 缺失的快照交回调度器刷新.
                    harnesses = self._wild_harnesses(target)
                    quotas = {h: self._cached_quota(h, now) for h in harnesses}
                    if None in quotas.values():
                        return
                    meta["wild"] = True
                    body = append_quota_note(body, format_wild_quota_block(quotas, harnesses[0], now))
                receipt = await self._deliver(
                    self.registry, item["creator"], target, body, [target], [], deadline, alarm=meta)
                if receipt["status"] != "accepted":
                    dead = (await self.probe(target))["status"] in _DEAD
            finally:
                lock.release()

        # 先释放会话锁再拿 write_lock, 并优先推进内存态以防磁盘异常时同周期死循环重发.
        async with self.write_lock:
            if self.alarms.items.get(item["id"]) != item:
                return
            draft = self.alarms.draft()
            if dead:
                draft.purge_endpoints([target])
            else:
                draft.complete_delivery(
                    item["id"], accepted=receipt["status"] == "accepted",
                    now=self.clock(), error=receipt.get("reason") or receipt["status"])
            self.alarms = draft
            self.alarm_wake.set()
            try:
                draft.save()
            except OSError:
                pass

    async def run_alarms(self):
        while True:
            self.alarm_wake.clear()
            delay = None
            now = self.clock()
            for item in sorted(self.alarms.items.values(), key=lambda r: (r["nextFireAt"], r["id"])):
                if item["nextFireAt"] > now:
                    delay = item["nextFireAt"] - now
                    break
                # 未就绪的 wild 不占用调度器, 刷新完成会主动唤醒. 只睡到最近的未来触发点.
                if item["wild"]:
                    missing = [h for h in self._wild_harnesses(item["target"]) if self._cached_quota(h, now) is None]
                    if missing:
                        for h in missing:
                            self._quota_task(h)
                        continue
                await self._fire_due_alarm(item)
                delay = 0
                break
            if delay == 0:
                continue
            try:
                await asyncio.wait_for(self.alarm_wake.wait(), timeout=delay)
            except TimeoutError:
                pass


def create_app(service):
    app = web.Application()

    def handler(operation):
        async def handle(request):
            try:
                caller = request.headers.get("X-A2A-Endpoint")
                if caller is not None:
                    caller = str(Endpoint.parse(caller))
                if request.method == "GET":
                    params = dict(request.query)
                    for key in ("inspect", "refresh", "full"):
                        if key in params:
                            if params[key] not in ("true", "false"):
                                raise ValueError(f"{key} 需要 true 或 false")
                            params[key] = params[key] == "true"
                    if operation == service.meter:
                        if "cwd" in params:
                            raise ValueError("meter 的 cwd 由 X-A2A-Cwd 指定")
                        cwd = Path(unquote(request.headers.get("X-A2A-Cwd", "")))
                        params["cwd"] = cwd if cwd.is_absolute() else None
                else:
                    params = await request.json()
                    if not isinstance(params, dict):
                        raise ValueError("请求体必须是 JSON 对象")
                if operation == service.spawn and "cwd" not in params:
                    params["cwd"] = unquote(request.headers.get("X-A2A-Cwd", ""))
                # 在 HTTP 边界拦截多余参数及伪布尔值, 避免字符串 "false" 开启 force.
                for key in ("force", "alone", "replace", "as_twin", "replace_twin", "twin_only",
                            "inspect", "all", "wild", "refresh", "full"):
                    if key in params and type(params[key]) is not bool:
                        raise ValueError(f"{key} 必须是布尔值")
                try:
                    inspect.signature(operation).bind(caller, **params)
                except TypeError as exc:
                    raise ValueError(f"接口参数错误: {exc}") from exc
                return web.json_response(await operation(caller, **params))
            except ValueError as exc:
                return web.json_response({"code": "invalid_request", "message": str(exc)}, status=400)
            except OSError as exc:
                return web.json_response({"code": "io_error", "message": f"本地读写失败: {exc}"}, status=500)
        return handle

    for name in ("whoami", "twin", "groups", "models", "meter"):
        app.router.add_get(f"/v1/{name}", handler(getattr(service, name)))
    for name in ("resolve", "status", "send", "spawn", "archive", "gc"):
        app.router.add_post(f"/v1/{name}", handler(getattr(service, name)))
    for path, operation in {
        "name/get": service.get_name, "name/set": service.set_name, "name/rm": service.remove_name,
        "group/set": service.set_group, "group/rm": service.remove_group,
        "twin/bind": service.bind, "twin/unbind": service.unbind,
        "alarms": service.list_alarms, "alarm/set": service.set_alarm, "alarm/cancel": service.cancel_alarm,
    }.items():
        app.router.add_post("/v1/" + path, handler(operation))
    app.router.add_post("/local/harnesses/agy", handler(service.sync))
    return app


@contextmanager
def _exclusive(path):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR, 0o600), "r+") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"已有 daemon 持有 {path}") from exc
        yield


@asynccontextmanager
async def serve(state_dir, socket_path, *, adapters=None, config_path=None, clock=time.time):
    state_dir, path = Path(state_dir), Path(socket_path)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # 分别锁数据目录和 socket, 显式覆盖其中一个仍能防止双写或抢占.
    with _exclusive(state_dir / "state.lock"), _exclusive(str(path) + ".lock"):
        reg = Registry(state_dir / "state.json")
        alarms = AlarmStore(state_dir / "alarms.json")
        if alarms.recover_after_restart(clock()):
            alarms.save()
        if adapters is None:
            adapters = {"codex": CodexAdapter(), "agy": AgyAdapter(state_dir / "agy-runtime.json")}
        service = Service(reg, adapters, config_path or default_config_path(), alarms, clock=clock)
        if path.is_socket():
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise RuntimeError(f"socket 正在使用: {path}")
        async with AsyncExitStack() as cleanup:
            sock = cleanup.enter_context(socket.socket(socket.AF_UNIX))
            sock.bind(str(path))
            cleanup.callback(path.unlink, missing_ok=True)
            path.chmod(0o600)
            runner = web.AppRunner(create_app(service))
            await runner.setup()
            cleanup.push_async_callback(service.close_quotas)
            cleanup.push_async_callback(runner.cleanup)
            await web.SockSite(runner, sock).start()
            scheduler = asyncio.create_task(service.run_alarms())

            async def stop_scheduler():
                scheduler.cancel()
                try:
                    await scheduler
                except asyncio.CancelledError:
                    pass

            cleanup.push_async_callback(stop_scheduler)
            yield service


async def _run(state_dir, socket_path, config_path):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    async with serve(state_dir, socket_path, config_path=config_path):
        await stop.wait()


def main():
    parser = argparse.ArgumentParser(description="本机 a2a 守护服务")
    parser.add_argument("--state-dir", type=Path, default=default_state_dir(), help="状态目录")
    parser.add_argument("--config", type=Path, default=default_config_path(), help="配对配置文件")
    parser.add_argument("--socket", type=Path, help="Unix socket 路径, 默认使用状态目录下的 a2a.sock")
    args = parser.parse_args()
    path = args.socket or default_socket_path(args.state_dir)
    asyncio.run(_run(args.state_dir, path, args.config))


if __name__ == "__main__":
    main()
