# AI Stack

OpenWebUI (chat UI) + LiteLLM (LLM proxy + Postgres) + SearXNG (search) +
OpenMem/MemOS (shared memory: Neo4j + Qdrant + local embeddings) wired
together as one Compose project, deployed behind Traefik.

The root `docker-compose.yaml` assembles everything via `include:`, so this
needs **Docker Compose v2.20+** (any recent Portainer bundles it). Routed
services attach to the Docker host's external `traefik` network and publish
their subdomains via container labels — no Traefik config changes required.

## Services & routes

| Service | Where | Auth |
| --- | --- | --- |
| `open-webui` | https://openwebui.seanreichel.com (host loopback: `127.0.0.1:3005`) | own accounts |
| `litellm` | https://litellm.seanreichel.com (host loopback: `127.0.0.1:4000`) | API key |
| `searxng` | https://searxng.seanreichel.com | none |
| `memos-mcp` | https://mcp.seanreichel.com/mcp (host loopback: `127.0.0.1:8002`) | basic auth (`MCP_BASICAUTH_USERS`) |
| `memos`, `litellm-db`, `memos-neo4j`, `memos-qdrant`, `openmem-embedder`, `openmem-sync` | internal only (compose network) | — |

Host loopback binds exist for debugging **on the stack host itself** — they
bypass Traefik (and the MCP basicauth). `searxng` and `memos` publish **no**
host ports: 8080 belongs to Traefik's insecure-API publish and 8000 to
Portainer's Edge tunnel port on the stack host.

## The `assistant` auto-router model

LiteLLM serves a virtual model named `assistant`: TypeSafe's Jev decision
model (`TYPESAFE_API_KEY`) classifies each prompt into a complexity tier and
the router dispatches — SIMPLE → `assistant-fast`, MEDIUM →
`assistant-kimi`, COMPLEX/REASONING → `assistant-reasoning`. Pick it in
OpenWebUI like any other model; if your OpenWebUI key is model-restricted,
allow `assistant` on it. Without a valid TypeSafe key the router silently
falls back to the built-in heuristic scorer (check
`x-litellm-complexity-router-cause` in the response headers to see which
classifier ran), so a placeholder key still yields a working model. If the
classifier/router itself fails, `assistant` falls back to `assistant-fast`
(cloud) rather than silently switching to the local box; the cloud tiers still
fall back to `assistant-local` on their own errors.

Web search and the task/title model are **DB-backed OpenWebUI settings**, not
compose env vars (existing config rows override env defaults): set
Settings → Interface → Web Search to **Always**, Admin → Settings → System
Model → Title Generation to `assistant-fast`, and in Admin → Settings → Web
Search enable "bypass web loader" and "bypass embedding/retrieval" so a search
returns in seconds rather than scraping full pages. On `assistant-local`, set
the model's function calling to **legacy** — qwen3:8b does not reliably emit
native tool calls, so web search never ran with native FC.

### Local fallback (`assistant-local`)

When a cloud tier under `assistant` fails or stalls for 60s, LiteLLM falls back
to `assistant-local`: qwen3:8b served by Ollama **on box**, at the OpenAI-compatible
`/v1` endpoint set by `ASSISTANT_LOCAL_API_BASE` (default
`http://10.69.1.80:11434/v1`; the model is also directly pickable in OpenWebUI
as an offline mode). The Ollama container runs with `OLLAMA_VULKAN=1` and
`/dev/dri/renderD128` — **Vulkan/RADV on the RX 6700 XT, not ROCm**. Consumer
gfx1031 has fragile ROCm support; Vulkan is the reliable path here.

The container is a standalone Compose project on box (`~/projects/ollama-local`),
deliberately **not** in this stack's `include:` — it has to run where the GPU is.
Host systemd Ollama is disabled to free port 11434; the container reuses
`/var/lib/ollama` (no re-download), keeps the model resident for 30 minutes
after the last request (`OLLAMA_KEEP_ALIVE=30m`), and caps context at 8192
(`OLLAMA_CONTEXT_LENGTH=8192`). `assistant-local` sends
`reasoning_effort: "none"` so qwen3:8b's default thinking mode doesn't consume
the whole 8192-token context and return empty content.

