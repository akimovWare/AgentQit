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
            raise rejected("MODEL_UNAVAILABLE")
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
        env = {k: os.environ[k] for k in ("HOME", "CODEX_HOME", "PATH", "LANG", "TMPDIR") if k in os.environ}
        proc = await asyncio.create_subprocess_exec(
            str(self.executable),
            *args,
            cwd=directory,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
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
            if await proc.wait():
                raise rejected("MODEL_UNAVAILABLE")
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
