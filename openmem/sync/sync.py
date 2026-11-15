"""OpenMem sync — one-way ingestion of context into MemOS (OpenMem).

Bridges a user's two AI surfaces into the shared memory store:

  * OpenCode  -> OpenMem : session transcripts, titles, and file-change
    summaries are read straight from OpenCode's local SQLite database
    (via a snapshot copy, so the live DB is never touched for writes)
    and added as memories tagged `opencode`.
  * OpenWebUI -> OpenMem : chat transcripts are pulled from the OpenWebUI
    REST API with user credentials (or an API key) and added as memories
    tagged `openwebui`.

Memories land in the shared MemOS user namespace, so both clients can see
them via the OpenMem MCP server (openwebui sees opencode sessions/changes;
opencode sees openwebui chats/memories).

State (per-item watermarks) is persisted in /state/sync_state.json so the
service restarts without re-ingesting history. Items are only ingested once
they have been idle for QUIESCE seconds, and only the message delta since
the previous ingest is sent.
"""

import json
import logging
import os
import shutil
import sqlite3
import time

import requests

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

MEMOS_API_BASE = os.getenv("MEMOS_API_BASE", "http://memos:8000/product").rstrip("/")
MEMOS_USER = os.getenv("OPENMEM_USER", "sean")
HTTP_TIMEOUT = float(os.getenv("MEMOS_HTTP_TIMEOUT", "180"))

OPENCODE_DB = os.getenv("OPENCODE_DB", "/host/opencode/opencode.db")

WEBUI_BASE = os.getenv("OPENWEBUI_BASE", "http://open-webui:8080").rstrip("/")
WEBUI_API_KEY = os.getenv("OPENWEBUI_API_KEY", "").strip()
WEBUI_EMAIL = os.getenv("OPENWEBUI_EMAIL", "").strip()
WEBUI_PASSWORD = os.getenv("OPENWEBUI_PASSWORD", "").strip()

SYNC_INTERVAL = int(os.getenv("SYNC_INTERVAL_SEC", "60"))
QUIESCE_SEC = int(os.getenv("SYNC_QUIESCE_SEC", "180"))
BACKFILL_MAX = int(os.getenv("SYNC_BACKFILL_MAX", "10"))
MSG_TRUNCATE = int(os.getenv("SYNC_MSG_TRUNCATE", "3000"))
MAX_MESSAGES = int(os.getenv("SYNC_MAX_MESSAGES", "50"))

STATE_PATH = os.getenv("SYNC_STATE_PATH", "/state/sync_state.json")
SNAPSHOT_DIR = os.getenv("SYNC_SNAPSHOT_DIR", "/tmp/opencode-snapshot")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("openmem-sync")

# --------------------------------------------------------------------------- #
# State
# --------------------------------------------------------------------------- #


def load_state() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {"opencode": {}, "openwebui": {}}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = f"{STATE_PATH}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, STATE_PATH)


# --------------------------------------------------------------------------- #
# MemOS helpers
# --------------------------------------------------------------------------- #


def memos_add(messages: list[dict], custom_tags: list[str], info: dict) -> bool:
    """Add memories (synchronous MemOS pipeline so failures surface here)."""
    payload = {
        "user_id": MEMOS_USER,
        "messages": messages,
        "async_mode": "sync",
        "custom_tags": custom_tags,
        "info": info,
    }
    try:
        resp = requests.post(
            f"{MEMOS_API_BASE}/add",
            json=payload,
            timeout=HTTP_TIMEOUT,
            headers={"Content-Type": "application/json"},
        )
        resp.raise_for_status()
        body = resp.json()
        if body.get("code", 200) != 200:
            log.warning("memos /add non-200 code: %s", body)
            return False
        return True
    except requests.RequestException as exc:
        detail = ""
        if getattr(exc, "response", None) is not None:
            detail = exc.response.text[:300]
        log.warning("memos /add failed: %s %s", exc, detail)
        return False