**Dependency:** if box is off or that container is down, the fallback target is
unreachable and LiteLLM surfaces the original cloud error — other models are
unaffected. If box's address changes, set `ASSISTANT_LOCAL_API_BASE` in `.env`
(or in the Portainer stack's environment) instead of editing
`litellm/litellm.yaml`.

## Environment

Copy the template and fill in real values — every secret lives in one place:

```bash
cp .env.example .env   # then edit
```

Compose loads `.env` automatically; compose files guard the critical vars
with `${VAR:?...}` so a missing secret fails the deploy loudly instead of
silently misconfiguring. Required: `WEBUI_SECRET_KEY`, `SEARXNG_SECRET`,
`LITELLM_MASTER_KEY`, `OPENROUTER_API_KEY`, `TYPESAFE_API_KEY`,
`MCP_BASICAUTH_USERS`, `OPENMEM_USER`, `OPENMEM_NEO4J_PASSWORD`
(plus `OPENMEM_WEBUI_API_KEY` for the OpenWebUI → OpenMem sync direction).

Notes:
- `MCP_BASICAUTH_USERS` is an htpasswd-style `user:bcrypt-hash` entry:
  `htpasswd -bnBC 10 sean '<password>'`. For MCP clients, send
  `"Authorization": "Basic $(printf 'sean:<password>' | base64)"`.
- `OPENMEM_OPENCODE_DIR` must point at OpenCode's state **on the Docker
  host**: `/home/sean/.local/share/opencode` on box, or the syncthing-synced
  copy (e.g. `/docker-data/opencode-state`) when the stack runs on Shamshel.

## Running locally

```bash
docker compose up -d
```

Needs the external `traefik` network to exist (`docker network create
traefik` if it doesn't). Unrouted services and all inter-service traffic
are unaffected by Traefik. See `openmem/README.md` for the memory layer.

## Deploying on Shamshel via Portainer (from Git)

### One-time prerequisites

1. **Traefik**: the existing instance already serves `*.seanreichel.com` on
   `websecure` with the `myresolver` Cloudflare DNS-01 wildcard — the four
   new subdomains need **no DNS or Traefik config changes**, only labels
   (already in this repo).
2. **Streaming timeouts**: add `serversTransport.respondingTimeouts.readTimeout: 0`
   to the static config in the `docker-compose-portainer` collection
   (`traefik/configs.yaml`). The 60s default will silently kill long/idle
   LLM reasoning streams through `litellm.seanreichel.com`.
3. **OpenCode state sync**: one-way syncthing (or an rsync timer) from
   `box:/home/sean/.local/share/opencode` → e.g. `/docker-data/opencode-state`
   on Shamshel; set `OPENMEM_OPENCODE_DIR` to that path. `openmem-sync`
   snapshots the SQLite file read-only, so a minutes-level sync interval is
   fine.
4. Push this repo to its private remote (`.env` never gets committed).

### First deploy

1. Portainer → **Stacks → Add stack → Repository** → the ai_stack remote,
   **Compose path** `docker-compose.yaml`, **name `ai_stack`** (also makes
   the volume prefix match the migration below).
2. Enter all variables from `.env.example` (filled in) in the stack's
   **Environment variables**.
3. Deploy — the first deploy **builds three images** (`openmem-memos`,
   `openmem-mcp`, `openmem-sync`); `memos` then takes up to ~2 min before its
   healthcheck passes (embeddings may download on first start).

### Migrating existing data from box

Keeps OpenWebUI chats/accounts, the LiteLLM DB, and memories. On box, with
the stack stopped but volumes kept:

```bash
docker compose down          # NO -v
mkdir -p /tmp/ai_stack_migration && cd /tmp/ai_stack_migration
for v in $(docker volume ls --format '{{.Name}}' | grep '^ai_stack_'); do
  docker run --rm -v "$v:/data" -v "$PWD:/backup" alpine \
    tar czf "/backup/$v.tar.gz" -C /data .
done
scp ai_stack_*.tar.gz <user>@<shamshel-host>:/tmp/
```

On Shamshel: deploy the stack in Portainer (creates the named volumes),
**stop it**, then seed the volumes and start again:

```bash
cd /tmp
for f in ai_stack_*.tar.gz; do
  v="${f%.tar.gz}"
  docker run --rm -v "$v:/data" -v "$PWD:/backup" alpine \
    tar xzf "/backup/$f" -C /data
done
```

Skipping migration just starts the stack fresh — box keeps its volumes until
you `docker compose down -v` there, so nothing is destroyed either way.

### Client cutover (on box)

```jsonc
// ~/.config/opencode/opencode.json
"openmem": {
  "type": "remote",
  "url": "https://mcp.seanreichel.com/mcp",
  "headers": { "Authorization": "Basic <printf 'sean:<password>' | base64>" },
  "enabled": true
}
```

- OpenWebUI's MCP connection (`http://memos-mcp:8002/mcp`) stays
  container-to-container — no change.
- LiteLLM clients: base URL `https://litellm.seanreichel.com/v1` with a
  virtual key minted in the LiteLLM UI (not the master key).
- Verify: OpenWebUI shows existing chats, SearXNG searches, OpenCode sees
  `openmem_list_memories`.
- Box cleanup: `docker compose down` (keep volumes as backup); the unused
  local `traefik` network can be removed later.

### Portainer redeploys

Three images are **built from source** in this repo. "Update the stack"
redeploys but does not rebuild images — after changing their code, run
`docker compose build` on the Shamshel Docker host (or delete the stale
image so Compose rebuilds it), then update the stack.

These three services carry `pull_policy: never` in `openmem/openmem.yaml`
because their `ai_stack/openmem-*` tags are never pushed to a registry.
Portainer's **Pull latest images / Pull image before deployment** toggle
runs `docker compose pull`, which would otherwise fail with
`pull access denied for ai_stack/openmem-...` on every deploy. The policy
makes Compose skip those three during the pull phase (registry images still
pull normally) and build/reuse them locally on `up` — so the toggle can
stay enabled.

## Known gaps / follow-ups

- The host loopback binds (`127.0.0.1:3005/4000/8002`) bypass Traefik and
  the MCP basicauth — same-host, trusted context only.
- LiteLLM's master key grants full admin; use it only for the UI and mint
  per-client virtual keys for anything distributed.
- OpenWebUI sessions survive the move as long as `WEBUI_SECRET_KEY` is the
  same on both sides (one logout happened when it was rotated).
