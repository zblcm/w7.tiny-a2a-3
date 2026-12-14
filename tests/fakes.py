"""真实传输层上的本地宿主桩. 每个测试有独立 HOME, socket 和凭证缓存."""

import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from a2a.agy import AgyAdapter
from a2a.codex import CodexAdapter


def conversation(tid, run="IDLE"):
    return {"id": tid, "state": {"runState": "RUN_STATE_" + run}, "metadata": {"rootConversationId": tid},
            "annotations": {}}


def thread(tid, status="idle"):
    return {"id": tid, "status": {"type": status}, "path": f"/sessions/{tid}.jsonl",
            "model": "gpt-6.3-astra", "reasoningEffort": "xhigh", "canAcceptDirectInput": True}


class Hosts(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.sock = self.root / "a2a.sock"
        self.state = self.root / "state"
        self.config = self.root / "config.toml"
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root), "PATH": str(self.root), "A2A_SOCKET": str(self.sock),
            "A2A_CONFIG": str(self.config), "A2A_STATE_DIR": str(self.state),
        }, clear=True))
        self.threads = {"b": thread("b")}
        self.convs = {"a": conversation("a", "RUNNING")}
        self.calls = []
        self.rpc_fail = {}
        self.disconnect = set()
        self.invalid_json = set()
        self.hooks = {}
        self.cache = self.root / "agy-runtime.json"
        self.log = self.root / "messages"
        self.exe = self.root / "fake-ls"
        self.exe.write_text(f"""#!{sys.executable}
import json, os, sys, time
from pathlib import Path
assert sys.argv[1:3] == ["agentapi", "send-message"]
assert os.environ["ANTIGRAVITY_CSRF_TOKEN"] == "test"
assert "ANTIGRAVITY_CONVERSATION_ID" not in os.environ
assert "CODEX_THREAD_ID" not in os.environ
with (Path.home() / "messages").open("a") as f:
    print(json.dumps(sys.argv[3:]), file=f)
if "SLEEP" in sys.argv[-1]:
    time.sleep(10)
if "FAIL" in sys.argv[-1]:
    sys.exit(1)
""")
        self.exe.chmod(0o700)
        # 独立模拟 usage, 避免混入 agentapi 消息记录或依赖本机真实额度.
        self.usage = self.root / "usage.json"
        self.usage.write_text(json.dumps({"command": {"data": {"groups": [
            {"name": "Gemini Models", "buckets": [{"window": "weekly", "remaining_fraction": 0.9}]}
        ]}}}))
        self.usage_cli = self.root / "agy"
        self.usage_cli.write_text(f"""#!{sys.executable}
import os, sys
from pathlib import Path
assert sys.argv[1:] == ["usage", "--json"]
assert not any(key.startswith(("ANTIGRAVITY_", "CODEX_")) for key in os.environ)
print((Path.home() / "usage.json").read_text())
""")
        self.usage_cli.chmod(0o700)
        self.limits = {"rateLimits": {"primary": {"windowDurationMins": 10080, "usedPercent": 10,
                                                  "resetsAt": int(time.time()) + 86400}}}
        self.cwd = self.root / "test project"
        self.cwd.mkdir()
        projects = self.root / ".gemini/config/projects"
        projects.mkdir(parents=True)
        for folder in (self.root, self.cwd):
            (projects / (folder.name + ".json")).write_text(json.dumps({
                "id": folder.name, "projectResources": {"resources": [{"folderUri": folder.as_uri()}]}}))
        self.transcript("a", [{"model": "gemini-4-carbon-high"}])

        # AGY 使用仅本机临时端口, Codex 与 a2ad 各自绑定临时 Unix socket.
        agy = web.Application()
        agy.router.add_post("/product.v1.ConversationService/{method}", self.connect_rpc)
        server = await self.enterAsyncContext(TestServer(agy, host="127.0.0.1"))
        self.creds = {"ANTIGRAVITY_LS_ADDRESS": str(server.make_url("/")),
                      "ANTIGRAVITY_CSRF_TOKEN": "test", "ANTIGRAVITY_AGENTAPI_EXE": str(self.exe)}
        codex = web.Application()
        codex.router.add_get("/", self.websocket)
        runner = web.AppRunner(codex)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        path = self.root / "codex.sock"
        await web.UnixSite(runner, str(path)).start()
        self.codex = CodexAdapter(path)
        self.agy = AgyAdapter(self.cache, env={**os.environ, **self.creds, "CODEX_THREAD_ID": "unrelated"})
        self.hosts = {"agy": self.agy, "codex": self.codex}

    def transcript(self, tid, rows):
        path = self.root / f".gemini/antigravity/brain/{tid}/.system_generated/logs/transcript.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return path

    def requests(self, method):
        return [params for name, params in self.calls if name == method]

    def deadline(self, seconds=3):
        return asyncio.get_running_loop().time() + seconds

    async def connect_rpc(self, request):
        if request.headers.get("x-antigravity-csrf-token") != "test":
            raise web.HTTPForbidden()
        method = request.match_info["method"]
        params = await request.json()
        self.calls.append((method, params))
        if method in self.hooks:
            await self.hooks[method](params)
        if method in self.invalid_json:
            return web.Response(text="{", content_type="application/json")
        if method in self.rpc_fail:
            return web.json_response({"code": self.rpc_fail[method]}, status=404)
        tid = params.get("conversationId")
        if method == "GetConversation":
            if tid not in self.convs:
                return web.json_response({"code": "not_found"}, status=404)
            return web.json_response(self.convs[tid])
        if method == "CreateConversation":
            tid = f"g{len(self.convs)}"
            self.convs[tid] = conversation(tid)
            return web.json_response({"conversation": self.convs[tid]})
        if method == "UpdateConversation":
            self.convs[tid]["annotations"].update(params["annotations"])
            return web.json_response({})
        if method == "ListConversations":
            return web.json_response({})
        raise AssertionError(method)

    async def websocket(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for frame in ws:
            msg = frame.json()
            method = msg["method"]
            params = msg["params"]
            self.calls.append((method, params))
            if method == "initialized":
                continue
            if method in self.hooks:
                await self.hooks[method](params)
            if method in self.disconnect:
                await ws.close()
                break
            if method in self.invalid_json:
                await ws.send_str("{")
                continue
            reply = {"id": msg["id"]}
            if method in self.rpc_fail:
                reply["error"] = {"message": self.rpc_fail[method]}
            elif method == "thread/read" and params["threadId"] not in self.threads:
                reply["error"] = {"message": "thread not found"}
            else:
                reply["result"] = self.response(method, params)
            await ws.send_json(reply)
        return ws

    def response(self, method, params):
        tid = params.get("threadId")
        match method:
            case "account/rateLimits/read":
                return self.limits
            case "initialize" | "thread/name/set":
                return {}
            case "thread/read" | "thread/resume":
                if method == "thread/resume":
                    self.threads[tid]["status"]["type"] = "idle"
                return {"thread": self.threads[tid]}
            case "thread/start":
                tid = f"c{len(self.threads)}"
                self.threads[tid] = thread(tid)
                return {"thread": self.threads[tid], "cwd": params["cwd"], "model": params.get("model", "default"),
                        "reasoningEffort": params.get("config", {}).get("model_reasoning_effort")}
            case "thread/turns/list":
                return {"data": [{"id": "t", "status": "inProgress"}]}
            case "thread/items/list":
                return {"data": [{"item": {"type": "agentMessage", "text": "生成中"}},
                                 {"completedAtMs": 1, "item": {"type": "agentMessage", "text": "完成"}}]}
            case "turn/start":
                self.threads[tid]["status"]["type"] = "active"
                return {"turn": {"id": "t"}}
            case "turn/steer":
                return {"turnId": "t"}
            case "turn/interrupt":
                self.threads[tid]["status"]["type"] = "idle"
                return {}
            case "thread/archive":
                self.threads[tid]["archived"] = True
                return {}
            case "model/list":
                if "cursor" not in params:
                    return {"data": [{"id": "m1"}], "nextCursor": "more"}
                return {"data": [{"id": "m2"}]}
            case _:
                raise AssertionError(method)
