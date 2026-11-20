"""Loopback Streamable HTTP MCP server backed by a live Quicksand sandbox."""

from __future__ import annotations

import asyncio
import json
import math
import posixpath
import shlex
import sys
import textwrap
from typing import Any
from urllib.parse import urlparse, urlsplit

from quicksand import Sandbox

from .config import SandboxSettings

MCP_HOST = "127.0.0.1"
MCP_PORT = 18081
_MAX_REQUEST_BYTES = 1024 * 1024
_PROTOCOL_VERSIONS = {"2025-03-26", "2025-06-18", "2025-11-25"}
_SERVER_INFO = {"name": "opencode-quicksand-sandbox", "version": "1.0.0"}

_TOOLS = [
    {
        "name": "execute_sudo",
        "title": "Execute command as root",
        "description": "Run a Bash command as root in the provided sandbox working directory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Bash command to run."},
                "working_directory": {
                    "type": "string",
                    "description": "Existing absolute working directory inside the sandbox.",
                },
                "timeout": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": "Command timeout in seconds. Defaults to 120.",
                },
            },
            "required": ["command", "working_directory"],
            "additionalProperties": False,
        },
        "annotations": {"destructiveHint": True, "openWorldHint": True},
    },
    {
        "name": "get_env",
        "title": "Get sandbox environment",
        "description": "Return Linux, image, resource, workspace, and display information for the sandbox.",
        "inputSchema": {"type": "object", "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
]

_GET_ENV_SCRIPT = textwrap.dedent(
    """
    import json
    import os
    import platform
    from pathlib import Path

    release = {}
    try:
        for line in Path("/etc/os-release").read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                key, value = line.split("=", 1)
                release[key.lower()] = value.strip().strip('"')
    except OSError:
        pass

    memory_bytes = None
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                memory_bytes = int(line.split()[1]) * 1024
                break
    except (OSError, ValueError, IndexError):
        pass

    print(json.dumps({
        "linux_version": platform.release(),
        "kernel_version": platform.version(),
        "architecture": platform.machine(),
        "distribution": {
            "name": release.get("name"),
            "pretty_name": release.get("pretty_name"),
            "id": release.get("id"),
            "version": release.get("version_id"),
        },
        "hostname": platform.node(),
        "cpu_count": os.cpu_count(),
        "memory_bytes": memory_bytes,
        "display": os.environ.get("DISPLAY"),
        "wayland_display": os.environ.get("WAYLAND_DISPLAY"),
        "desktop_session": os.environ.get("XDG_CURRENT_DESKTOP"),
        "workspace": "/data" if Path("/data").is_dir() else None,
    }))
    """
).strip()


class SandboxMcpServer:
    def __init__(self, sandbox: Sandbox, settings: SandboxSettings):
        self.sandbox = sandbox
        self.settings = settings
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_connection, MCP_HOST, MCP_PORT)

    async def close(self) -> None:
        if self._server is None:
            return
        self._server.close()
        await self._server.wait_closed()
        self._server = None

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        try:
            method, target, headers, body = await self._read_request(reader)
            status, response_headers, response_body = await self._handle_request(
                method, target, headers, body
            )
        except (ValueError, asyncio.IncompleteReadError) as error:
            status = 400
            response_headers = {"Content-Type": "application/json"}
            response_body = _encode_json(_error(None, -32600, str(error)))
        except Exception as error:  # Keep malformed clients from stopping the sandbox.
            print(f"Sandbox MCP request failed: {error}", file=sys.stderr)
            status = 500
            response_headers = {"Content-Type": "application/json"}
            response_body = _encode_json(_error(None, -32603, "Internal error"))

        response_headers["Content-Length"] = str(len(response_body))
        response_headers["Connection"] = "close"
        reason = {
            200: "OK",
            202: "Accepted",
            400: "Bad Request",
            403: "Forbidden",
            404: "Not Found",
            405: "Method Not Allowed",
            413: "Content Too Large",
            500: "Internal Server Error",
        }[status]
        head = [f"HTTP/1.1 {status} {reason}", *(f"{key}: {value}" for key, value in response_headers.items())]
        writer.write(("\r\n".join(head) + "\r\n\r\n").encode() + response_body)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def _read_request(
        self,
        reader: asyncio.StreamReader,
    ) -> tuple[str, str, dict[str, str], bytes]:
        request_line = (await reader.readline()).decode("ascii").strip()
        parts = request_line.split()
        if len(parts) != 3 or parts[2] not in {"HTTP/1.0", "HTTP/1.1"}:
            raise ValueError("invalid HTTP request line")
        method, target, _version = parts

        headers: dict[str, str] = {}
        while True:
            line = await reader.readline()
            if line in {b"\r\n", b"\n"}:
                break
            decoded = line.decode("iso-8859-1")
            if ":" not in decoded:
                raise ValueError("invalid HTTP header")
            key, value = decoded.split(":", 1)
            headers[key.strip().lower()] = value.strip()

        try:
            length = int(headers.get("content-length", "0"))
        except ValueError as error:
            raise ValueError("invalid Content-Length") from error
        if length < 0 or length > _MAX_REQUEST_BYTES:
            raise ValueError("request body is too large")
        body = await reader.readexactly(length) if length else b""
        return method, target, headers, body

    async def _handle_request(
        self,
        method: str,
        target: str,
        headers: dict[str, str],
        body: bytes,
    ) -> tuple[int, dict[str, str], bytes]:
        path = urlsplit(target).path
        if path == "/healthz" and method == "GET":
            return 200, {"Content-Type": "application/json"}, _encode_json(
                {"status": "ok", "server": _SERVER_INFO["name"]}
            )
        if path != "/mcp":
            return 404, {}, b""
        if not _origin_allowed(headers.get("origin")):
            return 403, {"Content-Type": "application/json"}, _encode_json(
                _error(None, -32000, "Forbidden Origin")
            )
        if method == "GET":
            return 405, {"Allow": "POST"}, b""
        if method != "POST":
            return 405, {"Allow": "GET, POST"}, b""

        protocol = headers.get("mcp-protocol-version")
        if protocol is not None and protocol not in _PROTOCOL_VERSIONS:
            return 400, {"Content-Type": "application/json"}, _encode_json(
                _error(None, -32600, "Unsupported MCP-Protocol-Version")
            )
        try:
            message = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return 400, {"Content-Type": "application/json"}, _encode_json(
                _error(None, -32700, "Parse error")
            )

        response = await self._dispatch(message)
        if response is None:
            return 202, {}, b""
        return 200, {"Content-Type": "application/json"}, _encode_json(response)

    async def _dispatch(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, -32600, "Invalid Request")
        if "id" not in message:
            return None

        request_id = message["id"]
        method = message.get("method")
        params = message.get("params", {})
        if not isinstance(params, dict):
            return _error(request_id, -32602, "params must be an object")

        if method == "initialize":
            requested = params.get("protocolVersion")
            protocol = requested if requested in _PROTOCOL_VERSIONS else "2025-11-25"
            result = {
                "protocolVersion": protocol,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": _SERVER_INFO,
                "instructions": (
                    "Use execute_sudo only when root access is required; "
                    "use get_env for sandbox details."
                ),
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": _TOOLS}
        elif method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict):
                return _error(request_id, -32602, "tool arguments must be an object")
            if name == "execute_sudo":
                result = await self._execute_sudo(arguments)
            elif name == "get_env":
                result = await self._get_env(arguments)
            else:
                return _error(request_id, -32602, f"Unknown tool: {name}")
        else:
            return _error(request_id, -32601, f"Method not found: {method}")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    async def _execute_sudo(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if set(arguments) - {"command", "working_directory", "timeout"}:
            return _tool_error("execute_sudo received unsupported arguments")
        command = arguments.get("command")
        working_directory = arguments.get("working_directory")
        timeout = arguments.get("timeout", 120)
        if not isinstance(command, str) or not command.strip():
            return _tool_error("command must be a non-empty string")
        if not isinstance(working_directory, str) or not working_directory.startswith("/"):
            return _tool_error("working_directory must be an absolute sandbox path")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            return _tool_error("timeout must be a positive number of seconds")
        directory = posixpath.normpath(working_directory)
        stdout_parts: list[str] = []
        stderr_parts: list[str] = []

        try:
            completed = await self.sandbox.execute(
                command,
                cwd=directory,
                shell="/bin/bash",
                user="root",
                timeout=timeout,
                on_stdout=stdout_parts.append,
                on_stderr=stderr_parts.append,
            )
        except TimeoutError:
            result = {
                "command": command,
                "working_directory": directory,
                "timeout": timeout,
                "timed_out": True,
                "exit_code": -1,
                "stdout": "".join(stdout_parts),
                "stderr": "".join(stderr_parts),
                "error": f"command timed out after {timeout} seconds",
            }
            return _tool_result(result, is_error=True)
        except Exception as error:
            return _tool_error(str(error))

        agent_error = completed.stderr if completed.exit_code == -1 else ""
        timed_out = completed.exit_code == -1 and (
            "timeout" in agent_error.lower() or "timed out" in agent_error.lower()
        )
        stdout = "".join(stdout_parts) if stdout_parts else completed.stdout
        stderr = "".join(stderr_parts)
        if not stderr_parts and not agent_error:
            stderr = completed.stderr
        result = {
            "command": command,
            "working_directory": directory,
            "timeout": timeout,
            "timed_out": timed_out,
            "exit_code": completed.exit_code,
            "stdout": stdout,
            "stderr": stderr,
        }
        if agent_error:
            result["error"] = agent_error
        return _tool_result(result, is_error=completed.exit_code != 0)

    async def _get_env(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if arguments:
            return _tool_error("get_env does not accept arguments")
        try:
            completed = await self.sandbox.execute(
                f"python3 -c {shlex.quote(_GET_ENV_SCRIPT)}",
                cwd="/",
                user="root",
                timeout=30,
            )
            if completed.exit_code != 0:
                return _tool_error(completed.stderr or "could not inspect sandbox environment")
            environment = json.loads(completed.stdout)
        except (Exception, json.JSONDecodeError) as error:
            return _tool_error(str(error))

        environment["flavor"] = self.settings.base_image
        environment["display_enabled"] = self.settings.enable_display
        environment["sandbox"] = {
            "image": self.settings.base_image,
            "image_tag": self.settings.image_tag,
            "cpus": self.settings.cpus,
            "memory": self.settings.memory,
            "disk_size": self.settings.disk_size,
            "display_enabled": self.settings.enable_display,
            "vnc_enabled": self.sandbox.vnc_port is not None,
            "execution": {
                "user": self.settings.execution_user,
                "groups": self.settings.execution_groups,
            },
        }
        return _tool_result(environment)


async def start_mcp_server(sandbox: Sandbox, settings: SandboxSettings) -> SandboxMcpServer:
    server = SandboxMcpServer(sandbox, settings)
    await server.start()
    return server


def _origin_allowed(origin: str | None) -> bool:
    if origin is None:
        return True
    try:
        parsed = urlparse(origin)
        return parsed.scheme in {"http", "https"} and parsed.hostname in {
            "127.0.0.1",
            "localhost",
            "::1",
        }
    except ValueError:
        return False


def _encode_json(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode()


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _tool_result(value: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(value, indent=2, sort_keys=True)}],
        "structuredContent": value,
        "isError": is_error,
    }


def _tool_error(message: str) -> dict[str, Any]:
    return _tool_result({"error": message}, is_error=True)
