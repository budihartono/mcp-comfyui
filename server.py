#!/usr/bin/env python3
"""
MCP Server for ComfyUI.

Bridges Claude Desktop to local and remote ComfyUI instances, including Comfy Cloud.
Config via COMFYUI_SERVERS env var (JSON dict) or .env file.

Server config format (per entry):
  String shorthand (local, no auth):
    "default": "http://localhost:8000"

  Dict (full options):
    "cloud": {
      "url": "https://cloud.comfy.org",
      "api_key": "your-key",
      "mode": "cloud"       # "local" (default) or "cloud"
    }
"""

import json
import os
from typing import Any, Dict, Optional

import httpx
from dotenv import load_dotenv
try:
    from mcp.server.fastmcp import FastMCP
except Exception:
    try:
        from mcp.fastmcp import FastMCP
    except Exception:
        raise ImportError(
            "Could not import FastMCP. Ensure the 'mcp' package is installed or available in PYTHONPATH"
        )
from pydantic import BaseModel, ConfigDict, Field

load_dotenv()

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def _normalize_server_entry(value: Any) -> Dict[str, Any]:
    """Normalize a server config entry to {url, api_key, mode}."""
    if isinstance(value, str):
        return {"url": value, "api_key": None, "mode": "local"}
    if isinstance(value, dict):
        return {
            "url": value.get("url", ""),
            "api_key": value.get("api_key") or None,
            "mode": value.get("mode", "local"),
        }
    raise ValueError(f"Invalid server config entry: {value!r}")


def _load_servers() -> Dict[str, Dict[str, Any]]:
    raw = os.environ.get("COMFYUI_SERVERS", "")
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return {k: _normalize_server_entry(v) for k, v in parsed.items()}
        except json.JSONDecodeError:
            pass
    return {"default": {"url": "http://localhost:8000", "api_key": None, "mode": "local"}}


SERVERS: Dict[str, Dict[str, Any]] = _load_servers()

# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

mcp = FastMCP("comfyui_mcp")

# ---------------------------------------------------------------------------
# Shared utilities
# ---------------------------------------------------------------------------

def _resolve_server(server: str) -> Dict[str, Any]:
    """Resolve server name to config dict. Raises ValueError if unknown."""
    if server not in SERVERS:
        known = ", ".join(SERVERS.keys())
        raise ValueError(f"Unknown server '{server}'. Known servers: {known}")
    return SERVERS[server]


def _headers(api_key: Optional[str]) -> Dict[str, str]:
    """Build request headers, including auth if api_key provided."""
    h: Dict[str, str] = {}
    if api_key:
        h["X-API-Key"] = api_key
    return h


def _handle_error(e: Exception) -> str:
    """Map common exceptions to actionable error strings."""
    if isinstance(e, ValueError):
        return f"Error: {e}"
    if isinstance(e, httpx.ConnectError):
        return "Error: Cannot connect to ComfyUI. Check the server is running and COMFYUI_SERVERS is correct."
    if isinstance(e, httpx.TimeoutException):
        return "Error: Request timed out. ComfyUI may be busy or unreachable."
    if isinstance(e, httpx.HTTPStatusError):
        code = e.response.status_code
        if code == 402:
            return "Error: Insufficient Comfy Cloud credits (HTTP 402)."
        if code == 429:
            return "Error: Comfy Cloud subscription inactive (HTTP 429)."
        return f"Error: ComfyUI returned HTTP {code}: {e.response.text[:200]}"
    return f"Error: {type(e).__name__}: {e}"


async def _get(base_url: str, path: str, api_key: Optional[str] = None, timeout: float = 30.0) -> Any:
    """Async GET helper, returns parsed JSON."""
    async with httpx.AsyncClient() as client:
        resp = await client.get(f"{base_url}{path}", headers=_headers(api_key), timeout=timeout)
        resp.raise_for_status()
        return resp.json()


async def _post(base_url: str, path: str, payload: Any, api_key: Optional[str] = None, timeout: float = 30.0) -> Any:
    """Async POST helper, returns parsed JSON."""
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"{base_url}{path}", json=payload, headers=_headers(api_key), timeout=timeout
        )
        resp.raise_for_status()
        return resp.json()

# ---------------------------------------------------------------------------
# Input models
# ---------------------------------------------------------------------------

class ServerInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, validate_assignment=True, extra="forbid")
    server: str = Field(default="default", description="Server name from COMFYUI_SERVERS config (e.g. 'default', 'cloud')")


class ListModelsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, validate_assignment=True, extra="forbid")
    server: str = Field(default="default", description="Server name from COMFYUI_SERVERS config")
    filter: str = Field(
        default="checkpoints",
        description=(
            "Model type to list. Common values: 'checkpoints', 'loras', "
            "'diffusion_models', 'unet', 'vae', 'clip', 'controlnet'. "
            "Use empty string for all types."
        ),
    )


class QueuePromptInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, validate_assignment=True, extra="forbid")
    server: str = Field(default="default", description="Server name from COMFYUI_SERVERS config")
    workflow: Dict[str, Any] = Field(
        ...,
        description="Complete ComfyUI workflow JSON object (API format, node-based). Must be valid and ready to execute.",
    )


class PollStatusInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, validate_assignment=True, extra="forbid")
    server: str = Field(default="default", description="Server name from COMFYUI_SERVERS config")
    prompt_id: str = Field(..., description="Prompt ID returned by comfyui_queue_prompt", min_length=1)


class GetOutputsInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, validate_assignment=True, extra="forbid")
    server: str = Field(default="default", description="Server name from COMFYUI_SERVERS config")
    prompt_id: str = Field(..., description="Prompt ID returned by comfyui_queue_prompt", min_length=1)

# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@mcp.tool(
    name="comfyui_health",
    annotations={
        "title": "Check ComfyUI Server Health",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def comfyui_health(params: ServerInput) -> str:
    """Check whether a ComfyUI server is reachable and responsive.

    Local mode: GET /system_stats (5 s timeout).
    Cloud mode: GET /api/queue (5 s timeout, requires X-API-Key).

    Args:
        params (ServerInput):
            - server (str): Server name from COMFYUI_SERVERS (default: 'default')

    Returns:
        str: JSON with keys:
            - status: 'ok' or 'error'
            - server: server name
            - mode: 'local' or 'cloud'
            - url: resolved base URL
            - response_time_ms: round-trip ms (on success)
            - error: error description (on failure)

    Examples:
        - "Is ComfyUI running?" -> server='default'
        - "Check cloud server" -> server='cloud'
    """
    import time

    try:
        cfg = _resolve_server(params.server)
        base_url = cfg["url"]
        api_key = cfg["api_key"]
        mode = cfg["mode"]

        probe_path = "/api/queue" if mode == "cloud" else "/system_stats"

        start = time.monotonic()
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{base_url}{probe_path}", headers=_headers(api_key), timeout=5.0
            )
            resp.raise_for_status()
        elapsed_ms = round((time.monotonic() - start) * 1000)

        return json.dumps({
            "status": "ok",
            "server": params.server,
            "mode": mode,
            "url": base_url,
            "response_time_ms": elapsed_ms,
        }, indent=2)

    except Exception as e:
        cfg = SERVERS.get(params.server, {})
        return json.dumps({
            "status": "error",
            "server": params.server,
            "mode": cfg.get("mode", "unknown"),
            "url": cfg.get("url", "unknown"),
            "error": _handle_error(e),
        }, indent=2)


