# OpenMem — shared memory/context service (MemOS)

A [MemOS](https://github.com/MemTensor/MemOS) (OpenMem) deployment that acts as
the **shared context layer** between the apps in this stack:

- **OpenWebUI → OpenMem**: chats are continuously synced into OpenMem, and
  OpenWebUI's chat models can query/add memories over MCP.
- **OpenCode → OpenMem**: coding session transcripts and file-change summaries
  are synced into OpenMem, and OpenCode can query/add memories over MCP.
- Because both sides share the same memory user, **OpenWebUI can see OpenCode
  sessions/changes** and **OpenCode can refer to OpenWebUI chats/memories**.

## Architecture

```
                         ┌──────────────────┐
 OpenWebUI ──MCP──────►   │                  │   REST    ┌─────────────┐
 (chat UI, :3005)         │  memos-mcp :8002 │ ────────► │ memos :8000 │──► memos-neo4j (graph)
 OpenCode  ──MCP──────►   │  Streamable HTTP │  /product │ (MemOS API) │──► memos-qdrant (vector)
 (localhost:8002)         └──────────────────┘           └─────────────┘──► openmem-embedder (TEI)
        ▲                                 ▲                      ▲
        │ sessions (opencode.db, read-only)│ chats (REST API)     │ LLM: LiteLLM `gpt-mem`
        └──────────── openmem-sync ────────┴──────────────────────┘
```

| Service | What it is | Port (host) |
| --- | --- | --- |
| `memos` | MemOS REST API (OpenAPI docs at `/docs`) | internal (exec: `docker compose exec memos curl -s localhost:8000/health`) |
| `memos-mcp` | MCP server (Streamable HTTP) — endpoint `https://mcp.seanreichel.com/mcp` (basic auth; loopback `http://127.0.0.1:8002/mcp` on the stack host) | `8002` behind Traefik |
| `openmem-embedder` | TEI with `bge-small-en-v1.5` (384-dim, OpenAI-compatible) | internal |
| `memos-neo4j`, `memos-qdrant` | MemOS graph & vector stores | internal |
| `openmem-sync` | Ingests OpenCode sessions + OpenWebUI chats into MemOS | internal |

The memory-extraction LLM is the stack's own LiteLLM proxy, via a dedicated
`gpt-mem` model alias (see `litellm/litellm.yaml`) — no external AI keys are
needed. MemOS picks LLM credentials by model-name family, hence the `gpt-`
prefix on the alias.

## MCP tools exposed

| Tool | Purpose |
| --- | --- |
| `add_memory(memory_content)` | Store a fact/preference/observation (LLM-distilled by MemOS). |
| `search_memories(query, top_k?)` | Semantic search across everything remembered. |
| `list_memories()` | Dump the current memories (browsing/verification). |

All tools default to the shared user (`OPENMEM_USER` in `.env`, `sean`), so
every client sees the same memory space.

## Connect OpenWebUI

OpenWebUI ≥ v0.6.31 speaks MCP (Streamable HTTP) natively. One-time, as admin:

1. Open **Settings → Admin Panel → Settings → Integrations**.
2. Under **External Tool Servers**, click **+ Add Connection**.
3. Set **Type** to **MCP (Streamable HTTP)** (not OpenAPI!).
4. **URL**: `http://memos-mcp:8002/mcp` — container-to-container over the
   compose network. **Auth**: None.
5. Save (restart OpenWebUI if prompted).

Then in any chat, enable the **OpenMem** tool server for the model (tools
toggle), and ask things like *“what did I work on in OpenCode yesterday?”* —
the model will call `search_memories` and answer from your OpenCode session
memories.

## Connect OpenCode

Wired in `~/.config/opencode/opencode.json`. The MCP endpoint lives behind
Traefik's basicauth (`MCP_BASICAUTH_USERS` in `.env`), so send the
credentials as a header:

```json
"mcp": {
  "openmem": {
    "type": "remote",
    "url": "https://mcp.seanreichel.com/mcp",
    "headers": {
      "Authorization": "Basic <printf 'sean:<password>' | base64>"
    },
    "enabled": true
  }
}
```

When OpenCode runs **on the stack host itself**, the loopback endpoint
`http://localhost:8002/mcp` also works (no auth header needed — it bypasses
Traefik).

Restart OpenCode to pick the server up. The tools appear as
`openmem_add_memory` / `openmem_search_memories` / `openmem_list_memories`;
you can then ask things like *“search my memories for what we discussed in
OpenWebUI about the Drupal site”* or *“remember that prod deploys happen via
the ai_stack compose file”*.

## OpenWebUI → OpenMem chat sync

`openmem-sync` reads OpenWebUI chats through its REST API — no direct DB
access needed. Give it credentials in `.env` (either option works):

```bash
OPENMEM_WEBUI_EMAIL=you@example.com        # a regular OpenWebUI account
OPENMEM_WEBUI_PASSWORD=...
# or, preferred:
OPENMEM_WEBUI_API_KEY=sk-...               # Settings → Account → API Keys
```

Leave both blank to disable this direction (OpenCode → OpenMem keeps
working). Only the account's own chats are synced.

## How syncing behaves

- Waits until a session/chat has been **idle for 3 minutes** before ingesting
  (`SYNC_QUIESCE_SEC`).
- Sends only the **new message delta** when a previously-seen session/chat
  continues.
- First run backfills only the **10 most recent** items per source
  (`SYNC_BACKFILL_MAX`); older ones are only ingested if they become active
  again.
- Watermark state lives in the `openmem_sync_state` volume — restarts don't
  re-ingest history.
- Memories are tagged (`opencode` / `openwebui`) and carry metadata
  (`source_type`, `title`, `directory`, changed files, etc.), which MemOS can
  filter on during search.

## Operations

```bash
# start everything
docker compose up -d

# MemOS logs (extraction errors from LiteLLM show up here)
docker compose logs -f memos

# sync activity (what's being ingested)
docker compose logs -f openmem-sync

# browse/curl the memory API directly (no host port: exec into the container)
docker compose exec memos curl -s localhost:8000/health
docker compose exec memos curl -s -X POST localhost:8000/product/search \
  -H 'Content-Type: application/json' \
  -d '{"user_id":"sean","query":"vue","top_k":5}'

# MCP handshake check (from the stack host — loopback bypasses basicauth)
curl -s -X POST localhost:8002/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

Reset all memories (keeps services):

```bash
docker compose exec memos neo4j ...   # or simply:
docker compose down memos memos-neo4j memos-qdrant
docker volume rm ai_stack_openmem_memos_data ai_stack_openmem_neo4j_data ai_stack_openmem_qdrant_data ai_stack_openmem_sync_state
docker compose up -d
```

## Tuning

| Env (openmem.yaml) | Default | Meaning |
| --- | --- | --- |
| `SYNC_INTERVAL_SEC` | 60 | Poll cadence. |
| `SYNC_QUIESCE_SEC` | 180 | Idle time before an item is considered finished. |
| `SYNC_BACKFILL_MAX` | 10 | How many old items to ingest on first run. |
| `SYNC_MSG_TRUNCATE` | 3000 | Max chars per message sent to MemOS. |
| `SYNC_MAX_MESSAGES` | 50 | Max messages per ingest. |
| `OPENMEM_USER` | sean | Shared MemOS user both clients default to. |

## Notes / gotchas

- **MemOS model families**: model names passed to MemOS must start with a
  known family (`gpt…` → OPENAI_API_KEY/OPENAI_API_BASE, which point at
  LiteLLM). If you swap the extraction model, keep a `gpt-` prefix or update
  the credential envs (`MEMRADER_API_BASE`, etc.).
- **Embeddings**: `BAAI/bge-small-en-v1.5` downloads on the first start
  (~130 MB) into the `openmem_embedder_cache` volume. For multilingual
  quality, switch the TEI command to `BAAI/bge-m3` and set
  `EMBEDDING_DIMENSION: "1024"` + matching `MOS_EMBEDDER_MODEL`.
- **Chat (memory-chat) endpoint** of MemOS is disabled
  (`ENABLE_CHAT_API=false`) to keep the config minimal; add/search via MCP is
  the intended path.
- The MCP server and REST API have **no auth** — the ports are meant for this
  host/LAN only. Don't expose `8000`/`8002` to the internet without a proxy.
- OpenCode data is read from `${OPENMEM_OPENCODE_DIR}` (default
  `~/.local/share/opencode`) **read-only**, via snapshot copies, so the live
  `opencode.db` is never at risk.
