"""AGY Connect RPC, 本地 transcript 和 agentapi 投递."""

import asyncio
import json
import os
from pathlib import Path
import re
import shutil
from urllib.parse import unquote, urlsplit

import aiohttp

from .alarm import parse_timestamp
from .identity import Endpoint
from .meter import CommandFailed, checked_number, command_output, make_quota, make_window
from .registry import atomic_json

FIXED_MODELS = ("gpt-oss-120b-medium", "pro", "flash", "flash_lite")
_ADJUSTABLE = ("gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen", "gemini-4-argon",
               "gemini-3.8-flash", "claude-opus-5-5", "claude-sonnet-5-5")
_EFFORTS = ("low", "medium", "high")
_ENV_KEYS = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR")
_USAGE_ENV_KEYS = _ENV_KEYS + (
    "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "DBUS_SESSION_BUS_ADDRESS",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy",
)
_USAGE_TIMEOUT = 25


def split_model(slug):
    if slug not in FIXED_MODELS and (m := re.fullmatch(r"(.+?)-(?:tiered-)?(low|medium|high)", slug)):
        return m.groups()
    return slug, None


def spawn_model(model, effort):
    if model in FIXED_MODELS or model is None:
        if effort is not None:
            raise ValueError(f"AGY 模型 {model!r} 不支持设置 effort")
        return model, model, None
    base, suffix = split_model(model)
    if suffix and effort is not None and suffix != effort:
        raise ValueError("AGY 模型后缀与 effort 冲突")
    chosen = effort or suffix or "medium"
    if chosen not in _EFFORTS:
        raise ValueError(f"AGY 不支持 effort {chosen}")
    return model if suffix else f"{base}-{chosen}", base, chosen


def _rows(path):
    # 从尾部逐块回读完整 JSONL 记录. 只忽略仍在写入的最后一行.
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return
    with stream:
        offset = stream.seek(0, 2)
        tail = b""
        last = True
        while offset:
            size = min(offset, 65536)
            offset -= size
            stream.seek(offset)
            lines = (stream.read(size) + tail).split(b"\n")
            tail = lines.pop(0) if offset else b""
            if last and lines:
                lines.pop()
                last = False
            for line in reversed(lines):
                if line.strip():
                    yield json.loads(line)


def _details(path, model, reply, full=False):
    result = {}
    for row in _rows(path):
        if model and isinstance(row.get("model"), str) and row["model"]:
            result["model"], result["effort"] = split_model(row["model"])
            model = False
        if (reply and row.get("type") == "PLANNER_RESPONSE" and row.get("status") == "DONE"
                and (text := row.get("content", "")).strip()):
            result["lastReply"] = text if full else text.strip()[:1000]
            reply = False
        if not model and not reply:
            break
    if model:
        result.update(model=None, effort=None)
    if reply:
        result["lastReply"] = ""
    return result


class _RpcError(Exception):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


_IO = (OSError, aiohttp.ClientError, json.JSONDecodeError, UnicodeDecodeError, TypeError, KeyError)