def clip_messages(conversation: list[dict]) -> list[dict]:
    """Truncate oversized transcripts and cap the number of messages sent."""
    clipped = []
    for msg in conversation:
        content = msg.get("content", "")
        if len(content) > MSG_TRUNCATE:
            content = content[:MSG_TRUNCATE] + " …[truncated]"
        if content.strip():
            clipped.append({"role": msg.get("role", "user"), "content": content})
    if len(clipped) > MAX_MESSAGES:
        head = clipped[:8]
        tail = clipped[-(MAX_MESSAGES - 9):]
        omitted = len(clipped) - len(head) - len(tail)
        marker = {"role": "user", "content": f"[… {omitted} older messages omitted …]"}
        clipped = head + [marker] + tail
    return clipped


# --------------------------------------------------------------------------- #
# OpenCode source
# --------------------------------------------------------------------------- #


def snapshot_opencode_db() -> str | None:
    """Copy the live OpenCode SQLite DB (+WAL) to a scratch dir we can open
    safely. The live DB is never opened for writing."""
    if not os.path.exists(OPENCODE_DB):
        log.info("OpenCode DB not found at %s (source disabled)", OPENCODE_DB)
        return None
    shutil.rmtree(SNAPSHOT_DIR, ignore_errors=True)
    os.makedirs(SNAPSHOT_DIR, exist_ok=True)
    dest = os.path.join(SNAPSHOT_DIR, "opencode.db")
    try:
        shutil.copyfile(OPENCODE_DB, dest)
        wal = OPENCODE_DB + "-wal"
        if os.path.exists(wal):
            shutil.copyfile(wal, dest + "-wal")
    except OSError as exc:
        log.warning("could not snapshot OpenCode DB: %s", exc)
        return None
    return dest


def _clean_model(raw) -> str:
    """OpenCode stores model as a JSON blob like
    {"id":"cline-pass/glm-5.3","providerID":"cline-pass"} — keep the id."""
    if not raw:
        return ""
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            return json.loads(raw).get("id") or raw
        except (json.JSONDecodeError, ValueError):
            return raw
    return str(raw)


def fetch_opencode_sessions(conn: sqlite3.Connection) -> list[dict]:
    """OpenCode v2.x writes to `session` and is migrating to `session_v2`;
    merge both (v2 wins on duplicate ids)."""
    sessions: dict[str, dict] = {}
    for table in ("session", "session_v2"):
        try:
            rows = conn.execute(
                f"""
                SELECT id, title, directory, agent, model,
                       time_created, time_updated,
                       summary_additions, summary_deletions, summary_files,
                       summary_diffs
                FROM {table}
                """
            ).fetchall()
        except sqlite3.Error:
            continue
        for row in rows:
            sessions[row[0]] = {
                "id": row[0],
                "title": row[1] or "(untitled session)",
                "directory": row[2] or "",
                "agent": row[3] or "",
                "model": _clean_model(row[4]),
                "time_created": row[5] or 0,
                "time_updated": row[6] or 0,
                "additions": row[7] or 0,
                "deletions": row[8] or 0,
                "files": row[9] or 0,
                "diffs": row[10] or "",
            }
    return sorted(sessions.values(), key=lambda s: s["time_updated"], reverse=True)


def _is_tool_call_text(text: str) -> bool:
    """Older OpenCode versions serialize LLM tool-call arguments as `text`
    parts shaped like {"name": "...", "arguments": {...}} — filter those out
    while keeping genuine replies (which may now carry a `time` field)."""
    if not text.lstrip().startswith("{"):
        return False
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return False
    return isinstance(parsed, dict) and "name" in parsed and "arguments" in parsed


