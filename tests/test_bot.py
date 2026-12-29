"""常驻自动回复 bot 的单元测试。"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

from lingyu.adapters.wechat import (
    WeChatAdapter,
    _looks_like_chat_id,
)
from lingyu.bot import BotConfig, BotEngine
from lingyu.bot import browser as browser_mod
from lingyu.bot import douyin as douyin_mod
from lingyu.bot import xiaohongshu as xhs_mod
from lingyu.bot import engine as engine_mod
from lingyu.bot import links as links_mod
from lingyu.bot import recall as recall_mod
from lingyu.bot.links import LinkInfo, extract_urls, format_link_block
from lingyu.bot.llm import LLMClient, LLMError
from lingyu.schemas import (
    ConnectionState,
    MessageRecord,
    SendResult,
    SendStatus,
    StatusResult,
)


async def _no_wait(_seconds: float) -> None:
    """测试用的「不等待」：发送节奏的数值由 pacing 的用例单独覆盖。"""
    return None


class _EmotionIsolation:
    """每个用例一套独立的情绪状态目录。

    情绪状态是**跨轮持久**的（同一会话越聊越有情绪），共用一个目录会让上一个
    用例的心情影响下一个用例——表现是「同一个用例单跑能过、连跑就挂」。
    """

    def setUp(self):
        super().setUp()
        self._emotion_dir = tempfile.mkdtemp(prefix="lingyu-emotion-")
        os.environ["WECHAT_BOT_EMOTION_DIR"] = self._emotion_dir
        # 情绪决定的发送停顿最长 8 秒，真等会把用例拖成分钟级。
        # 换成「不等」，停顿数值另有用例断言（见 EmotionFlowTests）。
        self._sleep_patch = mock.patch.object(engine_mod, "_sleep", _no_wait)
        self._sleep_patch.start()

    def tearDown(self):
        self._sleep_patch.stop()
        os.environ.pop("WECHAT_BOT_EMOTION_DIR", None)
        shutil.rmtree(self._emotion_dir, ignore_errors=True)
        super().tearDown()


class EngineTestCase(_EmotionIsolation, unittest.TestCase):
    """带情绪状态隔离的同步用例基类。"""


class AsyncEngineTestCase(_EmotionIsolation, unittest.IsolatedAsyncioTestCase):
    """带情绪状态隔离的异步用例基类。"""



# 链接服务默认只放行「媒体站点」链接（购物/新闻等普通网页不解析、不提示），
# 所以链接相关的用例统一用一个真实存在的媒体地址；这些用例都把网络请求与
# 下载替换成了假实现，不会真的访问 B 站。
MEDIA_URL = "https://www.bilibili.com/video/BV1xx411c7mD"


def make_record(
    chat="测试群",
    sender="张三",
    content="你好",
    is_group=True,
    is_at_me=False,
    reply_to_name="",
    message_id="",
    chat_id="",
    image_path="",
) -> MessageRecord:
    return MessageRecord(
        chat=chat,
        sender=sender,
        content=content,
        is_group=is_group,
        is_at_me=is_at_me,
        reply_to_name=reply_to_name,
        message_id=message_id,
        chat_id=chat_id,
        image_path=image_path,
        timestamp=1000.0,
    )


class FakeAdapter:
    """仅实现 BotEngine 依赖的适配层接口。"""

    def __init__(self, names=None):
        self.listeners = []
        self.names = set(names or [])
        self.sent = []
        self.files = []
        # 撤回调用记录（每次调用追加一次会话名）。
        self.recalls = []
        # 适配层配置（None 表示未提供，链接下载的白名单注入会跳过）。
        self.config = None
        # 引擎推过来的「发送失败后重试次数」（未推送时为 None）。
        self.send_attempts = None

    def add_message_listener(self, listener):
        self.listeners.append(listener)

    def remove_message_listener(self, listener):
        self.listeners.remove(listener)

    def self_names(self):
        return set(self.names)

    def get_status(self):
        return StatusResult(
            ok=True, state=ConnectionState.CONNECTED, backend="fake", listening=True
        )

    async def send_message(self, chat, text):
        self.sent.append((chat, text))
        return SendResult(ok=True, status=SendStatus.SENT, recipient=chat)

    async def send_file(self, recipient, file_path, dry_run=False, confirm=False):
        self.files.append((recipient, file_path))
        return SimpleNamespace(ok=True, status=SendStatus.SENT, error=None)

    async def recall_last_message(self, chat):
        """记录撤回调用；``recall_ok=False`` 可模拟撤回失败。"""
        self.recalls.append(chat)
        ok = bool(getattr(self, "recall_ok", True))
        return SendResult(
            ok=ok,
            status=SendStatus.SENT if ok else SendStatus.FAILED,
            recipient=chat,
            message_preview="撤回最近一条",
            error=None if ok else {"code": "recall_failed", "message": "撤回未成功"},
        )

    async def dispatch(self, record):
        for listener in list(self.listeners):
            result = listener(record)
            if asyncio.iscoroutine(result):
                await result

    def apply_send_attempts(self, attempts):
        """记录引擎推过来的「发送失败后重试次数」。"""
        self.send_attempts = int(attempts)

    async def pump(self):
        # 等待消费循环处理完队列；留足余量避免调度抖动导致的偶发失败。
        await asyncio.sleep(0.1)


class FakeLLM:
    def __init__(self, config, reply="本鲸鱼娘收到啦。"):
        self.config = config
        self.reply = reply
        self.calls = 0

    async def chat(self, messages, **_kwargs):
        self.calls += 1
        self.last_messages = messages
        return self.reply


class ConfigTests(EngineTestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bot.json"
            cfg = BotConfig(enabled=True, model="x", groups=["群A", "群B"])
            cfg.save(path)
            loaded = BotConfig.load(path)
            self.assertTrue(loaded.enabled)
            self.assertEqual(loaded.model, "x")
            self.assertEqual(loaded.groups, ["群A", "群B"])

    def test_missing_file(self):
        cfg = BotConfig.load(Path("X:/no-such-file.json"))
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.model, "deepseek-chat")

    def test_from_dict_tolerant(self):
        cfg = BotConfig.from_dict(
            {"unknown": 1, "context_messages": -5, "groups": ["群", "   "]}
        )
        self.assertEqual(cfg.context_messages, 1)  # 最小值纠正
        self.assertEqual(cfg.groups, ["群"])       # 空白项被过滤

    def test_corrupt_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bot.json"
            path.write_text("not json", encoding="utf-8")
            self.assertIsInstance(BotConfig.load(path), BotConfig)

    def test_engine_required_is_independent_of_chat_switch(self):
        """聊天关掉不影响链接解析 / 撤回：任何一项开着引擎就得跑。"""
        self.assertFalse(
            BotConfig(
                enabled=False, link_parse_enabled=False, recall_enabled=False
            ).engine_required
        )
        self.assertTrue(
            BotConfig(
                enabled=False, link_parse_enabled=True, recall_enabled=False
            ).engine_required
        )
        self.assertTrue(
            BotConfig(
                enabled=False, link_parse_enabled=False, recall_enabled=True
            ).engine_required
        )

    def test_service_switch_gates_everything(self):
        """服务总开关关闭时，即使聊天开着，引擎也不该运行。"""
        cfg = BotConfig(enabled=True, service_enabled=False)
        self.assertTrue(cfg.engine_required)
        self.assertFalse(cfg.service_active)
        cfg.service_enabled = True
        self.assertTrue(cfg.service_active)
        # 服务开着但所有功能都关掉，引擎同样没有可做的事。
        cfg.enabled = False
        cfg.link_parse_enabled = False
        cfg.recall_enabled = False
        self.assertFalse(cfg.service_active)


class TriggerTests(EngineTestCase):
    def setUp(self):
        super().setUp()
        self.adapter = FakeAdapter(names={"小深"})
        self.engine = BotEngine(self.adapter, BotConfig())

    def test_at_me(self):
        self.assertTrue(self.engine._should_reply(make_record(is_at_me=True)))

    def test_reply_to_me(self):
        self.assertTrue(
            self.engine._should_reply(make_record(reply_to_name="小深"))
        )

    def test_reply_to_someone_else(self):
        self.assertFalse(
            self.engine._should_reply(make_record(reply_to_name="李四"))
        )

    def test_plain_group_message(self):
        self.assertFalse(self.engine._should_reply(make_record()))

    def test_private_follows_switch(self):
        rec = make_record(is_group=False, sender="朋友", chat="朋友")
        self.assertTrue(self.engine._should_reply(rec))
        self.engine.config.reply_private = False
        self.assertFalse(self.engine._should_reply(rec))

    def test_group_scope(self):
        cfg = BotConfig(all_groups=False, groups=["其他群"])
        engine = BotEngine(self.adapter, cfg)
        self.assertFalse(engine._should_reply(make_record(is_at_me=True)))
        cfg.groups = ["测试群"]
        self.assertTrue(engine._should_reply(make_record(is_at_me=True)))

    def test_trigger_switches(self):
        cfg = BotConfig(trigger_at=False, trigger_reply=False)
        engine = BotEngine(self.adapter, cfg)
        self.assertFalse(engine._should_reply(make_record(is_at_me=True)))
        self.assertFalse(
            engine._should_reply(make_record(reply_to_name="小深"))
        )

    def test_reply_target_unknown_self_name(self):
        adapter = FakeAdapter(names=set())
        engine = BotEngine(adapter, BotConfig())
        self.assertTrue(
            engine._should_reply(make_record(reply_to_name="任意昵称"))
        )

    def test_continuation_after_reply(self):
        engine = BotEngine(self.adapter, BotConfig())
        engine._last_reply_to["测试群"] = ("张三", time.time())
        # 上一次被回的就是张三，他接着说 → 进内核（由情绪决定接不接）
        self.assertTrue(
            engine._should_reply(make_record(sender="张三", content="补充一句"))
        )
        # 没被回复过的李四发言 → 不算在跟我说话
        self.assertFalse(
            engine._should_reply(make_record(sender="李四", content="我也说"))
        )

    def test_continuation_has_no_time_window(self):
        """「隔了三个小时才回上一句」不该被宿主挡掉，那是内核的判断。"""
        engine = BotEngine(self.adapter, BotConfig())
        engine._last_reply_to["测试群"] = ("张三", time.time() - 3 * 3600)
        self.assertTrue(engine._should_reply(make_record(sender="张三")))

    def test_explain_no_reply_prints_bot_nickname(self):
        """群里没 @ 到机器人时给一行可读原因，并打出机器人当前昵称。"""
        engine = BotEngine(FakeAdapter(names={"小助手"}), BotConfig())
        engine._explain_no_reply(make_record(content="@群助手 在吗"))
        lines = [line["message"] for line in engine.get_logs(0)]
        self.assertEqual(len(lines), 1)
        self.assertIn("未 @ 机器人", lines[0])
        self.assertIn("小助手", lines[0])

    def test_explain_no_reply_reports_unknown_nickname(self):
        engine = BotEngine(FakeAdapter(names=set()), BotConfig())
        engine._explain_no_reply(make_record())
        lines = [line["message"] for line in engine.get_logs(0)]
        self.assertIn("未识别到昵称", lines[0])

    def test_explain_no_reply_ignores_private_and_out_of_scope(self):
        engine = BotEngine(
            FakeAdapter(names={"小深"}),
            BotConfig(all_groups=False, groups=["别的群"]),
        )
        engine._explain_no_reply(make_record(is_group=False, chat="朋友"))
        engine._explain_no_reply(make_record(chat="其他群"))
        lines = [line["message"] for line in engine.get_logs(0)]
        self.assertEqual(len(lines), 1)
        self.assertIn("群不在作用范围", lines[0])

    def test_explain_no_reply_when_at_trigger_off(self):
        engine = BotEngine(FakeAdapter(names={"小深"}), BotConfig(trigger_at=False))
        engine._explain_no_reply(make_record())
        lines = [line["message"] for line in engine.get_logs(0)]
        self.assertIn("触发已关闭", lines[0])


class RecentContextTests(EngineTestCase):
    """送给情绪引擎的「最近几轮对话」：带发言人、不含当前这条、受条数上限约束。"""

    def test_group_prefix_and_assistant(self):
        engine = BotEngine(FakeAdapter(), BotConfig(context_messages=10))
        engine._record_inbound(make_record(content="第一句"))
        engine._record_assistant("测试群", "回复一")
        engine._record_inbound(make_record(content="第二句"))
        lines = engine._recent_lines("测试群")
        # 当前这条（第二句）已经在历史里，但不能重复喂给引擎。
        self.assertEqual(lines, ["张三: 第一句", "我: 回复一"])

    def test_private_no_prefix(self):
        engine = BotEngine(FakeAdapter(), BotConfig())
        engine._record_inbound(make_record(is_group=False, chat="朋友", sender="朋友"))
        engine._record_inbound(make_record(is_group=False, chat="朋友", sender="朋友"))
        self.assertEqual(engine._recent_lines("朋友"), ["你好"])

    def test_context_limit(self):
        engine = BotEngine(FakeAdapter(), BotConfig(context_messages=2))
        for i in range(5):
            engine._record_inbound(make_record(content=f"m{i}"))
        lines = engine._recent_lines("测试群")
        # 触发消息 m4 被排除，只剩上限内的一条历史
        self.assertEqual(lines, ["张三: m3"])

    def test_vision_disabled_no_images(self):
        engine = BotEngine(FakeAdapter(), BotConfig(vision_enabled=False))
        engine._record_inbound(make_record(content="[图片]"))
        self.assertEqual(engine._image_uris("测试群"), [])


class LLMClientTests(AsyncEngineTestCase):
    async def test_missing_key(self):
        with self.assertRaises(LLMError) as ctx:
            await LLMClient(BotConfig(api_key="")).chat(
                [{"role": "user", "content": "hi"}]
            )
        self.assertEqual(ctx.exception.code, "api_key_missing")

    async def test_success(self):
        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"choices": [{"message": {"content": "好的主人"}}]},
            )
        )
        client = LLMClient(BotConfig(api_key="sk-x"), transport=transport)
        self.assertEqual(
            await client.chat([{"role": "user", "content": "hi"}]), "好的主人"
        )

    async def test_unauthorized(self):
        transport = httpx.MockTransport(lambda r: httpx.Response(401, json={}))
        client = LLMClient(BotConfig(api_key="bad"), transport=transport)
        with self.assertRaises(LLMError) as ctx:
            await client.chat([{"role": "user", "content": "hi"}])
        self.assertEqual(ctx.exception.code, "unauthorized")

    async def test_empty_reply(self):
        transport = httpx.MockTransport(
            lambda r: httpx.Response(
                200, json={"choices": [{"message": {"content": ""}}]}
            )
        )
        client = LLMClient(BotConfig(api_key="sk-x"), transport=transport)
        with self.assertRaises(LLMError) as ctx:
            await client.chat([{"role": "user", "content": "hi"}])
        self.assertEqual(ctx.exception.code, "empty_response")


class EngineFlowTests(AsyncEngineTestCase):
    async def test_end_to_end(self):
        adapter = FakeAdapter()
        cfg = BotConfig(enabled=True)
        fake_llm = FakeLLM(cfg)
        engine = BotEngine(
            adapter, cfg, llm_factory=lambda c: fake_llm
        )
        await engine.start()
        await adapter.dispatch(make_record(is_at_me=True, message_id="m1"))
        await adapter.pump()
        self.assertEqual(adapter.sent, [("测试群", "本鲸鱼娘收到啦。")])
        self.assertEqual(engine.reply_count_today, 1)
        self.assertIsNotNone(engine.last_trigger_at)
        # 发给模型的消息含 system（人设）
        self.assertEqual(fake_llm.last_messages[0]["role"], "system")
        await engine.stop()

    async def test_untriggered_group_message_is_explained_in_log(self):
        """端到端：群里没 @ 到机器人 → 不回复，但日志里能看到原因与机器人昵称。"""
        adapter = FakeAdapter(names={"小助手"})
        cfg = BotConfig(enabled=True)
        engine = BotEngine(adapter, cfg, llm_factory=lambda c: FakeLLM(c))
        await engine.start()
        await adapter.dispatch(make_record(content="@群助手 在吗", message_id="m1"))
        await adapter.pump()
        await engine.stop()
        self.assertEqual(adapter.sent, [])
        lines = [line["message"] for line in engine.get_logs(0)]
        self.assertTrue(
            any("未 @ 机器人" in m and "小助手" in m for m in lines), lines
        )

    async def test_continuation_replies_without_at(self):
        adapter = FakeAdapter()
        cfg = BotConfig(enabled=True)
        engine = BotEngine(adapter, cfg, llm_factory=lambda c: FakeLLM(c))
        await engine.start()
        await adapter.dispatch(make_record(is_at_me=True, message_id="m1"))
        await adapter.pump()
        self.assertEqual(engine._last_reply_to.get("测试群", ("", 0))[0], "张三")
        # 张三过一会儿（不是连发）再补一句、且没 @ 机器人，也应进内核
        adapter.sent.clear()
        engine._last_cycle_at.clear()
        await adapter.dispatch(
            make_record(sender="张三", content="再补一句", message_id="m2")
        )
        await adapter.pump()
        self.assertEqual(len(adapter.sent), 1)
        await engine.stop()

    async def test_burst_merge_skips_second(self):
        """连发合并：刚跑完一轮，两秒内又来一条，算同一句话的补充。

        这是防抖，不是「回复间隔」——间隔由情绪决定（见 PacingTests）。
        """
        adapter = FakeAdapter()
        engine = BotEngine(
            adapter, BotConfig(enabled=True), llm_factory=lambda c: FakeLLM(c)
        )
        await engine.start()
        await adapter.dispatch(make_record(is_at_me=True, message_id="m1"))
        await adapter.pump()
        await adapter.dispatch(make_record(is_at_me=True, message_id="m2"))
        await adapter.pump()
        self.assertEqual(len(adapter.sent), 1)
        await engine.stop()

    async def test_untriggered_no_reply(self):
        adapter = FakeAdapter()
        cfg = BotConfig(enabled=True)
        engine = BotEngine(
            adapter, cfg, llm_factory=lambda c: FakeLLM(c)
        )
        await engine.start()
        await adapter.dispatch(make_record())  # 普通群消息
        await adapter.pump()
        self.assertEqual(adapter.sent, [])
        # 但上下文已记录，触发时可见
        self.assertEqual(engine._recent_lines("测试群"), [])
        await engine.stop()

    async def test_llm_failure_falls_back_to_rules(self):
        """模型调用失败不再「一声不吭」：降级到规则版回一句，并把原因写进日志。"""

        class BrokenLLM:
            def __init__(self, config): pass

            async def chat(self, messages, **_kwargs):
                raise LLMError("unauthorized", "bad key")

        adapter = FakeAdapter()
        engine = BotEngine(
            adapter, BotConfig(enabled=True), llm_factory=BrokenLLM
        )
        await engine.start()
        await adapter.dispatch(make_record(is_at_me=True, message_id="m1"))
        await adapter.pump()
        self.assertEqual(len(adapter.sent), 1)
        self.assertEqual(engine.reply_count_today, 1)
        self.assertTrue(
            any("bad key" in line["message"] for line in engine.get_logs())
        )
        await engine.stop()


class EmotionFlowTests(AsyncEngineTestCase):
    """情绪引擎在完整链路中的行为：说话、沉默、按情绪拆条。"""

    LONG_REPLY = "你好呀。今天天气不错。要不要一起出去走走？我这边正好有空。"

    async def test_always_replies_when_emotion_speaks(self):
        """内核给出话就一定发出去——「回不回」不掷骰子。"""
        adapter = FakeAdapter()
        engine = BotEngine(
            adapter, BotConfig(enabled=True), llm_factory=lambda c: FakeLLM(c)
        )
        await engine.start()
        await adapter.dispatch(make_record(is_at_me=True, message_id="m1"))
        await adapter.pump()
        self.assertEqual(len(adapter.sent), 1)
        self.assertEqual(engine.reply_count_today, 1)
        await engine.stop()

    async def test_silent_decision_sends_nothing(self):
        """内核判定这一轮不发声时，一条消息都不发。"""
        from lingyu.bot.emotion import EmotionDecision

        adapter = FakeAdapter()
        engine = BotEngine(
            adapter, BotConfig(enabled=True), llm_factory=lambda c: FakeLLM(c)
        )

        async def _silent(**_kwargs):
            return EmotionDecision(silent=True, reason="调节要求收着")

        engine._emotion.respond = _silent  # type: ignore[method-assign]
        await engine.start()
        await adapter.dispatch(make_record(is_at_me=True, message_id="m1"))
        await adapter.pump()
        self.assertEqual(adapter.sent, [])
        self.assertEqual(engine.reply_count_today, 0)
        self.assertTrue(
            any("不发声" in line["message"] for line in engine.get_logs())
        )
        await engine.stop()

    @staticmethod
    def _decide(engine, text, *, activation, intensity, strategy):
        """把情绪结论换成固定节奏，专测「发送」这一段而不掺内核判断。"""
        from lingyu.bot.emotion import EmotionDecision, pacing_plan

        async def _respond(**_kwargs):
            return EmotionDecision(
                text=text,
                kind="message",
                reason="测试",
                pacing=pacing_plan(
                    text,
                    activation=activation,
                    intensity=intensity,
                    strategy=strategy,
                ),
            )

        engine._emotion.respond = _respond  # type: ignore[method-assign]

    async def test_high_activation_splits_into_parts(self):
        """高唤醒 + 强度够 → 拆成几条连发，拼回去仍是原文。"""
        adapter = FakeAdapter()
        engine = BotEngine(
            adapter, BotConfig(enabled=True), llm_factory=lambda c: FakeLLM(c)
        )
        self._decide(
            engine, self.LONG_REPLY, activation=0.85, intensity=0.6, strategy="share"
        )
        await engine.start()
        await adapter.dispatch(make_record(is_at_me=True, message_id="m1"))
        await adapter.pump()
        self.assertGreater(len(adapter.sent), 1)
        self.assertEqual("".join(text for _, text in adapter.sent), self.LONG_REPLY)
        self.assertEqual(engine.reply_count_today, 1)
        await engine.stop()

    async def test_low_activation_sends_one_message(self):
        """低唤醒 → 一整段说完（人低落时话是连着的）。"""
        adapter = FakeAdapter()
        engine = BotEngine(
            adapter, BotConfig(enabled=True), llm_factory=lambda c: FakeLLM(c)
        )
        self._decide(
            engine, self.LONG_REPLY, activation=0.15, intensity=0.2, strategy="hold"
        )
        await engine.start()
        await adapter.dispatch(make_record(is_at_me=True, message_id="m1"))
        await adapter.pump()
        self.assertEqual(adapter.sent, [("测试群", self.LONG_REPLY)])
        await engine.stop()

    async def test_lead_delay_is_skipped_when_zero(self):
        """lead=0 时不该有额外等待（低唤醒、share 的常见情形）。"""
        adapter = FakeAdapter()
        engine = BotEngine(
            adapter, BotConfig(enabled=True), llm_factory=lambda c: FakeLLM(c)
        )
        self._decide(engine, "好。", activation=0.2, intensity=0.1, strategy="share")
        await engine.start()
        await adapter.dispatch(make_record(is_at_me=True, message_id="m1"))
        await adapter.pump()
        self.assertEqual(len(adapter.sent), 1)
        await engine.stop()



class ProactiveTests(AsyncEngineTestCase):
    """重新开口：候选筛选（最后一句是我说的 + 沉默够久）、冷却与沉默。"""

    @staticmethod
    def _recent_group(**kwargs):
        record = make_record(
            is_group=True, chat="水群", sender="张三", content="今天好热", **kwargs
        )
        record.timestamp = time.time()
        return record

    def _make(self, adapter, llm, **cfg_kwargs) -> BotEngine:
        options = dict(enabled=True)
        options.update(cfg_kwargs)
        return BotEngine(adapter, BotConfig(**options), llm_factory=lambda c: llm)

    @staticmethod
    def _age_last(engine, key: str, hours: float) -> None:
        """把会话最后一条的时间往前拨，模拟「已经安静了这么久」。"""
        stamp = time.time() - hours * 3600.0
        engine._history[key][-1].timestamp = stamp
        for meta in engine._reopen_meta.values():
            if str(meta.get("chat_id") or "") == key:
                # 入站略早于出站：先把整段对话往前拨，再让沉默从「我最后一句」算起。
                meta["last_inbound_at"] = stamp - 1.0
                meta["last_outbound_at"] = stamp

    @staticmethod
    def _speak_last(engine, record, reply: str) -> None:
        """记录「我说的最后一句」，带上 record 才会登记重开元数据。"""
        engine._record_assistant(record.chat, reply, record=record)

    async def test_no_candidates_no_send(self):
        adapter = FakeAdapter()
        engine = self._make(adapter, FakeLLM(BotConfig()))
        await engine._reopen_tick()
        self.assertEqual(adapter.sent, [])

    async def test_reopens_when_quiet_long_enough(self):
        adapter = FakeAdapter()
        engine = self._make(adapter, FakeLLM(BotConfig(), reply="最近还好吗"))
        record = self._recent_group()
        engine._record_inbound(record)
        self._speak_last(engine, record, "那我先不打扰了")
        self._age_last(engine, "水群", 8.0)
        await engine._reopen_tick()
        # 安静超过身份文件的 silence_reopen_hours，内核才会主动开一次口。
        self.assertEqual(len(adapter.sent), 1)
        self.assertEqual(engine.reply_count_today, 1)

    async def test_bot_has_not_spoken_last_skips(self):
        adapter = FakeAdapter()
        engine = self._make(adapter, FakeLLM(BotConfig(), reply="在的"))
        engine._record_inbound(self._recent_group())
        self._age_last(engine, "水群", 8.0)
        await engine._reopen_tick()
        self.assertEqual(adapter.sent, [])

    async def test_not_quiet_long_enough_skips(self):
        adapter = FakeAdapter()
        engine = self._make(adapter, FakeLLM(BotConfig(), reply="在的"))
        record = self._recent_group()
        engine._record_inbound(record)
        self._speak_last(engine, record, "刚说完")
        self._age_last(engine, "水群", 0.5)
        await engine._reopen_tick()
        self.assertEqual(adapter.sent, [])

    async def test_silent_decision_skips_send(self):
        """内核判定「已经问过一次，不再重复追问」时不发任何消息。"""
        from lingyu.bot.emotion import EmotionDecision

        adapter = FakeAdapter()
        engine = self._make(adapter, FakeLLM(BotConfig(), reply="在的"))
        record = self._recent_group()
        engine._record_inbound(record)
        self._speak_last(engine, record, "我先说一句")
        self._age_last(engine, "水群", 8.0)

        async def _silent(**_kwargs):
            return EmotionDecision(silent=True, reason="已经重新开口过一次")

        engine._emotion.reopen = _silent  # type: ignore[method-assign]
        await engine._reopen_tick()
        self.assertEqual(adapter.sent, [])
        self.assertEqual(engine.reply_count_today, 0)

    async def test_eval_gap_blocks_repeated_ticks(self):
        """同一段沉默不必每 5 分钟问内核一次：评估间隔是防抖，不是「多久回」。"""
        adapter = FakeAdapter()
        engine = self._make(adapter, FakeLLM(BotConfig(), reply="在的"))
        record = self._recent_group()
        engine._record_inbound(record)
        self._speak_last(engine, record, "我先说一句")
        self._age_last(engine, "水群", 8.0)
        await engine._reopen_tick()
        self.assertEqual(len(adapter.sent), 1)
        # 评估间隔内即使更安静了也不会重复打扰
        self._age_last(engine, "水群", 9.0)
        await engine._reopen_tick()
        self.assertEqual(len(adapter.sent), 1)

    async def test_quiet_enough_is_decided_by_kernel(self):
        """宿主不用「安静几小时」挡人：0.5 小时也进内核，由身份文件说还没到时候。"""
        adapter = FakeAdapter()
        engine = self._make(adapter, FakeLLM(BotConfig(), reply="在的"))
        record = self._recent_group()
        engine._record_inbound(record)
        self._speak_last(engine, record, "刚说完")
        self._age_last(engine, "水群", 0.5)
        await engine._reopen_tick()
        self.assertEqual(adapter.sent, [])
        self.assertTrue(
            any("不发声" in line["message"] for line in engine.get_logs())
        )


class NoHostGatesTests(AsyncEngineTestCase):
    """宿主不再有「静默时段 / 群级节流 / 冷却」这些闸门。

    这些以前是「多久回」的配置项，现在都在内核里：深夜由 regulation 判断，
    是否收着说由情绪决定。这里钉住「宿主不会再拦人」——拦住就等于又回到了
    「过点就不理」的机器。
    """

    async def test_no_quiet_hours_gate(self):
        adapter = FakeAdapter()
        engine = BotEngine(
            adapter, BotConfig(enabled=True), llm_factory=lambda c: FakeLLM(c)
        )
        # 以前这个时刻会被静默时段挡住；现在照常进内核并回一句。
        await engine.start()
        await adapter.dispatch(make_record(is_at_me=True, message_id="m1"))
        await adapter.pump()
        self.assertEqual(len(adapter.sent), 1)
        await engine.stop()

    async def test_no_group_rate_gate(self):
        """两个不同的人先后 @ 它，都要进内核（不再被「群里回过几条」挡）。"""
        adapter = FakeAdapter()
        engine = BotEngine(
            adapter, BotConfig(enabled=True), llm_factory=lambda c: FakeLLM(c)
        )
        await engine.start()
        await adapter.dispatch(
            make_record(is_at_me=True, sender="张三", message_id="m1")
        )
        await adapter.pump()
        await adapter.dispatch(
            make_record(is_at_me=True, sender="李四", message_id="m2")
        )
        await adapter.pump()
        self.assertEqual(len(adapter.sent), 2)
        await engine.stop()

    def test_removed_knobs_are_gone(self):
        """这些字段删掉就别再加回来：它们都该由情绪决定。"""
        for name in (
            "reply_probability", "cooldown_seconds", "continuation_seconds",
            "humanize", "split_replies", "split_max_parts", "split_min_length",
            "split_delay_min", "split_delay_max", "quiet_hours_enabled",
            "quiet_hours_start", "quiet_hours_end", "group_rate_enabled",
            "group_rate_window_minutes", "group_rate_max_replies",
            "reopen_after_hours", "proactive_interval_min",
            "proactive_interval_max", "proactive_per_group_cooldown",
            "persona_custom",
        ):
            self.assertNotIn(name, BotConfig.__dataclass_fields__, name)



class _FakeDB:
    """按 username 精确返回 contact.db 行的最小替身。"""

    def __init__(self, rows=None):
        self.rows = rows or []

    def search_contact(self, keyword):
        return [r for r in self.rows if keyword in (r.get("username") or "")]


class _FakeBridge:
    def __init__(self, db=None, connected=True):
        self.is_connected = connected
        self._wx = SimpleNamespace(_db=db)
        self.sent = []

    async def send_text(self, room_name, content):
        self.sent.append((room_name, content))
        return True


ROOM_ID = "43081897466@chatroom"


class ChatIdentityTests(EngineTestCase):
    """会话识别改为「ID 为稳定标识、发送前反查显示名」。"""

    def test_looks_like_chat_id(self):
        self.assertTrue(_looks_like_chat_id(ROOM_ID))
        self.assertTrue(_looks_like_chat_id("wxid_abc123"))
        self.assertFalse(_looks_like_chat_id("玩什么游戏？！都给劳资打米！！"))

    def test_non_id_passthrough(self):
        adapter = WeChatAdapter()
        self.assertEqual(
            adapter.resolve_chat_identifier("玩什么游戏？"), "玩什么游戏？"
        )

    def test_id_without_db_unresolved(self):
        adapter = WeChatAdapter()
        self.assertEqual(adapter.resolve_chat_identifier(ROOM_ID), "")

    def test_id_resolved_from_contact_db(self):
        adapter = WeChatAdapter()
        adapter._bridge = _FakeBridge(
            db=_FakeDB(
                [
                    {
                        "username": ROOM_ID,
                        "nick_name": "玩什么游戏？！都给劳资打米！！",
                        "remark": "",
                    }
                ]
            )
        )
        self.assertEqual(
            adapter.resolve_chat_identifier(ROOM_ID),
            "玩什么游戏？！都给劳资打米！！",
        )

    def test_id_not_found_unresolved(self):
        adapter = WeChatAdapter()
        # 命中的是别的会话（模糊匹配），不是该 ID 本身 → 拒绝
        adapter._bridge = _FakeBridge(
            db=_FakeDB([{"username": "other@chatroom", "nick_name": "别的群"}])
        )
        self.assertEqual(adapter.resolve_chat_identifier(ROOM_ID), "")

    def test_cached_name_used_when_db_unavailable(self):
        # DB 快照偶发不可用（锁/WAL），用曾成功解析过的名字兜底
        adapter = WeChatAdapter()
        adapter._chat_id_names[ROOM_ID] = "玩什么游戏？"
        self.assertEqual(adapter.resolve_chat_identifier(ROOM_ID), "玩什么游戏？")

    def test_to_record_carries_chat_id(self):
        msg = SimpleNamespace(
            room_id=ROOM_ID,
            room_name="玩什么游戏？！都给劳资打米！！",
            sender_name="张三",
            content="你好",
        )
        record = WeChatAdapter._to_record(msg)
        self.assertEqual(record.chat, "玩什么游戏？！都给劳资打米！！")
        self.assertEqual(record.chat_id, ROOM_ID)

    def test_to_record_degrades_to_id(self):
        # 上游解析失败：显示名缺失时 chat 退化为 ID，但 chat_id 仍准确
        msg = SimpleNamespace(
            room_id=ROOM_ID,
            room_name="",
            sender_name="张三",
            content="你好",
        )
        record = WeChatAdapter._to_record(msg)
        self.assertEqual(record.chat, ROOM_ID)
        self.assertEqual(record.chat_id, ROOM_ID)


class SendTargetTests(AsyncEngineTestCase):
    """发送目标为会话 ID 时：能反查就发显示名，查不到就明确失败。"""

    async def test_unresolved_id_rejected(self):
        adapter = WeChatAdapter()
        adapter._bridge = _FakeBridge(db=_FakeDB([]))
        result = await adapter.send_message(ROOM_ID, "hi")
        self.assertFalse(result.ok)
        self.assertEqual(result.error["code"], "chat_id_unresolved")
        self.assertEqual(adapter._bridge.sent, [])

    async def test_unresolved_group_error_tells_user_to_name_the_group(self):
        """群聊反查不到名字时，错误里必须直接说清「去给群设个群名称」。

        无名群是最容易踩的坑：群里 @ 了机器人、模型也答了，但微信搜索框没有名字
        可用，回复就是发不出去。只报「无法解析会话名」用户根本猜不到原因。
        """
        adapter = WeChatAdapter()
        adapter._bridge = _FakeBridge(db=_FakeDB([]))
        result = await adapter.send_message(ROOM_ID, "hi")
        self.assertFalse(result.ok)
        self.assertIn("群名称", result.error["message"])
        self.assertIn(ROOM_ID, result.error["message"])

    async def test_unresolved_private_error_has_no_group_hint(self):
        """私聊没有群名一说，不要给出误导性的提示。"""
        adapter = WeChatAdapter()
        adapter._bridge = _FakeBridge(db=_FakeDB([]))
        result = await adapter.send_message("wxid_abc123", "hi")
        self.assertFalse(result.ok)
        self.assertEqual(result.error["code"], "chat_id_unresolved")
        self.assertNotIn("群名称", result.error["message"])

    async def test_id_resolved_before_send(self):
        adapter = WeChatAdapter()
        adapter._bridge = _FakeBridge(
            db=_FakeDB(
                [{"username": ROOM_ID, "nick_name": "玩什么游戏？", "remark": ""}]
            )
        )
        result = await adapter.send_message(ROOM_ID, "hi")
        self.assertTrue(result.ok)
        self.assertEqual(adapter._bridge.sent, [("玩什么游戏？", "hi")])

    async def test_on_message_caches_resolved_name(self):
        adapter = WeChatAdapter()
        msg = SimpleNamespace(
            room_id=ROOM_ID,
            room_name="玩什么游戏？",
            sender_name="张三",
            content="你好",
        )
        await adapter._on_message(msg)
        self.assertEqual(adapter.resolve_chat_identifier(ROOM_ID), "玩什么游戏？")


class ChatIdScopeTests(EngineTestCase):
    """群范围过滤同时接受群名与会话 ID；历史分桶以 ID 为准。"""

    def test_scope_accepts_chat_id(self):
        engine = BotEngine(
            FakeAdapter(), BotConfig(all_groups=False, groups=[ROOM_ID])
        )
        record = make_record(is_at_me=True, chat=ROOM_ID, chat_id=ROOM_ID)
        self.assertTrue(engine._should_reply(record))

    def test_history_bucket_keyed_by_chat_id(self):
        engine = BotEngine(FakeAdapter(), BotConfig())
        engine._record_inbound(make_record(chat=ROOM_ID, chat_id=ROOM_ID))
        engine._record_inbound(make_record(chat=ROOM_ID, chat_id=ROOM_ID))
        # 历史按会话 ID 分桶（显示名可能解析失败），且不重复喂当前这条
        self.assertEqual(len(engine._recent_lines(ROOM_ID)), 1)


class QuoteParserTests(EngineTestCase):
    """验证入库 wechat_bridge.py 的引用回复目标解析。"""

    @staticmethod
    def _parser():
        import importlib.util

        root = Path(__file__).resolve().parents[1]
        module_file = root / "packaging" / "wechat_bridge.py"
        spec = importlib.util.spec_from_file_location(
            "packaged_wechat_bridge", module_file
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.WeChatBridge._extract_reply_target

    def test_parse_displayname(self):
        raw = (
            "<msg><appmsg><refermsg><type>1</type>"
            "<displayname>小深</displayname><content>在吗</content>"
            "</refermsg></appmsg></msg>"
        )
        self.assertEqual(self._parser()(raw), "小深")

    def test_no_refermsg(self):
        self.assertEqual(self._parser()("普通文本"), "")
        self.assertEqual(self._parser()(""), "")



class OutboundEchoTests(unittest.IsolatedAsyncioTestCase):
    """发送动作完成后，晚到的自身回流仍应在确认窗口内生效。"""

    @staticmethod
    def _module():
        import importlib.util

        root = Path(__file__).resolve().parents[1]
        module_file = root / "packaging" / "wechat_bridge.py"
        spec = importlib.util.spec_from_file_location(
            "packaged_wechat_bridge_echo", module_file
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    async def test_echo_event_exists_before_enqueue_and_survives_send_return(self):
        module = self._module()
        bridge = object.__new__(module.WeChatBridge)
        bridge._send_queue = queue.Queue(maxsize=8)
        bridge._send_inflight = {}
        bridge._send_inflight_lock = threading.Lock()
        bridge._outbound_events = {}
        bridge._pending_outbound = {}
        bridge._outbound_lock = threading.Lock()
        bridge._recent_outbound = {}
        bridge._recent_sent = {}
        bridge._sender_thread = None
        bridge._sender_busy = threading.Event()
        bridge._sender_busy_since = 0.0
        bridge._accepting_sends = True
        bridge._backend = "fake"
        bridge._last_send_at = 0.0
        bridge.SEND_ITEM_TTL_SECONDS = 30.0

        def fake_send(room, content):
            key = bridge._sent_key(room, content)
            with bridge._outbound_lock:
                self.assertIn(key, bridge._outbound_events)
            return True

        bridge._send_text_sync = fake_send
        future = await bridge._enqueue_send("群", "晚到回流")
        self.assertTrue(future)
        key = bridge._sent_key("群", "晚到回流")
        with bridge._outbound_lock:
            event = bridge._outbound_events[key]
            event.set()
        self.assertTrue(event.is_set())
        bridge._end_outbound("群", "晚到回流")
        bridge._send_queue.put(None)
        bridge._sender_thread.join(timeout=1.0)



class VisionTests(EngineTestCase):
    """图像识别管道：开关、图片上限与无效路径兜底。

    图片不再拼进 messages，而是作为 ``images`` 交给情绪引擎的「感知」模块。
    """


    @staticmethod
    def _png(tmp: str, name: str = "a.png") -> str:
        path = Path(tmp) / name
        path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)
        return str(path)

    def test_disabled_no_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = BotEngine(FakeAdapter(), BotConfig(vision_enabled=False))
            engine._record_inbound(
                make_record(content="看这个", image_path=self._png(tmp))
            )
            self.assertEqual(engine._image_uris("测试群"), [])

    def test_enabled_returns_data_uri(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = BotEngine(
                FakeAdapter(), BotConfig(vision_enabled=True, vision_max_images=3)
            )
            engine._record_inbound(
                make_record(content="看这个", image_path=self._png(tmp))
            )
            uris = engine._image_uris("测试群")
            self.assertEqual(len(uris), 1)
            self.assertTrue(uris[0].startswith("data:image/png;base64,"))

    def test_max_images_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = BotEngine(
                FakeAdapter(), BotConfig(vision_enabled=True, vision_max_images=1)
            )
            for index in range(3):
                engine._record_inbound(
                    make_record(
                        content=f"图{index}",
                        image_path=self._png(tmp, f"{index}.png"),
                    )
                )
            self.assertEqual(len(engine._image_uris("测试群")), 1)

    def test_missing_file_skipped(self):
        engine = BotEngine(FakeAdapter(), BotConfig(vision_enabled=True))
        engine._record_inbound(make_record(content="图", image_path="X:/no.png"))
        self.assertEqual(engine._image_uris("测试群"), [])

    def test_unsupported_extension_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.tiff"
            path.write_bytes(b"x")
            engine = BotEngine(FakeAdapter(), BotConfig(vision_enabled=True))
            engine._record_inbound(make_record(content="图", image_path=str(path)))
            self.assertEqual(engine._image_uris("测试群"), [])


class BridgeNormalizeTests(EngineTestCase):
    """入库 wechat_bridge.py 的消息归一化（含 XML 声明前缀）。"""

    @staticmethod
    def _module():
        import importlib.util

        root = Path(__file__).resolve().parents[1]
        module_file = root / "packaging" / "wechat_bridge.py"
        spec = importlib.util.spec_from_file_location(
            "packaged_wechat_bridge_norm", module_file
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_xml_declaration_image_compacted(self):
        normalize = self._module().WeChatBridge.normalize_message_content
        raw = '<?xml version="1.0"?>\n<msg>\n\t<img aeskey="x"/>\n</msg>'
        self.assertEqual(normalize(raw, sender="张三"), "[图片]")

    def test_xml_declaration_emoji_compacted(self):
        normalize = self._module().WeChatBridge.normalize_message_content
        raw = '<?xml version="1.0"?><msg><emoji md5="x"/></msg>'
        self.assertEqual(normalize(raw), "[表情]")

    def test_plain_text_unchanged(self):
        normalize = self._module().WeChatBridge.normalize_message_content
        self.assertEqual(normalize("你好"), "你好")

    def test_message_carries_image_path(self):
        module = self._module()
        self.assertIn("image_path", module.WeChatMessage.__dataclass_fields__)

    def test_link_card_keeps_url(self):
        """链接卡片原先只留标题、丢掉 <url>，下游无法解析链接。"""
        normalize = self._module().WeChatBridge.normalize_message_content
        raw = (
            '<?xml version="1.0"?>\n<msg><appmsg><title>某某视频</title>'
            "<url>https://example.com/v</url></appmsg></msg>"
        )
        out = normalize(raw)
        self.assertIn("某某视频", out)
        self.assertIn("https://example.com/v", out)

    def test_link_card_without_url_still_title_only(self):
        normalize = self._module().WeChatBridge.normalize_message_content
        raw = "<msg><appmsg><title>只有标题</title></appmsg></msg>"
        self.assertEqual(normalize(raw), "只有标题")

    def test_miniprogram_card_keeps_pagepath(self):
        """小程序卡片的 <url> 只是降级页，应保留 weappinfo.pagepath + appid。"""
        normalize = self._module().WeChatBridge.normalize_message_content
        raw = (
            '<?xml version="1.0"?><msg><appmsg><title>抽卡分析</title>'
            "<type>33</type><url>https://mp.weixin.qq.com/mp/waerrpage?appid=wx1</url>"
            "<weappinfo><pagepath><![CDATA[pages/a/b.html?uid=1]]></pagepath>"
            "<username>gh_1@app</username><appid>wx1</appid></weappinfo></appmsg></msg>"
        )
        out = normalize(raw)
        self.assertIn("抽卡分析", out)
        self.assertIn("pages/a/b.html?uid=1", out)
        self.assertIn("appid=wx1", out)
        self.assertNotIn("waerrpage", out)

    def test_miniprogram_without_pagepath_falls_back_to_url(self):
        normalize = self._module().WeChatBridge.normalize_message_content
        raw = (
            "<msg><appmsg><title>无路径</title><type>33</type>"
            "<url>https://mp.weixin.qq.com/mp/waerrpage?appid=wx2</url></appmsg></msg>"
        )
        out = normalize(raw)
        self.assertIn("无路径", out)
        self.assertIn("waerrpage", out)

    def test_link_card_ignores_empty_weappinfo(self):
        normalize = self._module().WeChatBridge.normalize_message_content
        raw = (
            "<msg><appmsg><title>拼多多商品</title><type>5</type>"
            "<url>https://mobile.yangkeduo.com/goods.html?ps=x</url>"
            "<weappinfo><pagepath /></weappinfo></appmsg></msg>"
        )
        self.assertIn(
            "https://mobile.yangkeduo.com/goods.html?ps=x", normalize(raw)
        )


class _FakeHistoryDb:
    """只实现启动水位初始化用到的三个接口（workdir / 会话列表 / 最新一条）。"""

    def __init__(self, workdir, stored, newest, broken=()):
        self.workdir = str(workdir)
        self._newest = dict(newest)
        self.broken = set(broken)
        path = Path(self.workdir) / "listener_watermark.json"
        path.write_text(json.dumps(stored, ensure_ascii=False), encoding="utf-8")

    def get_sessions(self, limit=500):
        return [{"username": name} for name in self._newest]

    def get_messages(self, user, limit=1):
        if user in self.broken:
            raise RuntimeError("分片缺失")
        return [{"sort_seq": self._newest[user]}]


class BridgeStartupHistoryTests(EngineTestCase):
    """启动时不能把停机期间的历史消息当成新消息。

    背景：底层 ``wechatauto`` 的 Listener 从持久化水位续传，机器人停一晚再启动，
    这一晚的群聊会被整批重放（实测一个活跃群 2 分钟灌进 10759 条，引擎照着历史里
    的 @ 逐条回复，还去下载几小时前分享的链接）。两道防线：

    1. 注册监听前把水位顶到库里最新一条——从源头不重放；
    2. 兜底按消息真实创建时间丢弃早于启动的消息——水位再次被写坏也不至于回错。
    """

    @staticmethod
    def _module():
        import importlib.util

        root = Path(__file__).resolve().parents[1]
        module_file = root / "packaging" / "wechat_bridge.py"
        spec = importlib.util.spec_from_file_location(
            "packaged_wechat_bridge_history", module_file
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _bridge(self, started_at):
        module = self._module()
        bridge = object.__new__(module.WeChatBridge)
        bridge._listen_started_at = started_at
        bridge._history_skipped = 0
        # _handle_message 在历史过滤之前先做自发消息/回流判定；这里绕过了
        # __init__，需要补齐判定路径会读到的实例属性（与 __init__ 默认值一致）。
        bridge._bot_names = set()
        bridge._self_wxid = ""
        bridge._recent_sent = {}
        bridge._recent_outbound = {}
        return bridge

    def test_message_created_before_start_is_history(self):
        bridge = self._bridge(time.time())
        msg = SimpleNamespace(create_time=time.time() - 3600)
        self.assertTrue(bridge._is_pre_start_history(msg))
        self.assertEqual(bridge._history_skipped, 1)

    def test_message_created_after_start_is_new(self):
        started = time.time()
        bridge = self._bridge(started)
        msg = SimpleNamespace(create_time=started + 1)
        self.assertFalse(bridge._is_pre_start_history(msg))
        self.assertEqual(bridge._history_skipped, 0)

    def test_grace_window_keeps_near_start_messages(self):
        """刚启动前几秒的消息可能是正常到达的，别误杀。"""
        started = time.time()
        bridge = self._bridge(started)
        msg = SimpleNamespace(create_time=started - 3)
        self.assertFalse(bridge._is_pre_start_history(msg))

    def test_missing_create_time_is_treated_as_new(self):
        """UI 轮询后端没有 create_time，无法判断时宁可多回也不能吞消息。"""
        bridge = self._bridge(time.time())
        self.assertFalse(bridge._is_pre_start_history(SimpleNamespace()))

    def test_no_baseline_before_listening_starts(self):
        bridge = self._bridge(0.0)
        msg = SimpleNamespace(create_time=time.time() - 3600)
        self.assertFalse(bridge._is_pre_start_history(msg))

    def test_handle_message_drops_history_before_any_processing(self):
        """历史消息在解析正文、查库之前就返回，不产生任何副作用。"""
        bridge = self._bridge(time.time())
        msg = SimpleNamespace(
            create_time=time.time() - 7200, content="早上好", sender="张三"
        )
        bridge._handle_message("123@chatroom", msg, room_name="某群")
        self.assertEqual(bridge._history_skipped, 1)

    def test_seed_raises_stale_watermark(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _FakeHistoryDb(
                tmp,
                stored={"g1@chatroom": 100, "g2@chatroom": 0},
                newest={"g1@chatroom": 900, "g2@chatroom": 500},
            )
            bridge = self._bridge(0.0)
            bridge._wx = SimpleNamespace(_db=db)
            self.assertEqual(bridge._seed_listener_watermark(), 2)
            data = json.loads(
                (Path(tmp) / "listener_watermark.json").read_text(encoding="utf-8")
            )
            self.assertEqual(data["g1@chatroom"], 900)
            self.assertEqual(data["g2@chatroom"], 500)

    def test_seed_never_lowers_watermark(self):
        """水位只能抬高：写小了会把已处理过的消息又推一遍。"""
        with tempfile.TemporaryDirectory() as tmp:
            db = _FakeHistoryDb(
                tmp,
                stored={"g1@chatroom": 999},
                newest={"g1@chatroom": 100},
            )
            bridge = self._bridge(0.0)
            bridge._wx = SimpleNamespace(_db=db)
            self.assertEqual(bridge._seed_listener_watermark(), 0)
            data = json.loads(
                (Path(tmp) / "listener_watermark.json").read_text(encoding="utf-8")
            )
            self.assertEqual(data["g1@chatroom"], 999)

    def test_seed_survives_unreadable_session(self):
        """单个会话读不出来（分片缺失/正在同步）不能拖住启动。"""
        with tempfile.TemporaryDirectory() as tmp:
            db = _FakeHistoryDb(
                tmp,
                stored={},
                newest={"g1@chatroom": 700, "g2@chatroom": 300},
                broken={"g2@chatroom"},
            )
            bridge = self._bridge(0.0)
            bridge._wx = SimpleNamespace(_db=db)
            self.assertEqual(bridge._seed_listener_watermark(), 1)
            data = json.loads(
                (Path(tmp) / "listener_watermark.json").read_text(encoding="utf-8")
            )
            self.assertNotIn("g2@chatroom", data)


class BridgeCardLookupTests(EngineTestCase):
    """卡片消息正文回查。

    背景：UIA 监听对「文件/链接/卡片」只给类型占位符，`<url>` 只落在数据库的
    `StrContent` 里。不回查的话，分享到微信的链接卡片永远解析不出来——用户看到
    的就是「发了链接没反应」。
    """

    @staticmethod
    def _module():
        import importlib.util

        root = Path(__file__).resolve().parents[1]
        module_file = root / "packaging" / "wechat_bridge.py"
        spec = importlib.util.spec_from_file_location(
            "packaged_wechat_bridge_card", module_file
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _bridge(self, rows):
        module = self._module()
        bridge = module.WeChatBridge(target_groups=[], on_message=None)

        class _DB:
            def __init__(self, rows):
                self.rows = rows

            def get_messages(self, user, limit=20):
                return list(self.rows)

        bridge._wx = SimpleNamespace(_db=_DB(rows))
        return bridge

    def test_returns_card_xml_by_local_id(self):
        xml = (
            '<?xml version="1.0"?><msg><appmsg><title>标题</title>'
            "<url>https://example.com/v</url></appmsg></msg>"
        )
        bridge = self._bridge([{"local_id": 7, "content": xml}])
        self.assertEqual(bridge._lookup_raw_content("123@chatroom", 7), xml)

    def test_missing_local_id_returns_empty(self):
        bridge = self._bridge([{"local_id": 7, "content": "x"}])
        self.assertEqual(bridge._lookup_raw_content("123@chatroom", None), "")

    def test_no_database_returns_empty(self):
        module = self._module()
        bridge = module.WeChatBridge(target_groups=[], on_message=None)
        self.assertEqual(bridge._lookup_raw_content("x", 1), "")

    def test_unknown_local_id_returns_empty(self):
        bridge = self._bridge([{"local_id": 7, "content": "x"}])
        with mock.patch.object(bridge.__class__, "RAW_LOOKUP_RETRY_DELAY", 0.0):
            self.assertEqual(bridge._lookup_raw_content("x", 99), "")

    def test_card_xml_yields_url_after_normalize(self):
        """回查到的 XML 归一化后必须带 URL，引擎才抽得出链接。"""
        xml = (
            '<?xml version="1.0"?>\n<msg>\n<appmsg>\n<title>某视频</title>\n'
            "<url>https://example.com/v</url>\n</appmsg>\n</msg>"
        )
        bridge = self._bridge([])
        out = bridge.normalize_message_content(xml)
        self.assertIn("https://example.com/v", out)


class BridgeAtDetectionTests(EngineTestCase):
    """入库 wechat_bridge.py 的「@ 机器人」识别与昵称自动刷新。

    背景：昵称只在连接时读一次，用户改了微信昵称就得重启程序才能生效。现在遇到
    「消息里有 @ 但没匹配上」时会按冷却时间重读一次昵称。
    """

    @staticmethod
    def _module():
        import importlib.util

        root = Path(__file__).resolve().parents[1]
        module_file = root / "packaging" / "wechat_bridge.py"
        spec = importlib.util.spec_from_file_location(
            "packaged_wechat_bridge_at", module_file
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @staticmethod
    def _bridge(names=(), loaded_at=None):
        """绕开 __init__ 造一个只带昵称状态的桥接对象。

        ``loaded_at`` 默认取当前时间：昵称刚读过，不会触发刷新。要测「昵称已过期」
        的场景就显式传 ``0.0``。
        """
        module = BridgeAtDetectionTests._module()
        bridge = object.__new__(module.WeChatBridge)
        bridge._bot_names = set(names)
        bridge._self_wxid = "wxid_self"
        bridge._identity_loaded_at = (
            time.monotonic() if loaded_at is None else loaded_at
        )
        return bridge

    class _Msg:
        """没有 is_at / is_at_me 字段的消息对象（同 wechatauto 实际行为）。"""

    def test_matches_bot_name(self):
        bridge = self._bridge(names={"小助手"})
        self.assertTrue(bridge._is_at_me(self._Msg(), "@小助手 在吗"))
        self.assertTrue(bridge._is_at_me(self._Msg(), "@小助手？"))
        self.assertTrue(bridge._is_at_me(self._Msg(), "在吗 @小助手"))
        # 零宽字符（微信 @ 后常带）也要认
        self.assertTrue(bridge._is_at_me(self._Msg(), "@小助手\u200b在吗"))
        self.assertFalse(bridge._is_at_me(self._Msg(), "@群助手 在吗"))
        self.assertFalse(bridge._is_at_me(self._Msg(), "随便聊聊"))

    def test_at_flag_on_message_object_is_respected(self):
        bridge = self._bridge(names={"小助手"})

        class _Flagged:
            is_at = True

        self.assertTrue(bridge._is_at_me(_Flagged(), "任意内容"))

    def test_rename_is_picked_up_without_restart(self):
        """改完昵称后，下一条 @ 消息就能自动跟上，不必重启程序。"""
        bridge = self._bridge(names={"小助手"}, loaded_at=0.0)

        def fake_load():
            bridge._bot_names = {"群助手"}
            bridge._identity_loaded_at = time.monotonic()

        bridge._load_bot_identity = fake_load
        self.assertTrue(bridge._is_at_me(self._Msg(), "@群助手 在吗"))
        self.assertEqual(bridge._bot_names, {"群助手"})

    def test_refresh_is_throttled(self):
        bridge = self._bridge(names={"小助手"}, loaded_at=0.0)
        calls = []

        def fake_load():
            calls.append(1)
            bridge._identity_loaded_at = time.monotonic()

        bridge._load_bot_identity = fake_load
        # 冷却期内连续两条不匹配的消息只重读一次
        self.assertFalse(bridge._is_at_me(self._Msg(), "@张三 在吗"))
        self.assertFalse(bridge._is_at_me(self._Msg(), "@李四 在吗"))
        self.assertEqual(len(calls), 1)

    def test_no_refresh_without_at_sign(self):
        bridge = self._bridge(names={"小助手"}, loaded_at=0.0)
        calls = []

        def fake_load():
            calls.append(1)

        bridge._load_bot_identity = fake_load
        self.assertFalse(bridge._is_at_me(self._Msg(), "普通群消息"))
        self.assertEqual(calls, [])

    def test_load_keeps_previous_names_when_nothing_readable(self):
        """读不到昵称时保留旧值——清空会让群里 @ 机器人彻底失效。"""
        bridge = self._bridge(names={"小助手"}, loaded_at=0.0)

        class _FakeWx:
            nickname = ""

            class _db:
                @staticmethod
                def get_self_info():
                    return {}

        bridge._wx = _FakeWx()
        bridge._load_bot_identity()
        self.assertEqual(bridge._bot_names, {"小助手"})

    def test_load_reads_nickname_and_wxid(self):
        bridge = self._bridge(names={"小助手"}, loaded_at=0.0)

        class _FakeWx:
            nickname = "群助手"

            class _db:
                @staticmethod
                def get_self_info():
                    return {"nick_name": "群助手", "username": "wxid_new"}

        bridge._wx = _FakeWx()
        bridge._load_bot_identity()
        self.assertEqual(bridge._bot_names, {"群助手", "wxid_new"})
        self.assertEqual(bridge._self_wxid, "wxid_new")

    def test_load_reads_wechat_id_alias(self):
        """别人常按微信号（老名字）@ 机器人，只认昵称会漏掉。"""
        bridge = self._bridge(names={"小助手"}, loaded_at=0.0)

        class _Cursor:
            @staticmethod
            def fetchone():
                return ("老名字",)

        class _Conn:
            def execute(self, sql, params):
                return _Cursor()

            def close(self):
                pass

        class _FakeDb:
            @staticmethod
            def get_self_info():
                return {"nick_name": "小助手", "username": "wxid_self"}

            @staticmethod
            def _contact_conn():
                return _Conn()

        class _FakeWx:
            nickname = "小助手"

        _FakeWx._db = _FakeDb
        bridge._wx = _FakeWx()
        bridge._load_bot_identity()
        self.assertEqual(bridge._bot_names, {"小助手", "wxid_self", "老名字"})
        self.assertTrue(bridge._is_at_me(self._Msg(), "@老名字\u2005在吗"))

    def test_alias_read_failure_keeps_nickname(self):
        """读联系人库失败时只少一个别名，不能把已有昵称清空。"""
        bridge = self._bridge(names={"小助手"}, loaded_at=0.0)

        class _FakeDb:
            @staticmethod
            def get_self_info():
                return {"nick_name": "小助手", "username": "wxid_self"}

            @staticmethod
            def _contact_conn():
                raise RuntimeError("库被占用")

        class _FakeWx:
            nickname = "小助手"

        _FakeWx._db = _FakeDb
        bridge._wx = _FakeWx()
        bridge._load_bot_identity()
        self.assertEqual(bridge._bot_names, {"小助手", "wxid_self"})


class BridgeRoomNameTests(EngineTestCase):
    """无名群（微信里没设群名称）的显示名兜底。

    背景：群聊如果没设群名称，contact.db 里的 ``nick_name`` / ``remark`` 都是空的，
    而微信搜索框只认名字、不认 ``xxx@chatroom``——发送前定位不到会话，表现就是
    「群里 @ 了机器人、模型也答了，但群里就是不出现回复」。这里按微信自己的显示
    习惯（成员昵称拼起来）给一个可搜索名兜底。
    """

    @staticmethod
    def _module():
        import importlib.util

        root = Path(__file__).resolve().parents[1]
        module_file = root / "packaging" / "wechat_bridge.py"
        spec = importlib.util.spec_from_file_location(
            "packaged_wechat_bridge_room", module_file
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    class _Db:
        def __init__(self, nickname="", members=()):
            self.nickname = nickname
            self.members = list(members)
            self.group_member_calls = 0

        def get_nickname(self, chat_id):
            return self.nickname

        def get_group_members(self, chat_id):
            self.group_member_calls += 1
            return list(self.members)

    class _BoomDb:
        @staticmethod
        def get_nickname(chat_id):
            return ""

        @staticmethod
        def get_group_members(chat_id):
            raise RuntimeError("数据库读不了")

    def _bridge(self, db):
        module = self._module()
        bridge = object.__new__(module.WeChatBridge)
        bridge._wx = SimpleNamespace(_db=db)
        bridge._room_names_by_id = {}
        bridge._chat_names = {}
        bridge._nameless_rooms_warned = set()
        return bridge

    def test_named_group_keeps_group_name(self):
        bridge = self._bridge(self._Db(nickname="摸鱼群"))
        self.assertEqual(bridge._chat_display_name("123@chatroom"), "摸鱼群")

    def test_nameless_group_falls_back_to_member_names(self):
        db = self._Db(
            members=[
                {"username": "wxid_a", "nick_name": "派蒙", "remark": ""},
                {"username": "wxid_b", "nick_name": "旅行者", "remark": ""},
                {"username": "wxid_c", "nick_name": "", "remark": ""},
            ]
        )
        bridge = self._bridge(db)
        self.assertEqual(bridge._chat_display_name("123@chatroom"), "派蒙、旅行者")

    def test_remark_wins_over_nickname(self):
        db = self._Db(
            members=[
                {"username": "wxid_a", "nick_name": "小明", "remark": "老板"},
                {"username": "wxid_b", "nick_name": "小红", "remark": ""},
            ]
        )
        bridge = self._bridge(db)
        self.assertEqual(bridge._chat_display_name("123@chatroom"), "老板、小红")

    def test_member_count_is_capped(self):
        db = self._Db(
            members=[
                {"username": f"wxid_{i}", "nick_name": f"成员{i}", "remark": ""}
                for i in range(6)
            ]
        )
        bridge = self._bridge(db)
        name = bridge._chat_display_name("123@chatroom")
        self.assertEqual(name, "成员0、成员1、成员2")
        self.assertEqual(len(name.split("、")), 3)

    def test_single_member_name_is_not_guessed(self):
        """只有一个成员名时不猜：微信搜索会先命中同名联系人，可能把群消息发进私聊。"""
        db = self._Db(
            members=[
                {"username": "wxid_a", "nick_name": "派蒙", "remark": ""},
                {"username": "wxid_b", "nick_name": "", "remark": ""},
            ]
        )
        bridge = self._bridge(db)
        self.assertEqual(bridge._chat_display_name("123@chatroom"), "123@chatroom")

    def test_member_lookup_failure_keeps_chat_id(self):
        bridge = self._bridge(self._BoomDb())
        self.assertEqual(bridge._chat_display_name("123@chatroom"), "123@chatroom")

    def test_nameless_group_is_warned_once(self):
        db = self._Db(members=[])
        bridge = self._bridge(db)
        bridge._chat_display_name("123@chatroom")
        self.assertIn("123@chatroom", bridge._nameless_rooms_warned)
        bridge._chat_display_name("123@chatroom")
        self.assertEqual(len(bridge._nameless_rooms_warned), 1)

    def test_private_chat_untouched(self):
        bridge = self._bridge(self._Db(nickname="", members=[]))
        self.assertEqual(bridge._chat_display_name("wxid_x"), "wxid_x")

    def test_display_name_is_cached(self):
        db = self._Db(
            members=[
                {"username": "wxid_a", "nick_name": "派蒙", "remark": ""},
                {"username": "wxid_b", "nick_name": "旅行者", "remark": ""},
            ]
        )
        bridge = self._bridge(db)
        bridge._chat_display_name("123@chatroom")
        bridge._chat_display_name("123@chatroom")
        self.assertEqual(db.group_member_calls, 1)


class BridgeMediaContextTests(EngineTestCase):
    """媒体提取上下文解析。

    回归点：桥接层走全局监听（``AddListenAll``），其 chat 占位
    ``_AllMessageChat`` 只有 ``who``/``_wxid``、没有 ``_db``，早期实现因此
    永远拿不到 db，图片/语音提取静默失败。现在必须回退到 ``self._wx._db``。
    """

    @staticmethod
    def _module():
        import importlib.util

        root = Path(__file__).resolve().parents[1]
        module_file = root / "packaging" / "wechat_bridge.py"
        spec = importlib.util.spec_from_file_location(
            "packaged_wechat_bridge_media", module_file
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @staticmethod
    def _bridge(module, wx):
        bridge = object.__new__(module.WeChatBridge)
        bridge._backend = "wechatauto"
        bridge._wx = wx
        return bridge

    def test_falls_back_to_bridge_db_when_chat_has_none(self):
        import types

        module = self._module()
        db = object()
        bridge = self._bridge(module, types.SimpleNamespace(_db=db))
        # 模拟 _AllMessageChat：只有 _wxid，没有 _db
        root = types.SimpleNamespace(_wxid="123@chatroom")
        msg = types.SimpleNamespace(
            local_id=42, parent=types.SimpleNamespace(root=root)
        )
        self.assertEqual(
            bridge._resolve_media_context(msg, "123@chatroom"),
            (42, db, "123@chatroom"),
        )

    def test_prefers_chat_db_when_available(self):
        import types

        module = self._module()
        chat_db = object()
        bridge = self._bridge(module, types.SimpleNamespace(_db=object()))
        root = types.SimpleNamespace(_wxid="123@chatroom", _db=chat_db)
        msg = types.SimpleNamespace(
            local_id=7, parent=types.SimpleNamespace(root=root)
        )
        self.assertEqual(
            bridge._resolve_media_context(msg, "123@chatroom"),
            (7, chat_db, "123@chatroom"),
        )

    def test_missing_local_id_returns_none(self):
        import types

        module = self._module()
        bridge = self._bridge(module, types.SimpleNamespace(_db=object()))
        root = types.SimpleNamespace(_wxid="x@chatroom")
        msg = types.SimpleNamespace(
            local_id=None, parent=types.SimpleNamespace(root=root)
        )
        self.assertIsNone(bridge._resolve_media_context(msg, "x@chatroom"))

    def test_non_numeric_local_id_returns_none(self):
        import types

        module = self._module()
        bridge = self._bridge(module, types.SimpleNamespace(_db=object()))
        root = types.SimpleNamespace(_wxid="x@chatroom")
        msg = types.SimpleNamespace(
            local_id="abc", parent=types.SimpleNamespace(root=root)
        )
        self.assertIsNone(bridge._resolve_media_context(msg, "x@chatroom"))


class StubResolver:
    """替代 LinkResolver 的测试替身：完全不触网。"""

    def __init__(self, infos=None, download_path=""):
        self.timeout = 5.0
        self._infos = dict(infos or {})
        self.download_path = download_path
        self.batches = []
        self.downloads = []

    def cached(self, url):
        return self._infos.get(url)

    async def resolve_many(self, urls, limit=3):
        self.batches.append(list(urls))
        return {url: self._infos[url] for url in urls if url in self._infos}

    async def download(self, url, outdir, max_mb=0):
        outcome = await self.download_detailed(url, outdir, max_mb)
        return outcome.path

    async def download_detailed(self, url, outdir, max_mb=0):
        self.downloads.append((url, outdir, max_mb))
        if not self.download_path:
            # 测试替身默认「确定性失败」：不触发引擎的重试退避，免得拖慢用例。
            return links_mod.DownloadOutcome(error="测试替身未配置下载结果",
                                             retryable=False)
        return links_mod.DownloadOutcome(path=self.download_path)


class LinkExtractTests(EngineTestCase):
    """从消息文本里抽取 URL。"""

    def test_extracts_http_and_bare_www(self):
        self.assertEqual(
            extract_urls("看 https://a.com/x 和 www.b.com/y，谢谢"),
            ["https://a.com/x", "http://www.b.com/y"],
        )

    def test_strips_trailing_punctuation(self):
        self.assertEqual(
            extract_urls("链接：https://youtu.be/abc。"), ["https://youtu.be/abc"]
        )
        self.assertEqual(extract_urls("见（https://a.com/b）"), ["https://a.com/b"])

    def test_keeps_balanced_parentheses(self):
        url = "https://en.wikipedia.org/wiki/Mercury_(planet)"
        self.assertEqual(extract_urls(url), [url])

    def test_does_not_swallow_following_chinese(self):
        self.assertEqual(extract_urls("http://a.com/b，还有别的"), ["http://a.com/b"])

    def test_dedupes_and_preserves_order(self):
        self.assertEqual(
            extract_urls("https://a.com https://b.com https://a.com"),
            ["https://a.com", "https://b.com"],
        )

    def test_no_url(self):
        self.assertEqual(extract_urls("没有链接"), [])
        self.assertEqual(extract_urls(""), [])


class LinkInfoTests(EngineTestCase):
    """解析结果压成上下文文本。"""

    def test_summary_contains_fields(self):
        info = LinkInfo(
            url="https://x",
            ok=True,
            title="标题",
            uploader="作者",
            duration=213,
            description="简介",
            extractor="YouTube",
            is_media=True,
            webpage_url="https://x",
        )
        text = info.summary()
        for token in ("[链接]", "标题：标题", "作者：作者", "时长：3:33", "简介：简介"):
            self.assertIn(token, text)

    def test_failure_summary(self):
        text = LinkInfo(url="https://x", ok=False, error="超时").summary()
        self.assertIn("解析失败", text)
        self.assertIn("超时", text)

    def test_custom_label_is_used_as_prefix(self):
        """推文等特殊来源可改写前缀（默认仍是「链接」）。"""
        self.assertTrue(LinkInfo(url="https://x").summary().startswith("[链接]"))
        info = LinkInfo(url="https://x", ok=True, label="推文", description="正文")
        self.assertTrue(info.summary().startswith("[推文]"))
        self.assertTrue(
            LinkInfo(url="https://x", ok=False, label="推文").summary().startswith(
                "[推文]"
            )
        )

    def test_meta_is_merged_into_summary(self):
        """额外元信息（推文时间/点赞）原样并入摘要。"""
        info = LinkInfo(
            url="https://x", ok=True, extractor="X", meta="2014-09-03 23:18 · 458 喜欢"
        )
        text = info.summary()
        self.assertIn("2014-09-03 23:18", text)
        self.assertIn("458 喜欢", text)
        # 空 meta 不应产生多余的分隔符
        self.assertNotIn("｜｜", LinkInfo(url="https://x", ok=True).summary())

    def test_format_block_joins_lines(self):
        block = format_link_block(
            [
                LinkInfo(url="https://a", ok=True, title="A"),
                LinkInfo(url="https://b", ok=True, title="B"),
            ]
        )
        self.assertEqual(len(block.splitlines()), 2)


class _FakeResponse:
    """urllib 响应的最小替身（仅短链展开用到的两个方法）。"""

    def __init__(self, final_url: str, body: bytes = b"") -> None:
        self._final = final_url
        self._body = body

    def geturl(self) -> str:
        return self._final

    def read(self, _n: int = -1) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class ShortLinkTests(EngineTestCase):
    """短链展开：yt-dlp 不认识 b23.tv 等主机，须先拿到真实地址。"""

    def _patch_urlopen(self, response):
        return mock.patch.object(
            links_mod.urllib.request, "urlopen", lambda *a, **k: response
        )

    def test_is_short_link(self):
        self.assertTrue(links_mod._is_short_link("https://b23.tv/P7kJlgt"))
        self.assertTrue(links_mod._is_short_link("https://www.b23.tv/abc"))
        self.assertFalse(links_mod._is_short_link("https://www.bilibili.com/video/BV1"))
        self.assertFalse(links_mod._is_short_link("https://example.com/b23.tv"))

    def test_tiktok_share_path_is_short_link(self):
        """TikTok 分享面板给的是 www.tiktok.com/t/<code>/，主机不变、路径没有 ID。"""
        self.assertTrue(
            links_mod._is_short_link("https://www.tiktok.com/t/ZPLKukcFL/")
        )
        self.assertTrue(links_mod._is_short_link("https://www.tiktok.com/t/ZTPDYW28D"))
        self.assertFalse(
            links_mod._is_short_link("https://www.tiktok.com/@user/video/7412345678")
        )
        self.assertFalse(links_mod._is_short_link("https://www.tiktok.com/@user"))

    def test_tiktok_share_link_expands_to_canonical(self):
        real = "https://www.tiktok.com/@user/video/7412345678901234567"
        with self._patch_urlopen(_FakeResponse(real)):
            target, err = links_mod.LinkResolver()._expand_short_link(
                "https://www.tiktok.com/t/ZPLKukcFL/"
            )
        self.assertEqual(err, "")
        self.assertEqual(target, real)

    def test_normal_url_is_not_expanded(self):
        """非短链主机不应产生任何网络请求。"""
        with mock.patch.object(
            links_mod.urllib.request,
            "urlopen",
            side_effect=AssertionError("不应发起请求"),
        ):
            self.assertEqual(
                links_mod.LinkResolver()._expand_short_link("https://example.com/x"),
                ("", ""),
            )

    def test_follows_redirect_to_real_page(self):
        resp = _FakeResponse("https://www.bilibili.com/video/BV1xx411c7mD")
        with self._patch_urlopen(resp):
            target, err = links_mod.LinkResolver()._expand_short_link("https://b23.tv/abc")
        self.assertEqual(err, "")
        self.assertEqual(target, "https://www.bilibili.com/video/BV1xx411c7mD")

    def test_dead_short_link_reports_error(self):
        body = b'{"code":-404,"message":"\xe5\x95\xa5\xe9\x83\xbd\xe6\x9c\xa8\xe6\x9c\x89","ttl":1}'
        resp = _FakeResponse("https://b23.tv/abc", body)
        with self._patch_urlopen(resp):
            target, err = links_mod.LinkResolver()._expand_short_link("https://b23.tv/abc")
        self.assertEqual(target, "")
        self.assertEqual(err, "短链已失效")

    def test_extracts_target_from_body(self):
        """JS/meta 跳转（无 302）时从正文里捞真实地址。"""
        body = b'<script>location.href="https://www.bilibili.com/video/BV1yy411c7mE"</script>'
        resp = _FakeResponse("https://b23.tv/abc", body)
        with self._patch_urlopen(resp):
            target, _ = links_mod.LinkResolver()._expand_short_link("https://b23.tv/abc")
        self.assertEqual(target, "https://www.bilibili.com/video/BV1yy411c7mE")

    def test_rekey_keeps_original_url(self):
        info = LinkInfo(url="https://www.bilibili.com/video/BV1", ok=True, title="T")
        links_mod._rekey(info, "https://b23.tv/abc", "https://www.bilibili.com/video/BV1")
        self.assertEqual(info.url, "https://b23.tv/abc")
        self.assertEqual(info.webpage_url, "https://www.bilibili.com/video/BV1")

    def test_resolve_sync_rekeys_result_to_original_url(self):
        """展开后缓存键必须是原始短链（_link_block 按原文查找）。"""
        resolver = links_mod.LinkResolver()
        resolver._extract_with_ytdlp = lambda module, url: LinkInfo(
            url=url, ok=True, title="真实标题", webpage_url=url
        )
        resp = _FakeResponse("https://www.bilibili.com/video/BV1xx411c7mD")
        with self._patch_urlopen(resp), mock.patch.object(
            links_mod, "load_yt_dlp", lambda: object()
        ):
            info = resolver._resolve_sync("https://b23.tv/abc")
        self.assertEqual(info.url, "https://b23.tv/abc")
        self.assertEqual(info.title, "真实标题")
        self.assertEqual(info.webpage_url, "https://www.bilibili.com/video/BV1xx411c7mD")

    def test_dead_short_link_short_circuits_resolve(self):
        body = b'{"code":-404}'
        resp = _FakeResponse("https://b23.tv/abc", body)
        with self._patch_urlopen(resp):
            info = links_mod.LinkResolver()._resolve_sync("https://b23.tv/abc")
        self.assertFalse(info.ok)
        self.assertEqual(info.error, "短链已失效")

    def test_clean_display_url_strips_tracking_params(self):
        noisy = (
            "https://www.bilibili.com/video/BV19pHi6UEmz/?buvid=XU8&mid=GVK"
            "&p=1&share_source=COPY&unique_k=hOgf9CN&up_id=354"
        )
        self.assertEqual(
            links_mod._clean_display_url(noisy),
            "https://www.bilibili.com/video/BV19pHi6UEmz/",
        )

    def test_clean_display_url_keeps_meaningful_query(self):
        self.assertEqual(
            links_mod._clean_display_url("https://example.com/watch?v=abc123"),
            "https://example.com/watch?v=abc123",
        )
        self.assertEqual(
            links_mod._clean_display_url("https://example.com/plain"),
            "https://example.com/plain",
        )

    def test_download_expands_short_link(self):
        """下载前也必须展开短链，否则 yt-dlp 拿不到真实地址。"""
        resolver = links_mod.LinkResolver()
        seen = {}

        class _FakeYDL:
            def __init__(self, options):
                seen["options"] = options

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def extract_info(self, url, download=True):
                seen["url"] = url
                return {"requested_downloads": [{"filepath": ""}]}

        resp = _FakeResponse("https://www.bilibili.com/video/BV1xx411c7mD")
        with tempfile.TemporaryDirectory() as tmp:
            with self._patch_urlopen(resp), mock.patch.object(
                links_mod, "load_yt_dlp", lambda: SimpleNamespace(YoutubeDL=_FakeYDL)
            ):
                resolver._download_sync("https://b23.tv/abc", tmp, 0)
        self.assertEqual(seen["url"], "https://www.bilibili.com/video/BV1xx411c7mD")


class BridgeFileSendConfirmTests(EngineTestCase):
    """附件发送后的「数据库回查确认」。

    回归点：``guia._paste_attachment_and_send`` 对**非图片**附件无条件返回成功
    （不检测草稿、按完回车就 return True），微信若因体积超限等原因没把附件放上去，
    桥接层既收不到异常也收不到失败，只表现为「聊天里什么都没多出来」。
    0.8.7 实测：群里 101.6 MB 的视频被静默吞掉，日志却记成功。
    所以发送后必须回查数据库，把静默失败变成明确失败。
    """

    @staticmethod
    def _module():
        import importlib.util

        root = Path(__file__).resolve().parents[1]
        module_file = root / "packaging" / "wechat_bridge.py"
        spec = importlib.util.spec_from_file_location(
            "packaged_wechat_bridge_filesend", module_file
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @staticmethod
    def _bridge(module, wx):
        bridge = object.__new__(module.WeChatBridge)
        bridge._backend = "wechatauto"
        bridge._wx = wx
        bridge.FILE_CONFIRM_TIMEOUT_SECONDS = 0.6
        return bridge

    def test_confirms_when_attachment_lands(self):
        """发送后库里出现「自己发的视频消息」→ 确认成功。"""
        module = self._module()
        fake = _FakeWxDb(
            seq=100,
            new=[{"sender_id": 2, "type": "视频", "sort_seq": 101}],
        )
        bridge = self._bridge(module, SimpleNamespace(_db=fake))
        self.assertTrue(bridge._confirm_file_sent("群聊", 100))

    def test_fails_when_nothing_lands(self):
        """库里什么都没多出来 → 判定失败（而不是报成功）。"""
        module = self._module()
        fake = _FakeWxDb(seq=100, new=[])
        bridge = self._bridge(module, SimpleNamespace(_db=fake))
        self.assertFalse(bridge._confirm_file_sent("群聊", 100))

    def test_ignores_peer_messages_and_text(self):
        """别人发的、或纯文本消息都不算附件落地。"""
        module = self._module()
        fake = _FakeWxDb(
            seq=100,
            new=[
                {"sender_id": 1, "type": "视频", "sort_seq": 101},
                {"sender_id": 2, "type": "文本", "sort_seq": 102},
            ],
        )
        bridge = self._bridge(module, SimpleNamespace(_db=fake))
        self.assertFalse(bridge._confirm_file_sent("群聊", 100))

    def test_accepts_all_attachment_types(self):
        """图片 / 视频 / 文件三种类型都算落地（视频正文里没有文件名，只能靠类型）。"""
        module = self._module()
        for kind in ("图片", "视频", "文件/链接/卡片"):
            fake = _FakeWxDb(
                seq=1, new=[{"sender_id": 2, "type": kind, "sort_seq": 2}]
            )
            bridge = self._bridge(module, SimpleNamespace(_db=fake))
            with self.subTest(kind=kind):
                self.assertTrue(bridge._confirm_file_sent("群聊", 1))

    def test_unverifiable_baseline_is_not_a_failure(self):
        """拿不到水位（-1）或没有数据库时不阻断发送。"""
        module = self._module()
        bridge = self._bridge(module, SimpleNamespace(_db=None))
        self.assertTrue(bridge._confirm_file_sent("群聊", 100))
        bridge = self._bridge(
            module, SimpleNamespace(_db=_FakeWxDb(seq=0, new=[]))
        )
        self.assertTrue(bridge._confirm_file_sent("群聊", -1))

    def test_target_seq_returns_minus_one_without_db(self):
        module = self._module()
        bridge = self._bridge(module, SimpleNamespace(_db=None))
        self.assertEqual(bridge._target_seq("群聊"), -1)

    def test_target_seq_resolves_display_name(self):
        """按显示名发送，回查要用反查到的 username。"""
        module = self._module()
        fake = _FakeWxDb(seq=7, new=[], username="43081897466@chatroom")
        bridge = self._bridge(module, SimpleNamespace(_db=fake))
        self.assertEqual(bridge._target_seq("玩什么游戏"), 7)
        self.assertEqual(fake.asked_for, "43081897466@chatroom")

    def test_send_file_sync_fails_when_not_confirmed(self):
        """SendFiles 说成功、但库里没有 → 整体返回 False。"""
        module = self._module()
        fake = _FakeWxDb(seq=100, new=[])
        wx = SimpleNamespace(_db=fake, SendFiles=lambda *a, **k: None)
        bridge = self._bridge(module, wx)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "clip.mp4"
            target.write_bytes(b"x")
            self.assertFalse(bridge._send_file_sync("群聊", str(target)))

    def test_send_file_sync_rejects_explicit_failure(self):
        """SendFiles 明确返回失败 → 不再回查，直接失败。"""
        module = self._module()
        fake = _FakeWxDb(seq=100, new=[])
        wx = SimpleNamespace(_db=fake, SendFiles=lambda *a, **k: 0)
        bridge = self._bridge(module, wx)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "clip.mp4"
            target.write_bytes(b"x")
            self.assertFalse(bridge._send_file_sync("群聊", str(target)))

    def test_reset_layout_recalibration(self):
        """把 wechatauto「每会话只校准一次」的标志复位，让探测失败能再校准。"""
        module = self._module()
        gui = SimpleNamespace(_auto_recalibrated=True)
        bridge = self._bridge(module, SimpleNamespace(_gui=gui))
        bridge._reset_layout_recalibration()
        self.assertFalse(gui._auto_recalibrated)
        # 没有 _gui 或标志不存在时安静跳过
        bridge = self._bridge(module, SimpleNamespace())
        bridge._reset_layout_recalibration()

    # -- 明确被拒时重试（0.8.9） -------------------------------------------

    def _counting_wx(self, module, results, fake):
        calls = {"n": 0}

        def send_files(*args, **kwargs):
            index = min(calls["n"], len(results) - 1)
            calls["n"] += 1
            return results[index]

        wx = SimpleNamespace(_db=fake, SendFiles=send_files)
        return wx, calls

    def _tmp_file(self, tmp):
        target = Path(tmp) / "clip.mp4"
        target.write_bytes(b"x")
        return str(target)

    def test_retries_when_wechat_explicitly_rejects(self):
        """微信明确拒绝 → 附件没粘上去，重发是安全的，应重试到上限。"""
        module = self._module()
        fake = _FakeWxDb(seq=100, new=[])
        wx, calls = self._counting_wx(module, [0, 0], fake)
        bridge = self._bridge(module, wx)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(bridge._send_file_sync("群聊", self._tmp_file(tmp)))
        self.assertEqual(calls["n"], 2, "明确被拒时应重试到 FILE_SEND_ATTEMPTS 次")

    def test_succeeds_on_second_attempt(self):
        """第一次被拒、第二次成功并落库 → 整体成功。"""
        module = self._module()
        fake = _FakeWxDb(seq=100, new=[{"sender_id": 2, "type": "视频", "sort_seq": 101}])
        wx, calls = self._counting_wx(module, [0, None], fake)
        bridge = self._bridge(module, wx)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(bridge._send_file_sync("群聊", self._tmp_file(tmp)))
        self.assertEqual(calls["n"], 2)

    def test_does_not_retry_when_only_unconfirmed(self):
        """操作执行了但库没确认（可能只是落库慢）→ 不重试，避免同一附件发两遍。"""
        module = self._module()
        fake = _FakeWxDb(seq=100, new=[])
        wx, calls = self._counting_wx(module, [None, None], fake)
        bridge = self._bridge(module, wx)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(bridge._send_file_sync("群聊", self._tmp_file(tmp)))
        self.assertEqual(calls["n"], 1, "落库未确认时不得重发（会重复发送）")

    def test_large_attachment_warns_but_still_attempts(self):
        """大附件只告警、**不拦截**——微信上限随会话类型变化（自聊可达 10 GB），
        拦掉一个本来发得出去的文件比白试一轮更糟。"""
        module = self._module()
        fake = _FakeWxDb(seq=100, new=[{"sender_id": 2, "type": "视频", "sort_seq": 101}])
        wx, calls = self._counting_wx(module, [None], fake)
        bridge = self._bridge(module, wx)
        bridge.FILE_SEND_SIZE_WARN_MB = 1
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "big.mp4"
            target.write_bytes(b"x" * (1024 * 1024 + 1))  # 略超 1 MB
            self.assertTrue(bridge._send_file_sync("群聊", str(target)))
        self.assertEqual(calls["n"], 1, "大附件仍然要真的尝试发送")

    def test_oversize_hint_empty_for_sendable_file(self):
        """正常体积返回空串（不告警）；0 表示不打这条告警。"""
        module = self._module()
        bridge = self._bridge(module, SimpleNamespace(_db=None))
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "small.mp4"
            target.write_bytes(b"x" * 1024)
            self.assertEqual(bridge._oversize_hint(str(target)), "")
            bridge.FILE_SEND_SIZE_WARN_MB = 0
            self.assertEqual(bridge._oversize_hint(str(target)), "")

    def test_oversize_hint_reports_size(self):
        """告警里要带上实际体积与参考值，便于直接看懂日志。"""
        module = self._module()
        bridge = self._bridge(module, SimpleNamespace(_db=None))
        bridge.FILE_SEND_SIZE_WARN_MB = 1
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "big.mp4"
            target.write_bytes(b"x" * (2 * 1024 * 1024))
            hint = bridge._oversize_hint(str(target))
        self.assertIn("2.0 MB", hint)
        self.assertIn("1 MB", hint)

    def test_nudges_enter_when_unconfirmed_then_succeeds(self):
        """附件粘进输入框了、但回车被微信吞了 → 补按回车后发送成功。

        实测那条 101.6 MB 的视频：微信 10:26:45 就把原始文件拷进了自己的视频
        目录（说明**粘贴成功**），但数据库直到 12:33 人工点「发送」才有消息行——
        附件一直在输入框里躺着（用户截图可见）。所以「没确认」时该做的是
        **再按一次回车**，而不是直接判失败。
        """
        module = self._module()
        fake = _FakeWxDb(seq=100, new=[])
        pressed = []
        gui = SimpleNamespace(
            get_input_box=lambda: (0, 0, 10, 10),
            focus_input=lambda box: True,
            _input=SimpleNamespace(key=lambda vk: pressed.append(vk)),
        )
        wx = SimpleNamespace(_db=fake, SendFiles=lambda *a, **k: None, _gui=gui)
        bridge = self._bridge(module, wx)
        bridge.FILE_SEND_ENTER_NUDGE_INTERVAL = 0.0
        results = [False, True]  # 第一次没确认；补按回车后确认
        bridge._confirm_file_sent = lambda *a: results.pop(0) if results else True
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(bridge._send_file_sync("群聊", self._tmp_file(tmp)))
        self.assertEqual(len(pressed), 1, "应补按一次回车")

    def test_gives_up_after_nudges_exhausted(self):
        """补按回车用完仍没确认 → 判失败（不再无限按）。"""
        module = self._module()
        fake = _FakeWxDb(seq=100, new=[])
        pressed = []
        gui = SimpleNamespace(
            get_input_box=lambda: (0, 0, 10, 10),
            focus_input=lambda box: True,
            _input=SimpleNamespace(key=lambda vk: pressed.append(vk)),
        )
        wx = SimpleNamespace(_db=fake, SendFiles=lambda *a, **k: None, _gui=gui)
        bridge = self._bridge(module, wx)
        bridge.FILE_SEND_ENTER_NUDGE_INTERVAL = 0.0
        bridge._confirm_file_sent = lambda *a: False
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(bridge._send_file_sync("群聊", self._tmp_file(tmp)))
        self.assertEqual(len(pressed), module.WeChatBridge.FILE_SEND_ENTER_NUDGES)

    def test_does_not_press_enter_without_input_box(self):
        """定位不到输入框时**不**补按回车——回车会落到当前有焦点的别的窗口上。"""
        module = self._module()
        pressed = []
        gui = SimpleNamespace(
            get_input_box=lambda: None,
            focus_input=lambda box: True,
            _input=SimpleNamespace(key=lambda vk: pressed.append(vk)),
        )
        self.assertFalse(module.WeChatBridge._press_enter(gui))
        self.assertEqual(pressed, [])

    def test_does_not_press_enter_when_focus_fails(self):
        """聚焦输入框失败时也不按回车。"""
        module = self._module()
        pressed = []
        gui = SimpleNamespace(
            get_input_box=lambda: (0, 0, 10, 10),
            focus_input=lambda box: False,
            _input=SimpleNamespace(key=lambda vk: pressed.append(vk)),
        )
        self.assertFalse(module.WeChatBridge._press_enter(gui))
        self.assertEqual(pressed, [])


class BridgeRecallTests(EngineTestCase):
    """桥接层撤回：能力检查、调用底层 API、失败如实返回。"""

    @staticmethod
    def _module():
        import importlib.util

        root = Path(__file__).resolve().parents[1]
        module_file = root / "packaging" / "wechat_bridge.py"
        spec = importlib.util.spec_from_file_location(
            "packaged_wechat_bridge_recall", module_file
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _bridge(self, module, wx, backend="wechatauto", connected=True):
        bridge = object.__new__(module.WeChatBridge)
        bridge._backend = backend
        bridge._wx = wx
        bridge._status = (
            module.ConnectionStatus.CONNECTED
            if connected
            else module.ConnectionStatus.DISCONNECTED
        )
        bridge._send_gate = None
        bridge._last_send_at = 0.0
        return bridge

    def test_calls_underlying_api(self):
        module = self._module()
        calls: list[str] = []

        def _recall(who=None):
            calls.append(who)
            return SimpleNamespace(is_success=True)

        wx = SimpleNamespace(RecallLastMessage=_recall)
        bridge = self._bridge(module, wx)
        self.assertTrue(asyncio.run(bridge.recall_last_message("测试群")))
        self.assertEqual(calls, ["测试群"])

    def test_failure_is_reported(self):
        module = self._module()
        wx = SimpleNamespace(
            RecallLastMessage=lambda who=None: SimpleNamespace(is_success=False)
        )
        bridge = self._bridge(module, wx)
        self.assertFalse(asyncio.run(bridge.recall_last_message("测试群")))

    def test_unsupported_backend_is_rejected(self):
        """wxauto4 等后端没有撤回能力，要如实拒绝而不是假装成功。"""
        module = self._module()
        calls: list[str] = []
        wx = SimpleNamespace(RecallLastMessage=lambda who=None: calls.append(who))
        bridge = self._bridge(module, wx, backend="wxauto4")
        self.assertFalse(asyncio.run(bridge.recall_last_message("测试群")))
        self.assertEqual(calls, [])

    def test_not_connected_is_rejected(self):
        module = self._module()
        wx = SimpleNamespace(RecallLastMessage=lambda who=None: True)
        bridge = self._bridge(module, wx, connected=False)
        self.assertFalse(asyncio.run(bridge.recall_last_message("测试群")))

    def test_uia_recall_used_when_self_row_found(self):
        """认出自己那一行时走「右键自己 → 点撤回」，不去右键别人最新的消息。"""
        module = self._module()

        class _Row:
            ClassName = "mmui::ChatVideoItemView"

            def __init__(self):
                self.BoundingRectangle = SimpleNamespace(
                    left=0, top=100, right=400, bottom=160
                )

        self_row = _Row()

        class _List:
            def GetChildren(self):
                return [self_row]

        clicked: list[str] = []
        uia = SimpleNamespace(
            ensure_window=lambda: True,
            current_chat=lambda: "测试群",
            _message_list=lambda: _List(),
            _set_cursor=lambda x, y: None,
            _right_click=lambda: None,
            _uia_find_menu_item=lambda name: SimpleNamespace(name=name),
            _uia_click_menu_item=lambda item: clicked.append(item.name) or True,
        )
        wx = SimpleNamespace(
            _gui=SimpleNamespace(_get_uia=lambda: uia),
            RecallLastMessage=lambda who=None: self.fail("不该走兜底路径"),
        )
        bridge = self._bridge(module, wx)
        # 假消息行的重心在右侧 → 认成「自己发的」。
        bridge._row_ink_centroid_x = lambda rect: rect.right - 60
        self.assertTrue(asyncio.run(bridge.recall_last_message("测试群")))
        self.assertEqual(clicked, ["撤回"])


class _FakeGui:
    """只实现 `_strict_input_box` 用到的那几个方法。"""

    def __init__(self, boxes):
        """``boxes`` 是像素探测依次返回的值（None 表示探测失败）。"""
        self._boxes = list(boxes)
        self.probe_calls = 0
        self.recalibrated = 0
        self._auto_recalibrated = True

    def _probe_input_box(self):
        self.probe_calls += 1
        if not self._boxes:
            return None
        value = self._boxes.pop(0)
        return value

    def _get_uia(self):
        """模拟「UIA 不可用」——本类专测像素兜底那条路。"""
        return None

    def _update_render_rect(self):
        pass

    def calibrate_layout(self):
        self.recalibrated += 1


class StrictInputBoxTests(EngineTestCase):
    """输入框严格定位：探测失败必须返回 None，不能给猜测坐标。

    回归点：wechatauto 的 ``get_input_box()`` 探测失败时会兜底返回一个按
    ``render_h`` 比例算出来的猜测矩形，**永不返回 None**；而库里所有安全网
    （``focus_input`` 的 ``if not box``、``_open_chat_and_settle`` 的 5 次重试、
    ``send_file`` 的会话复用判断）都建立在「失败返回 None」上，于是一次性全部
    失效——附件被粘到错误坐标上，聊天里什么都没多出来，日志却记成功。
    """

    @staticmethod
    def _module():
        return BridgeFileSendConfirmTests._module()

    def setUp(self):
        super().setUp()
        self.module = self._module()
        self._old_interval = self.module._INPUT_BOX_PROBE_INTERVAL
        self.module._INPUT_BOX_PROBE_INTERVAL = 0.0
        # 像素兜底换成「按序列返回」的假实现，让本类只关心重试/重校准逻辑；
        # 真正的像素探测由 PixelInputBoxProbeTests 覆盖。
        self._old_probe = self.module._probe_input_box_rightside
        self.module._probe_input_box_rightside = lambda gui: gui._probe_input_box()

    def tearDown(self):
        self.module._INPUT_BOX_PROBE_INTERVAL = self._old_interval
        self.module._probe_input_box_rightside = self._old_probe

    def test_returns_box_when_probe_succeeds(self):
        gui = _FakeGui([None, (10, 20, 30, 40)])
        self.assertEqual(self.module._strict_input_box(gui), (10, 20, 30, 40))
        self.assertEqual(gui.recalibrated, 0, "探测成功时不该触发重新校准")

    def test_recalibrates_then_returns_box(self):
        """探测失败 → 强制重新校准一次 → 校准后探测成功。"""
        gui = _FakeGui([None] * 6 + [(1, 2, 3, 4)])
        self.assertEqual(self.module._strict_input_box(gui), (1, 2, 3, 4))
        self.assertEqual(gui.recalibrated, 1)
        self.assertFalse(gui._auto_recalibrated, "必须无视「每会话一次」的限制")

    def test_returns_none_instead_of_guessed_box(self):
        """探测 + 重校准都失败 → 返回 None（而不是猜测矩形）。"""
        gui = _FakeGui([None] * 20)
        self.assertIsNone(self.module._strict_input_box(gui))
        self.assertEqual(gui.recalibrated, 1)

    def test_recalibration_is_throttled(self):
        """重新校准开销大，间隔内不重复触发。"""
        gui = _FakeGui([None] * 20)
        self.module._INPUT_BOX_RECALIBRATE_INTERVAL = 9999.0
        self.assertIsNone(self.module._strict_input_box(gui))
        self.module._strict_input_box(gui)
        self.assertEqual(gui.recalibrated, 1, "第二次调用不应再次校准")


class _Rect:
    """UIA 的 ``BoundingRectangle``。"""

    def __init__(self, left, top, right, bottom):
        self.left, self.top, self.right, self.bottom = left, top, right, bottom


class _FakeUia:
    """只实现 UIA 取输入框 / 点击用到的那两个方法。"""

    def __init__(self, rect=None, clicks=None):
        self._win = object()
        self._rect = rect
        self._clicks = clicks if clicks is not None else []
        self.chat_input_calls = 0

    def _chat_input(self, win=None):
        self.chat_input_calls += 1
        if self._rect is None:
            return None
        return SimpleNamespace(BoundingRectangle=self._rect)

    def _click_at(self, x, y, right=False):
        self._clicks.append((x, y))


class UiaInputBoxTests(EngineTestCase):
    """输入框定位优先走 UIA：矩形精确、不需要截屏。

    回归点：像素探测依赖 ``right_pane_left``（= ``sidebar_ratio * render_w``），
    而 ``sidebar_ratio`` 可能是 ``calibrate_layout()`` 失败后**静默回落**的默认值
    0.22，于是探测必然失败；UIA 的 ``mmui::ChatInputField`` 矩形不受此影响，
    窗口缩在托盘里也照样有值。
    """

    @staticmethod
    def _module():
        return BridgeFileSendConfirmTests._module()

    def _gui(self, uia):
        return SimpleNamespace(
            _get_uia=lambda: uia, origin_x=100, origin_y=50,
            _update_render_rect=lambda: None,
        )

    def test_converts_absolute_rect_to_render_relative(self):
        module = self._module()
        uia = _FakeUia(_Rect(300, 400, 1300, 700))
        box = module._uia_input_box(self._gui(uia))
        self.assertEqual(box, (200, 350, 1200, 650))

    def test_rejects_degenerate_rects(self):
        """太小的矩形不是输入框（多半是别的 Edit）。"""
        module = self._module()
        for rect in (_Rect(0, 0, 40, 700), _Rect(0, 0, 900, 20)):
            with self.subTest(rect=(rect.left, rect.top, rect.right, rect.bottom)):
                self.assertIsNone(module._uia_input_box(self._gui(_FakeUia(rect))))

    def test_returns_none_when_uia_unavailable(self):
        module = self._module()
        self.assertIsNone(module._uia_input_box(self._gui(None)))
        self.assertIsNone(module._uia_input_box(self._gui(_FakeUia(None))))

    def test_failure_is_backed_off(self):
        """UIA 层不可用时冷却一段时间，别在热路径上反复付超时代价。"""
        module = self._module()
        calls = {"n": 0}

        def broken():
            calls["n"] += 1
            raise RuntimeError("UIA 未初始化")

        gui = SimpleNamespace(_get_uia=broken)
        self.assertIsNone(module._uia_input_box(gui))
        self.assertGreater(module._uia_input_box_disabled_until, time.time())
        self.assertIsNone(module._uia_input_box(gui))
        self.assertEqual(calls["n"], 1, "冷却期内不应再次调用 UIA")

    def test_strict_input_box_prefers_uia(self):
        """UIA 拿到值就不必再截屏探测。"""
        module = self._module()
        module._INPUT_BOX_PROBE_INTERVAL = 0.0
        probed = {"n": 0}

        def probe(_gui):
            probed["n"] += 1
            return None

        module._probe_input_box_rightside = probe
        uia = _FakeUia(_Rect(300, 400, 1300, 700))
        box = module._strict_input_box(self._gui(uia))
        self.assertEqual(box, (200, 350, 1200, 650))
        self.assertEqual(probed["n"], 0, "UIA 成功时不该走像素兜底")


class _PixelGui:
    """合成一块「微信界面」用于像素探测。

    左半是会话列表（灰 ``(238,238,240)``），右半是聊天区（白）；下半是输入框，
    顶边有一条 ``divider`` px 的浅灰分界线——与真实界面同构。
    """

    def __init__(
        self,
        render_w=1000,
        render_h=800,
        origin_x=0,
        origin_y=0,
        right_pane_left=0,
        input_top=520,
        divider=2,
        msg_left=500,
    ):
        self.render_w = render_w
        self.render_h = render_h
        self.origin_x = origin_x
        self.origin_y = origin_y
        self.right_pane_left = right_pane_left
        self.input_top = input_top
        self.divider = divider
        self.msg_left = msg_left
        self.boxes: list[tuple] = []

    def _grab_screen(self, box=None):
        from PIL import Image

        self.boxes.append(box)
        x0, y0, x1, y1 = box
        width, height = max(1, x1 - x0), max(1, y1 - y0)
        img = Image.new("RGB", (width, height), (255, 255, 255))
        px = img.load()
        for yy in range(height):
            ay = y0 + yy
            if ay >= self.input_top:
                band = "box"
            elif ay >= self.input_top - self.divider:
                band = "divider"
            else:
                band = "message"
            for xx in range(width):
                ax = x0 + xx
                if ax < self.msg_left:
                    px[xx, yy] = (238, 238, 240)
                elif band == "divider":
                    px[xx, yy] = (224, 224, 224)
                else:
                    px[xx, yy] = (255, 255, 255)
        return img


class PixelInputBoxProbeTests(EngineTestCase):
    """像素兜底：探测行**从右半侧起扫**，不依赖可能是默认值的 ``sidebar_ratio``。

    回归点（0.8.9 实测）：本机 ``layout-*.json`` 里 ``sidebar_ratio: 0.22``
    正好等于模块默认常量（``calibrate_layout()`` 的「搜索」OCR 锚点失败后静默
    回落），而真值 ≈0.384。按 0.22 起扫会多扫进 274px 会话列表底色
    ``(238,238,240)``，把白度从 **0.988 压到 0.782**，正好卡在 0.80 阈值之下，
    探测必然失败——日志里刷屏的「输入框定位失败」就是这么来的。
    """

    @staticmethod
    def _module():
        return BridgeFileSendConfirmTests._module()

    def test_returns_none_without_render_size(self):
        module = self._module()
        self.assertIsNone(module._probe_input_box_rightside(_PixelGui(render_w=0)))
        self.assertIsNone(module._probe_input_box_rightside(_PixelGui(render_h=0)))

    def test_ignores_uncalibrated_sidebar_ratio(self):
        """``right_pane_left`` 是默认值 0 / 0.22 时也必须能定位成功。"""
        module = self._module()
        for pane_left in (0, 220):
            with self.subTest(right_pane_left=pane_left):
                gui = _PixelGui(right_pane_left=pane_left)
                box = module._probe_input_box_rightside(gui)
                self.assertEqual(box, (500, 520, 1000, 680))
                # 第一个探测行必须从右半侧起扫（x=500），绝不落进会话列表。
                self.assertEqual(gui.boxes[0][0], 500)

    def test_requires_a_thin_divider_above(self):
        """顶边上方必须是 1-4px 细灰分界线，否则判为渲染未稳定。"""
        module = self._module()
        # 输入框顶边低到探测行之外 → 竖扫碰不到分界线 → 失败。
        self.assertIsNone(
            module._probe_input_box_rightside(_PixelGui(input_top=790))
        )

    def test_grey_row_is_rejected(self):
        """探测行整行不白（例如落在会话列表上）→ 该行作废，探测失败。"""
        module = self._module()
        self.assertIsNone(
            module._probe_input_box_rightside(_PixelGui(msg_left=1000))
        )



class WeChatWindowVisibilityTests(EngineTestCase):
    """附件/图片发送前先把微信主窗恢复可见。

    回归点（0.8.9 实测）：窗口隐藏时 ``GetWindowRect`` 仍返回完全正确的矩形，
    但 ``ImageGrab.grab`` 抓到的是**别的程序的画面**，于是所有像素判断一起失效
    ——日志里刷屏的「输入框定位失败」就是这么来的。
    """

    @staticmethod
    def _module():
        return BridgeFileSendConfirmTests._module()

    def test_private_handle_is_cached_and_distinct(self):
        import ctypes

        module = self._module()
        shared = ctypes.windll.user32
        before = shared.SendMessageW.argtypes
        first = module._user32()
        self.assertIs(first, module._user32(), "应缓存同一个句柄")
        self.assertIsNot(first, shared, "必须是独立句柄")
        self.assertEqual(
            shared.SendMessageW.argtypes, before,
            "不得改动共享单例的函数签名",
        )

    def test_ensure_visible_fails_open_without_hwnd(self):
        """拿不到句柄时判断不了 → 不阻断发送（返回 True）。"""
        module = self._module()
        self.assertTrue(module._ensure_wechat_visible(SimpleNamespace()))
        self.assertTrue(
            module._ensure_wechat_visible(SimpleNamespace(main_hwnd=0))
        )

    def test_ensure_visible_restores_a_hidden_window(self):
        """主窗被缩到托盘（``IsWindowVisible`` 为假）→ 恢复显示后继续发送。"""
        try:
            import win32gui
        except ImportError:  # pragma: no cover - 缺 pywin32 时跳过
            self.skipTest("缺少 pywin32")

        module = self._module()
        try:
            hwnd = win32gui.CreateWindow(
                "STATIC", "lingyu-hidden-test", 0, 0, 0, 10, 10, 0, 0, 0, None
            )
        except Exception as exc:  # pragma: no cover - 桌面会话受限时跳过
            self.skipTest(f"无法创建测试窗口: {exc}")
        if not hwnd:  # pragma: no cover
            self.skipTest("CreateWindow 返回 0")
        try:
            self.assertFalse(win32gui.IsWindowVisible(hwnd), "测试窗口应是隐藏的")
            self.assertTrue(
                module._ensure_wechat_visible(SimpleNamespace(main_hwnd=hwnd))
            )
            self.assertTrue(win32gui.IsWindowVisible(hwnd), "应已恢复显示")
        finally:
            try:
                win32gui.DestroyWindow(hwnd)
            except Exception:  # pragma: no cover
                pass


class _FakeWxDb:
    """只实现回查确认用到的那几个 WeChatDB 方法。"""

    def __init__(self, seq=0, new=None, username="wxid_target"):
        self.seq = seq
        self.new = list(new or [])
        self.username = username
        self.asked_for = None

    def search_contact(self, keyword):
        return [{"username": self.username, "nick_name": keyword}]

    def get_messages(self, user, limit=1, offset=0):
        self.asked_for = user
        return [{"sort_seq": self.seq, "local_id": 1}]

    def get_new_messages(self, user, since_seq=0, limit=200):
        self.asked_for = user
        return [row for row in self.new if row.get("sort_seq", 0) > since_seq]


class BrowserBridgeTests(EngineTestCase):
    """浏览器桥里不依赖真实浏览器的部分。"""

    def _make(self, suffix, age):
        path = Path(tempfile.gettempdir()) / (browser_mod._PROFILE_PREFIX + suffix)
        path.mkdir(exist_ok=True)
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))
        return path

    def test_sweep_removes_stale_and_keeps_fresh(self):
        stale = self._make("unittest-stale", browser_mod._PROFILE_STALE_SECONDS + 60)
        fresh = self._make("unittest-fresh", 5)
        other = Path(tempfile.gettempdir()) / "lingyu-unrelated"
        other.mkdir(exist_ok=True)
        try:
            browser_mod._sweep_stale_profiles()
            self.assertFalse(stale.exists(), "过期目录应被清掉")
            self.assertTrue(fresh.exists(), "新目录不能误删")
            self.assertTrue(other.exists(), "前缀不匹配的目录不能碰")
        finally:
            for path in (stale, fresh, other):
                try:
                    path.rmdir()
                except OSError:
                    pass

    def test_sweep_uses_owner_pid(self):
        """目录名里的 PID 还活着就不能删（同机另一个实例可能正在用）。"""
        alive = Path(tempfile.gettempdir()) / (
            f"{browser_mod._PROFILE_PREFIX}{os.getpid()}-unittest-alive"
        )
        dead = Path(tempfile.gettempdir()) / (
            f"{browser_mod._PROFILE_PREFIX}999999-unittest-dead"
        )
        for path in (alive, dead):
            path.mkdir(exist_ok=True)
        try:
            browser_mod._sweep_stale_profiles()
            self.assertTrue(alive.exists(), "自己的进程还在，目录不能删")
            self.assertFalse(dead.exists(), "PID 已不在的目录应被清掉")
        finally:
            for path in (alive, dead):
                try:
                    path.rmdir()
                except OSError:
                    pass


    def test_sweep_cleans_own_stale_profile(self):
        """自己进程留下的旧目录也要清掉。

        回归点：原来只看目录名里的 PID 是否存活，而**自己**的 PID 永远活着，
        于是每次解析漏下的临时目录和无头浏览器越堆越多（实测 78 分钟堆了 4 个）。
        对自家目录必须改用 mtime 判断。
        """
        mine_old = Path(tempfile.gettempdir()) / (
            f"{browser_mod._PROFILE_PREFIX}{os.getpid()}-unittest-mine-old"
        )
        mine_new = Path(tempfile.gettempdir()) / (
            f"{browser_mod._PROFILE_PREFIX}{os.getpid()}-unittest-mine-new"
        )
        for path in (mine_old, mine_new):
            path.mkdir(exist_ok=True)
        stamp = time.time() - (browser_mod._OWN_PROFILE_STALE_SECONDS + 60)
        os.utime(mine_old, (stamp, stamp))
        try:
            browser_mod._sweep_stale_profiles()
            self.assertFalse(mine_old.exists(), "自己的过期目录应被清掉")
            self.assertTrue(mine_new.exists(), "自己刚建的目录不能误删")
        finally:
            for path in (mine_old, mine_new):
                try:
                    path.rmdir()
                except OSError:
                    pass

    def test_pick_page_target_prefers_about_blank(self):
        """必须挑命令行指定的 about:blank，而不是 Edge 自己开的内部页。

        回归点：全新用户目录启动时 Edge 会额外开一个
        ``edge://sync-confirmation-dialog/``，它在 ``/json/list`` 里排在前面。
        原来取第一个 ``page`` 会连上它，导航落错地方，``about:blank`` 一直空白
        ——现象是「浏览器起来了但没进抖音」，解析白等一场。
        """
        targets = [
            {"type": "page", "url": "edge://sync-confirmation-dialog/", "webSocketDebuggerUrl": "ws://a"},
            {"type": "page", "url": "about:blank", "webSocketDebuggerUrl": "ws://b"},
        ]
        self.assertEqual(browser_mod._pick_page_target(targets)["url"], "about:blank")

    def test_pick_page_target_skips_internal_pages(self):
        """没有 about:blank 时，也要跳过内部页，挑真正的网页。"""
        targets = [
            {"type": "page", "url": "edge://sync-confirmation-dialog/", "webSocketDebuggerUrl": "ws://a"},
            {"type": "page", "url": "https://www.douyin.com/", "webSocketDebuggerUrl": "ws://c"},
        ]
        self.assertEqual(
            browser_mod._pick_page_target(targets)["url"], "https://www.douyin.com/"
        )

    def test_pick_page_target_ignores_non_pages(self):
        """只有 iframe/worker 时返回 None（让调用方继续轮询）。"""
        targets = [{"type": "iframe", "url": "about:blank", "webSocketDebuggerUrl": "ws://a"}]
        self.assertIsNone(browser_mod._pick_page_target(targets))
        self.assertIsNone(browser_mod._pick_page_target([]))


class BrowserStartDiagnosisTests(EngineTestCase):
    """浏览器「秒退」时的诊断与重试。

    回归点：2026-10-07 两次链接解析只用了约 3 秒就报「浏览器进程已退出」，
    而成功的那次要 11 秒——浏览器一被拉起就自己退了。当时 stderr 写死
    ``DEVNULL``，退出码和原因全部丢弃，只能靠时间差和系统事件日志反推。
    """

    def _session(self):
        return browser_mod.BrowserSession(logger=lambda level, message: None)

    def _with_profile(self, session):
        session._profile = tempfile.mkdtemp(
            prefix=browser_mod._PROFILE_PREFIX + "unittest-"
        )
        self.addCleanup(shutil.rmtree, session._profile, ignore_errors=True)

    def test_stderr_lands_in_the_profile_dir(self):
        session = self._session()
        self._with_profile(session)
        handle = session._open_stderr_sink()
        self.assertIsNotNone(handle)
        handle.write(b"line one\nline two\n")
        handle.close()
        self.assertEqual(session._read_stderr_tail(), "line one line two")
        self.assertTrue(
            session._stderr_path.startswith(session._profile),
            "stderr 落盘文件要放在临时 profile 里，才能随目录一起被清掉",
        )

    def test_stderr_tail_is_truncated(self):
        session = self._session()
        self._with_profile(session)
        handle = session._open_stderr_sink()
        handle.write(b"x" * (browser_mod._STDERR_TAIL_CHARS + 500))
        handle.close()
        tail = session._read_stderr_tail()
        self.assertEqual(len(tail), browser_mod._STDERR_TAIL_CHARS + 1)
        self.assertTrue(tail.startswith("…"))

    def test_read_stderr_tail_without_sink_is_empty(self):
        self.assertEqual(self._session()._read_stderr_tail(), "")

    def test_exit_diagnosis_reports_code_and_stderr(self):
        session = self._session()
        self._with_profile(session)
        handle = session._open_stderr_sink()
        handle.write("Failed to bind devtools port".encode("utf-8"))
        handle.close()
        session._process = SimpleNamespace(poll=lambda: 21)
        text = session._exit_diagnosis()
        self.assertIn("退出码 21", text)
        self.assertIn("Failed to bind devtools port", text)

    def test_exit_diagnosis_explains_empty_stderr(self):
        session = self._session()
        session._process = SimpleNamespace(poll=lambda: 0)
        text = session._exit_diagnosis()
        self.assertIn("退出码 0", text)
        self.assertIn("stderr 为空", text)

    def test_start_retries_once_after_browser_exit(self):
        session = self._session()
        calls = []

        def fake_start_once(exe):
            calls.append(exe)
            if len(calls) == 1:
                raise browser_mod.BrowserExitedError("浏览器进程已退出（退出码 0）")
            return session

        with mock.patch.object(browser_mod, "find_browser", return_value="edge.exe"):
            with mock.patch.object(session, "_start_once", side_effect=fake_start_once):
                with mock.patch.object(browser_mod.time, "sleep") as sleeper:
                    self.assertIs(session.start(), session)
        self.assertEqual(len(calls), 2, "第一次秒退后应重试一次")
        sleeper.assert_called_once_with(browser_mod._RETRY_DELAY_SECONDS)

    def test_start_gives_up_after_attempts(self):
        session = self._session()
        calls = []

        def always_exit(exe):
            calls.append(exe)
            raise browser_mod.BrowserExitedError("浏览器进程已退出（退出码 0）")

        with mock.patch.object(browser_mod, "find_browser", return_value="edge.exe"):
            with mock.patch.object(session, "_start_once", side_effect=always_exit):
                with mock.patch.object(browser_mod.time, "sleep"):
                    with self.assertRaises(browser_mod.BrowserExitedError):
                        session.start()
        self.assertEqual(len(calls), browser_mod._START_ATTEMPTS)

    def test_start_does_not_retry_port_timeouts(self):
        """端口迟迟不就绪是另一回事，重试只是白等 30 秒。"""
        session = self._session()
        calls = []

        def port_never_ready(exe):
            calls.append(exe)
            raise RuntimeError("浏览器调试端口未就绪：Connection refused")

        with mock.patch.object(browser_mod, "find_browser", return_value="edge.exe"):
            with mock.patch.object(session, "_start_once", side_effect=port_never_ready):
                with mock.patch.object(browser_mod.time, "sleep") as sleeper:
                    with self.assertRaises(RuntimeError):
                        session.start()
        self.assertEqual(len(calls), 1, "端口没就绪不该重试")
        sleeper.assert_not_called()

    def test_start_without_browser_reports_clearly(self):
        session = self._session()
        with mock.patch.object(browser_mod, "find_browser", return_value=""):
            with self.assertRaises(RuntimeError) as ctx:
                session.start()
        self.assertIn("未找到 Chrome / Edge", str(ctx.exception))

    def test_close_forgets_stderr_path(self):
        session = self._session()
        self._with_profile(session)
        session._open_stderr_sink().close()
        self.assertTrue(session._stderr_path)
        session.close()
        self.assertEqual(session._stderr_path, "", "下次启动不该读到上一个会话的旧文件")


class _RaisingBrowserSession:
    """``start()`` 就抛异常的假会话，用于验证异常路径会释放解析锁。"""

    def __init__(self, *args, **kwargs):
        pass

    def start(self):
        raise RuntimeError("模拟浏览器启动失败")


class DouyinTests(EngineTestCase):
    """抖音：域名识别、作品 ID、详情解析、浏览器桥与缓存。

    这里**不真的启动浏览器**——所有触网/起进程的入口都打桩。
    """

    def tearDown(self):
        douyin_mod.forget_cached()

    def test_is_douyin_url(self):
        self.assertTrue(douyin_mod.is_douyin_url("https://www.douyin.com/video/1234567890456"))
        self.assertTrue(douyin_mod.is_douyin_url("https://v.douyin.com/iRabcdef/"))
        self.assertTrue(
            douyin_mod.is_douyin_url("https://www.iesdouyin.com/share/video/123456")
        )
        self.assertFalse(douyin_mod.is_douyin_url("https://example.com/douyin.com"))
        self.assertFalse(douyin_mod.is_douyin_url(""))

    def test_extract_aweme_id(self):
        cases = {
            "https://www.douyin.com/video/7693096156315005922": "7693096156315005922",
            "https://www.douyin.com/note/7693096156315005922": "7693096156315005922",
            "https://www.douyin.com/slides/7693096156315005922": "7693096156315005922",
            "https://www.iesdouyin.com/share/video/7693096156315005922/?a=1": (
                "7693096156315005922"
            ),
            "https://www.douyin.com/user/xyz?modal_id=7693096156315005922": (
                "7693096156315005922"
            ),
            "https://www.douyin.com/7693096156315005922": "7693096156315005922",
            "https://v.douyin.com/iRabcdef/": "",
        }
        for url, expected in cases.items():
            self.assertEqual(douyin_mod.extract_aweme_id(url), expected, url)

    def test_parse_detail_video(self):
        detail = {
            "aweme_id": "1",
            "desc": "标题",
            "author": {"nickname": "作者"},
            "video": {
                "duration": 12167,
                "play_addr": {"url_list": ["https://v/1.mp4"]},
            },
        }
        video = douyin_mod.parse_detail(detail)
        self.assertTrue(video.ok)
        self.assertEqual(video.title, "标题")
        self.assertEqual(video.uploader, "作者")
        self.assertEqual(video.duration, 12)
        self.assertEqual(video.video_url, "https://v/1.mp4")
        self.assertFalse(video.is_images)

    def test_parse_detail_prefers_highest_bitrate(self):
        detail = {
            "aweme_id": "1",
            "video": {
                "duration": 1000,
                "play_addr": {"url_list": ["https://fallback.mp4"]},
                "bit_rate": [
                    {"bit_rate": 100, "play_addr": {"url_list": ["https://low.mp4"]}},
                    {"bit_rate": 900, "play_addr": {"url_list": ["https://high.mp4"]}},
                ],
            },
        }
        self.assertEqual(douyin_mod.parse_detail(detail).video_url, "https://high.mp4")

    def test_parse_detail_images_is_not_video(self):
        detail = {
            "aweme_id": "1",
            "desc": "图文",
            "images": [
                {"url_list": ["https://i1.jpg", "https://i1-big.jpg"]},
                {"url_list": ["https://i2.jpg"]},
            ],
            "video": {},
        }
        video = douyin_mod.parse_detail(detail)
        self.assertTrue(video.ok)
        self.assertTrue(video.is_images)
        self.assertEqual(len(video.images), 2)
        # 每张图取 url_list 的最后一个（通常分辨率最高）
        self.assertEqual(video.images[0], "https://i1-big.jpg")

    def test_fetch_via_browser_without_browser(self):
        with mock.patch.object(browser_mod, "browser_available", lambda: False):
            video = douyin_mod.fetch_video_via_browser("123")
        self.assertFalse(video.ok)
        self.assertIn("Chrome", video.error)

    def test_fetch_via_browser_without_id(self):
        video = douyin_mod.fetch_video_via_browser("")
        self.assertFalse(video.ok)
        self.assertIn("作品 ID", video.error)

    def test_browser_lock_timeout_returns_error(self):
        """拿不到解析锁时快速报错，而不是无限期排队。

        回归点：原来用裸 ``with _BROWSER_LOCK``，一旦某个会话卡在 CDP 上不返回，
        之后**每一次**抖音解析都会永久排队——现象正是「链接发了、提示也回了、
        然后永远没有下文」，而且一句日志都没有。实测 09:35 就这样堵死了。
        """
        held = douyin_mod._BROWSER_LOCK.acquire(blocking=False)
        self.assertTrue(held, "测试前置：应能拿到锁")
        try:
            with mock.patch.object(douyin_mod, "_BROWSER_LOCK_TIMEOUT", 0.2), \
                    mock.patch.object(
                        browser_mod, "browser_available", lambda: True
                    ):
                video = douyin_mod.fetch_video_via_browser("1234567890")
        finally:
            douyin_mod._BROWSER_LOCK.release()
        self.assertFalse(video.ok)
        self.assertIn("仍未结束", video.error or "")

    def test_browser_lock_released_on_failure(self):
        """解析失败也必须把锁放掉，否则后续链接全被堵死。"""
        with mock.patch.object(browser_mod, "browser_available", lambda: True), \
                mock.patch.object(
                    browser_mod, "BrowserSession", _RaisingBrowserSession
                ):
            video = douyin_mod.fetch_video_via_browser("1234567890")
        self.assertFalse(video.ok)
        self.assertTrue(
            douyin_mod._BROWSER_LOCK.acquire(blocking=False),
            "异常路径必须释放解析锁",
        )
        douyin_mod._BROWSER_LOCK.release()

    def test_video_for_coalesces_concurrent_calls(self):
        """同一作品被并发解析时只开一次浏览器，其余调用方共享结果。

        回归点：``engine._handle_links``（下载回发）和 ``engine._prefetch_links``
        （喂模型当上下文）会**同时**解析同一条链接，详情缓存只存成功结果，
        于是第一次必然双开浏览器、后到的那个堵在解析锁上直到超时。
        """
        started = threading.Event()
        calls = {"n": 0}
        video = douyin_mod.DouyinVideo(
            aweme_id="1234567890",
            ok=True,
            title="标题",
            video_url="https://v/1.mp4",
        )

        def fake_fetch(aweme_id, *, logger=None, timeout=30.0):
            calls["n"] += 1
            started.set()
            time.sleep(0.3)
            return video

        results: list[object] = []
        with mock.patch.object(douyin_mod, "fetch_video_via_browser", fake_fetch):
            first = threading.Thread(
                target=lambda: results.append(
                    douyin_mod.video_for("1234567890")
                )
            )
            first.start()
            self.assertTrue(started.wait(2.0), "第一个线程应已进入解析")
            # 第二个线程在解析进行中进来，应被合并掉。
            second = threading.Thread(
                target=lambda: results.append(
                    douyin_mod.video_for("1234567890")
                )
            )
            second.start()
            first.join(5.0)
            second.join(5.0)

        self.assertEqual(calls["n"], 1, "同一条作品只应真正解析一次")
        self.assertEqual(len(results), 2)
        self.assertTrue(all(item.ok for item in results))
        self.assertIs(results[0], results[1], "并发调用方应共享同一个结果对象")
        # 结束后在途记录要清干净，否则后续重试会一直被合并。
        self.assertEqual(douyin_mod._INFLIGHT, {})

    def test_video_for_shares_failure_without_rerun(self):
        """解析失败也共享，不让第二个调用方再开一次浏览器。"""
        started = threading.Event()
        calls = {"n": 0}
        failed = douyin_mod.DouyinVideo(aweme_id="1234567890", error="签名失败")

        def fake_fetch(aweme_id, *, logger=None, timeout=30.0):
            calls["n"] += 1
            started.set()
            time.sleep(0.3)
            return failed

        results: list[object] = []
        with mock.patch.object(douyin_mod, "fetch_video_via_browser", fake_fetch):
            first = threading.Thread(
                target=lambda: results.append(douyin_mod.video_for("1234567890"))
            )
            first.start()
            self.assertTrue(started.wait(2.0))
            second = threading.Thread(
                target=lambda: results.append(douyin_mod.video_for("1234567890"))
            )
            second.start()
            first.join(5.0)
            second.join(5.0)

        self.assertEqual(calls["n"], 1, "失败也不应触发第二次解析")
        self.assertEqual(len(results), 2)
        self.assertTrue(all(not item.ok for item in results))
        self.assertEqual(results[1].error, "签名失败")
        self.assertEqual(douyin_mod._INFLIGHT, {})

    def test_video_for_force_bypasses_inflight(self):
        """``force=True`` 不参与合并：下载失败重取直链时必须真的重跑。"""
        calls = {"n": 0}
        good = douyin_mod.DouyinVideo(
            aweme_id="1234567890", ok=True, video_url="https://v/1.mp4"
        )

        def fake_fetch(aweme_id, *, logger=None, timeout=30.0):
            calls["n"] += 1
            return good

        with mock.patch.object(douyin_mod, "fetch_video_via_browser", fake_fetch):
            douyin_mod.video_for("1234567890")
            douyin_mod.video_for("1234567890")          # 命中缓存
            self.assertEqual(calls["n"], 1)
            douyin_mod.video_for("1234567890", force=True)
        self.assertEqual(calls["n"], 2)

    def test_fetch_via_browser_returns_detail(self):
        """整条浏览器流程打桩：只验证「导航→轮询→解析」的编排。"""
        payload = {
            "aweme_detail": {
                "aweme_id": "123",
                "desc": "标题",
                "author": {"nickname": "作者"},
                "video": {"duration": 5000, "play_addr": {"url_list": ["https://v/1.mp4"]}},
            }
        }
        calls = {"xhr": 0, "navigate": "", "closed": False}

        class _FakePage:
            def start(self):
                return self

            def navigate(self, url):
                calls["navigate"] = url

            def wait_for(self, condition, timeout=20.0):
                return True

            def xhr_get(self, path, timeout_ms=15000):
                calls["xhr"] += 1
                if calls["xhr"] == 1:
                    return 403, "Blocked by ArgusSecurityPlugin Uifid Not Found"
                return 200, json.dumps(payload)

            def close(self, blocking=True):
                calls["closed"] = True

        with mock.patch.object(browser_mod, "browser_available", lambda: True), \
             mock.patch.object(browser_mod, "BrowserSession", lambda **kw: _FakePage()):
            video = douyin_mod.fetch_video_via_browser("123")

        self.assertTrue(video.ok)
        self.assertEqual(video.title, "标题")
        self.assertEqual(video.video_url, "https://v/1.mp4")
        # 1 次 403 + 1 次详情成功 + 1 次顺带取评论（都在同一个页面会话里）
        self.assertEqual(calls["xhr"], 3)
        self.assertIn("/video/123", calls["navigate"])
        self.assertTrue(calls["closed"])

    def test_video_for_caches_success(self):
        calls = []

        def fake(aweme_id, **kwargs):
            calls.append(aweme_id)
            return douyin_mod.DouyinVideo(aweme_id=aweme_id, ok=True, title="T")

        with mock.patch.object(douyin_mod, "fetch_video_via_browser", fake):
            first = douyin_mod.video_for("42")
            second = douyin_mod.video_for("42")
        self.assertIs(first, second)
        self.assertEqual(calls, ["42"])

    def test_video_for_does_not_cache_failure(self):
        calls = []

        def fake(aweme_id, **kwargs):
            calls.append(aweme_id)
            return douyin_mod.DouyinVideo(aweme_id=aweme_id, ok=False, error="x")

        with mock.patch.object(douyin_mod, "fetch_video_via_browser", fake):
            douyin_mod.video_for("43")
            douyin_mod.video_for("43")
        self.assertEqual(calls, ["43", "43"])

    def test_video_for_force_bypasses_cache(self):
        calls = []

        def fake(aweme_id, **kwargs):
            calls.append(aweme_id)
            return douyin_mod.DouyinVideo(aweme_id=aweme_id, ok=True, title="T")

        with mock.patch.object(douyin_mod, "fetch_video_via_browser", fake):
            douyin_mod.video_for("44")
            douyin_mod.video_for("44", force=True)
        self.assertEqual(calls, ["44", "44"])


class DouyinLinkTests(EngineTestCase):
    """抖音在 links.py 里的接线：解析走浏览器桥，下载走 play_addr 直链。"""

    def tearDown(self):
        douyin_mod.forget_cached()

    def test_resolve_routes_to_browser_bridge(self):
        resolver = links_mod.LinkResolver()
        video = douyin_mod.DouyinVideo(
            aweme_id="123",
            ok=True,
            title="标题",
            uploader="作者",
            duration=12,
            description="简介",
            video_url="https://v/1.mp4",
        )
        with mock.patch.object(douyin_mod, "video_for", lambda *a, **k: video), \
             mock.patch.object(
                 links_mod, "load_yt_dlp", side_effect=AssertionError("不该加载 yt-dlp")
             ):
            info = resolver._resolve_sync("https://www.douyin.com/video/1234567890")
        self.assertTrue(info.ok)
        self.assertEqual(info.label, "抖音")
        self.assertEqual(info.title, "标题")
        self.assertEqual(info.uploader, "作者")
        self.assertEqual(info.duration, 12)
        self.assertEqual(info.extractor, "抖音")
        self.assertEqual(info.meta, "类型：视频")
        self.assertIn("[抖音]", info.summary())

    def test_resolve_images_marks_type(self):
        resolver = links_mod.LinkResolver()
        video = douyin_mod.DouyinVideo(
            aweme_id="123",
            ok=True,
            title="图文",
            images=["https://i1.jpg", "https://i2.jpg"],
        )
        with mock.patch.object(douyin_mod, "video_for", lambda *a, **k: video):
            info = resolver._resolve_sync("https://www.douyin.com/video/1234567890")
        self.assertTrue(info.ok)
        self.assertEqual(info.meta, "类型：图文（2 张）")

    def test_resolve_reports_bridge_failure(self):
        resolver = links_mod.LinkResolver()
        video = douyin_mod.DouyinVideo(
            aweme_id="123", ok=False, error="未找到 Chrome/Edge，无法解析抖音链接"
        )
        with mock.patch.object(douyin_mod, "video_for", lambda *a, **k: video):
            info = resolver._resolve_sync("https://www.douyin.com/video/1234567890")
        self.assertFalse(info.ok)
        self.assertIn("Chrome", info.error)

    def test_resolve_without_aweme_id_skips_bridge(self):
        resolver = links_mod.LinkResolver()
        with mock.patch.object(
            douyin_mod, "video_for", side_effect=AssertionError("不该调用浏览器")
        ):
            info = resolver._resolve_sync("https://www.douyin.com/")
        self.assertFalse(info.ok)
        self.assertIn("作品 ID", info.error)

    def test_download_uses_play_addr(self):
        resolver = links_mod.LinkResolver()
        video = douyin_mod.DouyinVideo(
            aweme_id="123", ok=True, title="标题", video_url="https://v/1.mp4"
        )
        seen = {}

        def fake_download(url, outdir, **kwargs):
            seen["url"] = url
            seen["filename"] = kwargs.get("filename")
            seen["max_bytes"] = kwargs.get("max_bytes")
            return os.path.join(outdir, "标题.mp4")

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(douyin_mod, "video_for", lambda *a, **k: video), \
                 mock.patch.object(douyin_mod, "download_video", fake_download):
                path = resolver._download_sync(
                    "https://www.douyin.com/video/1234567890", tmp, 5
                )
        self.assertEqual(seen["url"], "https://v/1.mp4")
        self.assertEqual(seen["filename"], "标题")
        self.assertEqual(seen["max_bytes"], 5 * 1024 * 1024)
        self.assertTrue(path.endswith("标题.mp4"))

    def test_download_skips_image_posts(self):
        resolver = links_mod.LinkResolver()
        video = douyin_mod.DouyinVideo(
            aweme_id="123", ok=True, title="图文", images=["https://i1.jpg"]
        )
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(douyin_mod, "video_for", lambda *a, **k: video), \
                 mock.patch.object(
                     douyin_mod, "download_video", side_effect=AssertionError("不该下载")
                 ):
                path = resolver._download_sync(
                    "https://www.douyin.com/video/1234567890", tmp, 0
                )
        self.assertIsNone(path)


class XhsTests(EngineTestCase):
    """小红书：URL 识别、状态解析、Cookie 过滤。"""

    # 与线上 ``window.__INITIAL_STATE__.note.noteDetailMap`` 同构的样例
    STATE = {
        "note": {
            "noteDetailMap": {
                "64f0a1b2000000001f00abcd": {
                    "note": {
                        "noteId": "64f0a1b2000000001f00abcd",
                        "title": "周末去了趟山里",
                        "desc": "空气很好\n下次还来",
                        "type": "normal",
                        "user": {"nickname": "阿柴"},
                        "imageList": [
                            {
                                "urlDefault": "https://sns-img/default-1.jpg",
                                "infoList": [
                                    {"imageScene": "WB_PRV", "url": "https://sns-img/prev-1.jpg"},
                                    {"imageScene": "WB_DFT", "url": "https://sns-img/dft-1.jpg"},
                                ],
                            },
                            {"urlPre": "https://sns-img/pre-2.jpg"},
                        ],
                        "interactInfo": {"likedCount": "1.2万"},
                    }
                }
            }
        }
    }

    def test_is_xhs_url(self):
        for url in (
            "https://www.xiaohongshu.com/explore/64f0a1b2000000001f00abcd",
            "https://www.xiaohongshu.com/discovery/item/601a87f50000000001000a07",
            "http://xhslink.com/a/AbCdEf",
            "https://xhslink.com/m/1gJ5tO",
            "https://xhslink.cn/o/C9IHM7t3Ir",
        ):
            self.assertTrue(xhs_mod.is_xhs_url(url), url)
        for url in (
            "https://example.com/explore/64f0a1b2000000001f00abcd",
            "https://www.douyin.com/video/123",
            "",
        ):
            self.assertFalse(xhs_mod.is_xhs_url(url), url)

    def test_extract_note_id(self):
        cases = {
            "https://www.xiaohongshu.com/explore/64f0a1b2000000001f00abcd?xsec_token=ABC": "64f0a1b2000000001f00abcd",
            "https://www.xiaohongshu.com/discovery/item/601a87f50000000001000a07": "601a87f50000000001000a07",
            "https://www.xiaohongshu.com/user/profile/5febdf07000000000100591e/64f0a1b2000000001f00abcd": "64f0a1b2000000001f00abcd",
        }
        for url, expected in cases.items():
            self.assertEqual(xhs_mod.extract_note_id(url), expected, url)
        # 短链本身没有笔记 ID，得先展开
        self.assertEqual(xhs_mod.extract_note_id("http://xhslink.com/a/AbCdEf"), "")

    def test_parse_likes(self):
        self.assertEqual(xhs_mod.parse_likes("1.2万"), 12000)
        self.assertEqual(xhs_mod.parse_likes("3.4亿"), 340000000)
        self.assertEqual(xhs_mod.parse_likes(1234), 1234)
        self.assertEqual(xhs_mod.parse_likes(""), 0)
        self.assertEqual(xhs_mod.parse_likes("赞"), 0)

    def test_extract_state_tolerates_undefined(self):
        """状态是 JS 字面量，里面会出现 undefined（不是合法 JSON）。"""
        html = (
            "<script>window.__INITIAL_STATE__="
            '{"note":{"noteDetailMap":{},"firstNoteId":undefined}};'
            "</script>"
        )
        state = xhs_mod.extract_state(html)
        self.assertIsInstance(state, dict)
        self.assertIsNone(state["note"]["firstNoteId"])

    def test_note_from_state(self):
        note = xhs_mod.note_from_state(self.STATE, "64f0a1b2000000001f00abcd")
        self.assertIsNotNone(note)
        self.assertTrue(note.ok)
        self.assertEqual(note.title, "周末去了趟山里")
        self.assertEqual(note.uploader, "阿柴")
        self.assertIn("空气很好", note.description)
        self.assertEqual(note.likes, 12000)
        # WB_DFT 优先（原图尺度），没有 infoList 的退回 urlPre
        self.assertEqual(
            note.images, ["https://sns-img/dft-1.jpg", "https://sns-img/pre-2.jpg"]
        )
        self.assertEqual(note.kind, "normal")
        self.assertFalse(note.is_video)
        self.assertEqual(note.kind_label, "图文（2 张）")

    def test_note_from_state_without_note(self):
        self.assertIsNone(xhs_mod.note_from_state({"note": {"noteDetailMap": {}}}, "x"))
        self.assertIsNone(xhs_mod.note_from_state(None, "x"))

    def test_note_from_mobile_state(self):
        """移动 H5 的数据在 noteData.data.noteData（免登录走的就是这条）。"""
        state = {
            "noteData": {
                "data": {
                    "noteData": {
                        "title": "国家电网数据接入 Home Assistant｜两种方法",
                        "desc": "接入前：先下载「网上国网」App",
                        "type": "normal",
                        "user": {"nickName": "阿景造点东西"},
                        "interactInfo": {"likedCount": "397"},
                        "imageList": [
                            {
                                "url": "http://sns-webpic/fallback.jpg",
                                "infoList": [
                                    {"imageScene": "H5_PRV", "url": "http://sns-webpic/prev.jpg"},
                                    {"imageScene": "H5_DTL", "url": "http://sns-webpic/dtl.jpg"},
                                ],
                            },
                            {"url": "http://sns-webpic/only-url.jpg"},
                        ],
                    }
                }
            }
        }
        note = xhs_mod.note_from_state(state, "6ad706aa0000000025037430")
        self.assertIsNotNone(note)
        self.assertTrue(note.ok)
        self.assertEqual(note.title, "国家电网数据接入 Home Assistant｜两种方法")
        self.assertEqual(note.uploader, "阿景造点东西")
        self.assertEqual(note.likes, 397)
        # H5_DTL（1080 宽）优先，没有 infoList 的退回顶层 url
        self.assertEqual(
            note.images, ["http://sns-webpic/dtl.jpg", "http://sns-webpic/only-url.jpg"]
        )

    def test_unwrap_redirect(self):
        """桌面 UA 打开分享链会被甩到 /login，真地址藏在 redirectPath 里。"""
        inner = (
            "http://www.xiaohongshu.com/discovery/item/6ad706aa0000000025037430"
            "?xsec_token=CBCbrroM%3D"
        )
        wrapped = (
            "https://www.xiaohongshu.com/login?redirectPath="
            + urllib.parse.quote(inner, safe="")
        )
        self.assertEqual(xhs_mod.unwrap_redirect(wrapped), inner)
        # 不是小红书地址 / 没有 redirectPath 时原样返回
        self.assertEqual(xhs_mod.unwrap_redirect("https://x.com/a"), "https://x.com/a")

    def test_user_agent_is_mobile(self):
        """桌面 UA 一定被要求登录，HTTP 路线必须用移动 UA。"""
        self.assertIn("iPhone", xhs_mod.user_agent())

    def test_parse_video_note(self):
        """视频笔记：h264 masterUrl 当直链，kind=video。"""
        card = {
            "note_id": "64f0a1b2000000001f00abcd",
            "title": "vlog",
            "desc": "第一次拍",
            "type": "video",
            "user": {"nickName": "阿柴"},
            "image_list": [{"url_default": "https://sns-img/cover.jpg"}],
            "video": {
                "media": {"stream": {"h264": [{"masterUrl": "https://sns-video/1.mp4"}]}}
            },
            "interact_info": {"liked_count": "88"},
        }
        note = xhs_mod.parse_note(card)
        self.assertTrue(note.ok)
        self.assertEqual(note.video_url, "https://sns-video/1.mp4")
        self.assertEqual(note.uploader, "阿柴")
        self.assertEqual(note.likes, 88)
        self.assertTrue(note.is_video)
        self.assertEqual(note.kind_label, "视频")

    def test_cookie_header_filters_domain(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cookies.txt"
            path.write_text(
                "# Netscape HTTP Cookie File\n"
                ".xiaohongshu.com\tTRUE\t/\tFALSE\t0\tweb_session\tabc\n"
                ".xiaohongshu.com\tTRUE\t/\tFALSE\t0\ta1\txyz\n"
                ".douyin.com\tTRUE\t/\tFALSE\t0\tsessionid\tnope\n",
                encoding="utf-8",
            )
            header = xhs_mod._cookie_header(str(path))
        self.assertIn("web_session=abc", header)
        self.assertIn("a1=xyz", header)
        self.assertNotIn("sessionid", header)

    def test_cookie_header_missing_file(self):
        self.assertEqual(xhs_mod._cookie_header(""), "")
        self.assertEqual(xhs_mod._cookie_header("X:/no-such-cookies.txt"), "")

    def test_error_message_from_404_url(self):
        """没有 xsec_token 时会被 302 到 /404，错误说明要如实带回来。"""
        url = (
            "https://www.xiaohongshu.com/404?source=/404/sec_x"
            "&error_code=300031&error_msg=%E5%BD%93%E5%89%8D%E7%AC%94%E8%AE%B0"
        )
        self.assertEqual(xhs_mod._error_from_url(url), "当前笔记")

    def test_parse_note_keeps_avatar_and_comments(self):
        """头像与评论数也要解析出来（卡片头部和页脚要用）。"""
        note = xhs_mod.parse_note(
            {
                "noteId": "n1",
                "title": "标题",
                "desc": "正文",
                "type": "normal",
                "user": {"nickname": "阿柴", "avatar": "https://sns-avatar/a.jpg"},
                "imageList": [{"urlDefault": "https://sns-img/1.jpg"}],
                "interactInfo": {"likedCount": "397", "commentCount": "2.3万"},
            }
        )
        self.assertEqual(note.avatar, "https://sns-avatar/a.jpg")
        self.assertEqual(note.comments, 23000)

    def test_note_to_card_maps_fields(self):
        """笔记 → 卡片：标题与正文合并、副标题带类型、互动口径改成赞/评论。"""
        from lingyu.bot.card import note_to_card

        note = xhs_mod.parse_note(
            {
                "noteId": "n2",
                "title": "国家电网数据接入 Home Assistant",
                "desc": "两种方法都试过了",
                "type": "normal",
                "user": {"nickname": "阿景造点东西", "avatar": "https://sns-avatar/b.jpg"},
                "imageList": [
                    {"urlDefault": "https://sns-img/1.jpg"},
                    {"urlDefault": "https://sns-img/2.jpg"},
                ],
                "interactInfo": {"likedCount": "397", "commentCount": "12"},
            }
        )
        card = note_to_card(note)
        self.assertEqual(card.id, "n2")
        self.assertEqual(
            card.text, "国家电网数据接入 Home Assistant\n\n两种方法都试过了"
        )
        self.assertEqual(card.author_name, "阿景造点东西")
        self.assertEqual(card.subtitle, "小红书 · 图文（2 张）")
        self.assertEqual(card.avatar_url, "https://sns-avatar/b.jpg")
        self.assertEqual(card.photos, ["https://sns-img/1.jpg", "https://sns-img/2.jpg"])
        self.assertEqual((card.likes, card.likes_label), (397, "赞"))
        self.assertEqual((card.replies, card.replies_label), (12, "评论"))
        self.assertEqual(card.photo_total, 2)
        # 落盘前缀用 xhs，别和推文卡片混在一起
        self.assertEqual(card.prefix, "xhs")
        # 图文笔记没有播放角标
        self.assertEqual(card.video_poster, "")
        self.assertFalse(card.has_video)

    def test_note_to_card_does_not_repeat_title(self):
        """正文本身以标题开头时不要再拼一遍标题。"""
        from lingyu.bot.card import note_to_card

        note = xhs_mod.parse_note(
            {"noteId": "n3", "title": "标题即首行", "desc": "标题即首行\n后面还有内容"}
        )
        self.assertEqual(note_to_card(note).text, "标题即首行\n后面还有内容")

    def test_note_to_card_video_uses_first_image_as_poster(self):
        from lingyu.bot.card import note_to_card

        note = xhs_mod.parse_note(
            {
                "noteId": "n4",
                "title": "视频笔记",
                "type": "video",
                "imageList": [{"urlDefault": "https://sns-img/cover.jpg"}],
                "video": {
                    "media": {"stream": {"h264": [{"masterUrl": "https://sns-v/1.mp4"}]}}
                },
            }
        )
        card = note_to_card(note)
        self.assertTrue(card.has_video)
        self.assertEqual(card.video_poster, "https://sns-img/cover.jpg")

    def test_render_card_accepts_card_data(self):
        """渲染器改吃 CardData：小红书笔记也能直接出图，文件名带 xhs 前缀。"""
        from lingyu.bot import tweet as tweet_mod
        from lingyu.bot.card import note_to_card

        note = xhs_mod.parse_note(
            {
                "noteId": "n5",
                "title": "标题",
                "desc": "正文内容，够长才能看出折行是否正确。",
                "user": {"nickname": "阿柴"},
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = tweet_mod.render_card(note_to_card(note), tmp, timeout=5)
            self.assertIsNotNone(path)
            self.assertEqual(Path(path).name, "xhs-n5.png")
            self.assertTrue(Path(path).is_file())

    def test_card_footer_marks_extra_photos(self):
        """只画得下前几张时，页脚标「共 N 张图」——多一行页脚，卡片更高。"""
        from PIL import Image

        from lingyu.bot import tweet as tweet_mod
        from lingyu.bot.card import CardData

        base = dict(id="x1", text="正文", author_name="阿柴")
        plain = CardData(**base)
        many = CardData(
            **{**base, "id": "x2"},
            photos=["https://sns-img/1.jpg", "https://sns-img/2.jpg"],
            photo_total=6,
        )
        original = tweet_mod._load_image
        tweet_mod._load_image = lambda url, timeout: Image.new("RGB", (400, 300), (9, 9, 9))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                plain_path = tweet_mod.render_card(plain, tmp, timeout=5)
                many_path = tweet_mod.render_card(many, tmp, timeout=5)
                with Image.open(plain_path) as img:
                    plain_h = img.size[1]
                with Image.open(many_path) as img:
                    many_h = img.size[1]
        finally:
            tweet_mod._load_image = original
        self.assertGreater(many_h, plain_h)


class XhsLinkTests(EngineTestCase):
    """小红书在 links.py 里的接线：解析走 SSR 状态，视频走直链下载。"""

    def tearDown(self):
        xhs_mod.forget_cached()

    def test_resolve_routes_to_xhs_parser(self):
        resolver = links_mod.LinkResolver()
        note = xhs_mod.XhsNote(
            note_id="64f0a1b2000000001f00abcd",
            ok=True,
            title="周末去了趟山里",
            uploader="阿柴",
            description="空气很好",
            images=["https://sns-img/1.jpg", "https://sns-img/2.jpg"],
            likes=12000,
            kind="normal",
        )
        with mock.patch.object(xhs_mod, "note_for", lambda *a, **k: note), \
             mock.patch.object(
                 links_mod, "load_yt_dlp", side_effect=AssertionError("不该加载 yt-dlp")
             ):
            info = resolver._resolve_sync(
                "https://www.xiaohongshu.com/explore/64f0a1b2000000001f00abcd?xsec_token=ABC"
            )
        self.assertTrue(info.ok)
        self.assertEqual(info.label, "小红书")
        self.assertEqual(info.title, "周末去了趟山里")
        self.assertEqual(info.uploader, "阿柴")
        self.assertEqual(info.extractor, "小红书")
        self.assertEqual(info.meta, "类型：图文（2 张） · 12000 赞")
        self.assertFalse(info.is_media)
        self.assertIn("[小红书]", info.summary())

    def test_resolve_video_marks_media(self):
        resolver = links_mod.LinkResolver()
        note = xhs_mod.XhsNote(
            note_id="64f0a1b2000000001f00abcd",
            ok=True,
            title="vlog",
            video_url="https://sns-video/1.mp4",
            kind="video",
        )
        with mock.patch.object(xhs_mod, "note_for", lambda *a, **k: note):
            info = resolver._resolve_sync(
                "https://www.xiaohongshu.com/explore/64f0a1b2000000001f00abcd"
            )
        self.assertTrue(info.is_media)
        self.assertEqual(info.meta, "类型：视频")

    def test_resolve_reports_failure(self):
        resolver = links_mod.LinkResolver()
        note = xhs_mod.XhsNote(
            note_id="x", ok=False, error="当前笔记暂时无法浏览"
        )
        with mock.patch.object(xhs_mod, "note_for", lambda *a, **k: note):
            info = resolver._resolve_sync(
                "https://www.xiaohongshu.com/explore/64f0a1b2000000001f00abcd"
            )
        self.assertFalse(info.ok)
        self.assertIn("无法浏览", info.error)

    def test_download_video_note(self):
        resolver = links_mod.LinkResolver()
        note = xhs_mod.XhsNote(
            note_id="x", ok=True, title="vlog", video_url="https://v/1.mp4", kind="video"
        )
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "xhs.mp4"
            target.write_bytes(b"v")
            with mock.patch.object(xhs_mod, "note_for", lambda *a, **k: note), \
                 mock.patch.object(
                     xhs_mod, "download_video", lambda *a, **k: str(target)
                 ):
                outcome = resolver._attempt_download(
                    "https://www.xiaohongshu.com/explore/64f0a1b2000000001f00abcd", tmp, 0
                )
        self.assertTrue(outcome.ok)
        self.assertEqual(Path(outcome.path).name, "xhs.mp4")

    def test_download_images_note_is_not_retryable(self):
        """图文笔记没有可下的文件，重试也没意义。"""
        resolver = links_mod.LinkResolver()
        note = xhs_mod.XhsNote(
            note_id="x", ok=True, title="图文", images=["https://i/1.jpg"], kind="normal"
        )
        with mock.patch.object(xhs_mod, "note_for", lambda *a, **k: note):
            outcome = resolver._attempt_download(
                "https://www.xiaohongshu.com/explore/64f0a1b2000000001f00abcd",
                tempfile.gettempdir(),
                0,
            )
        self.assertFalse(outcome.ok)
        self.assertFalse(outcome.retryable)
        self.assertIn("图文笔记", outcome.error)


class TweetTests(EngineTestCase):
    """X 推文：URL 识别、token、JSON 解析、卡片渲染。"""

    def test_is_tweet_url(self):
        from lingyu.bot import tweet as tweet_mod

        for url in (
            "https://x.com/Interior/status/507185938620219395",
            "https://twitter.com/Interior/status/507185938620219395",
            "https://mobile.x.com/Interior/statuses/507185938620219395",
        ):
            self.assertTrue(tweet_mod.is_tweet_url(url), url)
        for url in (
            "https://x.com/Interior",
            "https://example.com/status/1",
            "https://b23.tv/abc",
        ):
            self.assertFalse(tweet_mod.is_tweet_url(url), url)

    def test_tweet_id(self):
        from lingyu.bot import tweet as tweet_mod

        self.assertEqual(tweet_mod.tweet_id("https://x.com/a/status/123"), "123")
        self.assertIsNone(tweet_mod.tweet_id("https://x.com/a"))

    def test_token_matches_react_tweet_algorithm(self):
        from lingyu.bot import tweet as tweet_mod

        self.assertEqual(
            tweet_mod._token("507185938620219395"), "189ddm8u5hzych3nyqhvvx6r"
        )

    def test_parse_tweet(self):
        from lingyu.bot import tweet as tweet_mod

        payload = {
            "id_str": "123",
            "text": "你好 world 🎉",
            "created_at": "2026-10-05T01:30:00.000Z",
            "favorite_count": 12,
            "conversation_count": 3,
            "user": {
                "name": "测试",
                "screen_name": "demo",
                "is_blue_verified": True,
                "profile_image_url_https": "https://img/a.jpg",
            },
            "photos": [{"url": "https://img/1.jpg"}],
            "mediaDetails": [{"type": "video"}],
        }
        info = tweet_mod.parse_tweet(payload, "https://x.com/demo/status/123")
        self.assertIsNotNone(info)
        self.assertEqual(info.author_handle, "demo")
        self.assertEqual(info.author_name, "测试")
        self.assertTrue(info.has_video)
        self.assertEqual(info.photos, ["https://img/1.jpg"])
        self.assertEqual(info.likes, 12)
        self.assertIn("demo", info.summary())
        self.assertIn("含视频", info.summary())

    def test_parse_tweet_without_media_is_not_video(self):
        from lingyu.bot import tweet as tweet_mod

        info = tweet_mod.parse_tweet(
            {"id_str": "1", "text": "纯文字", "user": {"screen_name": "a"}},
            "https://x.com/a/status/1",
        )
        self.assertFalse(info.has_video)
        self.assertEqual(info.photos, [])

    def test_parse_tweet_rejects_payload_without_id(self):
        from lingyu.bot import tweet as tweet_mod

        self.assertIsNone(tweet_mod.parse_tweet({}, "https://x.com/a/status/1"))

    def test_parse_tweet_picks_best_video_variant(self):
        """有多个 mp4 变体时取码率最高的那条；非 mp4 一律忽略。"""
        from lingyu.bot import tweet as tweet_mod

        payload = {
            "id_str": "9",
            "text": "带视频",
            "user": {"screen_name": "a"},
            "mediaDetails": [
                {
                    "type": "video",
                    "video_info": {
                        "variants": [
                            {"content_type": "application/x-mpegURL", "url": "https://m3u8"},
                            {"content_type": "video/mp4", "bitrate": 256000, "url": "https://low.mp4"},
                            {"content_type": "video/mp4", "bitrate": 2176000, "url": "https://high.mp4"},
                        ]
                    },
                }
            ],
        }
        info = tweet_mod.parse_tweet(payload, "https://x.com/a/status/9")
        self.assertTrue(info.has_video)
        self.assertEqual(info.video_url, "https://high.mp4")

    def test_parse_tweet_without_variants_has_no_video_url(self):
        from lingyu.bot import tweet as tweet_mod

        info = tweet_mod.parse_tweet(
            {"id_str": "9", "mediaDetails": [{"type": "video"}]}, "https://x.com/a/status/9"
        )
        self.assertTrue(info.has_video)
        self.assertEqual(info.video_url, "")

    def test_parse_tweet_uses_video_poster_as_thumbnail(self):
        """视频/动图没有 photos 条目，须用封面帧当卡片缩略图。"""
        from lingyu.bot import tweet as tweet_mod

        payload = {
            "id_str": "9",
            "text": "带视频",
            "user": {"screen_name": "a"},
            "mediaDetails": [
                {
                    "type": "video",
                    "media_url_https": "https://pbs.twimg.com/thumb.jpg",
                    "video_info": {
                        "variants": [
                            {"content_type": "video/mp4", "bitrate": 1, "url": "https://v.mp4"}
                        ]
                    },
                }
            ],
        }
        info = tweet_mod.parse_tweet(payload, "https://x.com/a/status/9")
        self.assertEqual(info.video_poster, "https://pbs.twimg.com/thumb.jpg")
        self.assertEqual(info.photos, ["https://pbs.twimg.com/thumb.jpg"])
        # 有视频时摘要说「含视频」，不该降级成「含 N 张图」
        self.assertIn("含视频", info.summary())
        self.assertNotIn("张图", info.summary())

    def test_parse_tweet_without_poster_has_no_video_poster(self):
        from lingyu.bot import tweet as tweet_mod

        info = tweet_mod.parse_tweet(
            {"id_str": "9", "mediaDetails": [{"type": "video"}]}, "https://x.com/a/status/9"
        )
        self.assertEqual(info.video_poster, "")
        self.assertEqual(info.photos, [])

    def test_parse_fx_tweet_maps_author_photos_and_stats(self):
        from lingyu.bot import tweet as tweet_mod

        payload = {
            "code": 200,
            "status": {
                "id": "123",
                "text": "你好 world",
                "created_at": "Tue Dec 22 07:27:00 +0000 2026",
                "likes": 118,
                "replies": 36,
                "author": {
                    "name": "Quincy",
                    "screen_name": "XDniwei",
                    "avatar_url": "https://img/a.jpg",
                    "verification": {"verified": True, "type": "individual"},
                },
                "media": {
                    "all": [
                        {"type": "photo", "url": "https://pbs.twimg.com/media/1.jpg?name=orig"},
                        {"type": "photo", "url": "https://pbs.twimg.com/media/2.jpg?name=orig"},
                    ]
                },
            },
        }
        info = tweet_mod.parse_fx_tweet(payload, "https://x.com/XDniwei/status/123")
        self.assertIsNotNone(info)
        self.assertEqual(info.id, "123")
        self.assertEqual(info.text, "你好 world")
        self.assertEqual(info.author_name, "Quincy")
        self.assertEqual(info.author_handle, "XDniwei")
        self.assertEqual(info.avatar_url, "https://img/a.jpg")
        self.assertEqual(info.verified, "blue")
        self.assertRegex(info.created_at, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")
        self.assertEqual(
            info.photos,
            [
                "https://pbs.twimg.com/media/1.jpg?name=orig",
                "https://pbs.twimg.com/media/2.jpg?name=orig",
            ],
        )
        self.assertFalse(info.has_video)
        self.assertEqual(info.likes, 118)
        self.assertEqual(info.replies, 36)

    def test_parse_fx_tweet_accepts_legacy_tweet_wrapper(self):
        from lingyu.bot import tweet as tweet_mod

        payload = {
            "code": 200,
            "tweet": {
                "id": "5",
                "text": "legacy",
                "author": {"screen_name": "a"},
            },
        }
        info = tweet_mod.parse_fx_tweet(payload, "https://x.com/a/status/5")
        self.assertIsNotNone(info)
        self.assertEqual(info.text, "legacy")
        self.assertIsNone(tweet_mod.parse_fx_tweet({"code": 404}, "https://x.com/a/status/5"))

    def test_parse_fx_tweet_picks_h264_mp4_video(self):
        from lingyu.bot import tweet as tweet_mod

        payload = {
            "status": {
                "id": "9",
                "text": "带视频",
                "author": {"screen_name": "a"},
                "media": {
                    "all": [
                        {
                            "type": "video",
                            "url": "https://video.twimg.com/fallback.mp4",
                            "thumbnail_url": "https://pbs.twimg.com/thumb.jpg",
                            "formats": [
                                {
                                    "container": "mp4",
                                    "codec": "hevc",
                                    "bitrate": 9999999,
                                    "url": "https://v/hevc.mp4",
                                },
                                {
                                    "container": "mp4",
                                    "codec": "h264",
                                    "bitrate": 2176000,
                                    "url": "https://v/h264-high.mp4",
                                },
                                {
                                    "container": "mp4",
                                    "codec": "h264",
                                    "bitrate": 832000,
                                    "url": "https://v/h264-low.mp4",
                                },
                                {
                                    "container": "m3u8",
                                    "codec": "h264",
                                    "bitrate": 0,
                                    "url": "https://v/playlist.m3u8",
                                },
                            ],
                        }
                    ]
                },
            }
        }
        info = tweet_mod.parse_fx_tweet(payload, "https://x.com/a/status/9")
        self.assertTrue(info.has_video)
        self.assertEqual(info.video_url, "https://v/h264-high.mp4")
        self.assertEqual(info.video_poster, "https://pbs.twimg.com/thumb.jpg")
        self.assertEqual(info.photos, ["https://pbs.twimg.com/thumb.jpg"])

    def test_fetch_tweet_falls_back_to_fx_when_syndication_forbidden(self):
        from lingyu.bot import tweet as tweet_mod

        fx_payload = {
            "code": 200,
            "status": {
                "id": "2135275897997451684",
                "text": "正文",
                "author": {"name": "Quincy", "screen_name": "XDniwei"},
            },
        }
        calls = []

        def fake_get(url, timeout):
            calls.append(url)
            if "syndication" in url:
                raise tweet_mod.urllib.error.HTTPError(url, 403, "Forbidden", {}, None)
            return json.dumps(fx_payload).encode("utf-8")

        with mock.patch.object(tweet_mod, "_get", fake_get):
            info = tweet_mod.fetch_tweet(
                "https://x.com/XDniwei/status/2135275897997451684?s=19"
            )
        self.assertIsNotNone(info)
        self.assertEqual(info.text, "正文")
        self.assertEqual(len(calls), 2)
        self.assertIn(
            "https://api.fxtwitter.com/2/status/2135275897997451684", calls[1]
        )

    def test_fetch_tweet_logs_once_when_both_sources_fail(self):
        from lingyu.bot import tweet as tweet_mod

        def fake_get(url, timeout):
            raise tweet_mod.urllib.error.HTTPError(url, 403, "Forbidden", {}, None)

        logs = []
        with mock.patch.object(tweet_mod, "_get", fake_get):
            info = tweet_mod.fetch_tweet(
                "https://x.com/a/status/1", logger=lambda level, message: logs.append(message)
            )
        self.assertIsNone(info)
        self.assertEqual(len(logs), 1)
        self.assertIn("HTTP 403", logs[0])

    def test_download_video_streams_to_file(self):
        from lingyu.bot import tweet as tweet_mod

        class _Resp:
            headers = {"Content-Length": "6"}

            def __init__(self):
                self._chunks = [b"abc", b"def", b""]

            def read(self, _n=-1):
                return self._chunks.pop(0)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        info = tweet_mod.Tweet(
            id="77", url="https://x.com/a/status/77", has_video=True, video_url="https://v.mp4"
        )
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(
                tweet_mod.urllib.request, "urlopen", lambda *a, **k: _Resp()
            ):
                path = tweet_mod.download_video(info, tmp, timeout=5)
            self.assertIsNotNone(path)
            self.assertEqual(Path(path).read_bytes(), b"abcdef")

    def test_download_video_respects_size_limit(self):
        from lingyu.bot import tweet as tweet_mod

        class _Resp:
            headers = {"Content-Length": str(10 * 1024 * 1024)}

            def read(self, _n=-1):
                return b"x" * 1024

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        info = tweet_mod.Tweet(
            id="78", url="https://x.com/a/status/78", has_video=True, video_url="https://v.mp4"
        )
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(
                tweet_mod.urllib.request, "urlopen", lambda *a, **k: _Resp()
            ):
                path = tweet_mod.download_video(info, tmp, timeout=5, max_mb=1)
            self.assertIsNone(path)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_best_photo_url_upgrades_size(self):
        """syndication 给的是小图，发回聊天前要换成大图。"""
        from lingyu.bot import tweet as tweet_mod

        self.assertEqual(
            tweet_mod.best_photo_url("https://pbs.twimg.com/media/A?format=jpg&name=small"),
            "https://pbs.twimg.com/media/A?format=jpg&name=large",
        )
        self.assertEqual(
            tweet_mod.best_photo_url("https://pbs.twimg.com/media/A?format=jpg"),
            "https://pbs.twimg.com/media/A?format=jpg&name=large",
        )
        # 非 pbs 的地址原样返回（别给别人的 CDN 乱加参数）
        self.assertEqual(
            tweet_mod.best_photo_url("https://img.example.com/a.jpg"),
            "https://img.example.com/a.jpg",
        )
        self.assertEqual(tweet_mod.best_photo_url(""), "")

    def test_photo_urls_skips_video_poster(self):
        """视频封面不是「配图」：视频会单独发，别把封面也当图发一遍。"""
        from lingyu.bot import tweet as tweet_mod

        info = tweet_mod.Tweet(
            id="v",
            url="https://x.com/a/status/v",
            has_video=True,
            photos=["https://p/1.jpg", "https://p/poster.jpg"],
            video_poster="https://p/poster.jpg",
        )
        self.assertEqual(tweet_mod.photo_urls(info), ["https://p/1.jpg"])
        # 普通多图推文按原顺序全给
        plain = tweet_mod.Tweet(
            id="p", url="https://x.com/a/status/p", photos=[f"https://p/{i}.jpg" for i in range(4)]
        )
        self.assertEqual(len(tweet_mod.photo_urls(plain)), 4)
        # 微信一次最多 9 张
        many = tweet_mod.Tweet(
            id="m", url="https://x.com/a/status/m", photos=[f"https://p/{i}.jpg" for i in range(20)]
        )
        self.assertEqual(len(tweet_mod.photo_urls(many)), 9)

    def test_render_card_without_media(self):
        """include_media=False 时不画配图，卡片更矮。"""
        from lingyu.bot import tweet as tweet_mod
        from PIL import Image

        info = tweet_mod.Tweet(
            id="nm",
            url="https://x.com/a/status/nm",
            text="只有文字的卡片",
            author_name="某人",
            photos=["https://p/1.jpg", "https://p/2.jpg"],
        )
        original = tweet_mod._load_image
        tweet_mod._load_image = lambda url, timeout: Image.new("RGB", (800, 450), (20, 60, 120))
        try:
            with_media = self._card_height(info)
            with tempfile.TemporaryDirectory() as tmp:
                path = tweet_mod.render_card(info, tmp, timeout=5, include_media=False)
                with Image.open(path) as card:
                    card.load()
                    without = card.size[1]
        finally:
            tweet_mod._load_image = original
        self.assertLess(without, with_media)

    def test_render_card_writes_png(self):
        """不触网渲染（无头像/无配图）也要能出图，且中英 emoji 混排不报错。"""
        from lingyu.bot import tweet as tweet_mod

        info = tweet_mod.Tweet(
            id="1",
            url="https://x.com/a/status/1",
            text="中文 English 混排 🎉 折行测试，这句话要足够长才能触发换行逻辑。" * 4,
            author_name="某人 Somebody",
            author_handle="someone",
            verified="blue",
            created_at="2026-10-05 09:30",
            likes=7,
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = tweet_mod.render_card(info, tmp, timeout=5)
            self.assertIsNotNone(path)
            self.assertTrue(Path(path).is_file())
            self.assertGreater(Path(path).stat().st_size, 1000)

    @staticmethod
    def _striped(width: int, height: int):
        """横向三等分色条（红/绿/蓝），用来判断是「裁切」还是「拉伸」。"""
        from PIL import Image

        img = Image.new("RGB", (width, height), (0, 0, 0))
        pixels = img.load()
        colors = [(255, 0, 0), (0, 255, 0), (0, 0, 255)]
        for x in range(width):
            color = colors[min(2, x * 3 // width)]
            for y in range(height):
                pixels[x, y] = color
        return img

    def test_media_boxes_single_keeps_aspect_ratio(self):
        from lingyu.bot import tweet as tweet_mod
        from PIL import Image

        inner = tweet_mod.CARD_WIDTH - tweet_mod._PAD * 2
        wide = Image.new("RGB", (1000, 500))
        box = tweet_mod._media_boxes([(wide, False)], inner)[0][1]
        self.assertEqual(box[2:], (inner, inner // 2))

        # 竖图限高时必须同步收窄，否则会被横向压扁。
        tall = Image.new("RGB", (500, 1000))
        box = tweet_mod._media_boxes([(tall, False)], inner)[0][1]
        self.assertEqual(box[3], tweet_mod._MAX_MEDIA_HEIGHT)
        self.assertAlmostEqual(box[2] / box[3], 0.5, places=2)

    def test_media_boxes_stacks_vertically(self):
        """多图竖排成长图：每张铺满宽度、按原比例排下来，一张都不裁。"""
        from lingyu.bot import tweet as tweet_mod
        from PIL import Image

        inner = 600
        shapes = [(1600, 900), (900, 1600), (1000, 1000)]
        media = [(Image.new("RGB", shape), False) for shape in shapes]
        boxes = tweet_mod._media_boxes(media, inner, 100)

        self.assertEqual(len(boxes), 3)
        expected_top = 0
        for (_img, (left, top, width, height), _play), (src_w, src_h) in zip(boxes, shapes):
            ratio = src_w / src_h
            self.assertEqual(top, expected_top)
            # 宽高比与原图一致（= 没有拉伸、没有裁切）
            self.assertAlmostEqual(width / height, ratio, places=2)
            self.assertLessEqual(left + width, 100 + inner)
            expected_top += height + tweet_mod._MEDIA_GAP

    def test_media_boxes_tall_image_narrowed_and_centered(self):
        """超高的图限高后要收窄并居中——只截高度不缩宽度就是横向压扁。"""
        from lingyu.bot import tweet as tweet_mod
        from PIL import Image

        inner = 600
        tall = Image.new("RGB", (400, 2000))  # 1:5，按宽度铺开会到 3000px 高
        (_, (left, top, width, height), _) = tweet_mod._media_boxes(
            [(tall, False)], inner, 100
        )[0]
        self.assertEqual(height, tweet_mod._MAX_MEDIA_HEIGHT)
        self.assertAlmostEqual(width / height, 0.2, places=2)
        self.assertEqual(left, 100 + (inner - width) // 2)

    def test_media_boxes_keeps_every_image(self):
        """张数不再截断到 4 张（竖排没有「格子」可填）。"""
        from lingyu.bot import tweet as tweet_mod
        from PIL import Image

        media = [(Image.new("RGB", (400, 400)), False) for _ in range(4)]
        self.assertEqual(len(tweet_mod._media_boxes(media, 600)), 4)

    def test_render_card_with_multiple_photos(self):
        """多图推文：横竖混排也要出图且不报错（回归「多图变形」）。"""
        from lingyu.bot import tweet as tweet_mod
        from PIL import Image

        info = tweet_mod.Tweet(
            id="42",
            url="https://x.com/a/status/42",
            text="多图测试",
            author_name="某人",
            author_handle="someone",
            photos=["https://p/1.jpg", "https://p/2.jpg", "https://p/3.jpg"],
        )
        shapes = [(1600, 900), (600, 1200), (900, 900)]
        original = tweet_mod._load_image
        tweet_mod._load_image = lambda url, timeout: Image.new(
            "RGB", shapes[int(url.rsplit("/", 1)[1].split(".")[0]) - 1]
        )
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = tweet_mod.render_card(info, tmp, timeout=5)
                self.assertIsNotNone(path)
                self.assertTrue(Path(path).is_file())
                with Image.open(path) as card:
                    self.assertEqual(card.size[0], tweet_mod.CARD_WIDTH)
        finally:
            tweet_mod._load_image = original

    # ---- 排版：段落空行 / 配图对齐 / 长文本（回归「文字压图」） ---- #

    def _card_height(self, info) -> int:
        from lingyu.bot import tweet as tweet_mod
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            path = tweet_mod.render_card(info, tmp, timeout=5)
            self.assertIsNotNone(path)
            with Image.open(path) as card:
                card.load()
                return card.size[1]

    def test_blank_lines_reserve_height(self):
        """段落空行必须占一行高度。

        早先 ``body_height`` 求和时用 ``if line`` 跳过了空行，但绘制时空行照样
        下移一行——正文比预估矮，末尾几行就压到配图上了。
        """
        from lingyu.bot import tweet as tweet_mod

        def height(text: str) -> int:
            return self._card_height(
                tweet_mod.Tweet(
                    id="b", url="https://x.com/a/status/b", text=text, author_name="某人"
                )
            )

        one = height("第一段\n第二段")
        two = height("第一段\n\n第二段")
        self.assertGreaterEqual(
            two - one, tweet_mod._line_advance(tweet_mod._BODY_SIZE) - 2
        )

    def test_body_never_overlaps_media(self):
        """正文底部必须落在配图上方（多段长文 + 单图，逐行算高度也不能越界）。

        直接看像素：配图是纯红，找出第一行「大面积红」当作配图顶边，
        再看它上方最后一行有墨迹的位置——两者之间必须留出间距。
        """
        from lingyu.bot import tweet as tweet_mod
        from PIL import Image

        text = "\n\n".join(["这是一段用来测试排版的正文。" * 3] * 4)
        info = tweet_mod.Tweet(
            id="c",
            url="https://x.com/a/status/c",
            text=text,
            author_name="某人",
            photos=["https://p/wide.jpg"],
            created_at="2026-10-05 09:30",
        )
        original = tweet_mod._load_image
        tweet_mod._load_image = lambda url, timeout: Image.new("RGB", (1200, 675), (255, 0, 0))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = tweet_mod.render_card(info, tmp, timeout=5)
                self.assertIsNotNone(path)
                with Image.open(path) as raw:
                    card = raw.convert("RGB")
                    width, height = card.size
                    pixels = card.load()
                    media_top = None
                    for y in range(height):
                        reds = sum(
                            1
                            for x in range(0, width, 4)
                            if pixels[x, y][0] > 200 and pixels[x, y][1] < 60
                        )
                        if reds > width // 16:
                            media_top = y
                            break
                    self.assertIsNotNone(media_top, "没找到配图")
                    text_bottom = 0
                    for y in range(media_top):
                        if any(
                            sum(pixels[x, y]) < 300 for x in range(0, width, 2)
                        ):
                            text_bottom = y
                    self.assertGreaterEqual(
                        media_top - text_bottom, 8, "正文压到配图上了"
                    )
        finally:
            tweet_mod._load_image = original

    @staticmethod
    def _text_width() -> int:
        from lingyu.bot import tweet as tweet_mod

        return tweet_mod.CARD_WIDTH - tweet_mod._PAD - (
            tweet_mod._PAD + tweet_mod._AVATAR + 20
        )

    def test_media_aligns_with_text_column(self):
        """配图与正文左对齐（早先配图顶到卡片最左留白里，视觉上挤着头像）。"""
        from lingyu.bot import tweet as tweet_mod
        from PIL import Image

        text_x = tweet_mod._PAD + tweet_mod._AVATAR + 20
        inner = self._text_width()
        box = tweet_mod._media_boxes(
            [(Image.new("RGB", (1000, 500)), False)], inner, text_x
        )[0][1]
        self.assertEqual(box[0], text_x)
        self.assertEqual(box[0] + box[2], tweet_mod.CARD_WIDTH - tweet_mod._PAD)

    def test_long_name_is_truncated(self):
        """超长昵称不能画到卡片外。"""
        from lingyu.bot import tweet as tweet_mod

        glyphs = tweet_mod._glyphs("A" * 80, tweet_mod._NAME_SIZE, True)
        clipped = tweet_mod._ellipsize(glyphs, self._text_width() - 40, tweet_mod._NAME_SIZE)
        self.assertLess(len(clipped), len(glyphs))
        self.assertEqual(clipped[-1][0], "…")
        self.assertLessEqual(tweet_mod._width(clipped), self._text_width() - 40)

    # ---- 字体回退（回归「部分语言乱码 / 豆腐块」） ---- #

    def test_font_fallback_covers_other_scripts(self):
        """韩文/泰文/天城文/阿拉伯文必须落到真正含字形的字体上。"""
        from lingyu.bot import tweet as tweet_mod

        samples = {
            "한": "malgun.ttf",   # 韩文
            "ส": "LeelawUI.ttf",  # 泰文
            "न": "Nirmala.ttf",   # 天城文
            "م": "segoeui.ttf",   # 阿拉伯文
        }
        for ch, expected in samples.items():
            if tweet_mod._font_file(expected, 25) is None:
                self.skipTest(f"系统缺少 {expected}")
            self.assertFalse(
                tweet_mod._has_glyph("msyh.ttc", 25, ch), f"雅黑不该有 {ch} 的字形"
            )
            self.assertTrue(tweet_mod._has_glyph(expected, 25, ch))
            self.assertEqual(
                Path(tweet_mod._pick_font(ch, 25, False).path).name, expected
            )

    def test_chinese_and_latin_stay_on_yahei(self):
        """常用字符仍然走雅黑（别为了回退把中文换成别的字体）。"""
        from lingyu.bot import tweet as tweet_mod

        if tweet_mod._font_file("msyh.ttc", 25) is None:
            self.skipTest("系统缺少 msyh.ttc")
        for ch in ("中", "A", "П"):
            self.assertEqual(
                Path(tweet_mod._pick_font(ch, 25, False).path).name, "msyh.ttc"
            )

    def test_rtl_text_is_reordered(self):
        """阿拉伯文按视觉顺序落笔（不做连写塑形，但顺序不能反）。"""
        from lingyu.bot import tweet as tweet_mod

        logical = "مرحبا"
        visual = tweet_mod._visual_order(logical)
        self.assertEqual(visual, logical[::-1])
        # 拉丁文/数字原样不动
        self.assertEqual(tweet_mod._visual_order("2026 hello"), "2026 hello")

    # ---- 翻译判定与译文排版 ---- #

    def test_needs_translation(self):
        from lingyu.bot import tweet as tweet_mod

        for text in (
            "Hello world, this is English.",
            "한국어 테스트입니다.",
            "日本語のツイートです。",
            "Привет мир!",
            "مرحبا بالعالم",
        ):
            self.assertTrue(tweet_mod.needs_translation(text), text)
        for text in (
            "今天天气不错，出门走走。",
            "今天发布了新版本 v2.0，非常开心！",
            "https://x.com/a/status/1",
            "123456",
            "",
        ):
            self.assertFalse(tweet_mod.needs_translation(text), text)

    def test_translation_becomes_body_and_original_is_quoted(self):
        """有译文时：正文用译文，原文另起一块，卡片更高。"""
        from lingyu.bot import tweet as tweet_mod

        plain = tweet_mod.Tweet(
            id="t1", url="https://x.com/a/status/t1", text="Hello world, a tweet.", author_name="A"
        )
        translated = tweet_mod.Tweet(
            id="t2",
            url="https://x.com/a/status/t2",
            text="Hello world, a tweet.",
            translation="你好世界，这是一条推文。",
            author_name="A",
        )
        self.assertGreater(self._card_height(translated), self._card_height(plain))
        self.assertIn("你好世界", translated.summary())

    def test_translation_equal_to_text_is_not_duplicated(self):
        """译文与原文相同（模型原样返回）时不要多画一个「原文」块。"""
        from lingyu.bot import tweet as tweet_mod

        same = tweet_mod.Tweet(
            id="t3",
            url="https://x.com/a/status/t3",
            text="一样的文字",
            translation="一样的文字",
            author_name="A",
        )
        plain = tweet_mod.Tweet(
            id="t4", url="https://x.com/a/status/t4", text="一样的文字", author_name="A"
        )
        self.assertEqual(self._card_height(same), self._card_height(plain))


class XhsEngineTests(AsyncEngineTestCase):
    """引擎：小红书笔记发卡片图；视频笔记再下载视频；关掉开关不发卡片。"""

    URL = "https://www.xiaohongshu.com/explore/64f0a1b2000000001f00abcd?xsec_token=ABC"

    def _engine(self, adapter, **cfg_kwargs):
        options = dict(enabled=True)
        options.update(cfg_kwargs)
        cfg = BotConfig(**options)
        llm = FakeLLM(cfg)
        return BotEngine(adapter, cfg, llm_factory=lambda c: llm)

    @staticmethod
    def _note(is_video: bool):
        return xhs_mod.XhsNote(
            note_id="64f0a1b2000000001f00abcd",
            ok=True,
            title="标题",
            uploader="阿柴",
            description="正文",
            images=["https://sns-img/1.jpg"],
            video_url="https://sns-v/1.mp4" if is_video else "",
            kind="video" if is_video else "normal",
        )

    async def _run(self, *, is_video: bool):
        from lingyu.bot import tweet as tweet_mod

        adapter = FakeAdapter()
        engine = self._engine(adapter, link_download_enabled=True)
        originals = (xhs_mod.note_for, tweet_mod.render_card)
        with tempfile.TemporaryDirectory() as tmp:
            card = Path(tmp) / "xhs-card.png"
            card.write_bytes(b"card")
            video = Path(tmp) / "video.mp4"
            video.write_bytes(b"video")
            xhs_mod.note_for = lambda *a, **k: self._note(is_video)
            tweet_mod.render_card = lambda *a, **k: card

            async def _fake_download(u, outdir, max_mb=0):
                return links_mod.DownloadOutcome(path=str(video))

            engine._links.download_detailed = _fake_download
            try:
                await engine._download_and_send(
                    make_record(
                        is_at_me=True, message_id="m1", content=f"看 {self.URL}"
                    )
                )
            finally:
                xhs_mod.note_for, tweet_mod.render_card = originals
        return [Path(path).name for _, path in adapter.files]

    async def test_image_note_sends_only_card(self):
        """图文笔记只发卡片，不逐张发原图。"""
        self.assertEqual(await self._run(is_video=False), ["xhs-card.png"])

    async def test_video_note_sends_card_then_video(self):
        self.assertEqual(await self._run(is_video=True), ["xhs-card.png", "video.mp4"])

    async def test_short_link_is_expanded_before_parsing(self):
        """分享短链要先展开成真实地址，否则解析必然报「未能识别笔记 ID」。"""
        from lingyu.bot import tweet as tweet_mod

        short = "https://xhslink.cn/o/C9IHM7t3Ir"
        full = (
            "https://www.xiaohongshu.com/discovery/item/64f0a1b2000000001f00abcd"
            "?xsec_token=ABC"
        )
        adapter = FakeAdapter()
        engine = self._engine(adapter, link_download_enabled=True)
        seen = []
        originals = (
            xhs_mod.note_for,
            tweet_mod.render_card,
            engine._links.expand_short_link,
        )
        engine._links.expand_short_link = lambda url: full
        xhs_mod.note_for = lambda url, **kwargs: (seen.append(url), self._note(False))[1]
        with tempfile.TemporaryDirectory() as tmp:
            card = Path(tmp) / "card.png"
            card.write_bytes(b"card")
            tweet_mod.render_card = lambda *a, **k: card
            try:
                await engine._download_and_send(
                    make_record(is_at_me=True, message_id="m1", content=f"看 {short}")
                )
            finally:
                (
                    xhs_mod.note_for,
                    tweet_mod.render_card,
                    engine._links.expand_short_link,
                ) = originals
        self.assertEqual(seen, [full])

    async def test_card_can_be_disabled(self):
        """关掉卡片开关后不渲染卡片；图文退回通用下载并如实提示不支持。"""
        from lingyu.bot import tweet as tweet_mod

        adapter = FakeAdapter()
        engine = self._engine(
            adapter, link_download_enabled=True, link_xhs_card_enabled=False
        )
        originals = (xhs_mod.note_for, tweet_mod.render_card)
        rendered = []
        xhs_mod.note_for = lambda *a, **k: self._note(False)
        tweet_mod.render_card = lambda *a, **k: rendered.append(1)

        async def _fail(u, outdir, max_mb=0):
            return links_mod.DownloadOutcome(
                error="图文笔记暂不支持下载（1 张图）", retryable=False
            )

        engine._links.download_detailed = _fail
        try:
            await engine._download_and_send(
                make_record(is_at_me=True, message_id="m1", content=f"看 {self.URL}")
            )
        finally:
            xhs_mod.note_for, tweet_mod.render_card = originals
        self.assertEqual(rendered, [])
        self.assertEqual(adapter.files, [])
        self.assertTrue(any("暂不支持下载" in text for _, text in adapter.sent))


class TweetEngineTests(AsyncEngineTestCase):
    """引擎：推文链接发卡片图；含视频时再下载视频回发。"""

    def _engine(self, adapter, **cfg_kwargs):
        options = dict(enabled=True)
        options.update(cfg_kwargs)
        cfg = BotConfig(**options)
        llm = FakeLLM(cfg)
        return BotEngine(adapter, cfg, llm_factory=lambda c: llm)

    async def _run(self, has_video: bool):
        from lingyu.bot import tweet as tweet_mod

        adapter = FakeAdapter()
        engine = self._engine(adapter, link_download_enabled=True)
        url = "https://x.com/demo/status/123"
        info = tweet_mod.Tweet(
            id="123",
            url=url,
            text="推文正文",
            author_name="作者",
            author_handle="demo",
            has_video=has_video,
        )
        original = (tweet_mod.fetch_tweet_cached, tweet_mod.render_card)
        with tempfile.TemporaryDirectory() as tmp:
            card = Path(tmp) / "card.png"
            card.write_bytes(b"card")
            video = Path(tmp) / "video.mp4"
            video.write_bytes(b"video")
            tweet_mod.fetch_tweet_cached = lambda *a, **k: info
            tweet_mod.render_card = lambda *a, **k: card

            async def _fake_download(u, outdir, max_mb=0):
                return links_mod.DownloadOutcome(path=str(video))

            engine._links.download_detailed = _fake_download
            try:
                record = make_record(
                    is_at_me=True, message_id="m1", content=f"看看这个 {url}"
                )
                await engine._download_and_send(record)
            finally:
                tweet_mod.fetch_tweet_cached, tweet_mod.render_card = original
        return [Path(path).name for _, path in adapter.files]

    async def test_tweet_with_video_sends_card_then_video(self):
        sent = await self._run(has_video=True)
        self.assertEqual(sent, ["card.png", "video.mp4"])

    async def test_tweet_without_video_sends_only_card(self):
        sent = await self._run(has_video=False)
        self.assertEqual(sent, ["card.png"])

    async def test_tweet_card_can_be_disabled(self):
        """关掉卡片开关后，含视频的推文只发视频。"""
        from lingyu.bot import tweet as tweet_mod

        adapter = FakeAdapter()
        engine = self._engine(
            adapter, link_download_enabled=True, link_tweet_card_enabled=False
        )
        url = "https://x.com/demo/status/123"
        info = tweet_mod.Tweet(id="123", url=url, text="t", has_video=True)
        original = tweet_mod.fetch_tweet_cached
        tweet_mod.fetch_tweet_cached = lambda *a, **k: info
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "video.mp4"
            video.write_bytes(b"v")

            async def _fake_download(u, outdir, max_mb=0):
                return links_mod.DownloadOutcome(path=str(video))

            engine._links.download_detailed = _fake_download
            try:
                await engine._download_and_send(
                    make_record(is_at_me=True, message_id="m1", content=f"看 {url}")
                )
            finally:
                tweet_mod.fetch_tweet_cached = original
        self.assertEqual([Path(p).name for _, p in adapter.files], ["video.mp4"])

    async def test_tweet_video_prefers_direct_link(self):
        """有 mp4 直链时直接下载，不该再走 yt-dlp。"""
        from lingyu.bot import tweet as tweet_mod

        adapter = FakeAdapter()
        # 本用例只关心视频下载路径，关掉卡片开关以免多出一张卡片图。
        engine = self._engine(
            adapter, link_download_enabled=True, link_tweet_card_enabled=False
        )
        url = "https://x.com/demo/status/123"
        info = tweet_mod.Tweet(
            id="123", url=url, text="t", has_video=True, video_url="https://v.mp4"
        )
        original = (tweet_mod.fetch_tweet_cached, tweet_mod.download_video)
        called: list[str] = []

        async def _fake_ytdlp(u, outdir, max_mb=0):
            called.append("ytdlp")
            return links_mod.DownloadOutcome()

        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "tweet-123.mp4"
            video.write_bytes(b"v")
            tweet_mod.fetch_tweet_cached = lambda *a, **k: info
            tweet_mod.download_video = lambda *a, **k: video
            engine._links.download_detailed = _fake_ytdlp
            try:
                await engine._download_and_send(
                    make_record(is_at_me=True, message_id="m1", content=f"看 {url}")
                )
            finally:
                tweet_mod.fetch_tweet_cached, tweet_mod.download_video = original
        self.assertEqual(called, [])
        self.assertEqual([Path(p).name for _, p in adapter.files], ["tweet-123.mp4"])

    async def test_tweet_video_falls_back_to_ytdlp(self):
        """直链下载失败时退回 yt-dlp。"""
        from lingyu.bot import tweet as tweet_mod

        adapter = FakeAdapter()
        engine = self._engine(
            adapter, link_download_enabled=True, link_tweet_card_enabled=False
        )
        url = "https://x.com/demo/status/123"
        info = tweet_mod.Tweet(
            id="123", url=url, text="t", has_video=True, video_url="https://v.mp4"
        )
        original = (tweet_mod.fetch_tweet_cached, tweet_mod.download_video)
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "video.mp4"
            video.write_bytes(b"v")

            async def _fake_ytdlp(u, outdir, max_mb=0):
                return links_mod.DownloadOutcome(path=str(video))

            tweet_mod.fetch_tweet_cached = lambda *a, **k: info
            tweet_mod.download_video = lambda *a, **k: None
            engine._links.download_detailed = _fake_ytdlp
            try:
                await engine._download_and_send(
                    make_record(is_at_me=True, message_id="m1", content=f"看 {url}")
                )
            finally:
                tweet_mod.fetch_tweet_cached, tweet_mod.download_video = original
        self.assertEqual([Path(p).name for _, p in adapter.files], ["video.mp4"])

    # ---- 推文翻译 ---- #

    async def _run_translate(self, text, reply="你好，世界。", fail=False, **cfg_kwargs):
        """跑一遍「发卡片」流程，返回 (渲染时看到的 Tweet, LLM 调用次数, 发出的文件)。"""
        from lingyu.bot import tweet as tweet_mod

        adapter = FakeAdapter()
        options = dict(enabled=True)
        options.update(cfg_kwargs)
        cfg = BotConfig(**options)

        class _LLM:
            def __init__(self, config):
                self.calls = 0

            async def chat(self, messages, **_kwargs):
                self.calls += 1
                if fail:
                    raise LLMError("timeout", "模型超时")
                return reply

        llm = _LLM(cfg)
        engine = BotEngine(adapter, cfg, llm_factory=lambda c: llm)
        url = "https://x.com/demo/status/9"
        info = tweet_mod.Tweet(id="9", url=url, text=text, author_name="A")
        seen: dict = {}
        original = (tweet_mod.fetch_tweet_cached, tweet_mod.render_card)
        with tempfile.TemporaryDirectory() as tmp:
            card = Path(tmp) / "card.png"
            card.write_bytes(b"card")

            def _render(target, *a, **k):
                seen["info"] = target
                return card

            tweet_mod.fetch_tweet_cached = lambda *a, **k: info
            tweet_mod.render_card = _render
            try:
                await engine._download_and_send(
                    make_record(is_at_me=True, message_id="m9", content=f"看 {url}")
                )
            finally:
                tweet_mod.fetch_tweet_cached, tweet_mod.render_card = original
        return seen.get("info"), llm.calls, [Path(p).name for _, p in adapter.files]

    async def test_foreign_tweet_translated_before_render(self):
        """外文推文先翻译，渲染时拿到的 Tweet 已带译文。"""
        info, calls, files = await self._run_translate(
            "Hello world, this is an English tweet.", reply="你好世界，这是一条英文推文。"
        )
        self.assertEqual(calls, 1)
        self.assertEqual(info.translation, "你好世界，这是一条英文推文。")
        self.assertEqual(files, ["card.png"])

    async def test_chinese_tweet_is_not_translated(self):
        """中文推文不翻译（省 token）。"""
        info, calls, files = await self._run_translate("今天天气不错，出门走走。")
        self.assertEqual(calls, 0)
        self.assertEqual(info.translation, "")
        self.assertEqual(files, ["card.png"])

    async def test_translation_can_be_disabled(self):
        info, calls, _files = await self._run_translate(
            "Hello world, this is an English tweet.", link_tweet_translate=False
        )
        self.assertEqual(calls, 0)
        self.assertEqual(info.translation, "")

    async def test_translation_failure_still_sends_card(self):
        """翻译失败不能连卡片一起丢：照原文渲染，卡片照发。"""
        info, calls, files = await self._run_translate(
            "Hello world, this is an English tweet.", fail=True
        )
        self.assertEqual(calls, 1)
        self.assertEqual(info.translation, "")
        self.assertEqual(files, ["card.png"])

    async def test_translation_skipped_when_already_present(self):
        """已带译文的 Tweet 不再重复调模型（同一条推文会被缓存复用）。"""
        from lingyu.bot import tweet as tweet_mod

        adapter = FakeAdapter()
        cfg = BotConfig(enabled=True)
        llm = FakeLLM(cfg, reply="你好世界。")
        engine = BotEngine(adapter, cfg, llm_factory=lambda c: llm)
        info = tweet_mod.Tweet(
            id="9", url="https://x.com/a/status/9", text="Hello world.", translation="你好世界。"
        )
        await engine._translate_tweet(info, info.url)
        self.assertEqual(llm.calls, 0)
        self.assertEqual(info.translation, "你好世界。")


    # ---- 多图：合成长图，一条消息发完 ---- #

    async def test_multi_photo_sends_single_long_image(self):
        """多图推文只发**一条**卡片（长图），不再拆成多条图片消息。"""
        from lingyu.bot import tweet as tweet_mod

        adapter = FakeAdapter()
        engine = self._engine(adapter, link_download_enabled=True)
        url = "https://x.com/demo/status/88"
        info = tweet_mod.Tweet(
            id="88",
            url=url,
            text="四张图",
            author_name="A",
            photos=[f"https://p/{i}.jpg" for i in range(4)],
        )
        seen: dict = {}
        original = (tweet_mod.fetch_tweet_cached, tweet_mod.render_card)
        with tempfile.TemporaryDirectory() as tmp:
            card = Path(tmp) / "card.png"
            card.write_bytes(b"card")

            def _render(_target, *_a, **kwargs):
                seen["include_media"] = kwargs.get("include_media", True)
                return card

            tweet_mod.fetch_tweet_cached = lambda *a, **k: info
            tweet_mod.render_card = _render
            try:
                await engine._download_and_send(
                    make_record(is_at_me=True, message_id="m88", content=f"看 {url}")
                )
            finally:
                tweet_mod.fetch_tweet_cached, tweet_mod.render_card = original
        self.assertTrue(seen["include_media"], "多图也要画进卡片（合成一张长图）")
        self.assertEqual([Path(p).name for _, p in adapter.files], ["card.png"])


class LinkAckTests(AsyncEngineTestCase):
    """链接服务：识别到链接就回**固定**提示（不经过大模型），私聊 / 群聊都生效。"""

    def _engine(self, adapter, **cfg_kwargs):
        options = dict(enabled=True)
        options.update(cfg_kwargs)
        cfg = BotConfig(**options)
        llm = FakeLLM(cfg)
        engine = BotEngine(adapter, cfg, llm_factory=lambda c: llm)
        engine._llm = llm  # 供断言模型是否被调用
        return engine

    async def _run(self, record, **cfg_kwargs):
        adapter = FakeAdapter()
        engine = self._engine(adapter, **cfg_kwargs)
        await engine._handle(record)
        return adapter, engine

    @staticmethod
    async def _drain(engine, rounds: int = 100) -> None:
        """等后台的下载任务跑完。"""
        for _ in range(rounds):
            if not engine._download_tasks:
                return
            await asyncio.sleep(0.01)

    async def test_group_link_gets_fixed_ack_without_at(self):
        """群里没 @ 机器人，只要有链接也要回固定提示。"""
        adapter, _ = await self._run(
            make_record(is_group=True, content="看这个 https://x.com/a/status/1")
        )
        self.assertEqual(adapter.sent, [("测试群", "正在解析链接")])

    async def test_private_link_gets_fixed_ack(self):
        adapter, _ = await self._run(
            make_record(is_group=False, content=MEDIA_URL)
        )
        self.assertEqual(adapter.sent[0], ("测试群", "正在解析链接"))

    async def test_message_without_link_has_no_ack(self):
        adapter, _ = await self._run(make_record(content="今天天气不错"))
        self.assertEqual(adapter.sent, [])

    async def test_ack_text_is_configurable(self):
        adapter, _ = await self._run(
            make_record(content=MEDIA_URL), link_ack_text="稍等，我看看"
        )
        self.assertEqual(adapter.sent, [("测试群", "稍等，我看看")])

    async def test_ack_can_be_disabled(self):
        adapter, _ = await self._run(
            make_record(content=MEDIA_URL), link_ack_enabled=False
        )
        self.assertEqual(adapter.sent, [])

    async def test_blank_ack_text_sends_nothing(self):
        adapter, _ = await self._run(
            make_record(content=MEDIA_URL), link_ack_text="   "
        )
        self.assertEqual(adapter.sent, [])

    async def test_group_out_of_scope_has_no_ack(self):
        adapter, _ = await self._run(
            make_record(is_group=True, chat="别的群", content=MEDIA_URL),
            all_groups=False,
            groups=["测试群"],
        )
        self.assertEqual(adapter.sent, [])

    async def test_same_message_id_is_acked_once(self):
        adapter = FakeAdapter()
        engine = self._engine(adapter)
        record = make_record(message_id="m1", content=MEDIA_URL)
        await engine._handle(record)
        await engine._handle(record)
        self.assertEqual(len(adapter.sent), 1)

    async def test_llm_still_replies_by_default(self):
        """默认 link_llm_followup=True：原本会回复的场景保持原样（提示 + 模型回复）。"""
        adapter, engine = await self._run(
            make_record(is_group=False, content=MEDIA_URL)
        )
        self.assertEqual(
            [text for _, text in adapter.sent], ["正在解析链接", "本鲸鱼娘收到啦。"]
        )
        # 情绪引擎一轮会调多次模型（感知/评估/表达），不再断言恰好 1 次。
        self.assertGreaterEqual(engine._llm.calls, 1)

    async def test_llm_followup_can_be_disabled(self):
        """关掉后带链接的消息只回固定提示，不再调用模型。"""
        adapter, engine = await self._run(
            make_record(is_group=False, content=MEDIA_URL),
            link_llm_followup=False,
        )
        self.assertEqual([text for _, text in adapter.sent], ["正在解析链接"])
        self.assertEqual(engine._llm.calls, 0)

    async def test_group_link_downloads_without_at(self):
        """群里没 @ 机器人也要把链接内容下载回发。"""
        adapter = FakeAdapter()
        engine = self._engine(adapter, link_download_enabled=True)
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "video.mp4"
            video.write_bytes(b"v")

            async def _fake_download(u, outdir, max_mb=0):
                return links_mod.DownloadOutcome(path=str(video))

            engine._links.download_detailed = _fake_download
            await engine._handle(
                make_record(is_group=True, content=MEDIA_URL)
            )
            await self._drain(engine)
        self.assertEqual([Path(p).name for _, p in adapter.files], ["video.mp4"])

    async def test_link_download_is_scheduled_only_once(self):
        """链接服务统一调度下载：不会再被模型回复路径重复调度。"""
        adapter = FakeAdapter()
        engine = self._engine(adapter, link_download_enabled=True)
        started: list[str] = []

        async def _fake_download(u, outdir, max_mb=0):
            started.append(u)
            # 返回成功，避免引擎按失败重试而多调几次，干扰「只调度一次」的判定。
            return links_mod.DownloadOutcome(path="C:/tmp/once.mp4")

        engine._links.download_detailed = _fake_download
        await engine._handle(
            make_record(is_group=False, content=MEDIA_URL)
        )
        await self._drain(engine)
        self.assertEqual(started, [MEDIA_URL])


class LinkSiteFilterTests(EngineTestCase):
    """链接服务只处理媒体站点：购物/新闻等普通网页不解析、也不提示失败。"""

    def test_supported_sites(self):
        for url in (
            "https://v.douyin.com/iRxAbcd/",
            "https://www.douyin.com/video/7300000000000000000",
            "https://www.bilibili.com/video/BV1xx411c7mD",
            "https://b23.tv/P7kJlgt",
            "https://youtu.be/abc",
            "https://www.youtube.com/watch?v=abc",
            "https://x.com/someone/status/1",
            "https://xhslink.com/a/abcd",
            "https://www.xiaohongshu.com/explore/abc",
            "https://weibo.com/1234/abcd",
            "https://v.kuaishou.com/abcd",
        ):
            self.assertTrue(links_mod.is_supported_url(url), url)

    def test_shopping_and_news_links_are_ignored(self):
        for url in (
            "https://item.taobao.com/item.htm?id=1",
            "https://detail.tmall.com/item.htm?id=1",
            "https://mobile.yangkeduo.com/goods.html?goods_id=1",
            "https://item.jd.com/1.html",
            "https://mp.weixin.qq.com/s/abcdef",
            "https://www.zhihu.com/question/1",
            "https://example.com/a",
        ):
            self.assertFalse(links_mod.is_supported_url(url), url)

    def test_host_matching_handles_subdomain_port_and_userinfo(self):
        self.assertTrue(links_mod.is_supported_url("https://m.bilibili.com/video/BV1"))
        self.assertTrue(links_mod.is_supported_url("https://www.x.com:443/a/status/1"))
        self.assertTrue(links_mod.is_supported_url("https://user:pw@youtu.be/abc"))

    def test_domain_suffix_trick_is_not_supported(self):
        """``bilibili.com.evil.com`` 这种伪装域名不能命中白名单。"""
        self.assertFalse(
            links_mod.is_supported_url("https://bilibili.com.evil.com/video/BV1")
        )

    def test_supported_urls_keeps_only_media_links(self):
        text = (
            "买这个 https://item.taobao.com/item.htm?id=1 "
            "再看 https://b23.tv/xyz 和 https://example.com/a"
        )
        self.assertEqual(links_mod.supported_urls(text), ["https://b23.tv/xyz"])

    def test_extra_sites_are_honored(self):
        url = "https://v.qq.com/x/cover/abc.html"
        self.assertFalse(links_mod.is_supported_url(url))
        self.assertTrue(links_mod.is_supported_url(url, ["qq.com"]))


class LinkScopeEngineTests(AsyncEngineTestCase):
    """引擎层面：普通网页链接不进链接服务，媒体链接照旧。"""

    def _engine(self, adapter, **cfg_kwargs):
        options = dict(enabled=True)
        options.update(cfg_kwargs)
        cfg = BotConfig(**options)
        return BotEngine(adapter, cfg, llm_factory=lambda c: FakeLLM(c))

    @staticmethod
    async def _drain(engine, rounds: int = 100) -> None:
        for _ in range(rounds):
            if not engine._download_tasks:
                return
            await asyncio.sleep(0.01)

    async def test_shopping_link_gets_no_ack_and_no_download(self):
        adapter = FakeAdapter()
        engine = self._engine(adapter, link_download_enabled=True)
        started: list[str] = []

        async def _fake_download(url, outdir, max_mb=0):
            started.append(url)
            return links_mod.DownloadOutcome(path="C:/tmp/v.mp4")

        engine._links.download_detailed = _fake_download
        await engine._handle(
            make_record(
                is_group=True, content="这个划算 https://item.taobao.com/item.htm?id=1"
            )
        )
        await self._drain(engine)
        self.assertEqual(adapter.sent, [], "普通网页链接不该回「正在解析链接」")
        self.assertEqual(started, [], "普通网页链接不该触发下载")
        self.assertEqual(adapter.files, [])

    async def test_media_link_still_acked(self):
        adapter = FakeAdapter()
        engine = self._engine(adapter)
        await engine._handle(make_record(is_group=True, content=f"看 {MEDIA_URL}"))
        self.assertEqual([text for _, text in adapter.sent], ["正在解析链接"])

    async def test_whitelist_can_be_turned_off(self):
        adapter = FakeAdapter()
        engine = self._engine(adapter, link_supported_only=False)
        await engine._handle(
            make_record(is_group=True, content="https://item.taobao.com/item.htm?id=1")
        )
        self.assertEqual([text for _, text in adapter.sent], ["正在解析链接"])

    async def test_extra_sites_enable_custom_site(self):
        adapter = FakeAdapter()
        engine = self._engine(adapter, link_extra_sites="qq.com")
        await engine._handle(
            make_record(is_group=True, content="https://v.qq.com/x/cover/abc.html")
        )
        self.assertEqual([text for _, text in adapter.sent], ["正在解析链接"])


class RecallCommandTests(AsyncEngineTestCase):
    """「@机器人 撤回」：撤掉机器人最新发出的媒体消息。"""

    def _engine(self, adapter, **cfg_kwargs):
        options = dict(enabled=True)
        options.update(cfg_kwargs)
        cfg = BotConfig(**options)
        return BotEngine(adapter, cfg, llm_factory=lambda c: FakeLLM(c))

    async def _bot_sent_media(self, engine, chat="测试群", text="正在解析链接"):
        """模拟机器人先回了一句提示，再发出一条媒体。"""
        await engine._send_plain(chat, text)
        await engine._send_file(chat, "C:/tmp/v.mp4", "链接内容")

    def test_command_variants_are_recognized(self):
        for text in (
            "撤回",
            "@灵语 撤回",
            "@灵语\u2005撤回",
            "/撤回",
            "撤回一下",
            "撤回吧",
            "撤回上一条",
        ):
            self.assertTrue(
                recall_mod.is_recall_command(text, ["撤回"]), text
            )

    def test_daily_talk_is_not_a_command(self):
        for text in (
            "别撤回",
            "他撤回了",
            "撤回的消息看不到吧",
            "撤回这条消息为什么没了呢",
            "这个视频撤回了吗",
        ):
            self.assertFalse(
                recall_mod.is_recall_command(text, ["撤回"]), text
            )

    def test_at_mention_is_stripped(self):
        self.assertEqual(recall_mod.normalize_command("@灵语\u2005撤回"), "撤回")
        self.assertEqual(recall_mod.normalize_command("@灵语 撤回。"), "撤回")

    async def test_recall_removes_latest_media_and_notices(self):
        adapter = FakeAdapter()
        engine = self._engine(adapter)
        await self._bot_sent_media(engine)
        await engine._handle(
            make_record(is_at_me=True, message_id="m9", content="@灵语 撤回")
        )
        self.assertEqual(adapter.recalls, ["测试群"])
        self.assertEqual(adapter.sent[-1], ("测试群", "已撤回上一条消息"))

    async def test_recall_also_removes_followup_text(self):
        """媒体后面又发了一条提示时，要连它一起撤才能撤到媒体。"""
        adapter = FakeAdapter()
        engine = self._engine(adapter)
        await self._bot_sent_media(engine)
        await engine._send_plain("测试群", "下载失败：网络不通，先不发了。")
        await engine._handle(
            make_record(is_at_me=True, message_id="m9", content="撤回一下")
        )
        self.assertEqual(len(adapter.recalls), 2)

    async def test_group_command_requires_at(self):
        adapter = FakeAdapter()
        engine = self._engine(adapter)
        await self._bot_sent_media(engine)
        await engine._handle(make_record(is_at_me=False, content="撤回"))
        self.assertEqual(adapter.recalls, [])

    async def test_at_not_required_when_configured(self):
        adapter = FakeAdapter()
        engine = self._engine(adapter, recall_require_at=False)
        await self._bot_sent_media(engine)
        await engine._handle(make_record(is_at_me=False, content="撤回"))
        self.assertEqual(adapter.recalls, ["测试群"])

    async def test_private_chat_needs_no_at(self):
        adapter = FakeAdapter()
        engine = self._engine(adapter)
        await self._bot_sent_media(engine, chat="张三")
        await engine._handle(
            make_record(chat="张三", is_group=False, content="撤回")
        )
        self.assertEqual(adapter.recalls, ["张三"])

    async def test_disabled_recall_falls_through_to_llm(self):
        adapter = FakeAdapter()
        engine = self._engine(adapter, recall_enabled=False)
        await self._bot_sent_media(engine, chat="张三")
        await engine._handle(
            make_record(chat="张三", is_group=False, content="撤回")
        )
        self.assertEqual(adapter.recalls, [])
        self.assertEqual(adapter.sent[-1], ("张三", "本鲸鱼娘收到啦。"))

    async def test_admin_only_ignores_other_members(self):
        adapter = FakeAdapter()
        engine = self._engine(
            adapter, recall_admin_only=True, recall_admins=["管理员"]
        )
        await self._bot_sent_media(engine)
        await engine._handle(
            make_record(sender="张三", is_at_me=True, message_id="m1", content="撤回")
        )
        self.assertEqual(adapter.recalls, [])
        # 张三那条 @ 了机器人，模型回了一句（也进了账本），先清账再测管理员那条。
        engine._recall_book.clear("测试群")
        engine._recall_book.record_media("测试群", "C:/tmp/v.mp4", "链接内容")
        await engine._handle(
            make_record(sender="管理员", is_at_me=True, message_id="m2", content="撤回")
        )
        self.assertEqual(adapter.recalls, ["测试群"])

    async def test_repeated_command_is_deduped(self):
        adapter = FakeAdapter()
        engine = self._engine(adapter)
        await self._bot_sent_media(engine)
        await engine._handle(
            make_record(is_at_me=True, message_id="m1", content="撤回")
        )
        await engine._handle(
            make_record(is_at_me=True, message_id="m2", content="撤回")
        )
        self.assertEqual(adapter.recalls, ["测试群"], "连点两次只该撤一条")

    async def test_failure_sends_fail_text(self):
        adapter = FakeAdapter()
        adapter.recall_ok = False
        engine = self._engine(adapter)
        await self._bot_sent_media(engine)
        await engine._handle(
            make_record(is_at_me=True, message_id="m1", content="撤回")
        )
        self.assertEqual(adapter.sent[-1], ("测试群", "撤回失败，可能需要手动撤回"))

    async def test_notice_can_be_disabled(self):
        adapter = FakeAdapter()
        engine = self._engine(adapter, recall_notice_enabled=False)
        await self._bot_sent_media(engine)
        before = len(adapter.sent)
        await engine._handle(
            make_record(is_at_me=True, message_id="m1", content="撤回")
        )
        self.assertEqual(adapter.recalls, ["测试群"])
        self.assertEqual(len(adapter.sent), before)

    async def test_recall_cancels_pending_download(self):
        """撤回时把还没发出去的下载掐掉，免得刚撤完又冒出来一条。"""
        adapter = FakeAdapter()
        engine = self._engine(adapter, link_download_enabled=True)

        async def _slow(url, outdir, max_mb=0):
            await asyncio.sleep(5)
            return links_mod.DownloadOutcome(path="C:/tmp/v.mp4")

        engine._links.download_detailed = _slow
        await engine._handle(make_record(is_group=True, content=f"看 {MEDIA_URL}"))
        await asyncio.sleep(0.05)
        self.assertTrue(engine._download_tasks, "下载任务应已在跑")
        await engine._handle(
            make_record(is_at_me=True, message_id="m2", content="撤回")
        )
        await asyncio.sleep(0.05)
        self.assertEqual(adapter.files, [], "被取消的下载不该再发文件")
        self.assertEqual(engine._download_tasks, set())

    async def test_expired_media_is_not_recalled(self):
        """超过撤回时限的记录不再尝试（微信 2 分钟后只允许「删除」）。"""
        adapter = FakeAdapter()
        engine = self._engine(adapter)
        engine._recall_book.record_media("测试群", "C:/tmp/v.mp4", "链接内容")
        for item in engine._recall_book.recent("测试群"):
            item.ts -= 600  # 十分钟前发的
        await engine._handle(
            make_record(is_at_me=True, message_id="m1", content="撤回")
        )
        # 账本里没有窗口内的媒体 → 兜底撤最新一条（仍会调用一次）。
        self.assertEqual(adapter.recalls, ["测试群"])
        self.assertNotIn(
            recall_mod.KIND_MEDIA,
            [item.kind for item in engine._recall_book.recent("测试群")],
            "撤回成功后要把那条记录从账本上抹掉",
        )


class LinkConfigTests(EngineTestCase):
    """链接解析配置的默认值与范围纠正。"""

    def test_defaults(self):
        cfg = BotConfig()
        self.assertTrue(cfg.link_parse_enabled)
        self.assertEqual(cfg.link_parse_max, 3)
        self.assertEqual(cfg.link_parse_timeout, 20.0)
        # 默认不带 Cookie：需要 Cookie 的站点（抖音等）会解析失败并给出提示。
        self.assertEqual(cfg.link_cookies_file, "")
        self.assertFalse(cfg.link_download_enabled)
        self.assertEqual(cfg.link_download_max, 1)
        self.assertEqual(cfg.link_download_max_mb, 100)
        # 下载目录总占用默认 1 GB，超限自动清理最旧文件。
        self.assertEqual(cfg.link_download_quota_mb, 1024)
        self.assertEqual(cfg.download_quota_bytes(), 1024 * 1024 * 1024)
        self.assertTrue(cfg.link_tweet_card_enabled)
        # 推文正文默认自动翻译成简体中文；目标语言留空时回落到默认值。
        self.assertTrue(cfg.link_tweet_translate)
        self.assertEqual(cfg.link_tweet_translate_target, "简体中文")
        # 识别到链接就回固定提示；默认不改变原有的模型回复行为。
        self.assertTrue(cfg.link_ack_enabled)
        self.assertEqual(cfg.link_ack_text, "正在解析链接")
        self.assertTrue(cfg.link_llm_followup)
        # 附件没发成功时默认再试 2 次。
        self.assertEqual(cfg.link_send_attempts, 2)
        # 下载失败默认重试 3 次（含首次），最终失败要往聊天里提示。
        self.assertEqual(cfg.link_download_attempts, 3)
        self.assertTrue(cfg.link_download_fail_notice)

    def test_download_attempts_clamped(self):
        self.assertEqual(
            BotConfig.from_dict({"link_download_attempts": 0}).link_download_attempts, 1
        )
        self.assertEqual(
            BotConfig.from_dict({"link_download_attempts": -5}).link_download_attempts,
            1,
        )
        self.assertEqual(
            BotConfig.from_dict({"link_download_attempts": 99}).link_download_attempts,
            10,
        )

    def test_ack_text_is_trimmed_and_newlines_collapsed(self):
        cfg = BotConfig.from_dict({"link_ack_text": "  正在\n解析  链接  "})
        self.assertEqual(cfg.link_ack_text, "正在 解析 链接")
        self.assertEqual(BotConfig.from_dict({"link_ack_text": "   "}).link_ack_text, "")

    def test_translate_target_falls_back_when_blank(self):
        """目标语言留空会让提示词变成半句话，必须回落到默认值。"""
        self.assertEqual(
            BotConfig.from_dict({"link_tweet_translate_target": "   "}).link_tweet_translate_target,
            "简体中文",
        )
        self.assertEqual(
            BotConfig.from_dict({"link_tweet_translate_target": " 英文 "}).link_tweet_translate_target,
            "英文",
        )

    def test_clamps(self):
        cfg = BotConfig.from_dict(
            {
                "link_parse_max": -3,
                "link_parse_timeout": 0,
                "link_download_max": -1,
                "link_download_max_mb": -5,
                "link_download_quota_mb": -7,
                "link_download_dir": "   ",
                "link_cookies_file": "   ",
            }
        )
        self.assertEqual(cfg.link_parse_max, 0)
        self.assertEqual(cfg.link_parse_timeout, 1.0)
        self.assertEqual(cfg.link_cookies_file, "")
        self.assertEqual(cfg.link_download_max, 0)
        self.assertEqual(cfg.link_download_max_mb, 0)
        # 0 表示「不限制」，负数一律归零而不是回落到默认值。
        self.assertEqual(cfg.link_download_quota_mb, 0)
        self.assertEqual(cfg.download_quota_bytes(), 0)
        self.assertEqual(cfg.link_download_dir, "")

    def test_download_dir_default_and_override(self):
        self.assertTrue(str(BotConfig().download_dir()).endswith("downloads"))
        cfg = BotConfig.from_dict({"link_download_dir": tempfile.gettempdir()})
        self.assertEqual(cfg.download_dir(), Path(tempfile.gettempdir()))

    def test_send_attempts_is_clamped_to_0_10(self):
        """发送重试次数：0 = 不重试，上限 10（再多只是白占发送通道）。"""
        self.assertEqual(
            BotConfig.from_dict({"link_send_attempts": -3}).link_send_attempts, 0
        )
        self.assertEqual(
            BotConfig.from_dict({"link_send_attempts": 99}).link_send_attempts, 10
        )
        self.assertEqual(
            BotConfig.from_dict({"link_send_attempts": 0}).link_send_attempts, 0
        )

    def test_supported_only_defaults_and_extra_sites(self):
        cfg = BotConfig()
        self.assertTrue(cfg.link_supported_only, "默认只解析媒体站点链接")
        self.assertEqual(cfg.link_extra_site_list(), ())
        cfg = BotConfig.from_dict(
            {"link_extra_sites": "qq.com, v.youku.com\nfoo.cn"}
        )
        self.assertEqual(
            cfg.link_extra_site_list(), ("qq.com", "v.youku.com", "foo.cn")
        )


class RecallConfigTests(EngineTestCase):
    """撤回相关配置的默认值与范围纠正。"""

    def test_defaults(self):
        cfg = BotConfig()
        self.assertTrue(cfg.recall_enabled)
        self.assertEqual(cfg.recall_keyword_list(), ["撤回"])
        self.assertTrue(cfg.recall_require_at, "群里必须 @ 机器人才算指令")
        self.assertFalse(cfg.recall_admin_only, "默认任何人都能喊停")
        self.assertEqual(cfg.recall_window_seconds, 110.0)
        self.assertEqual(cfg.recall_max_messages, 2)
        self.assertTrue(cfg.recall_stop_download)
        self.assertTrue(cfg.recall_notice_enabled)
        self.assertEqual(cfg.recall_ok_text, "已撤回上一条消息")

    def test_keywords_are_split(self):
        # 前导的「/」会被去掉（指令里写「/撤回」也能命中），去重后只留两个。
        cfg = BotConfig.from_dict({"recall_keywords": "撤回，撤掉 /撤回"})
        self.assertEqual(cfg.recall_keyword_list(), ["撤回", "撤掉"])

    def test_blank_keywords_fall_back(self):
        """指令词留空等于「没有指令」，与关掉撤回重复，故回填默认值。"""
        self.assertEqual(
            BotConfig.from_dict({"recall_keywords": "   "}).recall_keywords, "撤回"
        )

    def test_window_is_clamped_to_wechat_limit(self):
        """微信 2 分钟后只允许「删除」，时间窗不该超过 120 秒。"""
        self.assertEqual(
            BotConfig.from_dict({"recall_window_seconds": 999}).recall_window_seconds,
            120.0,
        )
        self.assertEqual(
            BotConfig.from_dict({"recall_window_seconds": -1}).recall_window_seconds,
            0.0,
        )

    def test_max_messages_is_clamped(self):
        self.assertEqual(
            BotConfig.from_dict({"recall_max_messages": 0}).recall_max_messages, 1
        )
        self.assertEqual(
            BotConfig.from_dict({"recall_max_messages": 99}).recall_max_messages, 5
        )

    def test_admins_are_trimmed(self):
        cfg = BotConfig.from_dict({"recall_admins": [" 张三 ", "", "李四"]})
        self.assertEqual(cfg.recall_admins, ["张三", "李四"])


class SendAttemptsWiringTests(EngineTestCase):
    """「附件发送失败后重试次数」从配置推到适配层。"""

    def test_pushed_on_engine_creation(self):
        adapter = FakeAdapter()
        BotEngine(adapter, BotConfig(link_send_attempts=4))
        self.assertEqual(adapter.send_attempts, 4)

    def test_pushed_on_config_update(self):
        """界面保存配置后热更新，不必重启。"""
        adapter = FakeAdapter()
        engine = BotEngine(adapter, BotConfig(link_send_attempts=2))
        engine.update_config(BotConfig(link_send_attempts=0))
        self.assertEqual(adapter.send_attempts, 0)

    def test_missing_method_is_tolerated(self):
        """适配层没实现这个方法时不该拖垮启动或保存配置。"""

        class BareAdapter:
            pass

        engine = BotEngine(BareAdapter(), BotConfig())
        engine._push_send_attempts()  # 不应抛异常

    def test_failing_method_is_logged_not_raised(self):
        """推送失败只记一条警告，不让配置保存整体失败。"""

        class BrokenAdapter:
            def apply_send_attempts(self, attempts):
                raise RuntimeError("桥接层不在")

        engine = BotEngine(BrokenAdapter(), BotConfig())
        engine._push_send_attempts()
        self.assertTrue(
            any("重试次数" in line["message"] for line in engine.get_logs()),
            "应留下一条关于重试次数的警告",
        )


class MultiAdapterTests(AsyncEngineTestCase):
    """微信与 QQ 同时接入：各自订阅消息，回复回到消息来源那一端。"""

    @staticmethod
    def _adapter(platform, names=None):
        adapter = FakeAdapter(names=names)
        adapter.platform = platform
        return adapter

    async def test_start_subscribes_every_adapter(self):
        wechat = self._adapter("wechat")
        qq = self._adapter("qq")
        engine = BotEngine(wechat, BotConfig(), adapters=[wechat, qq])
        await engine.start()
        self.assertEqual(len(wechat.listeners), 1)
        self.assertEqual(len(qq.listeners), 1)
        # stop 必须把两端的监听都摘干净（留下回调会继续往队列里塞消息）。
        await engine.stop()
        self.assertEqual(wechat.listeners, [])
        self.assertEqual(qq.listeners, [])

    async def test_reply_routes_back_to_source_adapter(self):
        wechat = self._adapter("wechat")
        qq = self._adapter("qq")
        engine = BotEngine(wechat, BotConfig(), adapters=[wechat, qq])
        await engine.start()
        try:
            # 两条都是「群里没 @ 我」的普通消息：只登记来源，不触发回复。
            await qq.dispatch(make_record(chat="QQ群", message_id="q1"))
            await wechat.dispatch(make_record(chat="微信群", message_id="w1"))
            await engine._send_plain("QQ群", "回 QQ")
            await engine._send_plain("微信群", "回微信")
        finally:
            await engine.stop()
        self.assertEqual(qq.sent, [("QQ群", "回 QQ")])
        self.assertEqual(wechat.sent, [("微信群", "回微信")])

    async def test_chat_id_also_routes_to_source(self):
        """单聊的显示名与 ID 不同：按 chat_id 发送时也要回到来源端。"""
        wechat = self._adapter("wechat")
        qq = self._adapter("qq")
        engine = BotEngine(wechat, BotConfig(), adapters=[wechat, qq])
        await engine.start()
        try:
            await qq.dispatch(
                make_record(
                    chat="QQ好友", chat_id="c2c_123", is_group=False, message_id="q2"
                )
            )
            await engine._send_plain("c2c_123", "hi")
        finally:
            await engine.stop()
        self.assertEqual(qq.sent, [("c2c_123", "hi")])
        self.assertEqual(wechat.sent, [])

    async def test_set_adapters_moves_listeners(self):
        """保存配置后热切换：旧适配器摘掉监听，新适配器立刻接上。"""
        wechat = self._adapter("wechat")
        qq = self._adapter("qq")
        engine = BotEngine(wechat, BotConfig(), adapters=[wechat, qq])
        await engine.start()
        new_qq = self._adapter("qq")
        await engine.set_adapters([wechat, new_qq])
        try:
            self.assertEqual(qq.listeners, [], "被替换的适配器不该再收到消息")
            self.assertEqual(len(wechat.listeners), 1)
            self.assertEqual(len(new_qq.listeners), 1)
            await new_qq.dispatch(make_record(chat="新QQ群", message_id="q3"))
            await engine._send_plain("新QQ群", "hi")
            self.assertEqual(new_qq.sent, [("新QQ群", "hi")])
        finally:
            await engine.stop()
        self.assertEqual(wechat.listeners, [])
        self.assertEqual(new_qq.listeners, [])

    def test_status_snapshot_reports_both(self):
        wechat = self._adapter("wechat")
        qq = self._adapter("qq")
        snap = BotEngine(wechat, BotConfig(), adapters=[wechat, qq]).status_snapshot()
        self.assertEqual(snap["platform"], "both")
        self.assertEqual(len(snap["adapters"]), 2)
        # 兼容字段仍指第一个适配器（旧调用方只读 adapter）。
        self.assertEqual(snap["adapter"], snap["adapters"][0])

    def test_status_snapshot_single_platform(self):
        wechat = self._adapter("wechat")
        snap = BotEngine(wechat, BotConfig()).status_snapshot()
        self.assertEqual(snap["platform"], "wechat")
        self.assertEqual(len(snap["adapters"]), 1)

    def test_send_attempts_pushed_to_every_adapter(self):
        wechat = self._adapter("wechat")
        qq = self._adapter("qq")
        BotEngine(wechat, BotConfig(link_send_attempts=3), adapters=[wechat, qq])
        self.assertEqual(wechat.send_attempts, 3)
        self.assertEqual(qq.send_attempts, 3)


class LinkCookiesTests(EngineTestCase):
    """cookies.txt 支持：路径规整、失败提示、缓存清理、传给 yt-dlp。"""

    @staticmethod
    def _write_cookies(directory, name="cookies.txt") -> Path:
        path = Path(directory) / name
        path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
        return path

    def test_usable_cookies_file_rejects_invalid_input(self):
        self.assertEqual(links_mod.usable_cookies_file(""), "")
        self.assertEqual(links_mod.usable_cookies_file("   "), "")
        self.assertEqual(links_mod.usable_cookies_file(None), "")
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(
                links_mod.usable_cookies_file(os.path.join(tmp, "nope.txt")), ""
            )
            # 目录不是文件：交给 yt-dlp 会让整条提取都失败，必须挡住。
            self.assertEqual(links_mod.usable_cookies_file(tmp), "")
            # 空文件同样无效（常见于「导出失败」留下的空壳）。
            empty = Path(tmp) / "empty.txt"
            empty.write_text("", encoding="utf-8")
            self.assertEqual(links_mod.usable_cookies_file(str(empty)), "")

    def test_usable_cookies_file_returns_absolute_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_cookies(tmp)
            self.assertEqual(links_mod.usable_cookies_file(str(path)), str(path))
            # 从界面粘贴进来的首尾空白与引号要能剥掉。
            self.assertEqual(
                links_mod.usable_cookies_file(f'  "{path}"  '), str(path)
            )

    def test_cookie_hint_translates_cookie_errors(self):
        for detail in (
            "Failed to download web detail JSON: HTTP Error 403: Forbidden; "
            "fresh cookies (not necessarily logged in) are needed",
            "Failed to decrypt with DPAPI",
            "Sign in to confirm you're not a bot",
            "cookies are required",
        ):
            self.assertTrue(links_mod._cookie_hint(detail), detail)
        # 普通失败不该被误报成「需要 Cookie」。
        self.assertEqual(links_mod._cookie_hint("Unable to extract"), "")
        self.assertEqual(links_mod._cookie_hint(""), "")

    def test_clear_failed_cache_keeps_successful_entries(self):
        resolver = links_mod.LinkResolver()
        resolver._store(LinkInfo(url="https://a", ok=True, title="好的"))
        resolver._store(LinkInfo(url="https://b", ok=False, error="HTTP 403"))
        self.assertEqual(resolver.clear_failed_cache(), 1)
        self.assertIsNotNone(resolver.cached("https://a"))
        self.assertIsNone(resolver.cached("https://b"))
        self.assertEqual(resolver.clear_failed_cache(), 0)

    def test_init_normalizes_cookies_file(self):
        self.assertEqual(links_mod.LinkResolver().cookies_file, "")
        self.assertEqual(
            links_mod.LinkResolver(cookies_file="/no/such/file.txt").cookies_file, ""
        )

    # -- 传给 yt-dlp ------------------------------------------------------ #

    @staticmethod
    def _capturing_module(captured, result=None, boom=None):
        class FakeYDL:
            def __init__(self, options):
                captured.update(options)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def extract_info(self, url, download=False):
                if boom is not None:
                    raise boom
                return result if result is not None else {}

        class FakeModule:
            YoutubeDL = FakeYDL

        return FakeModule

    def test_extract_passes_cookiefile(self):
        captured: dict = {}
        module = self._capturing_module(
            captured, result={"title": "视频", "extractor_key": "Test"}
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_cookies(tmp)
            info = links_mod.LinkResolver(cookies_file=str(path))._extract_with_ytdlp(
                module, "https://x"
            )
        self.assertTrue(info.ok)
        self.assertEqual(captured["cookiefile"], str(path))

    def test_extract_omits_cookiefile_when_unset(self):
        captured: dict = {}
        module = self._capturing_module(
            captured, result={"title": "视频", "extractor_key": "Test"}
        )
        links_mod.LinkResolver()._extract_with_ytdlp(module, "https://x")
        self.assertNotIn("cookiefile", captured)

    def test_extract_error_appends_cookie_hint(self):
        captured: dict = {}
        module = self._capturing_module(
            captured,
            boom=RuntimeError(
                "Failed to download web detail JSON: HTTP Error 403: Forbidden; "
                "fresh cookies (not necessarily logged in) are needed"
            ),
        )
        info = links_mod.LinkResolver()._extract_with_ytdlp(module, "https://x")
        self.assertFalse(info.ok)
        self.assertIn("Cookie", info.error)

    def test_download_passes_cookiefile(self):
        captured: dict = {}
        module = self._capturing_module(captured, result={})
        original = links_mod.load_yt_dlp
        links_mod.load_yt_dlp = lambda: module
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path = self._write_cookies(tmp)
                links_mod.LinkResolver(cookies_file=str(path))._download_sync(
                    "https://x", tmp, 0
                )
                self.assertEqual(captured["cookiefile"], str(path))
        finally:
            links_mod.load_yt_dlp = original

    def test_engine_update_config_hot_swaps_cookies(self):
        """换了 cookies.txt 要立刻生效，并清掉之前因缺 Cookie 的失败缓存。"""
        engine = BotEngine(
            FakeAdapter(), BotConfig(enabled=True), llm_factory=lambda c: FakeLLM(c)
        )
        engine._links._store(LinkInfo(url="https://b", ok=False, error="HTTP 403"))
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write_cookies(tmp)
            engine.update_config(
                BotConfig(enabled=True, link_cookies_file=str(path))
            )
            self.assertEqual(engine._links.cookies_file, str(path))
            self.assertIsNone(engine._links.cached("https://b"))

    def test_engine_update_config_clears_cookies_when_path_invalid(self):
        engine = BotEngine(
            FakeAdapter(), BotConfig(enabled=True), llm_factory=lambda c: FakeLLM(c)
        )
        engine._links.cookies_file = "/tmp/old.txt"
        engine.update_config(BotConfig(enabled=True, link_cookies_file="/no/such.txt"))
        self.assertEqual(engine._links.cookies_file, "")

    def test_resolve_sync_keeps_ytdlp_reason_when_page_fallback_fails(self):
        """两条路都失败时要保留 yt-dlp 的具体原因，否则用户只看到「未能提取标题」。"""
        module = self._capturing_module(
            {},
            boom=RuntimeError(
                "Fresh cookies (not necessarily logged in) are needed"
            ),
        )
        original = links_mod.load_yt_dlp
        links_mod.load_yt_dlp = lambda: module
        try:
            resolver = links_mod.LinkResolver()
            resolver._fetch_page = lambda url: LinkInfo(
                url=url, ok=False, error="未能提取标题"
            )
            info = resolver._resolve_sync("https://example.com/v")
        finally:
            links_mod.load_yt_dlp = original
        self.assertFalse(info.ok)
        self.assertIn("Fresh cookies", info.error)
        self.assertIn("未能提取标题", info.error)


class LinkEngineTests(AsyncEngineTestCase):
    """引擎：链接信息注入上下文 + 下载回发。"""

    def _engine(self, adapter, **cfg_kwargs):
        options = dict(enabled=True)
        options.update(cfg_kwargs)
        cfg = BotConfig(**options)
        llm = FakeLLM(cfg)
        engine = BotEngine(adapter, cfg, llm_factory=lambda c: llm)
        return engine, llm

    @staticmethod
    def _user_text(llm):
        return "\n".join(
            str(m["content"]) for m in llm.last_messages if m["role"] == "user"
        )

    async def test_link_info_injected_into_context(self):
        adapter = FakeAdapter()
        engine, llm = self._engine(adapter)
        url = MEDIA_URL
        engine._links = StubResolver(
            {
                url: LinkInfo(
                    url=url,
                    ok=True,
                    title="示例视频",
                    uploader="某人",
                    duration=213,
                    description="简介",
                    extractor="Test",
                    is_media=True,
                    webpage_url=url,
                )
            }
        )
        await engine.start()
        await adapter.dispatch(
            make_record(is_at_me=True, message_id="m1", content=f"看看这个 {url}")
        )
        await adapter.pump()
        text = self._user_text(llm)
        self.assertIn("[链接]", text)
        self.assertIn("示例视频", text)
        self.assertIn("3:33", text)
        await engine.stop()

    async def test_parse_disabled_no_link_block(self):
        adapter = FakeAdapter()
        engine, llm = self._engine(adapter, link_parse_enabled=False)
        url = MEDIA_URL
        engine._links = StubResolver({url: LinkInfo(url=url, ok=True, title="X")})
        await engine.start()
        await adapter.dispatch(
            make_record(is_at_me=True, message_id="m1", content=f"看看 {url}")
        )
        await adapter.pump()
        self.assertNotIn("[链接]", self._user_text(llm))
        await engine.stop()

    async def test_links_work_when_chat_switch_is_off(self):
        """关掉聊天总开关：链接照常处理，但一条聊天回复都不发。"""
        adapter = FakeAdapter()
        engine, llm = self._engine(adapter, enabled=False)
        url = MEDIA_URL
        engine._links = StubResolver({url: LinkInfo(url=url, ok=True, title="X")})
        await engine.start()
        await adapter.dispatch(
            make_record(is_at_me=True, message_id="m1", content=f"看看 {url}")
        )
        await adapter.pump()
        # 固定链接提示属于链接服务，不经过模型，也不受聊天开关影响。
        self.assertEqual(adapter.sent, [("测试群", "正在解析链接")])
        self.assertEqual(llm.calls, 0)
        await engine.stop()

    async def test_prefetch_covers_whole_context(self):
        """触发消息之外、上下文里更早出现的链接也要被解析。"""
        adapter = FakeAdapter()
        engine, _llm = self._engine(adapter)
        engine._links = StubResolver()
        await engine.start()
        await adapter.dispatch(
            make_record(
                sender="李四", message_id="m0", content=f"之前的 {MEDIA_URL}"
            )
        )
        await adapter.pump()
        await adapter.dispatch(make_record(is_at_me=True, message_id="m1", content="在吗"))
        await adapter.pump()
        self.assertTrue(engine._links.batches)
        self.assertIn(MEDIA_URL, engine._links.batches[-1])
        await engine.stop()

    async def test_download_and_send_back(self):
        adapter = FakeAdapter()
        engine, _llm = self._engine(adapter, link_download_enabled=True)
        url = MEDIA_URL
        engine._links = StubResolver(
            {url: LinkInfo(url=url, ok=True, title="X")},
            download_path="C:/tmp/v.mp4",
        )
        await engine.start()
        await adapter.dispatch(
            make_record(is_at_me=True, message_id="m1", content=f"下载 {url}")
        )
        await adapter.pump()
        self.assertEqual(adapter.files, [("测试群", "C:/tmp/v.mp4")])
        await engine.stop()

    async def test_download_disabled_sends_no_file(self):
        adapter = FakeAdapter()
        engine, _llm = self._engine(adapter)
        url = MEDIA_URL
        engine._links = StubResolver(
            {url: LinkInfo(url=url, ok=True, title="X")},
            download_path="C:/tmp/v.mp4",
        )
        await engine.start()
        await adapter.dispatch(
            make_record(is_at_me=True, message_id="m1", content=f"下载 {url}")
        )
        await adapter.pump()
        self.assertEqual(adapter.files, [])
        await engine.stop()

    async def test_download_dir_added_to_send_whitelist(self):
        adapter = FakeAdapter()
        adapter.config = SimpleNamespace(allow_send_dirs=())
        engine, _llm = self._engine(adapter, link_download_enabled=True)
        url = MEDIA_URL
        engine._links = StubResolver(
            {url: LinkInfo(url=url, ok=True, title="X")},
            download_path="C:/tmp/v.mp4",
        )
        await engine.start()
        await adapter.dispatch(
            make_record(is_at_me=True, message_id="m1", content=f"下载 {url}")
        )
        await adapter.pump()
        self.assertTrue(adapter.config.allow_send_dirs)
        await engine.stop()


    async def test_download_is_scheduled_in_background_and_deduped(self):
        """下载必须丢到后台（不阻塞消费循环），且同一链接不并发重复下载。"""
        adapter = FakeAdapter()
        engine, _ = self._engine(adapter, link_download_enabled=True)
        started = asyncio.Event()
        release = asyncio.Event()
        calls: list[str] = []

        async def _fake_download(record):
            calls.append(record.content)
            started.set()
            await release.wait()

        engine._download_and_send = _fake_download
        record = make_record(
            is_at_me=True, message_id="m1", content="看这个 https://b23.tv/abc"
        )
        engine._schedule_download(record)
        engine._schedule_download(record)  # 同一链接：不应再起第二个任务

        await asyncio.wait_for(started.wait(), timeout=1)
        self.assertEqual(len(engine._download_tasks), 1)
        self.assertIn("https://b23.tv/abc", engine._downloading_urls)

        release.set()
        await asyncio.gather(*list(engine._download_tasks))
        for _ in range(3):
            await asyncio.sleep(0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(engine._download_tasks, set())
        self.assertEqual(engine._downloading_urls, set())


class LinkDownloadTests(EngineTestCase):
    """下载路径抓取：合流后必须返回最终文件，而不是已被删除的分片。"""

    class _FakeYDL:
        def __init__(self, options, result, hook_filename=""):
            self._options = options
            self._result = result
            self._hook_filename = hook_filename

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            if self._hook_filename:
                for hook in self._options.get("progress_hooks", []):
                    hook({"status": "finished", "filename": self._hook_filename})
            return self._result

    def _run(self, tmp, result, hook_filename="", before_extra=None):
        class FakeModule:
            YoutubeDL = staticmethod(
                lambda options: LinkDownloadTests._FakeYDL(
                    options, result, hook_filename
                )
            )

        original = links_mod.load_yt_dlp
        links_mod.load_yt_dlp = lambda: FakeModule
        try:
            return links_mod.LinkResolver()._download_sync("https://x", tmp, 0)
        finally:
            links_mod.load_yt_dlp = original

    def test_prefers_final_file_over_part_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            final = Path(tmp) / "video.mp4"
            final.write_bytes(b"x")
            part = Path(tmp) / "video.f30280.m4a"  # 合流后已被删除
            path = self._run(
                tmp,
                {"requested_downloads": [{"filepath": str(final)}]},
                hook_filename=str(part),
            )
            self.assertEqual(path, str(final))

    def test_falls_back_to_newly_created_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "old.mp4").write_bytes(b"old")
            path = self._run(tmp, {})  # 没有 requested_downloads 时
            # 兜底只在有「新增文件」时返回；此处无新增 → None
            self.assertIsNone(path)

    def test_returns_none_when_yt_dlp_unavailable(self):
        original = links_mod.load_yt_dlp
        links_mod.load_yt_dlp = lambda: None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                self.assertIsNone(
                    links_mod.LinkResolver()._download_sync("https://x", tmp, 0)
                )
        finally:
            links_mod.load_yt_dlp = original

    def _run_raising(self, message, max_mb=0):
        """让 yt-dlp 抛指定异常，返回结构化的下载结果。"""

        class _Boom:
            def __init__(self, options):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def extract_info(self, url, download=False):
                raise RuntimeError(message)

        class FakeModule:
            YoutubeDL = staticmethod(_Boom)

        original = links_mod.load_yt_dlp
        links_mod.load_yt_dlp = lambda: FakeModule
        try:
            with tempfile.TemporaryDirectory() as tmp:
                return links_mod.LinkResolver()._attempt_download(
                    "https://x", tmp, max_mb
                )
        finally:
            links_mod.load_yt_dlp = original

    def test_transient_extract_error_is_retryable(self):
        """B 站偶发的 Unable to extract initial state 必须允许重试。"""
        outcome = self._run_raising("Unable to extract initial state")
        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.retryable)
        self.assertIn("initial state", outcome.error)

    def test_unsupported_url_is_permanent(self):
        outcome = self._run_raising("Unsupported URL: https://x")
        self.assertFalse(outcome.retryable)

    def test_http_5xx_is_retryable_but_404_is_not(self):
        self.assertTrue(self._run_raising("HTTP Error 503").retryable)
        self.assertFalse(self._run_raising("HTTP Error 404").retryable)

    def test_size_skip_is_permanent(self):
        """超过 max_filesize 时 yt-dlp 不抛异常，只能从它吞掉的告警里认出来。"""

        class _Skipper:
            def __init__(self, options):
                self._options = options

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def extract_info(self, url, download=False):
                logger = self._options.get("logger")
                logger.warning("[download] File is larger than max-filesize")
                return {}

        class FakeModule:
            YoutubeDL = staticmethod(_Skipper)

        original = links_mod.load_yt_dlp
        links_mod.load_yt_dlp = lambda: FakeModule
        try:
            with tempfile.TemporaryDirectory() as tmp:
                outcome = links_mod.LinkResolver()._attempt_download(
                    "https://x", tmp, 1
                )
        finally:
            links_mod.load_yt_dlp = original
        self.assertFalse(outcome.ok)
        self.assertFalse(outcome.retryable, "体积超限重试没有意义")
        self.assertIn("体积上限", outcome.error)


class StorageQuotaTests(EngineTestCase):
    """下载目录占用统计与「最旧优先」自动清理。"""

    @staticmethod
    def _touch(directory, name, size, mtime):
        path = Path(directory) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        os.utime(path, (mtime, mtime))
        return path

    def test_dir_usage_and_total_size(self):
        from lingyu.bot import storage

        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(storage.dir_usage(tmp), 0)
            self.assertEqual(storage.dir_usage(Path(tmp) / "不存在"), 0)
            self._touch(tmp, "a.bin", 100, 1000)
            self._touch(tmp, "sub/b.bin", 250, 1000)
            self.assertEqual(storage.dir_usage(tmp), 350)
            self.assertEqual(storage.total_size([Path(tmp) / "a.bin"]), 100)
            self.assertEqual(storage.total_size([Path(tmp) / "缺.bin"]), 0)

    def test_enforce_quota_removes_oldest_first(self):
        from lingyu.bot import storage

        with tempfile.TemporaryDirectory() as tmp:
            oldest = self._touch(tmp, "old.bin", 400, 1000)
            middle = self._touch(tmp, "mid.bin", 400, 2000)
            newest = self._touch(tmp, "new.bin", 400, 3000)
            # 总量 1200 > 900 → 只删最旧的一个（400）后正好 800 ≤ 900。
            removed = storage.enforce_quota(tmp, 900)
            self.assertEqual(removed, [oldest])
            self.assertFalse(oldest.exists())
            self.assertTrue(middle.exists() and newest.exists())
            self.assertEqual(storage.dir_usage(tmp), 800)

    def test_enforce_quota_noop_when_within_limit_or_disabled(self):
        from lingyu.bot import storage

        with tempfile.TemporaryDirectory() as tmp:
            keep = self._touch(tmp, "a.bin", 100, 1000)
            self.assertEqual(storage.enforce_quota(tmp, 100), [])
            self.assertEqual(storage.enforce_quota(tmp, 0), [])  # 0 = 不限制
            self.assertEqual(storage.enforce_quota(tmp, -1), [])
            self.assertTrue(keep.exists())

    def test_enforce_quota_never_deletes_protected_files(self):
        from lingyu.bot import storage

        with tempfile.TemporaryDirectory() as tmp:
            old = self._touch(tmp, "old.bin", 400, 1000)
            sending = self._touch(tmp, "sending.bin", 400, 2000)
            # 配额为 0 字节：除保护项外全删，保护项必须留下。
            removed = storage.enforce_quota(tmp, 1, protect=[sending])
            self.assertEqual(removed, [old])
            self.assertTrue(sending.exists())
            self.assertEqual(storage.dir_usage(tmp), 400)

    def test_enforce_quota_handles_missing_directory(self):
        from lingyu.bot import storage

        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(storage.enforce_quota(Path(tmp) / "缺", 10), [])


class DownloadQuotaEngineTests(AsyncEngineTestCase):
    """引擎：下载回发完成后按配置上限清理下载目录。"""

    def _engine(self, **cfg_kwargs):
        cfg = BotConfig(
            enabled=True, **cfg_kwargs
        )
        return BotEngine(FakeAdapter(), cfg, llm_factory=lambda c: FakeLLM(c))

    async def test_download_trims_oldest_file_when_over_quota(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = Path(tmp) / "old.mp4"
            old.write_bytes(b"x" * (2 * 1024 * 1024))
            os.utime(old, (1, 1))  # 很旧 → 应被清理

            engine = self._engine(
                link_download_enabled=True,
                link_download_dir=tmp,
                link_download_quota_mb=1,
            )

            async def _fake_download(url, outdir, max_mb=0):
                fresh = Path(outdir) / "new.mp4"
                fresh.write_bytes(b"y" * 1024)
                return links_mod.DownloadOutcome(path=str(fresh))

            engine._links.download_detailed = _fake_download
            await engine._download_and_send(
                make_record(content=MEDIA_URL)
            )

            self.assertFalse(old.exists(), "超出配额时应删掉最旧的下载")
            self.assertTrue((Path(tmp) / "new.mp4").is_file(), "最新的文件应保留")
            messages = [line["message"] for line in engine.get_logs(0)]
            self.assertTrue(any("已清理 1 个旧文件" in m for m in messages), messages)

    async def test_download_keeps_files_when_quota_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = Path(tmp) / "old.mp4"
            old.write_bytes(b"x" * (2 * 1024 * 1024))
            engine = self._engine(
                link_download_enabled=True,
                link_download_dir=tmp,
                link_download_quota_mb=0,
            )

            async def _fake_download(url, outdir, max_mb=0):
                fresh = Path(outdir) / "new.mp4"
                fresh.write_bytes(b"y")
                return links_mod.DownloadOutcome(path=str(fresh))

            engine._links.download_detailed = _fake_download
            await engine._download_and_send(
                make_record(content=MEDIA_URL)
            )
            self.assertTrue(old.exists(), "配额为 0 表示不限制，不应删除任何文件")


class DownloadRetryEngineTests(AsyncEngineTestCase):
    """引擎：下载失败自动重试，用尽次数后往聊天里发提示。"""

    def setUp(self):
        super().setUp()
        self.adapter = FakeAdapter()

    def _engine(self, **cfg_kwargs):
        cfg = BotConfig(
            enabled=True,
            link_download_enabled=True,
            **cfg_kwargs,
        )
        return BotEngine(self.adapter, cfg, llm_factory=lambda c: FakeLLM(c))

    async def _run(self, engine, outcomes, url=MEDIA_URL):
        """按顺序返回 outcomes（用完后重复最后一项），返回实际尝试次数。"""
        calls = []

        async def _fake(url_, outdir, max_mb=0):
            calls.append(url_)
            return outcomes[min(len(calls) - 1, len(outcomes) - 1)]

        engine._links.download_detailed = _fake
        with tempfile.TemporaryDirectory() as tmp:
            engine._config.link_download_dir = tmp
            await engine._download_and_send(make_record(content=url))
        return calls

    async def test_retries_until_success(self):
        engine = self._engine()
        with mock.patch.object(engine_mod, "_RETRY_DELAYS", (0.0, 0.0, 0.0, 0.0)):
            calls = await self._run(
                engine,
                [
                    links_mod.DownloadOutcome(error="Unable to extract initial state"),
                    links_mod.DownloadOutcome(path="C:/tmp/v.mp4"),
                ],
            )
        self.assertEqual(len(calls), 2, "第一次失败后应再试一次")
        self.assertEqual(self.adapter.files, [("测试群", "C:/tmp/v.mp4")])
        self.assertEqual(self.adapter.sent, [], "重试成功不该发失败提示")

    async def test_gives_up_after_three_attempts_and_notifies(self):
        engine = self._engine()
        with mock.patch.object(engine_mod, "_RETRY_DELAYS", (0.0, 0.0, 0.0, 0.0)):
            calls = await self._run(
                engine,
                [links_mod.DownloadOutcome(error="Unable to extract initial state")],
            )
        self.assertEqual(len(calls), 3, "默认最多尝试 3 次")
        self.assertEqual(self.adapter.files, [])
        self.assertEqual(len(self.adapter.sent), 1, "最终失败要发一条提示")
        text = self.adapter.sent[0][1]
        self.assertIn("下载失败", text)
        self.assertIn("重试 2 次", text)
        self.assertIn("initial state", text, "提示里要带失败原因，方便排查")

    async def test_permanent_failure_is_not_retried(self):
        engine = self._engine()
        calls = await self._run(
            engine,
            [
                links_mod.DownloadOutcome(
                    error="文件超过体积上限（100 MB），已跳过", retryable=False
                )
            ],
        )
        self.assertEqual(len(calls), 1, "确定性失败不该白重试")
        self.assertIn("体积上限", self.adapter.sent[0][1])

    async def test_attempts_config_is_respected(self):
        engine = self._engine(link_download_attempts=1)
        with mock.patch.object(engine_mod, "_RETRY_DELAYS", (0.0,)):
            calls = await self._run(
                engine, [links_mod.DownloadOutcome(error="网络不通")]
            )
        self.assertEqual(len(calls), 1)
        self.assertIn("下载失败", self.adapter.sent[0][1])
        self.assertNotIn("重试", self.adapter.sent[0][1])

    async def test_failure_notice_can_be_disabled(self):
        engine = self._engine(link_download_fail_notice=False)
        with mock.patch.object(engine_mod, "_RETRY_DELAYS", (0.0, 0.0, 0.0, 0.0)):
            calls = await self._run(
                engine, [links_mod.DownloadOutcome(error="网络不通")]
            )
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.adapter.sent, [], "关掉开关后只写日志")


class VoiceTranscriptFallbackTests(unittest.IsolatedAsyncioTestCase):
    """媒体库缺语音时的回退：不等落库重试，用鼠标点微信「语音转文字」取内容。

    覆盖四条路径：快路径成功→行为不变；提取为空→触发回退；回退成功→payload
    含转写文本；回退失败→优雅退化回卡片占位符。UI 层用 mock 的 uia/gui 验证。
    """

    VOICE_XML = (
        '<msg><voicemsg endflag="1" voiceformat="4" voicelength="10270" '
        'length="17238" aeskey="k" voiceurl="u"/></msg>'
    )
    TRANSCRIPT = "就先来一个年终总结报告的PPT模板。"

    @staticmethod
    def _module():
        import importlib.util

        root = Path(__file__).resolve().parents[1]
        module_file = root / "packaging" / "wechat_bridge.py"
        spec = importlib.util.spec_from_file_location(
            "packaged_wechat_bridge_voice", module_file
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _voice_msg(self, local_id=705):
        return SimpleNamespace(
            type="voice",
            content=self.VOICE_XML,
            local_id=local_id,
            sender="六竹",
            create_time=time.time(),
        )

    def _bridge(self, module, *, voice_path="", transcript=""):
        bridge = module.WeChatBridge(target_groups=[], on_message=None)
        bridge._backend = "wechatauto"
        bridge._wx = SimpleNamespace(_gui=None)
        bridge._extract_voice_file = lambda msg, chat_id: voice_path
        calls = []

        def _fake_ui(room_name, expect_seconds=None):
            calls.append((room_name, expect_seconds))
            return transcript

        bridge._voice_transcript_via_ui = _fake_ui
        return bridge, calls

    async def _dispatch(self, bridge, msg, room_name="六竹"):
        captured = []

        async def on_msg(m):
            captured.append(m)

        bridge.on_message = on_msg
        bridge._loop = asyncio.get_running_loop()
        bridge._handle_message("iaiuiuw", msg, room_name=room_name)
        for _ in range(25):
            await asyncio.sleep(0.02)
            if captured:
                break
        return captured

    async def test_fast_path_success_keeps_behavior(self):
        module = self._module()
        bridge, calls = self._bridge(module, voice_path=r"C:\temp\v.silk")
        captured = await self._dispatch(bridge, self._voice_msg())
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].voice_path, r"C:\temp\v.silk")
        self.assertEqual(captured[0].content, "[卡片消息]")
        self.assertEqual(calls, [], "快路径成功时不应触发回退")

    async def test_empty_extraction_triggers_fallback_with_transcript(self):
        module = self._module()
        bridge, calls = self._bridge(module, transcript=self.TRANSCRIPT)
        captured = await self._dispatch(bridge, self._voice_msg())
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].voice_path, "")
        self.assertEqual(captured[0].content, f"[语音转文字] {self.TRANSCRIPT}")
        self.assertEqual(
            calls, [("六竹", 10)], "应把会话名与语音时长传给回退"
        )

    async def test_fallback_failure_degrades_gracefully(self):
        module = self._module()
        bridge, calls = self._bridge(module, transcript="")
        captured = await self._dispatch(bridge, self._voice_msg())
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].voice_path, "")
        self.assertEqual(captured[0].content, "[卡片消息]")

    def test_voice_length_seconds_parsing(self):
        module = self._module()
        bridge = module.WeChatBridge(target_groups=[], on_message=None)
        self.assertEqual(bridge._voice_length_seconds(self.VOICE_XML), 10)
        self.assertEqual(
            bridge._voice_length_seconds(
                '<msg><voicemsg voicelength="3971"/></msg>'
            ),
            4,
        )
        self.assertIsNone(bridge._voice_length_seconds("<msg>text</msg>"))
        self.assertIsNone(bridge._voice_length_seconds(None))

    def test_transcript_suffix_and_duration_parsing(self):
        module = self._module()
        cls = module.WeChatBridge
        self.assertEqual(
            cls._voice_transcript_suffix(f'语音4"秒{self.TRANSCRIPT}'),
            self.TRANSCRIPT,
        )
        self.assertEqual(
            cls._voice_transcript_suffix("语音4″秒就先来一个。"), "就先来一个。"
        )
        self.assertEqual(cls._voice_transcript_suffix('语音4"秒未播放'), "")
        self.assertEqual(cls._voice_transcript_suffix("语音12″秒"), "")
        self.assertEqual(cls._voice_transcript_suffix(""), "")
        self.assertEqual(cls._voice_name_seconds("语音4″秒xx"), 4)
        self.assertIsNone(cls._voice_name_seconds("文本消息"))

    # ---------------------------------------------------------------- UI 层

    @staticmethod
    def _fake_ui_objects(initial_name='语音4"秒未播放'):
        class _Rect:
            def __init__(self, left, top, right, bottom):
                self.left, self.top, self.right, self.bottom = (
                    left,
                    top,
                    right,
                    bottom,
                )

        class _Ctrl:
            ClassName = "mmui::ChatVoiceItemView"
            IsOffscreen = False

            def __init__(self, name, rect):
                self.Name = name
                self.BoundingRectangle = rect

        class _Menu:
            BoundingRectangle = _Rect(345, 161, 497, 193)

        class _List:
            def __init__(self, items, bounds):
                self._items, self._bounds = items, bounds

            def GetChildren(self):
                return list(self._items)

            BoundingRectangle = property(lambda self: self._bounds)

        class _UIA:
            def __init__(self):
                self.voice = _Ctrl(initial_name, _Rect(275, 128, 791, 184))
                self.list = _List([self.voice], _Rect(275, 95, 791, 405))
                self.actions = []

            def _message_list(self):
                return self.list

            def current_chat(self):
                return "六竹"

            def open_chat(self, who):
                self.actions.append(("open", who))
                return True

            def _set_cursor(self, x, y):
                self.actions.append(("cursor", x, y))

            def _right_click(self):
                self.actions.append(("right",))

            def _left_click(self):
                self.actions.append(("left",))

            def _mouse_wheel(self, delta):
                self.actions.append(("wheel", delta))

            def _uia_find_menu_item(self, name_sub):
                return _Menu()

            def _uia_click_menu_item(self, ctrl):
                self.actions.append(("menu",))
                return True

        uia = _UIA()
        gui = SimpleNamespace(_get_uia=lambda: uia)
        return uia, gui

    def _ui_bridge(self, module, uia, gui):
        bridge = module.WeChatBridge(target_groups=[], on_message=None)
        bridge._backend = "wechatauto"
        bridge._wx = SimpleNamespace(_gui=gui)
        bridge.VOICE_UI_POLL_INTERVAL = 0.02
        bridge.VOICE_UI_SCROLL_SETTLE = 0.0
        bridge.VOICE_UI_RESULT_TIMEOUT = 0.5
        return bridge

    @staticmethod
    def _fake_wechatauto_lock():
        """假的 wechatauto.utils.lock 模块表。

        真包在 import 时会用 TextIOWrapper 重包 sys.stdout（wechatauto/logger.py），
        pytest 捕获下包装器被回收时会连带关掉捕获文件；单测用替身避开。
        """
        import types as _types

        class _ProcLock:
            def acquire(self, timeout=None):
                return True

            def release(self):
                pass

        class _Acquire:
            def __enter__(self):
                return None

            def __exit__(self, *exc):
                return False

        class _LockManager:
            process_lock = _ProcLock()
            acquire = staticmethod(lambda: _Acquire())

        lock_mod = _types.ModuleType("wechatauto.utils.lock")
        lock_mod.LockManager = _LockManager
        return {
            "wechatauto": _types.ModuleType("wechatauto"),
            "wechatauto.utils": _types.ModuleType("wechatauto.utils"),
            "wechatauto.utils.lock": lock_mod,
        }

    def test_ui_fallback_reads_transcript_from_uia_name(self):
        module = self._module()
        uia, gui = self._fake_ui_objects()
        bridge = self._ui_bridge(module, uia, gui)

        def _click(ctrl):
            # 模拟微信转写完成、结果回写气泡 Name
            uia.actions.append(("menu",))
            uia.voice.Name = f'语音4"秒{self.TRANSCRIPT}'
            return True

        uia._uia_click_menu_item = _click
        with mock.patch.object(
            module, "_ensure_wechat_foreground", lambda gui, timeout=1.5: True
        ), mock.patch.dict(sys.modules, self._fake_wechatauto_lock()):
            out = bridge._voice_transcript_via_ui("六竹", 4)
        self.assertEqual(out, self.TRANSCRIPT)
        self.assertIn(("right",), uia.actions)
        self.assertIn(("menu",), uia.actions)

    def test_ui_fallback_reuses_existing_transcript_without_click(self):
        module = self._module()
        uia, gui = self._fake_ui_objects(f'语音4"秒{self.TRANSCRIPT}')
        bridge = self._ui_bridge(module, uia, gui)
        with mock.patch.object(
            module, "_ensure_wechat_foreground", lambda gui, timeout=1.5: True
        ), mock.patch.dict(sys.modules, self._fake_wechatauto_lock()):
            out = bridge._voice_transcript_via_ui("六竹", 4)
        self.assertEqual(out, self.TRANSCRIPT)
        self.assertNotIn(("right",), uia.actions)

    def test_ui_fallback_degrades_to_ocr_when_uia_has_no_text(self):
        module = self._module()
        uia, gui = self._fake_ui_objects()
        bridge = self._ui_bridge(module, uia, gui)
        bridge._ocr_voice_transcript = lambda rect: "回微信只是用淋浴就好了"
        with mock.patch.object(
            module, "_ensure_wechat_foreground", lambda gui, timeout=1.5: True
        ), mock.patch.dict(sys.modules, self._fake_wechatauto_lock()):
            out = bridge._voice_transcript_via_ui("六竹", 4)
        self.assertEqual(out, "回微信只是用淋浴就好了")

    def test_ui_fallback_returns_empty_when_no_voice_bubble(self):
        module = self._module()
        uia, gui = self._fake_ui_objects()
        uia.list = type(uia.list)([], uia.list._bounds)
        bridge = self._ui_bridge(module, uia, gui)
        with mock.patch.object(
            module, "_ensure_wechat_foreground", lambda gui, timeout=1.5: True
        ), mock.patch.dict(sys.modules, self._fake_wechatauto_lock()):
            self.assertEqual(bridge._voice_transcript_via_ui("六竹", 4), "")

    def test_fallback_skipped_on_other_backends(self):
        module = self._module()
        bridge = module.WeChatBridge(target_groups=[], on_message=None)
        bridge._backend = "wxauto4"
        bridge._wx = None
        self.assertEqual(bridge._voice_transcript_via_ui("六竹", 4), "")


if __name__ == "__main__":
    unittest.main()
if __name__ == "__main__":
    unittest.main()