class AgyAdapter:
    def __init__(self, cache_path, *, env=None):
        self.env = os.environ if env is None else env
        self.home = Path(self.env["HOME"])
        self.brain = Path(self.env.get("ANTIGRAVITY_APP_DATA_DIR", self.home / ".gemini/antigravity")) / "brain"
        self.cache = Path(cache_path)
        self.creds = None
        address = self.env.get("ANTIGRAVITY_LS_ADDRESS")
        token = self.env.get("ANTIGRAVITY_CSRF_TOKEN")
        if address and token:
            self.configure(address, token, self.env.get("ANTIGRAVITY_AGENTAPI_EXE"))
        elif self.cache.exists():
            self.configure(**json.loads(self.cache.read_bytes()), save=False)

    def configure(self, address, csrfToken, agentapiExe=None, *, save=True):
        if not all(isinstance(x, str) and x.strip() for x in (address, csrfToken)):
            raise ValueError("AGY 需要非空的 address 和 csrfToken")
        if agentapiExe is not None and not isinstance(agentapiExe, str):
            raise ValueError("AGY agentapiExe 必须是路径")
        data = {"address": address, "csrfToken": csrfToken, "agentapiExe": agentapiExe}
        if save and data != self.creds:
            atomic_json(self.cache, data)
        self.creds = data
        return {"synced": True}

    def _credentials(self):
        if not self.creds:
            raise _RpcError("AGY 凭证尚未同步, 请执行 a2a agy-sync")
        return self.creds

    async def _rpc(self, creds, method, **params):
        address = creds["address"].rstrip("/")
        if not address.startswith(("http://", "https://")):
            address = "http://" + address
        headers = {"Connect-Protocol-Version": "1", "x-antigravity-csrf-token": creds["csrfToken"]}
        url = f"{address}/product.v1.ConversationService/{method}"
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=params, headers=headers, allow_redirects=False) as resp:
                raw = await resp.text()
                if not 200 <= resp.status < 300:
                    try:
                        error = json.loads(raw)
                    except json.JSONDecodeError as exc:
                        raise _RpcError(f"{method} 返回 HTTP {resp.status}: {raw}") from exc
                    code = error.get("code") if isinstance(error, dict) else None
                    raise _RpcError(f"{method} 返回 HTTP {resp.status}: {raw}", code)
                return json.loads(raw) if raw else {}

    async def _read(self, creds, tid):
        try:
            conv = await self._rpc(creds, "GetConversation", conversationId=tid)
        except _RpcError as exc:
            if exc.code == "not_found":
                return {"status": "missing", "reason": str(exc)}
            raise
        if conv["id"] != tid:
            raise _RpcError("AGY 返回了其他会话")
        meta = conv.get("metadata") or {}
        annotations = conv.get("annotations") or {}
        state = conv.get("state") or {}
        run = state.get("runState", "RUN_STATE_IDLE")
        root = meta.get("rootConversationId")
        # cancelling 参与 active 归档保护, 但不能当作可 steer 的 running.
        if annotations.get("archived") is True:
            status = "archived"
        elif run in ("RUN_STATE_RUNNING", "RUN_STATE_CANCELLING"):
            status = "active"
        elif run == "RUN_STATE_IDLE":
            status = "idle"
        else:
            raise _RpcError(f"未知 AGY runState: {run}")
        return {"status": status, "runState": run, "title": annotations.get("title") or state.get("summary"),
                "isSubagent": bool(meta.get("parentConversationId") or (root and root != tid))}

    async def probe(self, tid, *, detail=False, model=False, full=False):
        row = None
        try:
            async with asyncio.timeout(5):
                row = await self._read(self._credentials(), tid)
                if (detail or model) and row["status"] not in ("archived", "missing"):
                    Endpoint("agy", tid)
                    path = self.brain / tid / ".system_generated/logs/transcript.jsonl"
                    row.update(await asyncio.to_thread(_details, path, model or detail, detail, full))
                return row
        except (*_IO, _RpcError) as exc:
            if row is not None and detail:
                return {**row, "replyError": f"读取 AGY transcript 失败: {exc!r}"}
            return {"status": "unavailable", "reason": f"AGY 查询失败: {exc!r}"}

    def _usage_cli(self):
        if exe := self.env.get("ANTIGRAVITY_CLI_EXE"):
            return exe
        for path in (self.home / ".gemini/bin/agy", self.home / ".local/bin/agy"):
            if path.is_file():
                return str(path)
        return shutil.which("agy", path=self.env.get("PATH"))

    async def _usage(self, exe):
        # usage 需要代理和桌面密钥环, 不传入会话身份或 LS 凭证. 只重试快速失败的命令.
        env = {key: self.env[key] for key in _USAGE_ENV_KEYS if key in self.env}
        loop = asyncio.get_running_loop()
        started = loop.time()
        for attempt in range(2):
            try:
                return await command_output(exe, "usage", "--json", timeout=_USAGE_TIMEOUT, env=env, label="usage")
            except (TimeoutError, FileNotFoundError, PermissionError):
                raise
            except OSError:
                if attempt or loop.time() - started >= 5:
                    raise
                await asyncio.sleep(0.5)

    async def quota(self, *, now=None):
        try:
            exe = self._usage_cli()
            if not exe:
                return make_quota("agy", fetched_at=now, reason="未找到 agy 命令")
            raw = await self._usage(exe)
            groups = json.loads(raw)["command"]["data"]["groups"]
            group = next((g for g in groups if g["name"] == "Gemini Models"), None)
            if group is None:
                return make_quota("agy", fetched_at=now, reason="未找到 Gemini Models 额度组")
            windows = {}
            for bucket in group["buckets"]:
                kind = {"weekly": "weekly", "5h": "fiveHour"}.get(bucket["window"])
                if not kind:
                    continue
                if kind in windows:
                    raise ValueError("重复额度窗口")
                fraction = checked_number(bucket["remaining_fraction"], 1)
                reset = bucket.get("reset_time")
                timestamp = None if reset in (None, "") else parse_timestamp(reset)[1]
                windows[kind] = make_window(fraction * 100, timestamp)
            return make_quota("agy", fetched_at=now, **windows)
        except TimeoutError:
            reason = f"usage 查询超时 ({_USAGE_TIMEOUT}s)"
        except CommandFailed as exc:
            reason = str(exc)
        except (*_IO, ValueError, OverflowError, AttributeError) as exc:
            reason = f"usage 连接或协议异常 ({type(exc).__name__})"
        return make_quota("agy", fetched_at=now, reason=reason)

    def _models(self):
        # AGY 无独立模型列表接口, 用近期观测补充内置模型.
        known = dict.fromkeys((*_ADJUSTABLE, *FIXED_MODELS))
        paths = self.brain.glob("*/.system_generated/logs/transcript.jsonl")
        for path in sorted(paths, key=lambda p: p.stat().st_mtime, reverse=True)[:50]:
            model = _details(path, True, False)["model"]
            if model and model != "orchestrator":
                known[model] = None
        return [{"id": m, "efforts": [] if m in FIXED_MODELS else list(_EFFORTS),
                 "defaultEffort": None if m in FIXED_MODELS else "medium"} for m in known]

    async def list_models(self):
        try:
            async with asyncio.timeout(5):
                await self._rpc(self._credentials(), "ListConversations", pageSize=1)
                return {"available": True, "models": await asyncio.to_thread(self._models)}
        except (*_IO, _RpcError) as exc:
            return {"available": False, "models": [], "reason": f"AGY 模型查询失败: {exc!r}"}

    def _project(self, cwd):
        matches = []
        for path in (self.home / ".gemini/config/projects").glob("*.json"):
            project = json.loads(path.read_bytes())
            for resource in project.get("projectResources", {}).get("resources", []):
                uri = urlsplit(resource.get("folderUri", ""))
                if uri.scheme != "file" or uri.netloc not in ("", "localhost"):
                    continue
                folder = Path(unquote(uri.path)).resolve()
                if cwd.is_relative_to(folder):
                    matches.append((len(folder.parts), project["id"]))
        if not matches:
            raise ValueError(f"没有包含 {cwd} 的 AGY project")
        depth = max(n for n, _ in matches)
        best = {p for n, p in matches if n == depth}
        if len(best) != 1:
            raise ValueError(f"多个 AGY project 同时匹配 {cwd}")
        return best.pop()

    async def spawn(self, *, cwd, title, model, effort):
        slug, base, chosen = spawn_model(model, effort)
        sent = False
        try:
            async with asyncio.timeout(10):
                creds = self._credentials()
                project = await asyncio.to_thread(self._project, Path(cwd).resolve())
                params = {"projectId": project, "title": title}
                if slug:
                    params["model"] = slug
                sent = True
                data = await self._rpc(creds, "CreateConversation", **params)
                return {"status": "accepted", "threadId": data["conversation"]["id"],
                        "model": base, "effort": chosen, "cwd": cwd}
        except (_RpcError, aiohttp.ClientConnectorError) as exc:
            return {"status": "failed", "reason": str(exc)}
        except _IO as exc:
            return _failure(sent, exc)

    def _command(self, creds):
        if exe := creds["agentapiExe"]:
            return [exe, "agentapi"]
        wrapper = self.home / ".gemini/antigravity/bin/agentapi"
        if wrapper.is_file():
            return [str(wrapper)]
        if found := shutil.which("agentapi", path=self.env.get("PATH")):
            return [found]
        raise _RpcError("未找到 AGY agentapi 可执行文件")

    async def deliver(self, tid, text, deadline):
        process = None
        receipt = {}
        try:
            async with asyncio.timeout_at(deadline):
                creds = self._credentials()
                row = await self._read(creds, tid)
                if row["status"] == "idle":
                    receipt["route"] = "start"
                elif row["status"] == "active" and row["runState"] == "RUN_STATE_RUNNING":
                    receipt["route"] = "steer"
                else:
                    raise _RpcError(f"AGY 会话无法投递: {row['status']}")

                # 仅传运行凭证, 不把调用方的会话身份泄漏到 agentapi.
                env = {key: self.env[key] for key in _ENV_KEYS if key in self.env}
                env.update(ANTIGRAVITY_LS_ADDRESS=creds["address"], ANTIGRAVITY_CSRF_TOKEN=creds["csrfToken"])
                if asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError("投递已超时")
                process = await asyncio.create_subprocess_exec(
                    *self._command(creds), "send-message", "--title=a2a", tid, text,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env)
                try:
                    out, err = await process.communicate()
                finally:
                    if process.returncode is None:
                        process.kill()
                        await process.wait()
                if process.returncode:
                    raise _RpcError(f"agentapi 退出码 {process.returncode}: {(err or out).decode(errors='replace')}")
                return {**receipt, "status": "accepted"}
        except _RpcError as exc:
            return {**receipt, "status": "failed", "reason": str(exc)}
        except _IO as exc:
            return {**receipt, **_failure(process is not None, exc)}

    async def archive(self, tid, *, force=False):
        sent = False
        try:
            async with asyncio.timeout(5):
                creds = self._credentials()
                status = (await self._read(creds, tid))["status"]
                if status in ("archived", "missing"):
                    return {"status": "accepted", "previous": status}
                if status == "active" and not force:
                    raise _RpcError("AGY 会话已变为 active")
                sent = True
                await self._rpc(creds, "UpdateConversation", conversationId=tid, annotations={"archived": True})
                return {"status": "accepted"}
        except (_RpcError, aiohttp.ClientConnectorError) as exc:
            return {"status": "failed", "reason": str(exc)}
        except _IO as exc:
            return _failure(sent, exc)


def _failure(sent, exc):
    return {"status": "unknown" if sent else "failed", "reason": f"AGY 操作失败: {exc!r}"}