def fetch_opencode_transcript(conn: sqlite3.Connection, session_id: str) -> list[dict]:
    """Extract user/assistant text from a session's message/part rows."""
    transcript = []
    rows = conn.execute(
        """
        SELECT id, time_created, data FROM message
        WHERE session_id = ? ORDER BY time_created, id
        """,
        (session_id,),
    ).fetchall()
    for msg_id, _ts, data_json in rows:
        try:
            data = json.loads(data_json)
        except (json.JSONDecodeError, TypeError):
            continue
        role = data.get("role")
        if role not in ("user", "assistant"):
            continue
        chunks = []
        for (part_json,) in conn.execute(
            "SELECT data FROM part WHERE message_id = ? ORDER BY id", (msg_id,)
        ):
            try:
                part = json.loads(part_json)
            except (json.JSONDecodeError, TypeError):
                continue
            if part.get("type") == "text":
                text = (part.get("text") or "").strip()
                if text and not _is_tool_call_text(text):
                    chunks.append(text)
            elif part.get("type") == "tool" and part.get("tool"):
                # terse annotation so memories reflect which tools were used
                chunks.append(f"[used tool: {part['tool']}]")
        if chunks:
            transcript.append({"role": role, "content": "\n".join(chunks), "ts": _ts or 0})
    return transcript


def changed_files_from_diffs(diffs) -> list[str]:
    if not diffs:
        return []
    if isinstance(diffs, str):
        try:
            diffs = json.loads(diffs)
        except (json.JSONDecodeError, ValueError):
            return []
    files: list[str] = []
    if isinstance(diffs, dict):
        files = [str(k) for k in diffs.keys()]
    elif isinstance(diffs, list):
        for item in diffs:
            if isinstance(item, str):
                files.append(item)
            elif isinstance(item, dict):
                name = item.get("file") or item.get("path") or item.get("name")
                if name:
                    files.append(str(name))
    return files[:40]


def sync_opencode(now_ms: int, state: dict) -> None:
    snap = snapshot_opencode_db()
    if not snap:
        return
    try:
        conn = sqlite3.connect(f"file:{snap}?mode=rw", timeout=15.0, uri=True)
    except sqlite3.Error as exc:
        log.warning("could not open OpenCode snapshot: %s", exc)
        return
    try:
        conn.execute("PRAGMA wal_checkpoint(FULL)")
    except sqlite3.Error:
        pass

    confirm = state.setdefault("opencode", {})
    backfill_budget = BACKFILL_MAX
    try:
        sessions = fetch_opencode_sessions(conn)
    except sqlite3.DatabaseError as exc:
        log.warning("OpenCode snapshot unreadable (will retry): %s", exc)
        conn.close()
        return

    for sess in sessions:
        sid = sess["id"]
        prev = confirm.get(sid)
        if prev and prev.get("time_updated", 0) >= sess["time_updated"]:
            continue  # already ingested at this (or a newer) revision
        if now_ms - sess["time_updated"] < QUIESCE_SEC * 1000:
            continue  # session still active — wait for it to go idle

        transcript = fetch_opencode_transcript(conn, sid)
        total = len(transcript)
        prev_count = prev.get("msg_count") if prev else None
        if isinstance(prev_count, int) and prev_count >= 0 and total > prev_count:
            delta = transcript[prev_count:]
            scope = f"continuation with {len(delta)} new messages"
        elif isinstance(prev_count, int) and prev_count > 0 and total <= prev_count:
            confirm[sid] = {"time_updated": sess["time_updated"], "msg_count": total}
            continue  # nothing new
        else:
            delta = transcript
            scope = f"full transcript of {total} messages"

        if not delta:
            # Empty sessions get marked as seen without consuming backfill
            # budget — content-bearing items below must not be crowded out.
            confirm[sid] = {"time_updated": sess["time_updated"], "msg_count": total}
            continue

        if prev is None and backfill_budget <= 0:
            # Outside the backfill window on first run: mark as seen so we
            # only ingest it if it is ever updated again.
            confirm[sid] = {"time_updated": sess["time_updated"], "msg_count": None,
                            "skipped": True}
            continue
        if prev is None:
            backfill_budget -= 1

        files = changed_files_from_diffs(sess["diffs"])
        changes = (
            f"Code changes: {sess['additions']} additions, {sess['deletions']} deletions"
            + (f" across {sess['files']} files" if sess["files"] else "")
            + (f". Files touched: {', '.join(files)}" if files else "")
            + "."
        )
        started = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(sess["time_created"] / 1000))
        last_active = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(sess["time_updated"] / 1000))
        header = (
            f"OpenCode session record — title: \"{sess['title']}\"; started: {started}; "
            f"last activity: {last_active}; project directory: "
            f"{sess['directory'] or 'unknown'}; agent: {sess['agent'] or 'unknown'}; "
            f"model: {sess['model'] or 'unknown'}. {changes} "
            f"Capturing {scope}. Conversation follows:"
        )
        messages = [{"role": "user", "content": header}] + clip_messages(delta)
        info = {
            "source_type": "opencode",
            "session_id": sid,
            "title": sess["title"],
            "directory": sess["directory"],
            "agent": sess["agent"],
            "model": sess["model"],
            "additions": sess["additions"],
            "deletions": sess["deletions"],
            "changed_files": files,
        }
        log.info("ingesting OpenCode session '%s' (%s)", sess["title"], scope)
        if memos_add(messages, ["opencode", "session"], info):
            confirm[sid] = {"time_updated": sess["time_updated"], "msg_count": total}
            log.info("OK   OpenCode session '%s' stored", sess["title"])
        save_state(state)
    conn.close()


