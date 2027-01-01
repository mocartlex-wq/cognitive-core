"""Private stdio Codex App Server process for a managed Core task."""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
from pathlib import Path

MODEL = "gpt-6.2-sol"
EFFORT = "xhigh"
TOOL = "cognitive_read_record"
DISABLED = ("apps", "plugins", "hooks", "memories", "shell_tool")


class ClientStopped(RuntimeError):
    """The owned App Server process stopped before a reply arrived."""


class CodexSession:
    def __init__(self, binary: Path, cwd: Path, disabled_servers: tuple[str, ...] = (),
                 tool_url: str | None = None, tool_token: str | None = None):
        args = [str(binary), "app-server"]
        for feature in DISABLED:
            args.extend(("--disable", feature))
        for setting in ('web_search="disabled"', 'approval_policy="never"', 'sandbox_mode="read-only"',
                        'model_provider="openai"', "project_doc_max_bytes=0", "analytics.enabled=false"):
            args.extend(("-c", setting))
        for name in disabled_servers:
            if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
                raise ValueError("An inherited MCP server name cannot be safely disabled")
            args.extend(("-c", f"mcp_servers.{name}.enabled=false"))
        env = {key: value for key, value in os.environ.items()
               if key.upper() not in {"DATABASE_URL", "REDIS_URL", "AGENT_API_KEYS"}
               and not key.upper().startswith("COGCORE_")
               and not key.upper().endswith(("_TOKEN", "_API_KEY", "_PASSWORD"))}
        if tool_url is not None:
            args.extend(("-c", f"mcp_servers.core_managed.url={json.dumps(tool_url)}",
                         "-c", 'mcp_servers.core_managed.env_http_headers={"X-Managed-Core"="MANAGED_CORE_LANE"}',
                         "-c", f'mcp_servers.core_managed.enabled_tools=["{TOOL}"]',
                         "-c", f'mcp_servers.core_managed.tools.{TOOL}.approval_mode="writes"',
                         "-c", "mcp_servers.core_managed.required=true"))
            env["MANAGED_CORE_LANE"] = tool_token
        self.proc = subprocess.Popen(args, cwd=cwd, env=env, encoding="utf-8", bufsize=1,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.messages: queue.Queue = queue.Queue()
        self.pending: dict = {}
        self.events: list[dict] = []
        self.counter = 0
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def __enter__(self):
        try:
            self.request("initialize", {"clientInfo": {"name": "core_managed_codex", "version": "1"}})
            self.send({"method": "initialized"})
            return self
        except BaseException:
            self.close()
            raise

    def __exit__(self, *_):
        self.close()

    def _read(self):
        try:
            for line in self.proc.stdout:
                try:
                    self.messages.put(json.loads(line))
                except ValueError:
                    continue
        finally:
            self.messages.put(None)

    def send(self, body: dict):
        try:
            self.proc.stdin.write(json.dumps(body) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise ClientStopped("Managed Codex transport closed") from exc

    def receive(self, deadline: float):
        try:
            message = self.messages.get(timeout=max(0.01, deadline - time.monotonic()))
        except queue.Empty as exc:
            raise TimeoutError("Managed Codex reply exceeded its deadline") from exc
        if message is None:
            raise ClientStopped("Managed Codex child stopped")
        if "method" not in message and "id" in message:
            self.pending[message["id"]] = message
        elif "method" in message and "id" in message:
            # There is no interactive approval path for commands or other tools.
            self.send({"id": message["id"], "error": {"code": -32603, "message": "Action outside managed scope"}})
        else:
            self.events.append(message)
        return message

    def request(self, method: str, params: dict, timeout: float = 25) -> dict:
        self.counter += 1
        identifier = self.counter
        self.send({"id": identifier, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while identifier not in self.pending:
            self.receive(deadline)
        response = self.pending.pop(identifier)
        if "result" not in response:
            error = response.get("error", {})
            raise RuntimeError(f"Managed Codex rejected {method} ({error.get('code')}): {str(error.get('message', ''))[:220]}")
        return response["result"]

    def verify_config(self, enabled: set[str]):
        cfg = self.request("config/read", {"includeLayers": False})["config"]
        active = {name for name, value in cfg["mcp_servers"].items() if value.get("enabled", True)}
        if (active != enabled or cfg.get("sandbox_mode") != "read-only" or cfg.get("approval_policy") != "never"
                or any(cfg["features"].get(feature) is not False for feature in DISABLED)):
            raise RuntimeError("Managed Codex effective scope differs from the configuration")
        identity = self.request("account/read", {"refreshToken": False})
        if (identity.get("account") or {}).get("type") != "chatgpt":
            raise RuntimeError("Expected the existing ChatGPT subscription")

    def verify_tool(self, thread_id: str):
        result = self.request("mcpServerStatus/list", {"serverName": "core_managed", "threadId": thread_id,
                                                      "detail": "toolsAndAuthOnly"})["data"]
        if len(result) != 1 or set(result[0]["tools"]) != {TOOL}:
            raise RuntimeError("Managed Codex does not have the one enrolled read tool")
        if result[0]["tools"][TOOL].get("annotations", {}).get("readOnlyHint") is not True:
            raise RuntimeError("Managed Codex tool is missing its verified read-only declaration")

    def turn(self, thread_id: str, prompt: str, *, parent: str | None = None) -> str:
        params = {"threadId": thread_id, "effort": EFFORT, "input": [{"type": "text", "text": prompt}],
                  "outputSchema": {"type": "object", "properties": {"result": {"type": "string"}},
                                   "required": ["result"], "additionalProperties": False}}
        if parent is not None:
            params["parentTurnId"] = parent
        result = self.request("turn/start", params)
        return result["turn"]["id"]

    def wait_turn(self, turn_id: str, timeout: float = 120, check=lambda: None) -> tuple[dict, str, dict | None]:
        deadline = time.monotonic() + timeout
        reviewed = 0
        output = ""
        usage = None
        while True:
            while reviewed < len(self.events):
                message = self.events[reviewed]
                reviewed += 1
                params = message.get("params", {})
                if message.get("method") == "thread/tokenUsage/updated":
                    usage = params.get("tokenUsage", {}).get("total")
                if params.get("turnId") == turn_id and message.get("method") == "item/completed":
                    item = params["item"]
                    if item.get("type") == "agentMessage":
                        output = item["text"]
                if message.get("method") == "turn/completed" and params["turn"]["id"] == turn_id:
                    return params["turn"], output, usage
            check()
            if time.monotonic() >= deadline:
                raise TimeoutError("Managed Codex turn exceeded its deadline")
            try:
                self.receive(min(deadline, time.monotonic() + 1))
            except TimeoutError:
                continue

    def close(self):
        if self.proc.poll() is None:
            self.proc.stdin.close()
            try:
                self.proc.wait(timeout=6)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=6)
        self.reader.join(timeout=3)
