"""额度阈值, 宿主协议, 缓存生命周期与发信联动."""

import asyncio
from contextlib import redirect_stdout
from datetime import datetime
import io
import json
import math
import sys
import time
import unittest
from unittest.mock import AsyncMock, patch

from a2a import A2AError, AsyncClient, Client, cli
from a2a.daemon import serve
from a2a.meter import (CommandFailed, collect_host_resources, command_output, diagnostic, evaluate_quota_advice,
                       format_wild_quota_block, make_quota, make_window, window_safety)
from fakes import Hosts

RPC = "account/rateLimits/read"


def quota(h, pct, reset=None):
    return make_quota(h, weekly=make_window(pct, reset))


class SafetyTest(unittest.TestCase):
    def test_reserves_and_exact_minutes(self):
        for h, kind, period, rate in (("agy", "weekly", 86400, 5), ("codex", "weekly", 86400, 10),
                                      ("agy", "fiveHour", 3600, 10), ("codex", "fiveHour", 3600, 10)):
            with self.subTest(h=h, kind=kind):
                at = 10 * period / rate
                for extra, wait in ((0, 0), (0.5, 1), (60, 1), (60.5, 2)):
                    row = window_safety(h, kind, make_window(10, at + extra), 0)
                    self.assertEqual((row["belowSafety"], row["waitMinutes"]), (extra > 0, wait))
                self.assertEqual(window_safety(h, kind, make_window(0, 0), 1)["safePct"], 0)
                self.assertIsNone(window_safety(h, kind, make_window(0, None), 1))

    def test_exit_priority_and_unknown(self):
        def advise(weekly, short):
            q = make_quota("agy", weekly=weekly, fiveHour=short)
            return evaluate_quota_advice(wild=True, target_harness="agy", quotas={"agy": q}, now=0)

        self.assertIn("退出 wild mode", advise(make_window(9.9999, None), make_window(0, 3600)))
        both = advise(make_window(10, 2 * 86400 + 120), make_window(0, 3600))
        self.assertIn("等待 60 分钟", both)
        self.assertNotIn("退出", both)
        self.assertIn("周额度未知", advise(None, make_window(0, 3600)))
        self.assertIn("重置时间未知", advise(make_window(40, None), make_window(70, 3600)))
        self.assertIn("5h重置时间未知", advise(make_window(40, 86400), make_window(70, None)))
        self.assertIn("无法读取", advise(None, None))
        self.assertIn("可自由", advise(make_window(10, 2 * 86400), make_window(10, 3600)))

    def test_rounded_safety_boundary(self):
        def advise(pct, safe):
            q = quota("codex", pct, safe * 8640)
            return evaluate_quota_advice(wild=True, target_harness="codex", quotas={"codex": q}, now=0)

        self.assertIn("剩余 <35.00%, 低于安全线 35.00%", advise(34.999, 35))
        self.assertIn("略低于安全线", advise(35.001, 35.002))
        self.assertIn("可自由", advise(35, 35))

        q = make_quota("agy", weekly=make_window(40, 86400), fiveHour=make_window(9.999, 9.998 * 360))
        block = format_wild_quota_block({"agy": q}, "agy", 0)
        self.assertIn("5h额度剩余 <10%, 达到安全线 (约 10.00%)", block)
        self.assertIn("可自由", block)

    def test_wild_peer_facts_do_not_change_advice(self):
        own = quota("agy", 20, 3 * 86400)
        expected = evaluate_quota_advice(wild=True, target_harness="agy", quotas={"agy": own}, now=0)
        self.assertIn("可自由", expected)
        for pct, safe, fact in (
            (9.999, 5, "剩余 <10%, 低于 10% 周额度红线"),
            (10, 10, "剩余 10.00%, 达到安全线 10.00%"),
            (34.999, 35, "剩余 <35.00%, 低于安全线 35.00%"),
            (35.001, 35.002, "略低于安全线 (约 35.00%)"),
        ):
            with self.subTest(pct=pct):
                peer = make_quota("codex", weekly=make_window(pct, safe * 8640), fiveHour=make_window(3, 3600))
                block = format_wild_quota_block({"codex": peer, "agy": own}, "agy", 0)
                first, second, advice = block.splitlines()
                self.assertEqual(first, "自身 (agy)  周额度剩余 20.00%, 高于安全线 15.00% (约 4320 分钟后重置)")
                self.assertTrue(second.startswith("拍档 (codex)  周额度"))
                self.assertIn(fact, second)
                self.assertIn("5h额度剩余 3.00%, 低于安全线 10.00% (约 60 分钟后重置)", second)
                self.assertNotIn("退出", block)
                self.assertNotIn("等待", block)
                self.assertEqual(advice, expected)

    def test_wild_unavailable_peer(self):
        quotas = {"codex": quota("codex", 90, 86400), "agy": make_quota("agy", reason="查询失败")}
        block = format_wild_quota_block(quotas, "codex", 0)
        self.assertEqual(block.splitlines()[1], "拍档 (agy)  无法读取额度 (查询失败)")
        self.assertIn("可自由", block.splitlines()[-1])

    def test_strict_thresholds_and_self(self):
        for pct, warn in ((4.9999, True), (5, False), (10, False)):
            note = evaluate_quota_advice(wild=False, source_harness="agy", target_harness="agy",
                                         quotas={"agy": quota("agy", pct)})
            self.assertEqual(bool(note), warn)
            if note:
                self.assertEqual(note.count("agy"), 1)
                self.assertNotIn("退出", note)
        for value in (math.nan, math.inf, True, -0.01, "0", 100.01):
            with self.assertRaises(ValueError):
                make_window(value, None)