# --------------------------------------------------------------------------- #
# OpenWebUI source
# --------------------------------------------------------------------------- #


class WebUiClient:
    def __init__(self) -> None:
        self.api_key: str = WEBUI_API_KEY
        self.base = WEBUI_BASE

    def _signin(self) -> None:
        resp = requests.post(
            f"{self.base}/api/v1/auths/signin",
            json={"email": WEBUI_EMAIL, "password": WEBUI_PASSWORD},
            timeout=30,
        )
        resp.raise_for_status()
        token = resp.json()["token"]
        # Mint a durable API key for this user (token itself would also work).
        try:
            key_resp = requests.post(
                f"{self.base}/api/v1/auths/api_key",
                headers={"Authorization": f"Bearer {token}"},
                timeout=30,
            )
            key_resp.raise_for_status()
            self.api_key = key_resp.json()["api_key"]
        except requests.RequestException:
            self.api_key = token  # fall back to the session JWT
        log.info("signed in to OpenWebUI as %s", WEBUI_EMAIL)

    def get(self, path: str) -> requests.Response:
        if not self.api_key:
            self._signin()
        resp = requests.get(
            f"{self.base}{path}",
            headers={"Authorization": f"Bearer {self.api_key}"},
            timeout=30,
        )
        if resp.status_code == 401:
            self.api_key = ""  # force re-auth next call
            raise requests.HTTPError("401 from OpenWebUI", response=resp)
        return resp


def ui_message_text(msg: dict) -> str:
    content = msg.get("content", "")
    if isinstance(content, list):  # rare multi-part content
        chunks = []
        for item in content:
            if isinstance(item, str):
                chunks.append(item)
            elif isinstance(item, dict) and item.get("type") in ("text", "output_text"):
                chunks.append(str(item.get("text", "")))
        content = "\n".join(chunks)
    if not isinstance(content, str):
        content = str(content)
    # Ignore large embedded file dumps if present
    return content.strip()


