import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from lingyu.bot.config import BotConfig
from lingyu.bot.dsh_agent import DshAgentClient
from lingyu.bot.engine import BotEngine


class DshAgentTests(unittest.IsolatedAsyncioTestCase):
    def test_provider_defaults_to_codex(self):
        cfg = BotConfig()
        self.assertEqual(cfg.agent_provider, "codex")
        self.assertEqual(cfg.dsh_profile, "headless")
        self.assertEqual(cfg.dsh_command, "dsh")

    def test_provider_and_dsh_settings_are_normalized(self):
        cfg = BotConfig.from_dict({
            "agent_provider": "DSH",
            "dsh_command": "  DSH  ",
            "dsh_profile": " HeadLess ",
            "dsh_session_file": "  C:/tmp/dsh.json  ",
        })
        self.assertEqual(cfg.agent_provider, "dsh")
        self.assertEqual(cfg.dsh_command, "DSH")
        self.assertEqual(cfg.dsh_profile, "headless")
        self.assertEqual(cfg.dsh_session_file, "C:/tmp/dsh.json")

    def test_parse_json_stream_uses_final_text_and_session_id(self):
        output = "\n".join([
            '{"type":"session","sessionId":"session-1","cwd":"C:/work"}',
            '{"type":"status","phase":"turn_end","reason":"completed"}',
            '{"type":"final","sessionId":"session-1","reason":null,"text":"OK"}',
        ])
        session_id, text, errors = DshAgentClient.parse_json_lines(output)
        self.assertEqual(session_id, "session-1")
        self.assertEqual(text, "OK")
        self.assertEqual(errors, [])

    def test_parse_json_stream_reports_error_in_final_reason(self):
        output = (
            '{"type":"final","sessionId":"session-1","reason":{"kind":"error",'
            '"error":{"message":"MISSING_CREDENTIAL"}},"text":""}'
        )
        _session_id, text, errors = DshAgentClient.parse_json_lines(output)
        self.assertEqual(text, "")
        self.assertEqual(errors, ["MISSING_CREDENTIAL"])

    def test_parse_json_stream_reports_error_events(self):
        output = '{"type":"error","message":"session \\"session-1\\" does not exist"}'
        session_id, text, errors = DshAgentClient.parse_json_lines(output)
        self.assertEqual(session_id, "")
        self.assertEqual(text, "")
        self.assertTrue(errors)

    async def test_chat_uses_headless_run_and_saves_session(self):
        with self._tmp() as tmp:
            config = BotConfig(
                agent_enabled=True,
                agent_workspace=tmp,
                agent_session_file=str(self._session_path(tmp)),
            )
            client = DshAgentClient(config, session_key="wxid_a")
            with patch.object(client, "_run", AsyncMock(return_value=("session-9", "hello"))):
                reply = await client.chat([{"role": "user", "content": "hi"}])
            self.assertEqual(reply, "hello")
            self.assertEqual(client._load_session_id(), "session-9")

    def test_engine_selects_dsh_client(self):
        config = BotConfig(agent_provider="dsh")
        engine = BotEngine.__new__(BotEngine)
        engine._config = config
        client = engine._make_agent_client("chat-1")
        self.assertIsInstance(client, DshAgentClient)

    @staticmethod
    def _session_path(tmp):
        return Path(tmp) / "sessions.json"

    @staticmethod
    def _tmp():
        import tempfile
        return tempfile.TemporaryDirectory()


if __name__ == "__main__":
    unittest.main()