class ProtocolTest(Hosts):
    async def test_usage_env_and_fast_retry(self):
        allowed = ("XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
                   "DBUS_SESSION_BUS_ADDRESS", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                   "http_proxy", "https_proxy", "all_proxy", "no_proxy")
        self.agy.env.update({key: "test" for key in allowed})
        self.agy.env.update(ANTIGRAVITY_CONVERSATION_ID="a", CODEX_HOME="unrelated", OTHER_SECRET="private")
        with patch("a2a.agy.command_output", side_effect=[OSError("EOF"), self.usage.read_bytes()]) as run, \
                patch("a2a.agy.asyncio.sleep") as sleep:
            self.assertTrue((await self.agy.quota())["available"])
        sleep.assert_awaited_once_with(0.5)
        self.assertEqual(run.await_count, 2)
        for call in run.await_args_list:
            self.assertEqual(call.kwargs["timeout"], 25)
            env = call.kwargs["env"]
            self.assertTrue(all(env[k] == "test" for k in allowed))
            self.assertFalse(any(k.startswith(("ANTIGRAVITY_", "CODEX_", "OTHER_")) for k in env))

    async def test_usage_retry_limits(self):
        with patch("a2a.agy.command_output", side_effect=CommandFailed("usage 退出码 1: EOF")) as run, \
                patch("a2a.agy.asyncio.sleep"):
            self.assertEqual((await self.agy.quota())["reason"], "usage 退出码 1: EOF")
            self.assertEqual(run.await_count, 2)
        with patch("a2a.agy.command_output", side_effect=TimeoutError) as run:
            self.assertEqual((await self.agy.quota())["reason"], "usage 查询超时 (25s)")
            run.assert_awaited_once()
        with patch("a2a.agy.command_output", return_value=b"not json") as run:
            self.assertIn("JSONDecodeError", (await self.agy.quota())["reason"])
            run.assert_awaited_once()
        with patch("a2a.agy.command_output", side_effect=OSError("EOF")) as run, \
                patch("a2a.agy.asyncio.get_running_loop") as loop:
            loop.return_value.time.side_effect = [0, 5]
            self.assertIn("OSError", (await self.agy.quota())["reason"])
            run.assert_awaited_once()

    async def test_command_error_tail_and_redaction(self):
        script = r"""
import sys
sys.stderr.write('private' * 50000 + '\n\x1b[31mPlease sign in\x1b[0m\x00\n\n')
sys.exit(1)
"""
        with self.assertRaisesRegex(CommandFailed, "^usage 退出码 1: Please sign in$"):
            await command_output(sys.executable, "-c", script, timeout=3, label="usage")
        for detail in ("Bearer xyz", "token=secret", "api_key=abc", "https://user:pw@host", "x" * 50):
            self.assertEqual(diagnostic("失败", detail), "失败")
        self.assertEqual(diagnostic("失败", "Post https://host/path?key=xyz"), "失败: Post https://host/path")
        self.assertEqual(diagnostic("失败", 'Post "https://service.example.org/api/long": EOF'),
                         '失败: Post "<URL>": EOF')
        self.assertEqual(diagnostic("失败", "短句" * 70), "失败: " + "短句" * 60)

    async def test_agy_exact_group_and_clean_env(self):
        other = {"name": "Claude and GPT models", "buckets": [{"window": "weekly", "remaining_fraction": 0}]}
        weekly = {"window": "weekly", "remaining_fraction": 0.35, "reset_time": "2026-12-17T07:50:45Z"}
        short = {"window": "5h", "remaining_fraction": 0.01, "reset_time": ""}
        group = {"name": "Gemini Models", "buckets": [short, weekly]}
        self.usage.write_text(json.dumps({"command": {"data": {"groups": [other, group]}}}))
        self.agy.env["ANTIGRAVITY_CLI_EXE"] = str(self.usage_cli)
        q = await self.agy.quota(now=20)
        self.assertEqual(q["fetchedAt"], 20)
        self.assertEqual(q["weekly"]["remainingPct"], 35)
        self.assertEqual(datetime.fromisoformat(q["weekly"]["resetAt"]).timestamp(), q["weekly"]["resetsAt"])
        self.assertEqual(q["fiveHour"], make_window(1, None))
        for groups in ([other], [dict(group, buckets=[])], [dict(group, buckets=[dict(weekly, remaining_fraction=2)])]):
            self.usage.write_text(json.dumps({"command": {"data": {"groups": groups}}}))
            self.assertFalse((await self.agy.quota())["available"])
        self.usage.write_text("credential should not leak")
        q = await self.agy.quota()
        self.assertFalse(q["available"])
        self.assertNotIn("credential", q["reason"])
        self.usage_cli.unlink()
        self.assertFalse((await self.agy.quota())["available"])

    async def test_codex_exact_duration_and_bucket_precedence(self):
        weekly = {"windowDurationMins": 10080, "usedPercent": 98.5, "resetsAt": 123}
        short = {"windowDurationMins": 300, "usedPercent": 20}
        for first, second in ((weekly, short), (short, weekly)):
            self.limits["rateLimitsByLimitId"] = {"codex": {"primary": first, "secondary": second}}
            q = await self.codex.quota()
            self.assertEqual(q["weekly"], make_window(1.5, 123))
            self.assertEqual(q["fiveHour"], make_window(80, None))
        self.assertEqual(self.requests(RPC), [{"excludeResetCreditDetails": True}] * 2)
        del self.limits["rateLimitsByLimitId"]
        for change in ({"usedPercent": -1}, {"usedPercent": None}, {"resetsAt": True},
                       {"windowDurationMins": None}, {"windowDurationMins": 1440}, {"windowDurationMins": 60}):
            self.limits["rateLimits"] = {"primary": {**weekly, **change}}
            self.assertFalse((await self.codex.quota())["available"])
        self.rpc_fail[RPC] = "private rpc payload"
        self.assertNotIn("private", (await self.codex.quota())["reason"])

    async def test_gpu_and_command_cleanup(self):
        # 临时 PATH 内没有真实 GPU 工具. 仅通过桩脚本验证采集及降级路径.
        self.assertEqual((await collect_host_resources())["gpus"], [])
        exe = self.root / "nvidia-smi"
        exe.write_text("#!/bin/sh\necho '0, Demo GPU, 10, 20, 30'\n")
        exe.chmod(0o700)
        self.assertEqual((await collect_host_resources())["gpus"][0]["totalMiB"], 20)
        exe.write_text("#!/bin/sh\nexit 1\n")
        self.assertIn("gpuError", await collect_host_resources())
        exe.write_text("#!/bin/sh\nexec /bin/sleep 10\n")
        async with asyncio.timeout(2):
            with self.assertRaises(TimeoutError):
                await command_output(exe, timeout=0.1)
            with self.assertRaises(TimeoutError):
                await command_output(sys.executable, "-c", "import os\nwhile True: os.write(2, b'x'*100000)",
                                     timeout=0.1)

    async def test_shutdown_cancels_inflight_refresh(self):
        entered = asyncio.Event()
        async def slow():
            entered.set()
            await asyncio.Event().wait()
        with patch.object(self.codex, "quota", slow):
            async with serve(self.state, self.sock, adapters=self.hosts) as service:
                service.quota_cache["codex"] = make_quota("codex", fetched_at=0)
                await service.quotas_for(["codex"], blocking=False)
                await asyncio.wait_for(entered.wait(), 2)
                task = service.quota_tasks["codex"]
            self.assertTrue(task.cancelled())
            self.assertEqual(service.quota_tasks, {})


