# AI Stack

OpenWebUI (chat UI) + LiteLLM (LLM proxy + Postgres) + SearXNG (search) +
OpenMem/MemOS (shared memory: Neo4j + Qdrant + local embeddings) wired
together as one Compose project.

The root `docker-compose.yaml` assembles everything via `include:`, so this
needs **Docker Compose v2.20+** (any recent Portainer bundles it).

## Services & ports

| Service | Host port | Auth | Notes |
| --- | --- | --- | --- |
| `open-webui` | `3000` | own accounts | Chat UI; first registered user is admin |
| `litellm` | `4000` | API key | Proxy UI is admin-only (master key) |
| `searxng` | `8080` | none | Search API (`formats: html, json`) |
| `openmem-memos` | `8000` | **none** | MemOS REST API — trusted LAN only |
| `openmem-mcp` | `8002` | **none** | MCP endpoint `POST /mcp` — trusted LAN only |
| `litellm-db`, `memos-neo4j`, `memos-qdrant`, `openmem-embedder`, `openmem-sync` | internal | — | never published |

The MCP server and MemOS API have no authentication; they are meant for this
host/LAN. Don't put `8000`/`8002` on the internet without an auth layer in
front (planned: Traefik basic-auth middleware on the MCP route).

## Environment

Copy the template and fill in real values — every secret lives in one place:

```bash
cp .env.example .env   # then edit
```

Compose loads `.env` automatically; compose files guard the critical vars
with `${VAR:?...}` so a missing secret fails the deploy loudly instead of
silently running unauthenticated. Required: `WEBUI_SECRET_KEY`,
`SEARXNG_SECRET`, `LITELLM_MASTER_KEY`, `CLINEPASS_API_KEY`,
`TYPESAFE_API_KEY`, `OPENMEM_USER`, `OPENMEM_NEO4J_PASSWORD`
(plus `OPENMEM_WEBUI_API_KEY` for the OpenWebUI → OpenMem sync direction).

## Running locally

```bash
docker compose up -d
```

See `openmem/README.md` for the memory layer's details.

## Deploying as a Portainer stack (from Git)

Portainer's web editor can only store a single compose file, so deploy from
a repository — with the full tree checked out, `include:`, `build:` and the
single `.env`-based secret plumbing all work unchanged:

1. **Push this project to a private Git repo.** `.env` is gitignored — never
   commit it; the variables go into Portainer instead (step 3).
2. Portainer → **Stacks → Add stack** → **Repository**. Point it at the repo,
   set **Compose path** to `docker-compose.yaml`, add repo credentials.
3. Enter all variables from `.env.example` (filled in with real values) in the
   stack's **Environment variables** section.
4. **Name the stack exactly `ai_stack`.** The stack name becomes the Compose
   project name, so this is what makes it adopt the existing `ai_stack_*`
   volumes instead of coming up empty.
5. Deploy. Expected: 10 containers; `openmem-memos` takes up to ~2 min before
   its healthcheck passes (embeddings may download on first start).

If the stack was previously run from the CLI, stop it first so container
names don't conflict — **without** removing data:

```bash
docker compose down        # NO -v !
```

### Portainer redeploys

Three images are **built from source** in this repo: `openmem-memos`,
`openmem-mcp`, `openmem-sync`. "Update the stack" redeploys but does not
rebuild images — after changing their code, run on the Docker host:

```bash
docker compose build    # same Docker daemon Portainer deploys to
```

(or delete the stale image so Compose rebuilds it), then update the stack.

## Known gaps / follow-ups

- SearXNG's `base_url` still says `http://localhost:8080/` — update to the
  LAN/domain URL when Traefik enters the picture.
- LiteLLM's master key grants full admin; use it only for the UI and mint
  per-client virtual keys for anything distributed LAN-wide.
- Traefik domain routing (OpenWebUI, SearXNG, LiteLLM, MCP-with-auth) is the
  next planned step.
