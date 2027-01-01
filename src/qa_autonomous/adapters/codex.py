"""Opt-in Codex CLI JSONL adapter. The CLI owns its login outside AgentQit."""

from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from qa_autonomous.sdk.completion import Completion, Prompt, ProviderPin
from qa_autonomous.sdk.messages import Usage, digest, rejected

# Preserve the host's routing and TLS verification without inheriting application
# credentials, model API keys, alternate API endpoints, or the caller's full environment.
_CLI_ENV = (
    "HOME",
    "CODEX_HOME",
    "PATH",
    "LANG",
    "TMPDIR",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "https_proxy",
    "http_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "CODEX_PROXY_CERT",
)


def _failure(lines: list[bytes]) -> str:
    # Never put raw provider diagnostics in an exception or the journal.
    for raw in lines:
        try:
            event = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict) or event.get("type") not in {"error", "turn.failed"}:
            continue
        detail = event.get("error") or event
        message = str(detail.get("message", "") if isinstance(detail, dict) else detail).lower()
        if "model is not supported when using codex with a chatgpt account" in message:
            return "MODEL_UNSUPPORTED"
        if any(
            text in message
            for text in (
                "access token could not be refreshed",
                "please sign in again",
                "401 unauthorized",
                "please log in again",
            )
        ):
            return "MODEL_LOGIN_REQUIRED"
    return "MODEL_UNAVAILABLE"


def _parse(lines: list[bytes], prompt: Prompt) -> Completion:
    answer = usage = None
    for raw in lines:
        event = json.loads(raw)
        kind = event.get("type")
        if (
            kind
            not in {
                "thread.started",
                "turn.started",
                "item.started",
                "item.updated",
                "item.completed",
                "turn.completed",
            }
            or usage is not None
        ):
            raise rejected(_failure(lines))
        if kind in {"item.started", "item.completed", "item.updated"}:
            item = event["item"]
            if item["type"] not in {"agent_message", "reasoning"}:
                raise rejected("UNEXPECTED_MODEL_TOOL")
            if kind == "item.completed" and item["type"] == "agent_message":
                answer = item["text"]
        if kind == "turn.completed":
            counts = event["usage"]
            usage = Usage(
                input_tokens=counts["input_tokens"], output_tokens=counts["output_tokens"], meter_complete=True
            )
    if not usage or not answer:
        raise rejected("INCOMPLETE_COMPLETION")
    return Completion(prompt=digest(prompt), answer=answer, usage=usage)


class Codex:
    """Use a host-installed CLI with an existing login, in an empty working directory."""

    def __init__(self, executable: Path, *, model: str, version: str):
        if not executable.is_absolute() or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}", model):
            raise rejected("INVALID_PROVIDER")
        self.executable = executable
        self.pin = ProviderPin(provider="codex", version=version, model=model)

    async def _invoke(self, directory: str, args: list[str], data: bytes) -> list[bytes]:
        env = {key: os.environ[key] for key in _CLI_ENV if key in os.environ}
        login_status = args == ["login", "status"]
        proc = await asyncio.create_subprocess_exec(
            str(self.executable),
            *args,
            cwd=directory,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT if login_status else asyncio.subprocess.DEVNULL,
            limit=131072,
        )
        try:
            proc.stdin.write(data)
            await proc.stdin.drain()
            proc.stdin.close()
            lines = []
            total = 0
            async for line in proc.stdout:
                total += len(line)
                if total > 524288:
                    raise rejected("REPLY_TOO_LARGE")
                lines.append(line)
            code = await proc.wait()
            if login_status:
                if code or not any(line.strip() == b"Logged in using ChatGPT" for line in lines):
                    raise rejected("MODEL_LOGIN_REQUIRED")
                return []
            if code:
                raise rejected(_failure(lines))
            return lines
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()

    async def complete(self, prompt: Prompt) -> Completion:
        with TemporaryDirectory() as work:
            actual = b"".join(await self._invoke(work, ["--version"], b"")).decode().strip()
            if actual != self.pin.version:
                raise rejected("PROVIDER_CHANGED")
            await self._invoke(work, ["login", "status"], b"")
            schema = Path(work) / "response.json"
            schema.write_text(prompt.output_schema, encoding="utf-8")
            args = [
                "exec",
                "--ignore-user-config",
                "--ephemeral",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "--disable",
                "shell_tool",
                "--disable",
                "unified_exec",
                "--disable",
                "plugins",
                "--disable",
                "multi_agent",
                "-c",
                'web_search="disabled"',
                "-c",
                'forced_login_method="chatgpt"',
                "--model",
                self.pin.model,
                "--json",
                "--output-schema",
                str(schema),
                "-",
            ]
            lines = await self._invoke(work, args, (prompt.instructions + "\n" + prompt.data).encode())
            return _parse(lines, prompt)

    async def aclose(self) -> None:
        """Each invocation owns its process."""
