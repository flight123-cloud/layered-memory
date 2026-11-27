"""Model access for dreaming. Stdlib only; any OpenAI-compatible endpoint works
(DeepSeek, OpenAI, Ollama, vLLM, OpenRouter...), plus native Anthropic and the
`claude` CLI for Claude Code users without an API key."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from typing import Any, Callable


class LLMError(RuntimeError):
    pass


class LLM:
    def complete(self, system: str, user: str, *, max_tokens: int = 4000) -> str:  # pragma: no cover
        raise NotImplementedError


class OpenAICompatLLM(LLM):
    def __init__(self, model: str, base_url: str = "https://api.openai.com/v1", api_key: str = "", timeout: int = 300):
        self.model, self.base_url, self.api_key, self.timeout = model, base_url.rstrip("/"), api_key, timeout

    def complete(self, system: str, user: str, *, max_tokens: int = 4000) -> str:
        body = {"model": self.model, "max_tokens": max_tokens, "temperature": 0.2,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        data = _post(f"{self.base_url}/chat/completions", body,
                     {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}, self.timeout)
        try:
            return data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError) as exc:
            raise LLMError(f"unexpected response: {str(data)[:300]}") from exc


class AnthropicLLM(LLM):
    def __init__(self, model: str, api_key: str, base_url: str = "https://api.anthropic.com", timeout: int = 300):
        self.model, self.api_key, self.base_url, self.timeout = model, api_key, base_url.rstrip("/"), timeout

    def complete(self, system: str, user: str, *, max_tokens: int = 4000) -> str:
        body = {"model": self.model, "max_tokens": max_tokens, "system": system,
                "messages": [{"role": "user", "content": user}]}
        data = _post(f"{self.base_url}/v1/messages", body,
                     {"x-api-key": self.api_key, "anthropic-version": "2023-06-01"}, self.timeout)
        return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


class ClaudeCLILLM(LLM):
    """Runs headless `claude -p`; uses whatever auth Claude Code already has.

    Dream prompts contain raw transcripts (tool output, fetched pages), so the model must not be
    able to act on them: no built-in tools, no MCP servers, no skills or slash commands, no saved
    session, and an empty temporary working directory so no project files or CLAUDE.md are loaded."""

    LOCKDOWN = ["--tools", "", "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"]
    # For older CLIs without the flags above: deny the tools that can act on the machine or network.
    LEGACY_LOCKDOWN = ["--strict-mcp-config", "--disallowedTools",
                       "Bash", "Edit", "Write", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch", "Task"]

    def __init__(self, model: str = "", timeout: int = 600):
        self.model, self.timeout = model, timeout

    def complete(self, system: str, user: str, *, max_tokens: int = 4000) -> str:
        exe = shutil.which("claude")
        if not exe:
            raise LLMError("claude CLI not found on PATH")
        base = [exe, "-p", "--output-format", "text", "--append-system-prompt", system]
        if self.model:
            base += ["--model", self.model]
        env = {**os.environ, "LMEM_DISABLE_HOOKS": "1"}  # don't let the dream session archive itself
        with tempfile.TemporaryDirectory(prefix="lmem-dream-") as cwd:
            r = self._run(base + self.LOCKDOWN, user, env, cwd)
            if r.returncode != 0 and "unknown option" in (r.stderr or "").lower():
                r = self._run(base + self.LEGACY_LOCKDOWN, user, env, cwd)
        if r.returncode != 0:
            raise LLMError(f"claude -p failed: {r.stderr[:500]}")
        return r.stdout

    def _run(self, cmd: list[str], user: str, env: dict, cwd: str) -> subprocess.CompletedProcess:
        return subprocess.run(cmd, input=user, capture_output=True, text=True, timeout=self.timeout, env=env, cwd=cwd)


class FunctionLLM(LLM):
    """Wraps a callable(system, user) -> str. Used by tests and for embedding in hosts that
    already hold a model client (e.g. a framework's own LLM)."""

    def __init__(self, fn: Callable[[str, str], str]):
        self.fn = fn

    def complete(self, system: str, user: str, *, max_tokens: int = 4000) -> str:
        return self.fn(system, user)


def _post(url: str, body: dict, headers: dict, timeout: int) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raise LLMError(f"HTTP {exc.code}: {exc.read().decode(errors='replace')[:500]}") from exc
    except urllib.error.URLError as exc:
        raise LLMError(f"cannot reach {url}: {exc.reason}") from exc


def from_config(cfg: dict | None = None) -> LLM:
    """Resolve from config dict (``llm`` block) then environment.

    LMEM_LLM = openai | anthropic | claude-cli   (default: auto-detect)
    LMEM_LLM_MODEL, LMEM_LLM_BASE_URL, LMEM_LLM_API_KEY
    """
    c = dict((cfg or {}).get("llm") or {})
    provider = c.get("provider") or os.environ.get("LMEM_LLM", "")
    model = c.get("model") or os.environ.get("LMEM_LLM_MODEL", "")
    base_url = c.get("base_url") or os.environ.get("LMEM_LLM_BASE_URL", "")
    key = c.get("api_key") or os.environ.get("LMEM_LLM_API_KEY", "")
    if c.get("api_key_env"):
        key = os.environ.get(c["api_key_env"], key)

    if not provider:
        if os.environ.get("ANTHROPIC_API_KEY"):
            provider = "anthropic"
        elif os.environ.get("DEEPSEEK_API_KEY"):
            provider, base_url = "openai", base_url or "https://api.deepseek.com"
            model, key = model or "deepseek-chat", key or os.environ["DEEPSEEK_API_KEY"]
        elif os.environ.get("OPENAI_API_KEY"):
            provider = "openai"
        elif shutil.which("claude"):
            provider = "claude-cli"
        else:
            raise LLMError("no model configured for dreaming: set LMEM_LLM / LMEM_LLM_MODEL / LMEM_LLM_API_KEY "
                           "or an ANTHROPIC_API_KEY / OPENAI_API_KEY / DEEPSEEK_API_KEY")
    if provider == "anthropic":
        return AnthropicLLM(model or "claude-sonnet-5-5", key or os.environ.get("ANTHROPIC_API_KEY", ""),
                            base_url or "https://api.anthropic.com")
    if provider == "openai":
        return OpenAICompatLLM(model or "gpt-5-mini", base_url or "https://api.openai.com/v1",
                               key or os.environ.get("OPENAI_API_KEY", ""))
    if provider == "claude-cli":
        return ClaudeCLILLM(model)
    raise LLMError(f"unknown LLM provider {provider!r}")


def complete_json(llm: LLM, system: str, user: str, *, max_tokens: int = 4000) -> Any:
    """Ask for JSON; tolerate code fences and prose; one repair retry."""
    text = llm.complete(system, user, max_tokens=max_tokens)
    try:
        return extract_json(text)
    except ValueError:
        text = llm.complete(system, user + "\n\nYour previous reply was not valid JSON. Reply with ONLY the JSON.",
                            max_tokens=max_tokens)
        return extract_json(text)


def extract_json(text: str) -> Any:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if starts:
        start = min(starts)
        end = max(text.rfind("}"), text.rfind("]"))
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            pass
    raise ValueError(f"no JSON in model output: {text[:200]}")
