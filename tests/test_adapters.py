import json

from a2a.agy import AgyAdapter, spawn_model, split_model
from fakes import Hosts, conversation, thread


class AdapterTest(Hosts):
    async def test_invalid_json_stays_at_protocol_boundary(self):
        self.invalid_json.update(("GetConversation", "thread/read"))
        self.assertEqual((await self.agy.probe("a"))["status"], "unavailable")
        self.assertEqual((await self.codex.probe("b"))["status"], "unavailable")
        self.invalid_json = {"CreateConversation", "turn/start"}
        result = await self.agy.spawn(cwd=str(self.cwd), title="新会话", model="flash", effort=None)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual((await self.codex.deliver("b", "任务", self.deadline()))["status"], "unknown")

    async def test_codex_create_materialize(self):
        result = await self.codex.spawn(cwd=str(self.cwd), title="新会话", model="m", effort="high")
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(self.requests("thread/name/set"), [{"threadId": result["threadId"], "name": "新会话"}])
        self.assertEqual(self.requests("thread/start"), [{
            "cwd": str(self.cwd), "approvalPolicy": "never", "sandbox": "danger-full-access",
            "model": "m", "config": {"model_reasoning_effort": "high"}}])
        self.assertFalse(self.requests("turn/start"))
        self.assertEqual([m["id"] for m in (await self.codex.list_models())["models"]], ["m1", "m2"])

    async def test_codex_resume_start_steer(self):
        self.threads["b"] = thread("b", "notLoaded")
        result = await self.codex.deliver("b", "启动", self.deadline())
        self.assertEqual(result, {"status": "accepted", "route": "start", "turnId": "t"})
        self.assertEqual(self.requests("thread/resume"), [{"threadId": "b", "excludeTurns": True}])
        self.assertEqual((await self.codex.deliver("b", "继续", self.deadline()))["route"], "steer")
        self.assertEqual(self.requests("turn/steer")[0]["expectedTurnId"], "t")
        self.assertEqual((await self.codex.probe("b", detail=True))["lastReply"], "完成")

    async def test_codex_no_resurrection(self):
        for change in ({"path": "/home/x/archived_sessions/file"}, {"archived": True}):
            self.threads["b"] = {**thread("b", "notLoaded"), **change}
            self.assertEqual((await self.codex.probe("b"))["status"], "archived")
            self.assertEqual((await self.codex.deliver("b", "x", self.deadline()))["status"], "failed")
        self.assertFalse(self.requests("thread/resume"))
        self.assertFalse(self.requests("turn/start"))

    async def test_codex_native_children(self):
        for change in ({"parentThreadId": "p"}, {"canAcceptDirectInput": False}):
            self.threads["b"] = {**thread("b", "notLoaded"), **change}
            self.assertTrue((await self.codex.probe("b"))["isSubagent"])
        self.assertEqual((await self.codex.deliver("b", "x", self.deadline()))["status"], "failed")
        self.assertFalse(self.requests("thread/resume"))

    async def test_codex_missing_unavailable(self):
        self.assertEqual((await self.codex.probe("gone"))["status"], "missing")
        self.rpc_fail["thread/read"] = "no rollout found for thread"
        self.assertEqual((await self.codex.probe("b"))["status"], "unavailable")

    async def test_codex_no_retry_after_disconnect(self):
        self.disconnect.add("turn/start")
        self.assertEqual((await self.codex.deliver("b", "x", self.deadline()))["status"], "unknown")
        self.assertEqual(len(self.requests("turn/start")), 1)
        self.disconnect.clear()
        self.rpc_fail["turn/start"] = "拒绝"
        self.assertEqual((await self.codex.deliver("b", "x", self.deadline()))["status"], "failed")

    async def test_codex_archive_force_only(self):
        self.threads["b"] = thread("b", "active")
        self.assertEqual((await self.codex.archive("b"))["status"], "failed")
        self.assertFalse(self.requests("turn/interrupt"))
        self.assertFalse(self.requests("thread/archive"))
        self.assertEqual((await self.codex.archive("b", force=True))["status"], "accepted")
        self.assertEqual(self.requests("turn/interrupt"), [{"threadId": "b", "turnId": "t"}])

    async def test_agy_no_resurrection_and_cancelling(self):
        self.convs["a"]["annotations"]["archived"] = True
        self.assertEqual((await self.agy.probe("a"))["status"], "archived")
        self.assertEqual((await self.agy.deliver("a", "x", self.deadline()))["status"], "failed")
        self.convs["a"] = conversation("a", "CANCELLING")
        self.assertEqual((await self.agy.probe("a"))["status"], "active")
        self.assertEqual((await self.agy.deliver("a", "x", self.deadline()))["status"], "failed")
        self.assertEqual((await self.agy.archive("a"))["status"], "failed")
        self.assertFalse(self.requests("UpdateConversation"))
        self.assertFalse(self.log.exists())

    async def test_agy_subagent_and_unknown(self):
        for meta in ({"rootConversationId": "other"}, {"parentConversationId": "p"}):
            self.convs["a"]["metadata"] = meta
            self.assertTrue((await self.agy.probe("a"))["isSubagent"])
        self.convs["a"] = conversation("a", "FUTURE")
        self.assertEqual((await self.agy.probe("a"))["status"], "unavailable")
        self.assertEqual((await self.agy.probe("missing"))["status"], "missing")
        self.rpc_fail["GetConversation"] = "bad_gateway"
        self.assertEqual((await self.agy.probe("a"))["status"], "unavailable")

    async def test_agy_cached_creds_and_real_subprocess(self):
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o600)
        adapter = AgyAdapter(self.cache)
        self.assertEqual((await adapter.deliver("a", "hello", self.deadline()))["route"], "steer")
        self.convs["a"] = conversation("a")
        self.assertEqual((await self.agy.deliver("a", "继续", self.deadline()))["route"], "start")
        self.assertEqual(json.loads(self.log.read_text().splitlines()[-1])[-1], "继续")
        self.assertEqual((await self.agy.deliver("a", "FAIL", self.deadline()))["status"], "failed")
        self.assertEqual((await self.agy.deliver("a", "SLEEP", self.deadline(.2)))["status"], "unknown")

    async def test_agy_transcript(self):
        path = self.transcript("a", [{"type": "PLANNER_RESPONSE", "content": "回复", "status": "DONE"},
                                     {"model": "gemini-4-carbon-tiered-low", "padding": "a" * 70000}])
        with path.open("a") as f:
            f.write('{"model":')
        self.assertNotIn("model", await self.agy.probe("a"))
        details = await self.agy.probe("a", detail=True)
        self.assertEqual((details["model"], details["effort"], details["lastReply"]),
                         ("gemini-4-carbon", "low", "回复"))
        self.assertEqual(split_model("gpt-oss-120b-medium"), ("gpt-oss-120b-medium", None))

    async def test_agy_project_and_slugs(self):
        result = await self.agy.spawn(cwd=str(self.cwd), title="子会话", model="gemini-4-neon", effort=None)
        self.assertEqual(result["status"], "accepted")
        self.assertEqual(self.requests("CreateConversation"), [{
            "projectId": self.cwd.name, "title": "子会话", "model": "gemini-4-neon-medium"}])
        for model in ("flash", "pro", "flash_lite", "gpt-oss-120b-medium"):
            self.assertEqual(spawn_model(model, None), (model, model, None))
            with self.assertRaises(ValueError):
                spawn_model(model, "low")
        self.assertTrue((await self.agy.list_models())["available"])
