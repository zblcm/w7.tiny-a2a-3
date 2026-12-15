import asyncio
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from unittest.mock import patch

from a2a import A2AError, AsyncClient, Client
from a2a import cli
from a2a.agy import AgyAdapter
from a2a.daemon import serve
from a2a.registry import Registry
from fakes import Hosts, conversation, thread


def envelope(text):
    marker, head, body = text.split("\n", 2)
    assert marker == "[a2a]"
    return json.loads(head), body[1:]


class DaemonTest(Hosts):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.service = await self.enterAsyncContext(serve(self.state, self.sock, adapters=self.hosts))
        self.a = AsyncClient(endpoint="agy:a")
        self.b = AsyncClient(endpoint="codex:b")
        self.human = AsyncClient()

    async def command(self, *args, stdin=""):
        def run():
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err), patch("sys.stdin", io.StringIO(stdin)):
                code = cli.main(list(args))
            return code, out.getvalue(), err.getvalue()
        return await asyncio.to_thread(run)

    async def pair(self):
        await self.a.set_name("gemini")
        await self.b.set_name("codex")
        await self.a.set_group("team", ["gemini", "codex"])
        await self.a.bind_twin("codex")

    async def test_permissions_and_flock(self):
        self.assertEqual(self.sock.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        for state, sock in ((self.state, self.root / "other.sock"), (self.root / "other", self.sock)):
            with self.assertRaises(RuntimeError):
                async with serve(state, sock, adapters=self.hosts):
                    self.fail("第二个 daemon 获得了锁")
        self.assertEqual((await self.a.whoami())["endpoint"], "agy:a")

    async def test_credentials_sync(self):
        fresh = AgyAdapter(self.state / "agy-runtime.json")
        self.hosts["agy"] = fresh
        self.assertEqual((await fresh.probe("a"))["status"], "unavailable")
        await AsyncClient(env=self.creds).whoami()
        self.assertEqual((await fresh.probe("a"))["status"], "active")
        self.assertEqual(fresh.cache.stat().st_mode & 0o777, 0o600)

    async def test_local_and_raw_queries(self):
        self.assertEqual(await self.command("--socket", "/unused", "--as", "agy:a", "whoami", "--endpoint"),
                         (0, "agy:a\n", ""))
        self.assertEqual(await self.command("whoami", "--endpoint"), (1, "", ""))
        for cmd, flag in (("name", "--raw"), ("twin", "--endpoint")):
            self.assertEqual(await self.command("--as", "agy:a", cmd, flag), (1, "", ""))
        await self.pair()
        self.calls.clear()
        self.assertEqual(await self.command("--as", "agy:a", "twin", "--endpoint"), (0, "codex:b\n", ""))
        self.assertEqual(await self.command("--as", "agy:a", "name", "--raw"), (0, "gemini\n", ""))
        self.assertEqual(await self.command("name", "get", "gemini", "--raw"), (0, "gemini\n", ""))
        self.assertEqual(await asyncio.to_thread(Client(endpoint="codex:b").my_name), "codex")
        self.assertFalse(self.calls)

    async def test_management_and_live_details(self):
        await self.pair()
        self.assertEqual(await self.a.resolve("@team"), ["agy:a", "codex:b"])
        self.assertEqual((await self.a.my_twin())["status"], "idle")
        self.assertEqual((await self.a.status())["sessions"]["codex:b"]["lastReply"], "完成")
        self.assertTrue((await self.a.models())["harnesses"]["agy"]["available"])
        self.assertEqual(await self.a.groups(), {"team": ["gemini", "codex"]})
        await self.a.unbind_twin()
        self.assertIsNone(await self.b.my_twin())
        await self.a.remove_group("team")
        await self.a.remove_name()
        self.assertIsNone(await self.a.my_name())
        with self.assertRaises(A2AError):
            await self.a.resolve("twin")

    async def test_send_group_snapshot_and_stdin(self):
        await self.pair()
        code, out, err = await self.command("--as", "agy:a", "--json", "send", "-t", "codex", "twin",
                                            "--cc", "@team", "-m", "-", stdin="多行\n消息\n")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(list(json.loads(out)["receipts"]), ["codex:b", "agy:a"])
        head, body = envelope(self.requests("turn/start")[0]["input"][0]["text"])
        self.assertEqual(head, {"to": ["codex:b"], "cc": ["agy:a"], "from": "agy:a",
                                "fromName": "gemini", "twin": True})
        self.assertEqual(body, "多行\n消息\n")
        copy, _ = envelope(json.loads(self.log.read_text())[-1])
        self.assertNotIn("twin", copy)
        self.assertEqual(len(self.requests("turn/start")), 1)

    async def test_human_explicit_self_and_validation(self):
        with self.assertRaises(A2AError):
            await self.human.send("无身份")
        with self.assertRaises(A2AError):
            await self.a.send("错误选择器", to=["codex:b", "unknown"])
        self.assertFalse(self.requests("turn/start"))
        await self.human.send("人类", to="codex:b")
        self.assertIsNone(envelope(self.requests("turn/start")[0]["input"][0]["text"])[0]["from"])
        self.assertEqual((await self.b.send("唤醒"))["receipts"]["codex:b"]["route"], "steer")

    async def test_spawn_twin_and_reply(self):
        await self.a.set_name("gemini")
        async def first(params):
            child = AsyncClient(endpoint="codex:" + params["threadId"])
            self.assertEqual(await child.whoami(), {"endpoint": child.endpoint, "twin": "agy:a", "name": "codex"})
            await child.send("回信", to="twin")
        self.hooks["turn/start"] = first
        result = await self.a.spawn_twin(prompt="你好", name="codex", cwd=self.cwd)
        self.assertEqual(result["delivery"]["status"], "accepted")
        params = self.requests("thread/start")[0]
        self.assertEqual(params["model"], "gpt-6.3-astra")
        self.assertEqual(params["config"], {"model_reasoning_effort": "high"})
        self.assertEqual((await self.a.twin_endpoint()), result["endpoint"])
        reply, _ = envelope(json.loads(self.log.read_text())[-1])
        self.assertTrue(reply["twin"])
        self.assertEqual(reply["fromName"], "codex")
        self.assertTrue(envelope(self.requests("turn/start")[0]["input"][0]["text"])[0]["twin"])

    async def test_reverse_and_explicit_model(self):
        result = await self.b.spawn_twin(cwd=self.cwd)
        self.assertEqual((result["model"], result["effort"]), ("gemini-4-carbon", "high"))
        self.assertEqual(self.requests("CreateConversation")[0]["model"], "gemini-4-carbon-high")
        await self.b.spawn_twin(cwd=self.cwd, model="gemini-4-neon", replace=True)
        self.assertEqual(self.requests("CreateConversation")[-1]["model"], "gemini-4-neon-medium")
        await self.a.spawn_twin(model="m")
        self.assertNotIn("config", self.requests("thread/start")[0])

    async def test_preflight_no_spawn_on_error(self):
        self.transcript("a", [{"model": "flash"}])
        with self.assertRaisesRegex(A2AError, "flash"):
            await self.a.spawn_twin()
        with self.assertRaisesRegex(A2AError, "同宿主"):
            await self.a.spawn_twin(harness="agy")
        await self.b.set_name("taken")
        with self.assertRaisesRegex(A2AError, "占用"):
            await self.a.spawn_twin(model="m", name="taken")
        self.convs["a"]["metadata"]["rootConversationId"] = "p"
        with self.assertRaisesRegex(A2AError, "sub-agent"):
            await self.a.spawn_twin(model="m")
        with self.assertRaisesRegex(A2AError, "sub-agent"):
            await self.b.bind_twin("agy:a")
        self.assertFalse(self.requests("thread/start"))

    async def test_stale_replacement_and_gc(self):
        await self.pair()
        self.threads["b"]["path"] = "/archived_sessions/r"
        self.threads["b"]["status"]["type"] = "notLoaded"
        self.assertEqual((await self.a.send("x", to="twin"))["receipts"]["codex:b"]["status"], "failed")
        result = await self.a.spawn_twin(name="codex")
        self.assertEqual(await self.a.resolve("codex"), [result["endpoint"]])
        self.assertEqual(await self.a.groups(), {"team": ["gemini"]})
        self.rpc_fail["thread/read"] = "no rollout found"
        self.assertIn(result["endpoint"], (await self.a.gc())["unavailable"])
        self.assertEqual(await self.a.twin_endpoint(), result["endpoint"])
        self.rpc_fail.clear()
        del self.threads[result["threadId"]]
        self.assertEqual((await self.a.gc())["removed"][0]["name"], "codex")
        self.assertIsNone(await self.a.twin_endpoint())

    async def test_spawn_commit_failure_keeps_old(self):
        await self.pair()
        with patch.object(Registry, "save", side_effect=OSError("模拟写失败")):
            result = await self.a.spawn_twin(prompt="不可送达", replace=True)
        self.assertEqual(result["cleanup"]["status"], "accepted")
        self.assertTrue(self.threads[result["threadId"]]["archived"])
        self.assertFalse(self.requests("turn/start"))
        self.assertEqual(await self.a.twin_endpoint(), "codex:b")

    async def test_spawn_post_commit_unknown(self):
        self.disconnect.add("turn/start")
        code, text, err = await self.command("--as", "agy:a", "--json", "twin", "spawn", "-m", "首投")
        result = json.loads(text)
        self.assertEqual((code, result["delivery"]["status"]), (1, "unknown"))
        self.assertIn("不要重复", err)
        self.assertEqual(await self.a.twin_endpoint(), result["endpoint"])
        self.assertFalse(self.requests("thread/archive"))

    async def test_archive_preflight_self_active_unavailable(self):
        await self.pair()
        with self.assertRaisesRegex(A2AError, "自身"):
            await self.a.archive("twin", force=True)
        with self.assertRaisesRegex(A2AError, "active"):
            await self.human.archive("codex")
        self.rpc_fail["GetConversation"] = "unauthorized"
        with self.assertRaisesRegex(A2AError, "unavailable"):
            await self.human.archive("codex", force=True)
        self.assertFalse(self.requests("thread/archive"))
        self.assertFalse(self.requests("UpdateConversation"))
        self.assertEqual(await self.b.twin_endpoint(), "agy:a")

    async def test_archive_both(self):
        await self.pair()
        self.convs["a"] = conversation("a")
        result = await self.human.archive("gemini", "@team")
        self.assertEqual(len(result["removed"]), 2)
        self.assertTrue(self.convs["a"]["annotations"]["archived"])
        self.assertTrue(self.threads["b"]["archived"])
        self.assertEqual(await self.a.groups(), {})
        self.assertEqual((await self.a.status())["sessions"], {})

    async def test_archive_twin_only(self):
        await self.pair()
        await self.a.archive_twin()
        self.assertFalse(self.requests("UpdateConversation"))
        self.assertEqual(await self.a.groups(), {"team": ["gemini"]})
        self.assertIsNone(await self.a.twin_endpoint())

    async def test_archive_partial_failure(self):
        await self.pair()
        self.convs["a"] = conversation("a")
        self.disconnect.add("thread/archive")
        result = await self.human.archive("gemini")
        self.assertEqual(result["receipts"]["codex:b"]["status"], "unknown")
        self.assertIsNone(await self.b.twin_endpoint())
        self.assertEqual(await self.a.groups(), {"team": ["codex"]})
        self.assertEqual(await self.b.my_name(), "codex")

    async def test_concurrent_spawn_only_creates_once(self):
        entered, resume = asyncio.Event(), asyncio.Event()

        async def pause(params):
            entered.set()
            await resume.wait()

        self.hooks["thread/start"] = pause
        async with asyncio.timeout(3):
            first = asyncio.create_task(self.a.spawn_twin(name="one"))
            await entered.wait()
            try:
                second = asyncio.create_task(self.a.spawn_twin(name="two"))
                self.assertIsNone(await self.a.twin_endpoint())
                self.assertTrue(self.service.write_lock.locked())
            finally:
                resume.set()
            result = await first
            with self.assertRaisesRegex(A2AError, "已有 twin"):
                await second
        self.assertEqual(len(self.requests("thread/start")), 1)
        self.assertEqual(await self.a.twin_endpoint(), result["endpoint"])

    async def test_first_delivery_handoff(self):
        entered, resume, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def pause(params):
            entered.set()
            await resume.wait()

        self.hooks["turn/start"] = pause
        async with asyncio.timeout(3):
            spawn = asyncio.create_task(self.a.spawn_twin(prompt="首条", name="partner"))
            await entered.wait()
            try:
                ep = await self.a.twin_endpoint()
                self.assertFalse(self.service.write_lock.locked())
                self.assertTrue(self.service.lock(ep).locked())
                await self.a.set_name("other")
                original = self.service.lock

                def observe(target):
                    queued.set()
                    return original(target)

                # 精确等到第二条消息开始取目标锁, 不用 sleep 推测调度进度.
                with patch.object(self.service, "lock", observe):
                    send = asyncio.create_task(self.a.send("后续", to="partner"))
                    await queued.wait()
                    self.assertFalse(send.done())
                    self.assertEqual(len(self.requests("turn/start")), 1)
            finally:
                resume.set()
            self.assertEqual((await spawn)["delivery"]["route"], "start")
            self.assertEqual((await send)["receipts"][ep]["route"], "steer")
            self.assertEqual(envelope(self.requests("turn/steer")[0]["input"][0]["text"])[1], "后续")

    async def test_archive_excludes_send_until_commit(self):
        await self.pair()
        self.convs["a"] = conversation("a")
        entered, resume, queued = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def pause(params):
            entered.set()
            await resume.wait()

        self.hooks["thread/archive"] = pause
        async with asyncio.timeout(3):
            archive = asyncio.create_task(self.human.archive("codex"))
            await entered.wait()
            try:
                self.assertTrue(self.service.lock("agy:a").locked())
                self.assertTrue(self.service.lock("codex:b").locked())
                original = self.service.lock

                def observe(target):
                    queued.set()
                    return original(target)

                with patch.object(self.service, "lock", observe):
                    send = asyncio.create_task(self.human.send("排队", to="codex"))
                    await queued.wait()
                    self.assertFalse(send.done())
                    self.assertFalse(self.requests("turn/start"))
            finally:
                resume.set()
            await archive
            self.assertEqual((await send)["receipts"]["codex:b"]["status"], "failed")
            self.assertFalse(self.requests("turn/start"))

    async def test_archive_rechecks_external_activity(self):
        await self.pair()
        self.convs["a"] = conversation("a")

        async def change_status(params):
            if len(self.requests("thread/read")) == 2:
                self.threads["b"] = thread("b", "active")

        self.calls.clear()
        self.hooks["thread/read"] = change_status
        result = await self.human.archive("codex")
        self.assertEqual(result["receipts"]["codex:b"]["status"], "failed")
        self.assertFalse(self.requests("thread/archive"))
        self.assertFalse(self.requests("turn/interrupt"))
        self.assertEqual(await self.a.groups(), {"team": ["codex"]})

    async def test_group_names_match_response_keys(self):
        await self.a.set_name("gemini")
        for group in ("receipts", "delivery", "status"):
            await self.a.set_group(group, ["gemini"])
        code, out, err = await self.command("group", "ls")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("receipts", out)

    async def test_hot_config_fixed_model(self):
        self.config.write_text('[models]\nflash="gpt-6.3-astra"')
        await self.b.spawn_twin(cwd=self.cwd)
        self.assertEqual(self.requests("CreateConversation")[0]["model"], "flash")
        self.config.write_text('[models]\npro="gpt-6.3-astra"')
        self.assertEqual((await self.human.models(harness="codex"))["pairing"]["models"], {"pro": "gpt-6.3-astra"})
        with self.assertRaisesRegex(A2AError, "effort"):
            await self.b.spawn_twin(cwd=self.cwd, replace=True, effort="high")
        self.assertEqual(len(self.requests("CreateConversation")), 1)

    async def test_spawn_plain_and_archive_alone(self):
        result = await self.human.spawn(harness="codex", prompt="任务")
        self.assertEqual(result["delivery"]["status"], "accepted")
        self.assertEqual((await self.human.status())["sessions"], {})
        await self.pair()
        await self.human.archive("codex", alone=True)
        self.assertFalse(self.requests("UpdateConversation"))
        self.assertEqual(await self.a.my_name(), "gemini")
        self.assertIsNone(await self.a.twin_endpoint())

    async def test_new_subagent_rejected(self):
        async def mark_native(params):
            self.threads[params["threadId"]]["parentThreadId"] = "b"

        self.hooks["thread/name/set"] = mark_native
        result = await self.a.spawn_twin(prompt="任务")
        self.assertEqual(result["status"], "failed")
        self.assertIn("sub-agent", result["reason"])
        self.assertIsNone(await self.a.twin_endpoint())
        self.assertFalse(self.requests("turn/start"))

    async def test_spawn_name_set_disconnect_reports_known_thread(self):
        self.disconnect.add("thread/name/set")
        result = await self.a.spawn_twin(prompt="任务")
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["endpoint"], "codex:" + result["threadId"])
        self.assertEqual(result["cleanup"]["status"], "accepted")
        self.assertIsNone(await self.a.twin_endpoint())
        self.assertFalse(self.requests("turn/start"))

    async def test_invalid_force_does_not_interrupt(self):
        self.threads["b"] = thread("b", "active")
        with self.assertRaisesRegex(A2AError, "布尔值"):
            await self.human.archive("codex:b", force="false")
        self.assertFalse(self.requests("turn/interrupt"))

    async def test_archive_local_commit_failure_is_visible(self):
        await self.pair()
        with patch.object(Registry, "save", side_effect=OSError("写失败")):
            result = await self.a.archive_twin()
        self.assertEqual(result["receipts"]["codex:b"]["status"], "accepted")
        self.assertIn("写失败", result["registryError"])
        self.assertEqual(await self.a.twin_endpoint(), "codex:b")
        await self.a.gc()
        self.assertIsNone(await self.a.twin_endpoint())

    async def test_global_options_at_each_level(self):
        # 刻意让环境指向不存在的 socket, 确认 --socket 在不同位置都能生效.
        with patch.dict("os.environ", A2A_SOCKET=str(self.root / "unused.sock")):
            code, out, err = await self.command("whoami", "--as", "agy:a", "--socket", str(self.sock), "--json")
            self.assertEqual((code, err, json.loads(out)["endpoint"]), (0, "", "agy:a"))
            code, out, err = await self.command("--as", "agy:a", "twin", "--socket", str(self.sock),
                                                "spawn", "-m", "hi", "--json")
            self.assertEqual((code, err, json.loads(out)["delivery"]["status"]), (0, "", "accepted"))
            code, out, err = await self.command("--json", "name", "--as", "agy:a", "set", "gemini",
                                                "--socket", str(self.sock))
            self.assertEqual((code, err, json.loads(out)["name"]), (0, "", "gemini"))
            code, out, err = await self.command("--socket", str(self.sock), "group", "--json", "set", "team", "gemini")
            self.assertEqual((code, err, json.loads(out)["members"]), (0, "", ["gemini"]))

    async def test_resolve_cli(self):
        await self.pair()
        self.calls.clear()
        self.assertEqual(await self.command("resolve", "@team"), (0, "agy:a\ncodex:b\n", ""))
        self.assertEqual(await self.command("resolve", "twin", "--as", "agy:a"), (0, "codex:b\n", ""))
        code, out, err = await self.command("resolve", "@team", "--json")
        self.assertEqual((code, err, json.loads(out)), (0, "", ["agy:a", "codex:b"]))
        code, out, err = await self.command("resolve", "unknown")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("名字不存在", err)
        self.assertFalse(self.calls)

    async def test_empty_text_and_status_lines(self):
        for args in (("whoami",), ("whoami", "--local"), ("group", "ls"), ("status",)):
            self.assertEqual(await self.command(*args), (0, "无\n", ""))
        self.assertEqual(await self.command("group", "ls", "--json"), (0, "{}\n", ""))
        await self.pair()
        self.transcript("a", [{"type": "PLANNER_RESPONSE", "status": "DONE", "content": "第一行\n第二行"}])
        code, out, err = await self.command("status")
        self.assertEqual((code, err), (0, ""))
        sessions = [line for line in out.splitlines() if line.startswith(("agy:", "codex:"))]
        self.assertEqual(len(sessions), 2)
        self.assertIn("第一行 第二行", sessions[0])
        self.assertIn("codex:b", sessions[1])
        self.assertIn("@team", out)
        _, out, _ = await self.command("status", "--json")
        self.assertEqual(json.loads(out)["sessions"]["agy:a"]["lastReply"], "第一行\n第二行")

    def test_management_help_and_conflicting_twin_options(self):
        for command, actions in (
            ("twin", {"spawn": "互补宿主", "bind": "不唤醒", "unbind": "不归档", "archive": "归档当前拍档"}),
            ("name", {"get": "查询", "set": "登记", "rm": "移除"}),
            ("group", {"ls": "列出", "set": "替换全部成员", "rm": "删除群组"}),
        ):
            for action, meaning in actions.items():
                with self.subTest(command=command, action=action):
                    for args in ([command], [command, action]):
                        out = io.StringIO()
                        with redirect_stdout(out), self.assertRaises(SystemExit) as done:
                            cli.main([*args, "-h"])
                        self.assertEqual(done.exception.code, 0)
                        self.assertIn(meaning, out.getvalue())
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            cli.main(["twin", "--full", "--endpoint"])
        self.assertEqual(error.exception.code, 2)

    async def test_unnamed_status_and_twin_reply_lengths(self):
        code, out, err = await self.command("--as", "codex:b", "twin", "--full", "bind", "agy:a")
        self.assertEqual((code, err), (0, ""))
        self.assertFalse(self.log.exists())
        reply = "第一行\n  第二行 " + "字" * 1100 + "\n最后一行"
        self.transcript("a", [{"type": "PLANNER_RESPONSE", "status": "DONE", "content": reply}])
        summary = " ".join(reply.split())
        _, out, _ = await self.command("status", "agy:a")
        self.assertEqual(out.splitlines()[0], "agy:a  -  active  -  -  " + summary[:77] + "...")
        args = ("twin", "--as", "codex:b")
        _, out, _ = await self.command(*args)
        self.assertIn("lastReply " + summary[:117] + "...\n", out)
        self.assertNotIn("最后一行", out)
        self.assertIn("lastReply " + reply + "\n", (await self.command(*args, "--full"))[1])
        self.assertEqual(json.loads((await self.command(*args, "--json"))[1])["lastReply"], reply[:1000])
        with self.assertRaisesRegex(A2AError, "full"):
            await self.b._request("twin", get=True, full="yes")

        # Codex 也必须在宿主读取处解除 1000 字限制, 保留换行和原始缩进.
        original = self.response
        def respond(method, params):
            if method == "thread/items/list":
                return {"data": [{"completedAtMs": 1, "item": {"type": "agentMessage", "text": reply}}]}
            return original(method, params)
        with patch.object(self, "response", respond):
            _, out, _ = await self.command("twin", "--as", "agy:a", "--full", "--json")
            self.assertEqual(json.loads(out)["lastReply"], reply)
            self.assertEqual((await self.a.my_twin())["lastReply"], reply[:1000])

    async def test_compact_models_and_original_json(self):
        code, out, err = await self.command("models")
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.startswith("pair  gemini-4-carbon <-> gpt-6.3-astra\n"))
        self.assertIn("effort  agy_to_codex  low->low", out)
        self.assertIn("xhigh->high", out)
        self.assertIn("agy  gemini-4-carbon  efforts=low,medium,high  default=medium", out)
        self.assertIn("codex  m2  efforts=-  default=-", out)
        self.assertEqual(json.loads((await self.command("models", "--json"))[1]), await self.a.models())
        self.rpc_fail["model/list"] = "denied"
        _, out, _ = await self.command("models", "--harness", "codex")
        self.assertIn("codex  不可用:", out)
        self.assertIn("denied", out)
        self.assertNotIn("\nagy  ", out)

    async def test_twin_detail_and_registry_only(self):
        await self.pair()
        self.transcript("a", [{"type": "PLANNER_RESPONSE", "status": "DONE", "content": "来自 AGY",
                               "model": "gemini-4-carbon-high"}])
        self.calls.clear()
        self.assertEqual(await self.b.twin_endpoint(), "agy:a")
        self.assertEqual(await self.a.my_twin(inspect=False), {"endpoint": "codex:b", "name": "codex"})
        self.assertFalse(self.calls)
        info = await self.b.my_twin()
        self.assertEqual((info["model"], info["effort"], info["lastReply"]), ("gemini-4-carbon", "high", "来自 AGY"))
        code, out, err = await self.command("twin", "--as", "agy:a", "--json")
        self.assertEqual((code, err, json.loads(out)["lastReply"]), (0, "", "完成"))

    async def test_agy_project_rejected_before_create(self):
        projects = self.root / ".gemini/config/projects"
        (projects / (self.root.name + ".json")).unlink()
        with self.assertRaises(A2AError) as caught:
            await self.human.spawn(harness="agy", cwd=self.root)
        self.assertEqual((caught.exception.status, caught.exception.code), (400, "invalid_request"))
        self.assertEqual(str(caught.exception), f"没有包含 {self.root} 的 AGY project")
        self.assertFalse(self.requests("CreateConversation"))
