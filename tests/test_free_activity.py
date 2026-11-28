import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from lingyu.bot import BotConfig, BotEngine
from lingyu.bot.agent import CodexAgentClient


class FreeActivityConfigTests(unittest.TestCase):
    def test_defaults_are_disabled_with_two_to_six_hour_window(self):
        cfg = BotConfig()
        self.assertFalse(cfg.free_activity_enabled)
        self.assertEqual(cfg.free_activity_interval_min, 7200.0)
        self.assertEqual(cfg.free_activity_interval_max, 21600.0)
        self.assertEqual(cfg.free_activity_target_list(), [])

    def test_targets_and_intervals_are_normalized(self):
        cfg = BotConfig.from_dict(
            {
                "free_activity_enabled": True,
                "free_activity_interval_min": -10,
                "free_activity_interval_max": 30,
                "free_activity_targets": "六竹\n  某个群  \n六竹\n",
            }
        )
        self.assertTrue(cfg.free_activity_enabled)
        self.assertEqual(cfg.free_activity_interval_min, 60.0)
        self.assertEqual(cfg.free_activity_interval_max, 60.0)
        self.assertEqual(cfg.free_activity_target_list(), ["六竹", "某个群"])


class CodexFreeActivityTests(unittest.IsolatedAsyncioTestCase):
    def _client(self, tmp: str, sessions: dict[str, str] | None = None) -> CodexAgentClient:
        mapping = Path(tmp) / "sessions.json"
        mapping.write_text(json.dumps(sessions or {}), encoding="utf-8")
        cfg = BotConfig(
            agent_enabled=True,
            agent_self_reply=True,
            agent_workspace=tmp,
            agent_session_file=str(mapping),
            agent_reply_transport="http",
        )
        return CodexAgentClient(cfg, session_key="wxid_target")

    async def test_missing_thread_is_skipped_without_creating_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp)
            conn = AsyncMock()
            with patch.object(client, "_connection", return_value=conn):
                self.assertFalse(await client.free_activity("六竹"))
            conn.run.assert_not_awaited()
            conn.new_thread.assert_not_awaited()

    async def test_existing_thread_receives_minimal_free_activity_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, {"wxid_target": "thread-1"})
            conn = AsyncMock()
            conn._turns = {}
            with patch.object(client, "_connection", return_value=conn):
                self.assertTrue(await client.free_activity("六竹"))
            conn.run.assert_awaited_once_with(
                "thread-1",
                "[自由活动]\n[wx:私] 六竹\n[r:Http]",
                "",
            )

    async def test_busy_thread_is_not_steered(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(tmp, {"wxid_target": "thread-1"})
            conn = AsyncMock()
            conn._turns = {"thread-1": {"status": "inProgress"}}
            with patch.object(client, "_connection", return_value=conn):
                self.assertFalse(await client.free_activity("六竹"))
            conn.run.assert_not_awaited()


class FreeActivityEngineTests(unittest.IsolatedAsyncioTestCase):
    class _Adapter:
        def search_contact(self, keyword, limit=20):
            if keyword == "六竹":
                return SimpleNamespace(
                    ok=True,
                    candidates=[
                        SimpleNamespace(
                            name="六竹", username="wxid_target", is_group=False
                        )
                    ],
                )
            return SimpleNamespace(ok=True, candidates=[])

    def _engine(self, tmp: str, targets: str) -> BotEngine:
        mapping = Path(tmp) / "sessions.json"
        mapping.write_text(json.dumps({"wxid_target": "thread-1"}), encoding="utf-8")
        cfg = BotConfig(
            agent_enabled=True,
            agent_self_reply=True,
            agent_workspace=tmp,
            agent_session_file=str(mapping),
            free_activity_enabled=True,
            free_activity_targets=targets,
        )
        return BotEngine(self._Adapter(), cfg)

    async def test_target_name_resolves_to_existing_thread(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = self._engine(tmp, "六竹")
            candidates = engine._free_activity_candidates()
        self.assertEqual([(name, is_group) for _, name, is_group in candidates], [("六竹", False)])

    async def test_unknown_target_does_not_resolve(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = self._engine(tmp, "不存在")
            candidates = engine._free_activity_candidates()
        self.assertEqual(candidates, [])

    async def test_loop_waits_before_first_tick(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = self._engine(tmp, "六竹")
            engine._running = True
            sleeps = []
            tick = AsyncMock()

            async def fake_sleep(delay):
                sleeps.append(delay)
                engine._running = False

            with patch("lingyu.bot.engine.asyncio.sleep", side_effect=fake_sleep), patch(
                "lingyu.bot.engine.random.uniform", return_value=123.0
            ), patch.object(engine, "_free_activity_tick", tick):
                await engine._free_activity_loop()

        self.assertEqual(sleeps, [123.0])
        tick.assert_not_awaited()

    async def test_tick_wakes_one_resolved_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = self._engine(tmp, "六竹")
            client = SimpleNamespace(free_activity=AsyncMock(return_value=True))
            with patch.object(
                engine, "_free_activity_candidates", return_value=[(client, "六竹", False)]
            ):
                await engine._free_activity_tick()
        client.free_activity.assert_awaited_once_with("六竹", is_group=False)
