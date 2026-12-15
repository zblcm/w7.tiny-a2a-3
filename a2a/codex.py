"""Codex app-server Unix WebSocket. 每个操作独占连接, 会话锁由 daemon 管理."""

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import uuid

import aiohttp

from .meter import checked_number, diagnostic, make_quota, make_window


class _Rejected(Exception):
    """宿主明确拒绝, 或本地前置条件不满足."""


class _ProtocolError(Exception):
    """宿主连接或响应不满足协议."""


_IO = (aiohttp.ClientError, OSError, _ProtocolError, json.JSONDecodeError, UnicodeDecodeError, KeyError, TypeError)
_QUIET = ["item/agentMessage/delta", "item/reasoning/textDelta", "item/reasoning/summaryTextDelta",
          "item/commandExecution/outputDelta", "process/outputDelta"]


async def _discover_socket():
    process = await asyncio.create_subprocess_exec(
        "codex", "app-server", "daemon", "version", stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode:
        raise _ProtocolError(f"无法发现 Codex socket: {err.decode(errors='replace')}")
    return json.loads(out)["socketPath"]


class _Connection:
    def __init__(self, ws):
        self.ws = ws
        self.sequence = 0
        self.sent = False

    async def rpc(self, method, params, *, mutate=False):
        self.sequence += 1
        if mutate:
            self.sent = True
        await self.ws.send_json({"method": method, "id": self.sequence, "params": params})
        # 跳过异步通知和同 ID 的服务端反向请求.
        while True:
            frame = await self.ws.receive()
            if frame.type != aiohttp.WSMsgType.TEXT:
                raise _ProtocolError(f"Codex WebSocket 响应异常: {frame.type.name}")
            msg = frame.json()
            if msg.get("id") == self.sequence and "method" not in msg:
                if "error" in msg:
                    raise _Rejected(f"{method}: {msg['error']['message']}")
                return msg["result"]

    async def read(self, tid):
        try:
            thread = (await self.rpc("thread/read", {"threadId": tid, "includeTurns": False}))["thread"]
        except _Rejected as exc:
            if "thread not found" in str(exc).lower():
                return {"status": "missing", "reason": str(exc)}
            raise
        if thread["id"] != tid:
            raise _ProtocolError("thread/read 返回了其他会话")
        return _metadata(thread)

    async def current_turn(self, tid):
        page = await self.rpc("thread/turns/list", {
            "threadId": tid, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded"})
        if not page["data"] or page["data"][0]["status"] != "inProgress":
            raise _Rejected("Codex 未提供 active 会话的当前轮次")
        return page["data"][0]["id"]

    async def pages(self, method, **params):
        while True:
            page = await self.rpc(method, {"sortDirection": "desc", "limit": 8, **params})
            for item in page["data"]:
                yield item
            if not page.get("nextCursor"):
                break
            params["cursor"] = page["nextCursor"]

    async def last_reply(self, tid, *, full=False):
        # 按需分开取轮次和消息, 跳过尚在生成的片段.
        async for turn in self.pages("thread/turns/list", threadId=tid, itemsView="notLoaded"):
            async for entry in self.pages("thread/items/list", threadId=tid, turnId=turn["id"]):
                if turn["status"] == "inProgress" and entry.get("completedAtMs") is None:
                    continue
                item = entry["item"]
                if item["type"] == "agentMessage" and (text := item["text"]).strip():
                    return text if full else text.strip()[:1000]
        return ""


def _metadata(thread):
    # 已归档的会话仍可能显示 notLoaded, 必须在 resume 之前判定.
    if thread.get("archived") is True or "archived_sessions" in Path(thread.get("path") or "").parts:
        status = "archived"
    else:
        status = thread["status"]["type"]
        if status not in ("idle", "active", "notLoaded"):
            raise _ProtocolError(f"未知 Codex 状态: {status}")
    blocked = thread.get("canAcceptDirectInput") is False
    return {"status": status, "title": thread.get("name"), "cwd": thread.get("cwd"),
            "model": thread.get("model"), "effort": thread.get("reasoningEffort"),
            "isSubagent": thread.get("parentThreadId") is not None or blocked,
            "canAcceptDirectInput": not blocked}


class CodexAdapter:
    def __init__(self, socket_path=None):
        self.socket_path = socket_path

    @asynccontextmanager
    async def _connect(self):
        path = self.socket_path or await _discover_socket()
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=path)) as session:
            async with session.ws_connect("http://localhost/", max_msg_size=32 * 1024 * 1024,
                                          timeout=aiohttp.ClientWSTimeout(ws_close=0)) as ws:
                conn = _Connection(ws)
                await conn.rpc("initialize", {
                    "clientInfo": {"name": "tiny_a2a_3", "version": "0.1.0"},
                    "capabilities": {"experimentalApi": True, "optOutNotificationMethods": _QUIET}})
                await ws.send_json({"method": "initialized", "params": {}})
                yield conn

    async def probe(self, tid, *, detail=False, model=False, full=False):
        row = None
        try:
            async with asyncio.timeout(5), self._connect() as conn:
                row = await conn.read(tid)
                if detail and row["status"] not in ("archived", "missing"):
                    row["lastReply"] = await conn.last_reply(tid, full=full)
                return row
        except (*_IO, _Rejected) as exc:
            if row is not None:
                return {**row, "replyError": f"读取回复失败: {exc!r}"}
            return {"status": "unavailable", "reason": f"Codex 查询失败: {exc!r}"}

    async def quota(self, *, now=None):
        try:
            async with asyncio.timeout(15), self._connect() as conn:
                result = await conn.rpc("account/rateLimits/read", {"excludeResetCreditDetails": True})
            bucket = (result.get("rateLimitsByLimitId") or {}).get("codex") or result["rateLimits"]
            windows = {}
            # 不同套餐主次桶顺序不同, 只按精确时长匹配.
            for window in (bucket.get("primary"), bucket.get("secondary")):
                if window is None:
                    continue
                kind = {300: "fiveHour", 10080: "weekly"}.get(window.get("windowDurationMins"))
                if not kind:
                    continue
                if kind in windows:
                    raise _ProtocolError("重复额度窗口")
                used = checked_number(window["usedPercent"], 100)
                windows[kind] = make_window(100 - used, window.get("resetsAt"))
            return make_quota("codex", fetched_at=now, **windows)
        except TimeoutError:
            reason = "额度查询超时 (15s)"
        except _Rejected as exc:
            reason = diagnostic("额度查询被拒绝", str(exc).partition(": ")[2])
        except (*_IO, ValueError, OverflowError, AttributeError) as exc:
            reason = f"连接或协议异常 ({type(exc).__name__})"
        return make_quota("codex", fetched_at=now, reason=reason)

    async def list_models(self):
        models = []
        try:
            async with asyncio.timeout(5), self._connect() as conn:
                params = {}
                while True:
                    page = await conn.rpc("model/list", params)
                    for item in page["data"]:
                        models.append({"id": item["id"], "defaultEffort": item.get("defaultReasoningEffort"),
                                       "efforts": [e["reasoningEffort"] for e in item.get("supportedReasoningEfforts", [])]})
                    if not page.get("nextCursor"):
                        return {"available": True, "models": models}
                    params = {"cursor": page["nextCursor"]}
        except (*_IO, _Rejected) as exc:
            return {"available": False, "models": [], "reason": f"Codex 模型查询失败: {exc!r}"}

    async def spawn(self, *, cwd, title, model, effort):
        params = {"cwd": cwd, "approvalPolicy": "never", "sandbox": "danger-full-access"}
        if model is not None:
            params["model"] = model
        if effort is not None:
            params["config"] = {"model_reasoning_effort": effort}
        conn = None
        result = {}
        try:
            async with asyncio.timeout(10), self._connect() as conn:
                data = await conn.rpc("thread/start", params, mutate=True)
                tid = data["thread"]["id"]
                result["threadId"] = tid
                # 无首轮时必须物化 rollout, 否则断开连接后无法保证可恢复.
                await conn.rpc("thread/name/set", {"threadId": tid, "name": title})
                return {**result, "status": "accepted", "cwd": data["cwd"], "model": data["model"],
                        "effort": data.get("reasoningEffort")}
        except _Rejected as exc:
            return {**result, "status": "unknown" if result else "failed", "reason": str(exc)}
        except _IO as exc:
            return {**result, **_failure(conn, exc)}

    async def deliver(self, tid, text, deadline):
        conn = None
        receipt = {}
        try:
            async with asyncio.timeout_at(deadline), self._connect() as conn:
                row = await conn.read(tid)
                if row["status"] == "notLoaded" and row["canAcceptDirectInput"]:
                    data = await conn.rpc("thread/resume", {"threadId": tid, "excludeTurns": True})
                    row = _metadata(data["thread"])
                if row["status"] not in ("active", "idle") or not row["canAcceptDirectInput"]:
                    raise _Rejected(f"Codex 会话无法投递: {row['status']}")
                params = {"threadId": tid, "clientUserMessageId": str(uuid.uuid4()),
                          "input": [{"type": "text", "text": text, "text_elements": []}]}
                if row["status"] == "active":
                    params["expectedTurnId"] = await conn.current_turn(tid)
                    route = "steer"
                else:
                    route = "start"
                receipt["route"] = route
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("投递已超时")
                result = await conn.rpc(f"turn/{route}", params, mutate=True)
                turn = result["turnId"] if route == "steer" else result["turn"]["id"]
                if not turn or turn != params.get("expectedTurnId", turn):
                    raise _ProtocolError("Codex 回执轮次不匹配")
                return {**receipt, "status": "accepted", "turnId": turn}
        except _Rejected as exc:
            return {**receipt, "status": "failed", "reason": str(exc)}
        except _IO as exc:
            return {**receipt, **_failure(conn, exc)}

    async def archive(self, tid, *, force=False):
        conn = None
        try:
            async with asyncio.timeout(5), self._connect() as conn:
                # daemon 已完成整批准入, 再次读取以缩小外部客户端造成的竞态窗口.
                status = (await conn.read(tid))["status"]
                if status in ("archived", "missing"):
                    return {"status": "accepted", "previous": status}
                if status == "active":
                    if not force:
                        raise _Rejected("Codex 会话已变为 active")
                    turn = await conn.current_turn(tid)
                    await conn.rpc("turn/interrupt", {"threadId": tid, "turnId": turn}, mutate=True)
                await conn.rpc("thread/archive", {"threadId": tid}, mutate=True)
                return {"status": "accepted"}
        except _Rejected as exc:
            return {"status": "failed", "reason": str(exc)}
        except _IO as exc:
            return _failure(conn, exc)


def _failure(conn, exc):
    return {"status": "unknown" if conn and conn.sent else "failed", "reason": f"Codex 操作失败: {exc!r}"}
