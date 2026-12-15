"""闹钟时间解析, 严格持久化, 重启恢复, 双宿主调度与防诈尸测试."""

import asyncio
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from a2a import A2AError, AsyncClient, Client
from a2a import cli
from a2a.alarm import AlarmStore, build_alarm, iso_time, parse_duration, parse_timestamp
from a2a.daemon import serve
from a2a.meter import make_quota, make_window
from fakes import Hosts, conversation, thread


def envelope(text):
    marker, head, body = text.split("\n", 2)
    assert marker == "[a2a]"
    return json.loads(head), body[1:]


class AlarmStoreTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "alarms.json"

    def test_legacy_wild_and_strict_schema(self):
        item = build_alarm(target="agy:a", creator=None, delay="1h", wild=True)
        legacy = item.copy()
        del legacy["wild"]
        for row in (item, legacy):
            self.path.write_text(json.dumps({"version": 1, "alarms": [row]}))
            self.assertIs(AlarmStore(self.path).list_views()[0]["wild"], row.get("wild", False))
        for edit in ({"wild": 1}, {"wild": "false"}, {"wild": None}, {"unexpected": False}):
            self.path.write_text(json.dumps({"version": 1, "alarms": [{**item, **edit}]}))
            with self.assertRaises(ValueError):
                AlarmStore(self.path)
        with self.assertRaises(ValueError):
            build_alarm(target="agy:a", creator=None, delay="1h", wild=1)

    def test_durations_timestamps_and_bounds(self):
        self.assertAlmostEqual(parse_duration("500ms"), 0.5)
        self.assertAlmostEqual(parse_duration("1h30m10s"), 5410.0)
        self.assertAlmostEqual(parse_duration("1d"), 86400.0)
        for bad in ("", "30", "0s", "-5m", "10x", "1h 2m"):
            with self.assertRaises(ValueError):
                parse_duration(bad)
        for bad in ("", "not-a-date", "2026-12-15T09:00:00"):
            with self.assertRaises(ValueError):
                parse_timestamp(bad)

        now = 1797240000.0
        future = iso_time(now + 120)
        past = iso_time(now - 10)
        for kwargs in (
            dict(),
            dict(every="10s"),
            dict(delay="10s", at=future),
            dict(delay="10s", count=2),
            dict(delay="10s", every="10s"),
            dict(at=past),
            dict(every="10s", count=0),
            dict(every="10s", count=True),
            dict(every="10s", until=past),
            dict(every="200s", until=future),
            dict(delay="10s", body="   "),
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                build_alarm(target="codex:b", creator="codex:b", now=now, **kwargs)

    def test_strict_load_and_restart_recovery(self):
        now = 1797240000.0
        store = AlarmStore(self.path)
        oneshot = build_alarm(target="codex:b", creator="codex:b", delay="10s", body="单次", now=now)
        periodic = build_alarm(target="agy:a", creator="agy:a", every="30s", count=5, body="周期", now=now)
        expiring = build_alarm(target="agy:a", creator=None, every="20s", until=iso_time(now + 45), now=now)
        for item in (oneshot, periodic, expiring):
            store.add(item)
        store.save()
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

        # 重启时已过期的单次和超出 until 的周期直接清理, 未到期的周期跳到下一个未来点.
        reloaded = AlarmStore(self.path)
        self.assertTrue(reloaded.recover_after_restart(now + 65))
        views = reloaded.list_views()
        self.assertEqual([v["id"] for v in views], [periodic["id"]])
        self.assertAlmostEqual(views[0]["nextFireAt"], now + 90)
        self.assertEqual(views[0]["fired"], 0)

        for broken in (
            {"version": 2, "alarms": []},
            {"version": 1, "alarms": [{}]},
            {"version": 1, "alarms": [{**periodic, "every": None, "count": 2}]},
            {"version": 1, "alarms": [{**periodic, "count": None, "until": None}]},
            {"version": 1, "alarms": [periodic, periodic]},
        ):
            self.path.write_text(json.dumps(broken))
            with self.assertRaises(ValueError):
                AlarmStore(self.path)


class AlarmDaemonTest(Hosts):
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

    async def test_periodic_count_and_oneshot_across_harnesses(self):
        delivered = asyncio.Event()

        async def on_codex_deliver(params):
            if len(self.requests("turn/start")) + len(self.requests("turn/steer")) >= 2:
                delivered.set()

        self.hooks["turn/start"] = on_codex_deliver
        self.hooks["turn/steer"] = on_codex_deliver
        await self.b.set_name("worker")

        created = await self.b.set_alarm(every="30ms", count=2, message="检查进度")
        self.assertEqual((created["target"], created["everyText"], created["count"]), ("codex:b", "0.03s", 2))
        await asyncio.wait_for(delivered.wait(), timeout=3)
        # 等待第二次投递收尾落盘后, 活跃列表应自动归零.
        for _ in range(50):
            if not await self.b.alarms():
                break
            await asyncio.sleep(0.01)
        self.assertEqual(await self.b.alarms(), [])

        sent = [self.requests("turn/start")[0]["input"][0]["text"],
                self.requests("turn/steer")[0]["input"][0]["text"]]
        h1, b1 = envelope(sent[0])
        h2, b2 = envelope(sent[1])
        self.assertEqual((b1, b2), ("检查进度", "检查进度"))
        self.assertEqual((h1["alarm"]["seq"], h2["alarm"]["seq"]), (1, 2))
        self.assertEqual((h1["fromName"], h1["to"]), ("worker", ["codex:b"]))

        # AGY 会话单次延时唤醒 (stdin CLI 入口).
        code, out, err = await self.command("--as", "agy:a", "--json", "alarm", "set",
                                            "--in", "25ms", "-m", "-", stdin="AGY 唤醒")
        self.assertEqual((code, err), (0, ""))
        aid = json.loads(out)["id"]
        for _ in range(100):
            if self.log.exists() and aid in self.log.read_text():
                break
            await asyncio.sleep(0.01)
        head, body = envelope(json.loads(self.log.read_text().splitlines()[-1])[-1])
        self.assertEqual((head["alarm"]["id"], head["alarm"]["count"], body), (aid, 1, "AGY 唤醒"))

    async def test_preflight_scoping_cancel_and_archive_cascade(self):
        await self.a.set_name("gemini")
        await self.b.set_name("codex")
        self.threads["dead"] = {**thread("dead"), "archived": True}
        with self.assertRaisesRegex(A2AError, "archived"):
            await self.human.set_alarm(to="codex:dead", delay="10m")

        first = await self.a.set_alarm(delay="1h", message="A 的闹钟")
        second = await self.b.set_alarm(every="10m", until=(datetime.now().astimezone() + timedelta(hours=2)).isoformat())

        # 调用方默认只看和只清自己的闹钟; --all 或无身份终端查看全局.
        self.assertEqual([r["id"] for r in await self.a.alarms()], [first["id"]])
        self.assertEqual({r["id"] for r in await self.a.alarms(all=True)}, {first["id"], second["id"]})
        self.assertEqual({r["id"] for r in await self.human.alarms()}, {first["id"], second["id"]})

        code, out, err = await self.command("--as", "agy:a", "alarm")
        self.assertEqual((code, err), (0, ""))
        self.assertIn(first["id"], out)
        self.assertNotIn(second["id"], out)

        with self.assertRaisesRegex(A2AError, "不存在"):
            await self.a.cancel_alarm("deadbeef")
        self.assertEqual([r["id"] for r in (await self.a.cancel_alarm(all=True))["cancelled"]], [first["id"]])
        self.assertEqual([r["id"] for r in await self.b.alarms()], [second["id"]])

        # 归档目标会话时自动级联清理其闹钟.
        await self.human.archive("codex")
        self.assertEqual(await self.human.alarms(), [])

    async def test_external_archive_purges_on_fire_without_resurrection(self):
        fired = asyncio.Event()
        original = self.service._fire_due_alarm

        async def tracked(item):
            await original(item)
            fired.set()

        with patch.object(self.service, "_fire_due_alarm", tracked):
            await self.b.set_alarm(every="30ms", count=3, message="防诈尸")
            self.threads["b"]["path"] = "/archived_sessions/b.jsonl"
            self.threads["b"]["status"]["type"] = "notLoaded"
            await asyncio.wait_for(fired.wait(), timeout=3)

        self.assertFalse(self.requests("thread/resume"))
        self.assertFalse(self.requests("turn/start"))
        self.assertEqual(await self.human.alarms(), [])

    async def test_sync_client_and_cli_empty(self):
        self.assertEqual(await self.command("--as", "codex:b", "alarm", "ls"), (0, "无\n", ""))
        sync = Client(endpoint="codex:b")
        created = await asyncio.to_thread(sync.set_alarm, delay="2h", message="同步客户端")
        self.assertEqual(len(await asyncio.to_thread(sync.alarms)), 1)
        await asyncio.to_thread(sync.cancel_alarm, created["id"])
        self.assertEqual(await asyncio.to_thread(sync.alarms), [])

    async def test_wild_cli_and_target_advice(self):
        with self.assertRaises(A2AError):
            await self.b.set_alarm(delay="1h", wild="false")
        code, out, err = await self.command("--as", "codex:b", "alarm", "set", "--wild", "--in", "15m",
                                            "-m", "单次", "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(json.loads(out)["wild"])
        self.assertIn("wild", (await self.command("--as", "codex:b", "alarm", "ls"))[1])
        await self.b.cancel_alarm(json.loads(out)["id"])

        await self.a.bind_twin("codex:b")
        self.limits["rateLimits"]["primary"]["usedPercent"] = 91
        now = self.service.clock()
        self.service.clock = lambda: now
        done = asyncio.Event()
        original = self.service._fire_due_alarm
        async def track(item):
            await original(item)
            done.set()
        with patch.object(self.service, "_fire_due_alarm", track):
            code, out, err = await self.command("--as", "agy:a", "--json", "alarm", "set", "--wild",
                                                "--every", "30m", "--count", "2", "-t", "twin", "-m", "原文")
            self.assertEqual((code, err), (0, ""))
            self.assertTrue(json.loads(out)["wild"])
            now += 1800
            self.service.alarm_wake.set()
            await asyncio.wait_for(done.wait(), 3)
            self.assertEqual(set(self.service.quota_cache), {"codex", "agy"})
            head, body = envelope(self.requests("turn/start")[0]["input"][0]["text"])
            self.assertTrue(head["alarm"]["wild"])
            self.assertEqual(head["alarm"]["firedAt"], iso_time(now))
            self.assertTrue(head["twin"])
            self.assertTrue(body.startswith("原文\n\n[a2a:quota]\n自身 (codex)  周额度剩余 9.00%, 低于 10% 周额度红线"))
            self.assertIn("\n拍档 (agy)  周额度剩余 90.00% (重置时间未知)\n行动建议: ", body)
            self.assertIn("退出 wild mode", body.splitlines()[-1])
            self.assertEqual(self.service.alarms.list_views()[0]["body"], "原文")

    async def test_wild_same_harness_twin(self):
        self.threads["c"] = thread("c")
        await self.b.bind_twin("codex:c")
        delivered = asyncio.Event()

        async def observe(params):
            delivered.set()

        self.hooks["turn/start"] = observe
        await self.b.set_alarm(delay="10ms", wild=True)
        await asyncio.wait_for(delivered.wait(), 3)
        body = envelope(self.requests("turn/start")[0]["input"][0]["text"])[1]
        self.assertEqual(set(self.service.quota_cache), {"codex"})
        self.assertEqual(len(self.requests("account/rateLimits/read")), 1)
        self.assertEqual(body.count("自身 (codex)"), 1)
        self.assertNotIn("拍档", body)
        self.assertIn("行动建议: 当前额度达到连续安全线", body)

    async def test_wild_unbind_while_waiting_for_lock(self):
        self.threads["c"] = thread("c")
        await self.b.bind_twin("codex:c")
        waiting, delivered = asyncio.Event(), asyncio.Event()
        original = self.service._fire_due_alarm

        async def track(item):
            waiting.set()
            await original(item)

        async def observe(params):
            delivered.set()

        self.hooks["turn/start"] = observe
        peer = make_quota("agy", weekly=make_window(2, None))
        with patch.object(self.service, "_fire_due_alarm", track), patch.object(self.agy, "quota", return_value=peer):
            async with self.service.lock("codex:b"):
                await self.b.set_alarm(delay="10ms", wild=True)
                await asyncio.wait_for(waiting.wait(), 3)
                self.assertNotIn("agy", self.service.quota_cache)
                await self.b.unbind_twin()
            await asyncio.wait_for(delivered.wait(), 3)
        body = envelope(self.requests("turn/start")[0]["input"][0]["text"])[1]
        self.assertIn("拍档 (agy)  周额度剩余 2.00%, 低于 10% 周额度红线", body)
        self.assertIn("行动建议: 当前额度达到连续安全线", body)
        self.assertNotIn("退出 wild mode", body)
        self.assertEqual(len(self.requests("account/rateLimits/read")), 1)

    async def test_slow_wild_does_not_block_ordinary_or_resurrect_cancelled(self):
        entered, resume, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()
        peer_entered = asyncio.Event()
        async def peer_quota():
            peer_entered.set()
            return make_quota("agy", weekly=make_window(90, None))
        async def pause(params):
            entered.set()
            await resume.wait()
        async def observe(params):
            delivered.set()
        self.hooks["account/rateLimits/read"] = pause
        self.hooks["turn/start"] = observe
        self.hooks["turn/steer"] = observe
        async with asyncio.timeout(3):
            self.enterContext(patch.object(self.agy, "quota", peer_quota))
            first = await self.b.set_alarm(delay="10ms", wild=True, message="取消")
            try:
                # 两宿主冷缓存同时发起刷新, 不等待首个查询完成.
                await asyncio.gather(entered.wait(), peer_entered.wait())
                self.assertFalse(self.service.lock("codex:b").locked())
                await self.b.set_alarm(delay="10ms", wild=True, message="保留")
                await self.b.set_alarm(delay="20ms", message="普通")
                await delivered.wait()
                delivered.clear()
                await self.b.cancel_alarm(first["id"])
                self.assertEqual(envelope(self.requests("turn/start")[0]["input"][0]["text"])[1], "普通")
            finally:
                resume.set()
            await delivered.wait()
            text = self.requests("turn/steer")[0]["input"][0]["text"]
            self.assertTrue(envelope(text)[1].startswith("保留\n\n[a2a:quota]"))
            self.assertEqual(len(self.requests("account/rateLimits/read")), 1)

    async def test_cancel_while_waiting_for_lock(self):
        waiting, finished = asyncio.Event(), asyncio.Event()
        original = self.service._fire_due_alarm
        async def observe(item):
            waiting.set()
            await original(item)
            finished.set()
        async with asyncio.timeout(3):
            with patch.object(self.service, "_fire_due_alarm", observe):
                async with self.service.lock("codex:b"):
                    alarm = await self.b.set_alarm(delay="10ms", wild=True)
                    await waiting.wait()
                    await self.b.cancel_alarm(alarm["id"])
                await finished.wait()
            self.assertFalse(self.requests("turn/start"))

    async def test_host_returns_expired_quota(self):
        self.limits["rateLimits"]["primary"].update(resetsAt=1, usedPercent=99)
        delivered = asyncio.Event()
        async def observe(params):
            delivered.set()
        self.hooks["turn/start"] = observe
        await self.b.set_alarm(delay="10ms", wild=True)
        await asyncio.wait_for(delivered.wait(), 3)
        text = self.requests("turn/start")[0]["input"][0]["text"]
        self.assertIn("无法读取额度", text)
        self.assertNotIn("退出 wild mode", text)
        self.assertEqual(len(self.requests("account/rateLimits/read")), 1)