class MeterTest(Hosts):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.now = time.time()
        self.service = await self.enterAsyncContext(serve(
            self.state, self.sock, adapters=self.hosts, clock=lambda: self.now))
        self.a = AsyncClient(endpoint="agy:a")
        self.b = AsyncClient(endpoint="codex:b")

    async def command(self, *args):
        def run():
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cli.main(list(args)), 0)
            return out.getvalue()
        return await asyncio.to_thread(run)

    async def test_meter_views_refresh_cli_cwd(self):
        self.limits["rateLimits"]["primary"].update(usedPercent=95, resetsAt=self.now + 86400)
        with patch("a2a.daemon.collect_host_resources", new_callable=AsyncMock, return_value={}) as resources:
            with patch("a2a.client.os.getcwd", return_value=str(self.cwd)):
                result = await self.b.meter()
            resources.assert_awaited_once_with(self.cwd)
        self.assertEqual(set(result), {"quotas", "resources", "advice"})
        self.assertIn("退出 wild mode", result["advice"])
        self.assertEqual(result["quotas"]["codex"]["weekly"]["safety"]["safePct"], 10)
        self.assertNotIn("safety", self.service.quota_cache["codex"]["weekly"])
        self.now += 120
        human = await asyncio.to_thread(Client().meter)
        self.assertEqual(human["quotas"]["codex"]["weekly"]["safety"]["safePct"], 9.99)
        self.assertIn("如果 agy", human["advice"])
        self.assertIn("如果 codex", human["advice"])
        self.assertNotIn("退出", (await self.a.meter())["advice"])
        self.assertEqual(len(self.requests(RPC)), 1)
        text = await self.command("meter", "--refresh", "--as", "codex:b")
        for field in ("CPU", "GPU", "RAM", "Disk", "安全线", "退出 wild mode"):
            self.assertIn(field, text)
        self.assertEqual(len(self.requests(RPC)), 2)
        self.assertEqual(set(json.loads(await self.command("--json", "meter"))), set(result))
        with self.assertRaises(A2AError):
            await self.b._request("meter", get=True, refresh="yes")

    async def test_weekly_only_plan(self):
        self.limits["rateLimits"]["primary"]["usedPercent"] = 5
        self.limits["rateLimits"]["secondary"] = None
        result = await self.b.meter()
        q = result["quotas"]["codex"]
        self.assertIsNone(q["fiveHour"])
        self.assertIn("可自由推进探索", result["advice"])
        block = format_wild_quota_block({"codex": q}, "codex", self.now)
        self.assertIn("周额度剩余 95.00%", block)
        self.assertNotIn("5h", block)
        text = await self.command("meter", "--as", "codex:b")
        self.assertIn("codex 周  剩余 95.00%", text)
        self.assertNotIn("codex 5h", text)

    async def test_lkg_age_cooldown_explicit_refresh_and_recovery(self):
        start = self.now
        self.limits["rateLimits"]["primary"]["resetsAt"] = start + 86400
        fresh = (await self.b.meter())["quotas"]["codex"]
        self.assertEqual((fresh["stale"], fresh["ageSec"], fresh["refreshError"]), (False, 0, None))
        self.now += 120
        self.rpc_fail[RPC] = "rate limited"
        q = (await self.b.meter(refresh=True))["quotas"]["codex"]
        self.assertTrue(q["available"] and q["stale"])
        self.assertEqual((q["fetchedAt"], q["lastAttemptAt"], q["ageSec"]), (start, self.now, 120))
        self.assertEqual(q["weekly"]["safety"]["safePct"], 9.99)
        self.assertEqual(q["weekly"]["remainingPct"], 90)
        self.assertIsNone(q["reason"])
        message = "缓存 2m 前, 刷新失败: 额度查询被拒绝: rate limited"
        self.assertIn(message, await self.command("meter"))
        self.assertIn(message, format_wild_quota_block({"codex": q}, "codex", self.now))
        self.now += 59
        await self.b.send("冷却期内")
        self.assertEqual(len(self.requests(RPC)), 2)
        self.assertFalse(self.service.quota_tasks)
        self.now += 1
        q = (await self.b.meter())["quotas"]["codex"]
        self.assertEqual((len(self.requests(RPC)), q["ageSec"], q["fetchedAt"]), (3, 180, start))
        del self.rpc_fail[RPC]
        self.limits["rateLimits"]["primary"]["usedPercent"] = 30
        q = (await self.b.meter(refresh=True))["quotas"]["codex"]
        self.assertEqual((len(self.requests(RPC)), q["weekly"]["remainingPct"]), (4, 70))
        self.assertEqual((q["stale"], q["refreshError"], q["fetchedAt"]), (False, None, self.now))

    async def test_lkg_prunes_each_window_even_during_cooldown(self):
        self.limits["rateLimits"]["primary"].update(usedPercent=99, resetsAt=self.now + 10)
        self.limits["rateLimits"]["secondary"] = {
            "windowDurationMins": 300, "usedPercent": 40, "resetsAt": self.now + 20}
        await self.b.meter()
        self.rpc_fail[RPC] = "denied"
        result = await self.b.meter(refresh=True)
        self.assertIn("退出 wild mode", result["advice"])
        self.now += 10
        result = await self.b.meter()
        q = result["quotas"]["codex"]
        self.assertTrue(q["available"] and q["stale"])
        self.assertIsNone(q["weekly"])
        self.assertEqual(q["fiveHour"]["remainingPct"], 60)
        self.assertNotIn("退出 wild mode", result["advice"])
        self.assertNotIn("warnings", await self.b.send("已跨周重置"))
        self.now += 10
        q = (await self.b.meter())["quotas"]["codex"]
        self.assertFalse(q["available"] or q["stale"])
        self.assertIsNone(q["fiveHour"])
        self.assertIn("codex  额度不可用: 额度查询被拒绝: denied", await self.command("meter"))
        self.assertEqual(len(self.requests(RPC)), 4)

    async def test_lkg_age_limit_applies_to_send_and_alarm(self):
        self.limits["rateLimits"]["primary"]["usedPercent"] = 99
        await self.b.meter()
        self.now += 3599
        self.rpc_fail[RPC] = "fail"
        result = await self.b.meter(refresh=True)
        self.assertTrue(result["quotas"]["codex"]["stale"])
        self.assertIn("warnings", await self.b.send("上限内"))
        self.now += 1
        self.assertIsNone(self.service._cached_quota("codex", self.now))
        self.assertNotIn("warnings", await self.b.send("上限外"))
        q = (await self.b.meter())["quotas"]["codex"]
        self.assertFalse(q["available"])
        self.assertIsNone(q["weekly"])
        self.assertEqual(len(self.requests(RPC)), 3)

    async def test_failed_cold_cache_uses_shorter_ttl(self):
        self.service.quota_ttl = 15
        self.rpc_fail[RPC] = "fail"
        await self.b.meter()
        self.now += 14
        await self.b.meter()
        self.assertEqual(len(self.requests(RPC)), 1)
        self.now += 1
        await self.b.meter()
        self.assertEqual(len(self.requests(RPC)), 2)

    async def test_first_send_and_group_warnings(self):
        self.limits["rateLimits"]["primary"]["usedPercent"] = 99
        with patch.object(self.agy, "quota", return_value=quota("agy", 2)):
            result = await self.a.send("原文", to=["codex:b"], cc=["agy:a", "codex:b"])
        self.assertEqual([line.split()[0] for line in result["warnings"]], ["agy", "codex"])
        text = self.requests("turn/start")[0]["input"][0]["text"]
        self.assertTrue(text.endswith("原文\n\n[a2a:quota]\n" + "\n".join(result["warnings"])))
        copy = json.loads(self.log.read_text())[-1]
        self.assertNotIn("codex 周额度", copy)
        self.assertTrue(copy.endswith(result["warnings"][0]))
        human = await AsyncClient().send("人类", to=["codex:b", "agy:a"])
        self.assertEqual(human["warnings"], result["warnings"][::-1])
        cli_text = await self.command("send", "--as", "codex:b", "-m", "低额")
        self.assertIn("accepted", cli_text)
        self.assertEqual(cli_text.splitlines()[-1], result["warnings"][1])

    async def test_single_flight_and_cancelled_waiter(self):
        entered, resume = asyncio.Event(), asyncio.Event()
        async def pause(params):
            entered.set()
            await resume.wait()
        self.hooks[RPC] = pause
        async with asyncio.timeout(3):
            first = asyncio.create_task(self.service.quotas_for(["codex"]))
            await entered.wait()
            self.assertFalse(self.service.write_lock.locked())
            self.assertFalse(self.service.lock("codex:b").locked())
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.assertFalse(self.service.quota_tasks["codex"].done())
            resume.set()
            await self.service.quotas_for(["codex"], refresh=True)
        self.assertEqual(len(self.requests(RPC)), 1)
        self.assertFalse(self.service.quota_tasks)

    async def test_swr_and_reset(self):
        entered, resume = asyncio.Event(), asyncio.Event()
        async def pause(params):
            entered.set()
            await resume.wait()
        self.hooks[RPC] = pause
        self.service.quota_cache["codex"] = make_quota(
            "codex", weekly=make_window(1, self.now + 10), fetched_at=self.now - 180)
        async with asyncio.timeout(3):
            try:
                self.assertIn("warnings", await self.b.send("TTL 过期"))
                await entered.wait()
                self.now += 10
                self.assertNotIn("warnings", await self.b.send("已重置"))
                self.assertNotIn("[a2a:quota]", self.requests("turn/steer")[0]["input"][0]["text"])
                self.assertEqual(len(self.requests(RPC)), 1)
            finally:
                resume.set()
            await self.service.quotas_for(["codex"])
        self.assertEqual(self.service.quota_cache["codex"]["weekly"]["remainingPct"], 90)

    async def test_quota_failure_never_blocks_send(self):
        self.rpc_fail[RPC] = "denied"
        result = await self.b.send("继续")
        self.assertNotIn("warnings", result)
        self.assertEqual(result["receipts"]["codex:b"]["status"], "accepted")
        self.assertFalse(self.service.quota_cache["codex"]["available"])

    async def test_cross_reset_before_ttl_and_no_spawn_note(self):
        self.limits["rateLimits"]["primary"].update(usedPercent=99, resetsAt=self.now + 5)
        self.assertIn("warnings", await self.b.send("低额"))
        self.assertEqual(len(self.requests(RPC)), 1)
        await self.a.spawn(harness="codex", prompt="新任务")
        self.assertTrue(self.requests("turn/start")[-1]["input"][0]["text"].endswith("\n\n新任务"))
        self.now += 5
        self.limits["rateLimits"]["primary"].update(usedPercent=0, resetsAt=self.now + 86400)
        result = await self.b.meter()
        self.assertEqual(len(self.requests(RPC)), 2)
        self.assertEqual(result["quotas"]["codex"]["weekly"]["remainingPct"], 100)
        self.assertNotIn("退出", result["advice"])

    async def test_cold_send_waits_for_both_hosts_before_lock(self):
        entered, resume = asyncio.Event(), asyncio.Event()
        async def wait_for_peer(params):
            entered.set()
            await resume.wait()
        async def other_host():
            await entered.wait()
            self.assertFalse(self.service.lock("codex:b").locked())
            self.assertFalse(self.service.write_lock.locked())
            self.assertFalse(self.requests("turn/start"))
            resume.set()
            return quota("agy", 1)
        self.hooks[RPC] = wait_for_peer
        with patch.object(self.agy, "quota", other_host):
            async with asyncio.timeout(3):
                result = await self.a.send("冷启动", to="codex:b")
        self.assertEqual(len(result["warnings"]), 1)
        self.assertIn("agy 周额度", self.requests("turn/start")[0]["input"][0]["text"])
