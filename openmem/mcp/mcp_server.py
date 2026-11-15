"""OpenMem MCP server — a thin MCP (Streamable HTTP) facade over the MemOS REST API.

Mirrors the layout of MemOS's own `examples/mem_mcp/simple_fastmcp_serve.py`
(MCP server -> HTTP calls -> Server API), packaged as a tiny long-running
service so both OpenWebUI (native MCP support, Streamable HTTP only) and
OpenCode (remote MCP) can share one memory store.

Tools exposed:
  - add_memory      store a memory for the shared user
  - search_memories semantic/keyword search over stored memories
  - list_memories   dump the user's memories for browsing/verification
"""

import argparse
import json
import os

import requests
from fastmcp import FastMCP

MEMOS_API_BASE_URL = os.getenv("MEMOS_API_BASE_URL", "http://memos:8000/product").rstrip("/")
DEFAULT_USER_ID = os.getenv("OPENMEM_USER", "sean")
DEFAULT_CUBE_ID = os.getenv("OPENMEM_CUBE_ID", "").strip()
HTTP_TIMEOUT = float(os.getenv("MEMOS_HTTP_TIMEOUT", "60"))

mcp = FastMCP("openmem")


def _cube_ids(cube_id: str) -> list[str] | None:
    cube = (cube_id or "").strip() or DEFAULT_CUBE_ID
    return [cube] if cube else None


def _post(path: str, payload: dict) -> dict:
    resp = requests.post(
        f"{MEMOS_API_BASE_URL}{path}",
        json=payload,
        timeout=HTTP_TIMEOUT,
        headers={"Content-Type": "application/json"},
    )
    resp.raise_for_status()
    return resp.json()


def _flatten_memories(node, out: list[dict]) -> None:
    """Walk the MemOS search response tree and collect memory objects.

    The response shape varies across MemOS versions ({"text_mem": [{"memories":
    [...]}]}, or {"memory_detail_list": [...]}), so we recurse over anything
    dict/list-shaped and keep dicts that look like memory records.
    """
    if isinstance(node, dict):
        if any(k in node for k in ("memory", "content", "text")) and any(
            k in node for k in ("id", "memory_id", "key", "metadata")
        ):
            out.append(node)
            return
        for value in node.values():
            _flatten_memories(value, out)
    elif isinstance(node, list):
        for item in node:
            _flatten_memories(item, out)


def _render_memories(memories: list[dict]) -> str:
    lines = []
    for mem in memories:
        text = mem.get("memory") or mem.get("content") or mem.get("text") or ""
        meta = mem.get("metadata") or {}
        key = meta.get("key") or mem.get("key")
        tags = meta.get("tags") or []
        relativity = meta.get("relativity") or mem.get("relativity")
        parts = [str(text).strip()]
        details = []
        if key:
            details.append(f"key: {key}")
        if tags:
            details.append(f"tags: {', '.join(map(str, tags))}")
        if isinstance(relativity, (int, float)):
            details.append(f"score: {float(relativity):.2f}")
        if details:
            parts.append("(" + "; ".join(details) + ")")
        lines.append("- " + " ".join(p for p in parts if p))
    return "\n".join(lines) if lines else "No memories found."


@mcp.tool
def add_memory(
    memory_content: str,
    user_id: str = "",
    cube_id: str = "",
) -> str:
    """Store a new long-term memory, fact, preference or event about the user
    or their work. MemOS runs an LLM extraction step, so send the raw
    information/conversation and it will be distilled into structured memories.

    Args:
        memory_content: The information to remember (a fact, preference,
            conversation excerpt, session summary, etc.).
        user_id: Optional MemOS user id; defaults to the shared stack user.
        cube_id: Optional memory-cube id; defaults to the user's default cube.
    """
    user_id = user_id.strip() or DEFAULT_USER_ID
    payload: dict = {
        "user_id": user_id,
        "messages": [{"role": "user", "content": memory_content}],
        "async_mode": "sync",
    }
    cube_ids = _cube_ids(cube_id)
    if cube_ids:
        payload["writable_cube_ids"] = cube_ids
    try:
        resp = _post("/add", payload)
        return f"OK: {resp.get('message', resp)}"
    except requests.RequestException as e:
        body = e.response.text[:500] if e.response is not None else ""
        return f"Error adding memory: {e} {body}"


@mcp.tool
def search_memories(
    query: str,
    user_id: str = "",
    cube_id: str = "",
    top_k: int = 10,
) -> str:
    """Search the user's stored memories semantically. Use this to recall
    anything previously remembered: preferences, decisions, OpenCode coding
    sessions and file changes, OpenWebUI chat summaries, etc.

    Args:
        query: What to look for, e.g. "shell preference" or
            "what did I change in the ai_stack repo".
        user_id: Optional MemOS user id; defaults to the shared stack user.
        cube_id: Optional memory-cube id to restrict the search to.
        top_k: Maximum number of memories to return (default 10).
    """
    user_id = user_id.strip() or DEFAULT_USER_ID
    payload: dict = {"query": query, "user_id": user_id, "top_k": max(1, int(top_k))}
    cube_ids = _cube_ids(cube_id)
    if cube_ids:
        payload["readable_cube_ids"] = cube_ids
    try:
        resp = _post("/search", payload)
        memories: list[dict] = []
        _flatten_memories(resp.get("data"), memories)
        return _render_memories(memories)
    except requests.RequestException as e:
        body = e.response.text[:500] if e.response is not None else ""
        return f"Error searching memories: {e} {body}"


@mcp.tool
def list_memories(user_id: str = "") -> str:
    """List the stored memories for the user (most recent first). Useful to
    browse or verify what the memory service knows, e.g. after a sync run.

    Args:
        user_id: Optional MemOS user id; defaults to the shared stack user.
    """
    user_id = user_id.strip() or DEFAULT_USER_ID
    payload = {
        "user_id": user_id,
        "memory_type": "text_mem",
        "mem_cube_ids": ([DEFAULT_CUBE_ID] if DEFAULT_CUBE_ID else None),
    }
    try:
        resp = _post("/get_all", payload)
        memories: list[dict] = []
        _flatten_memories(resp.get("data"), memories)
        return _render_memories(memories)
    except requests.RequestException as e:
        body = e.response.text[:500] if e.response is not None else ""
        return f"Error listing memories: {e} {body}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OpenMem MCP server (streamable HTTP)")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=int(os.getenv("MCP_PORT", "8002")))
    args = parser.parse_args()
    mcp.run(transport="http", host=args.host, port=args.port)
