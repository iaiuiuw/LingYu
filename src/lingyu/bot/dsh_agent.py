"""DSH headless client for LingYu WeChat conversations.

LingYu owns the conversation trigger and event metadata. DSH owns one
rollout per ``dsh --profile headless --json`` process. The persisted DSH
session id is reused for the same WeChat conversation.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

from .agent import CodexAgentClient
from .config import BotConfig, default_config_path
from .llm import LLMError

_STREAM_LIMIT = 64 * 1024 * 1024
_DSH_PROCESSES: set[asyncio.subprocess.Process] = set()
_DSH_ACTIVE_SESSIONS: set[str] = set()


class DshAgentClient:
    """One DSH headless session per WeChat conversation."""

    def __init__(self, config: BotConfig, *, session_key: str = ""):
        self._config = config
        self._session_key = session_key or "default"

    def has_session(self) -> bool:
        return bool(self._load_session_id())

    def has_active_turn(self) -> bool:
        session_id = self._load_session_id()
        return bool(session_id and session_id in _DSH_ACTIVE_SESSIONS)

    def _session_path(self) -> Path:
        configured = self._config.dsh_session_file
        if configured:
            return Path(configured).expanduser()
        return default_config_path().with_name("dsh-sessions.json")

    def _load_session_id(self) -> str:
        try:
            data = json.loads(self._session_path().read_text(encoding="utf-8"))
            value = data.get(self._session_key, "")
            if isinstance(value, dict):
                return str(value.get("session_id", "") or value.get("thread_id", ""))
            return str(value or "")
        except (OSError, ValueError, TypeError):
            return ""

    def _save_session_id(self, session_id: str) -> None:
        if not session_id:
            return
        path = self._session_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            except (OSError, ValueError):
                data = {}
            data[self._session_key] = session_id
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            self._debug(f"cannot save dsh session id: {exc}")

    def _clear_session_id(self) -> None:
        path = self._session_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            data.pop(self._session_key, None)
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except (OSError, ValueError, TypeError):
            pass

    def _debug(self, message: str) -> None:
        try:
            path = self._session_path().with_name("dsh-agent-debug.log")
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
        except OSError:
            pass

    def _base_command(self) -> list[str]:
        configured = str(self._config.dsh_command or "dsh").strip() or "dsh"
        resolved = shutil.which(configured) or configured
        if os.name == "nt":
            suffix = Path(resolved).suffix.lower()
            if suffix == ".ps1":
                powershell = shutil.which("pwsh") or "powershell.exe"
                return [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", resolved]
            if suffix in {".cmd", ".bat"}:
                return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", resolved]
        return [resolved]

    def _command(self, *, session_id: str = "") -> list[str]:
        command = self._base_command()
        command.extend([
            "--profile", str(self._config.dsh_profile or "headless").strip() or "headless",
            "--json",
            "--permission-mode", str(self._config.agent_sandbox_mode or "workspace-write"),
            "--approval-policy", "never",
        ])
        if session_id:
            command.extend(["--session-id", session_id])
        for item in self._config.allow_send_dirs or []:
            path = Path(str(item)).expanduser()
            if path.is_absolute():
                command.extend(["--add-dir", str(path)])
        command.append("-")
        return command

    @staticmethod
    def parse_json_lines(output: str) -> tuple[str, str, list[str]]:
        """Return (session_id, final_text, errors) from DSH --json output."""
        session_id = ""
        final_text = ""
        errors: list[str] = []
        for raw in str(output or "").splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "session":
                session_id = str(event.get("sessionId") or "")
            elif event.get("type") == "final":
                session_id = str(event.get("sessionId") or session_id)
                final_text = str(event.get("text") or "")
                reason = event.get("reason")
                if isinstance(reason, dict) and reason.get("kind") == "error":
                    error = reason.get("error") if isinstance(reason.get("error"), dict) else {}
                    message = str(error.get("message") or reason.get("message") or "")
                    if message and message not in errors:
                        errors.append(message)
            elif event.get("type") == "error":
                message = str(event.get("message") or "DSH run failed")
                if message not in errors:
                    errors.append(message)
        return session_id, final_text, errors

    async def _run(self, prompt: str, session_id: str = "") -> tuple[str, str]:
        workspace = Path(self._config.agent_workspace).expanduser()
        command = self._command(session_id=session_id)
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=str(workspace),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=_STREAM_LIMIT,
        )
        _DSH_PROCESSES.add(process)
        if session_id:
            _DSH_ACTIVE_SESSIONS.add(session_id)
        try:
            assert process.stdin is not None
            process.stdin.write(prompt.encode("utf-8"))
            await process.stdin.drain()
            process.stdin.close()
            try:
                stdout_b, stderr_b = await asyncio.wait_for(
                    process.communicate(),
                    timeout=max(10.0, float(self._config.agent_timeout_seconds)),
                )
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
                raise LLMError("dsh_timeout", "DSH 运行超时。")
            stdout = stdout_b.decode("utf-8", errors="replace")
            stderr = stderr_b.decode("utf-8", errors="replace")
            new_session, final_text, errors = self.parse_json_lines(stdout)
            if new_session:
                self._save_session_id(new_session)
            if process.returncode != 0 or errors:
                detail = errors[-1] if errors else (stderr.strip() or f"exit={process.returncode}")
                self._debug(f"dsh failed session={session_id or '-'}: {detail[:1000]}")
                raise LLMError("dsh_failed", f"DSH 运行失败：{detail[:300]}")
            if not final_text:
                raise LLMError("dsh_empty", "DSH 没有返回最终文本。")
            return new_session or session_id, final_text
        finally:
            _DSH_PROCESSES.discard(process)
            if session_id:
                _DSH_ACTIVE_SESSIONS.discard(session_id)

    async def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> str:
        workspace = Path(self._config.agent_workspace).expanduser()
        if not workspace.is_dir():
            raise LLMError("agent_workspace_missing", f"Agent 工作区不存在：{workspace}")
        prompt, image_path = CodexAgentClient._prompt(self._config, kwargs, messages)
        if image_path:
            prompt += f"\n[img:{image_path}]"
        session_id = self._load_session_id()
        try:
            if not session_id:
                _session, reply = await self._run(prompt)
            else:
                try:
                    _session, reply = await self._run(prompt, session_id)
                except LLMError as exc:
                    message = str(exc).lower()
                    if "does not exist" not in message and "session not found" not in message:
                        raise
                    self._debug(f"dsh session missing; starting a new session: {exc}")
                    self._clear_session_id()
                    _session, reply = await self._run(prompt)
            self._save_session_id(_session)
            return reply
        except LLMError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._debug(f"dsh unexpected error: {exc}")
            raise LLMError("dsh_failed", f"DSH 会话失败：{exc}") from exc

    async def free_activity(self, chat_name: str, *, is_group: bool = False) -> bool:
        workspace = Path(self._config.agent_workspace).expanduser()
        if not self._config.agent_enabled or not self._config.agent_self_reply:
            return False
        if not workspace.is_dir() or not self._load_session_id():
            return False
        if self.has_active_turn():
            return False
        prompt = CodexAgentClient._free_activity_prompt(
            self._config, chat_name, is_group
        )
        try:
            await self._run(prompt, self._load_session_id())
            return True
        except LLMError as exc:
            self._debug(f"dsh free activity failed: {exc}")
            return False

    async def steer_record(self, record: Any) -> bool:
        """DSH headless is one task per process and cannot be steered."""
        return False


async def close_dsh_processes() -> None:
    """Terminate any headless processes still owned by LingYu."""
    processes = list(_DSH_PROCESSES)
    for process in processes:
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
    if processes:
        await asyncio.gather(*(process.wait() for process in processes), return_exceptions=True)
    _DSH_PROCESSES.clear()
    _DSH_ACTIVE_SESSIONS.clear()