@mcp.tool(
    name="comfyui_list_models",
    annotations={
        "title": "List Available ComfyUI Models",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def comfyui_list_models(params: ListModelsInput) -> str:
    """List models available on a ComfyUI server, optionally filtered by type.

    Tries GET /api/models/<type> first; falls back to /api/object_info.

    Args:
        params (ListModelsInput):
            - server (str): Server name from COMFYUI_SERVERS (default: 'default')
            - filter (str): Model type category, e.g. 'checkpoints', 'loras',
              'diffusion_models', 'unet', 'vae', 'clip', 'controlnet'.
              Empty string returns all types.

    Returns:
        str: JSON with keys:
            - server: server name
            - filter: filter applied
            - count: number of models found
            - models: list of model name strings

        Error response: "Error: <description>"

    Examples:
        - "What checkpoints are available?" -> filter='checkpoints'
        - "List all LoRAs" -> filter='loras'
        - "Show all models" -> filter=''
    """
    try:
        cfg = _resolve_server(params.server)
        base_url = cfg["url"]
        api_key = cfg["api_key"]

        model_type = params.filter.strip()
        models: list = []

        if model_type:
            try:
                data = await _get(base_url, f"/api/models/{model_type}", api_key=api_key)
                if isinstance(data, list):
                    models = data
                elif isinstance(data, dict):
                    models = data.get("models", data.get("files", []))
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 404:
                    models = await _list_models_via_object_info(base_url, model_type, api_key)
                else:
                    raise
        else:
            models = await _list_models_via_object_info(base_url, "", api_key)

        return json.dumps({
            "server": params.server,
            "filter": params.filter,
            "count": len(models),
            "models": models,
        }, indent=2)

    except Exception as e:
        return _handle_error(e)


async def _list_models_via_object_info(base_url: str, model_type: str, api_key: Optional[str]) -> list:
    """Extract model lists from /api/object_info (fallback method)."""
    data = await _get(base_url, "/api/object_info", api_key=api_key)
    collected: list = []
    type_lower = model_type.lower()

    for node_name, node_def in data.items():
        if not isinstance(node_def, dict):
            continue
        inputs = node_def.get("input", {})
        for input_category in ("required", "optional"):
            for field_name, field_def in inputs.get(input_category, {}).items():
                if not isinstance(field_def, list) or not field_def:
                    continue
                values = field_def[0]
                if not isinstance(values, list):
                    continue
                field_lower = field_name.lower()
                if not type_lower or type_lower in field_lower or field_lower in type_lower:
                    for v in values:
                        if isinstance(v, str) and v not in collected:
                            collected.append(v)
    return collected


@mcp.tool(
    name="comfyui_queue_prompt",
    annotations={
        "title": "Queue a ComfyUI Workflow",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
async def comfyui_queue_prompt(params: QueuePromptInput) -> str:
    """Queue a workflow for execution on ComfyUI. Returns immediately with a prompt ID.

    Does NOT wait for completion. Use comfyui_poll_status to track progress
    and comfyui_get_outputs to retrieve results.

    Both local and cloud modes POST to /api/prompt.

    Args:
        params (QueuePromptInput):
            - server (str): Server name from COMFYUI_SERVERS (default: 'default')
            - workflow (dict): Complete ComfyUI API-format workflow JSON.

    Returns:
        str: JSON with keys:
            - prompt_id: unique ID for this queued prompt
            - number: queue position (local only; null on cloud)
            - server: server name

        Error response: "Error: <description>"
    """
    try:
        cfg = _resolve_server(params.server)
        base_url = cfg["url"]
        api_key = cfg["api_key"]

        payload = {"prompt": params.workflow}
        data = await _post(base_url, "/api/prompt", payload, api_key=api_key)

        return json.dumps({
            "prompt_id": data.get("prompt_id"),
            "number": data.get("number"),
            "server": params.server,
        }, indent=2)

    except Exception as e:
        return _handle_error(e)


@mcp.tool(
    name="comfyui_poll_status",
    annotations={
        "title": "Poll ComfyUI Prompt Status",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def comfyui_poll_status(params: PollStatusInput) -> str:
    """Poll the execution status of a queued ComfyUI prompt.

    Local mode: checks /history/<prompt_id> then /queue.
    Cloud mode: checks /api/job/<prompt_id>/status.

    Call repeatedly until status is 'completed' or 'error'.

    Args:
        params (PollStatusInput):
            - server (str): Server name from COMFYUI_SERVERS (default: 'default')
            - prompt_id (str): Prompt ID from comfyui_queue_prompt

    Returns:
        str: JSON with keys:
            - prompt_id: the queried prompt ID
            - server: server name
            - status: 'queued' | 'running' | 'completed' | 'error' | 'cancelled'
            - outputs: dict of node outputs (local mode, status='completed')
            - error: error details (status='error')

        Error response: "Error: <description>"
    """
    try:
        cfg = _resolve_server(params.server)
        base_url = cfg["url"]
        api_key = cfg["api_key"]
        mode = cfg["mode"]

        if mode == "cloud":
            return await _poll_status_cloud(base_url, api_key, params.server, params.prompt_id)
        else:
            return await _poll_status_local(base_url, api_key, params.server, params.prompt_id)

    except Exception as e:
        return _handle_error(e)


async def _poll_status_cloud(
    base_url: str, api_key: Optional[str], server: str, prompt_id: str
) -> str:
    """Poll status via Comfy Cloud /api/job/<prompt_id>/status."""
    data = await _get(base_url, f"/api/job/{prompt_id}/status", api_key=api_key)
    raw_status = data.get("status", "")

    # Map cloud status values to our canonical set
    status_map = {
        "pending": "queued",
        "in_progress": "running",
        "completed": "completed",
        "failed": "error",
        "cancelled": "cancelled",
    }
    status = status_map.get(raw_status, raw_status)

    result: Dict[str, Any] = {
        "prompt_id": prompt_id,
        "server": server,
        "status": status,
    }
    if raw_status == "failed":
        result["error"] = data.get("error") or "Job failed on Comfy Cloud."
    return json.dumps(result, indent=2)


async def _poll_status_local(
    base_url: str, api_key: Optional[str], server: str, prompt_id: str
) -> str:
    """Poll status via local ComfyUI /history + /queue."""
    # Check history first (completed prompts appear here)
    try:
        history = await _get(base_url, f"/history/{prompt_id}", api_key=api_key)
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 404:
            history = {}
        else:
            raise

    if prompt_id in history:
        entry = history[prompt_id]
        status_info = entry.get("status", {})
        if status_info.get("completed", False):
            return json.dumps({
                "prompt_id": prompt_id,
                "server": server,
                "status": "completed",
                "outputs": entry.get("outputs", {}),
            }, indent=2)
        else:
            messages = status_info.get("messages", [])
            return json.dumps({
                "prompt_id": prompt_id,
                "server": server,
                "status": "error",
                "error": messages,
            }, indent=2)

    # Not in history — check the queue
    queue_data = await _get(base_url, "/queue", api_key=api_key)
    running = queue_data.get("queue_running", [])
    pending = queue_data.get("queue_pending", [])

    for item in running:
        if isinstance(item, list) and len(item) > 1 and item[1] == prompt_id:
            return json.dumps({"prompt_id": prompt_id, "server": server, "status": "running"}, indent=2)

    for item in pending:
        if isinstance(item, list) and len(item) > 1 and item[1] == prompt_id:
            return json.dumps({"prompt_id": prompt_id, "server": server, "status": "queued"}, indent=2)

    # Not found anywhere — likely completed and evicted from history cache
    return json.dumps({
        "prompt_id": prompt_id,
        "server": server,
        "status": "completed",
        "note": "Prompt not found in queue or recent history. May have completed and been evicted.",
    }, indent=2)


@mcp.tool(
    name="comfyui_get_outputs",
    annotations={
        "title": "Get ComfyUI Prompt Output Paths",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    },
)
async def comfyui_get_outputs(params: GetOutputsInput) -> str:
    """Retrieve output file info for a completed ComfyUI prompt.

    Local mode: reads /history/<prompt_id>, builds absolute filesystem paths.
    Cloud mode: reads /history/<prompt_id>, builds /api/view download URLs.

    Args:
        params (GetOutputsInput):
            - server (str): Server name from COMFYUI_SERVERS (default: 'default')
            - prompt_id (str): Prompt ID from comfyui_queue_prompt

    Returns:
        str: JSON with keys:
            - prompt_id: the queried prompt ID
            - server: server name
            - output_count: total number of output files
            - outputs: list of dicts, each with:
                - node_id: ComfyUI node that produced this output
                - type: 'image' | 'video' | 'audio' | 'file'
                - filename: file name
                - subfolder: subfolder within ComfyUI output dir
                - absolute_path: full local path (local mode only)
                - view_url: /api/view download URL (cloud mode; follows 302 to signed URL)

        Error response: "Error: <description>"
    """
    try:
        cfg = _resolve_server(params.server)
        base_url = cfg["url"]
        api_key = cfg["api_key"]
        mode = cfg["mode"]

        # Fetch history (both modes)
        try:
            history = await _get(base_url, f"/history/{params.prompt_id}", api_key=api_key)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return json.dumps({
                    "prompt_id": params.prompt_id,
                    "server": params.server,
                    "error": "Prompt not found in history. It may still be queued or running.",
                }, indent=2)
            raise

        if params.prompt_id not in history:
            return json.dumps({
                "prompt_id": params.prompt_id,
                "server": params.server,
                "error": "Prompt not in history. Use comfyui_poll_status to check if complete.",
            }, indent=2)

        # Resolve output directory (local mode only)
        output_dir = ""
        if mode == "local":
            try:
                stats = await _get(base_url, "/system_stats", api_key=api_key, timeout=5.0)
                system = stats.get("system", {})
                output_dir = system.get("output_directory", "")
                if not output_dir:
                    argv = system.get("argv", [])
                    for i, arg in enumerate(argv):
                        if arg == "--output-directory" and i + 1 < len(argv):
                            output_dir = argv[i + 1]
                            break
            except Exception:
                pass

        entry = history[params.prompt_id]
        node_outputs = entry.get("outputs", {})
        collected = []

        for node_id, node_data in node_outputs.items():
            if not isinstance(node_data, dict):
                continue
            for output_type in ("images", "videos", "audio", "files"):
                items = node_data.get(output_type, [])
                if not isinstance(items, list):
                    continue
                singular = output_type.rstrip("s")  # images→image, videos→video
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    filename = item.get("filename", "")
                    subfolder = item.get("subfolder", "")
                    file_type = item.get("type", "output")

                    entry_out: Dict[str, Any] = {
                        "node_id": node_id,
                        "type": singular,
                        "filename": filename,
                        "subfolder": subfolder,
                    }

                    if mode == "cloud":
                        # Build /api/view URL; caller follows 302 redirect to signed URL
                        params_str = f"filename={filename}&subfolder={subfolder}&type={file_type}"
                        entry_out["view_url"] = f"{base_url}/api/view?{params_str}"
                    else:
                        abs_path = ""
                        if output_dir and filename:
                            parts = [output_dir]
                            if subfolder:
                                parts.append(subfolder)
                            parts.append(filename)
                            abs_path = os.path.join(*parts)
                        entry_out["absolute_path"] = abs_path

                    collected.append(entry_out)

        return json.dumps({
            "prompt_id": params.prompt_id,
            "server": params.server,
            "output_count": len(collected),
            "outputs": collected,
        }, indent=2)

    except Exception as e:
        return _handle_error(e)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run()