def sync_openwebui(now_sec: int, state: dict, client: WebUiClient) -> None:
    if not (WEBUI_API_KEY or (WEBUI_EMAIL and WEBUI_PASSWORD)):
        if not getattr(sync_openwebui, "_logged_disabled", False):
            log.info(
                "OpenWebUI sync disabled — set OPENWEBUI_EMAIL/OPENWEBUI_PASSWORD "
                "or OPENWEBUI_API_KEY in .env to enable"
            )
            sync_openwebui._logged_disabled = True
        return

    confirm = state.setdefault("openwebui", {})
    backfill_budget = BACKFILL_MAX
    try:
        resp = client.get("/api/v1/chats/")
        resp.raise_for_status()
        chats = resp.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("OpenWebUI chat list failed: %s", exc)
        return
    if not isinstance(chats, list):
        log.warning("OpenWebUI chat list returned unexpected shape")
        return

    for chat_meta in chats:
        if not isinstance(chat_meta, dict) or "id" not in chat_meta:
            continue
        cid = chat_meta["id"]
        updated_at = chat_meta.get("updated_at") or chat_meta.get("created_at") or 0
        prev = confirm.get(cid)
        if prev and prev.get("updated_at", 0) >= updated_at:
            continue
        if now_sec - updated_at < QUIESCE_SEC:
            continue  # chat still active

        try:
            detail = client.get(f"/api/v1/chats/{cid}")
            detail.raise_for_status()
            chat = detail.json()
        except (requests.RequestException, ValueError) as exc:
            log.warning("OpenWebUI chat fetch %s failed: %s", cid, exc)
            continue

        title = chat.get("title") or chat_meta.get("title") or "(untitled chat)"
        messages_raw = (chat.get("chat") or {}).get("messages") or []
        conversation = []
        for msg in messages_raw:
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            if role not in ("user", "assistant"):
                continue
            text = ui_message_text(msg)
            if text:
                conversation.append({"role": role, "content": text})
        total = len(conversation)
        prev_count = prev.get("msg_count") if prev else None
        if isinstance(prev_count, int) and prev_count >= 0 and total > prev_count:
            delta = conversation[prev_count:]
            scope = f"continuation with {len(delta)} new messages"
        elif isinstance(prev_count, int) and prev_count > 0 and total <= prev_count:
            confirm[cid] = {"updated_at": updated_at, "msg_count": total}
            continue
        else:
            delta = conversation
            scope = f"full transcript of {total} messages"

        if not delta:
            # Empty chats get marked as seen without consuming backfill
            # budget — content-bearing items must not be crowded out.
            confirm[cid] = {"updated_at": updated_at, "msg_count": total}
            continue

        if prev is None and backfill_budget <= 0:
            confirm[cid] = {"updated_at": updated_at, "msg_count": None, "skipped": True}
            continue
        if prev is None:
            backfill_budget -= 1

        models = ", ".join((chat.get("chat") or {}).get("models") or []) or "unknown model"
        chat_created = chat.get("created_at") or 0
        chat_updated = chat.get("updated_at") or updated_at
        timeframe = ""
        if chat_created:
            timeframe = (
                f"; chat started: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(chat_created))}"
                f"; last activity: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(chat_updated))}"
            )
        header = (
            f"OpenWebUI chat record — title: \"{title}\"; models: {models}; chat id: {cid}"
            f"{timeframe}. "
            f"Capturing {scope}. Conversation follows:"
        )
        messages = [{"role": "user", "content": header}] + clip_messages(delta)
        info = {"source_type": "openwebui", "chat_id": cid, "title": title}
        log.info("ingesting OpenWebUI chat '%s' (%s)", title, scope)
        if memos_add(messages, ["openwebui", "chat"], info):
            confirm[cid] = {"updated_at": updated_at, "msg_count": total}
            log.info("OK   OpenWebUI chat '%s' stored", title)
        save_state(state)


# --------------------------------------------------------------------------- #
# Main loop
# --------------------------------------------------------------------------- #


def main() -> None:
    log.info(
        "openmem-sync starting (memos=%s user=%s openwebui=%s opencode_db=%s)",
        MEMOS_API_BASE,
        MEMOS_USER,
        WEBUI_BASE,
        OPENCODE_DB,
    )
    client = WebUiClient()
    state = load_state()
    while True:
        started = time.time()
        try:
            sync_opencode(int(time.time() * 1000), state)
        except Exception:  # noqa: BLE001 — keep the loop alive no matter what
            log.exception("OpenCode sync cycle crashed")
        try:
            sync_openwebui(int(time.time()), state, client)
        except Exception:  # noqa: BLE001
            log.exception("OpenWebUI sync cycle crashed")
        save_state(state)
        elapsed = int(time.time() - started)
        log.info("cycle done in %ss; sleeping %ss", elapsed, SYNC_INTERVAL)
        time.sleep(SYNC_INTERVAL)


if __name__ == "__main__":
    main()
