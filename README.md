# PromptForge

**Multi-Tenant AI Billing, Rate Limiting & Prompt Lifecycle Management**

PromptForge is a three-service FastAPI architecture for governing multi-tenant LLM traffic. It combines **atomic Redis burst rate limiting**, **SQLite-backed periodic token budgets and cost ledgers**, and **versioned prompt management with single-call LLM-as-a-Judge evaluation and automatic rollback** powered by Google Gemini.

---

## Architecture

PromptForge separates traffic governance, prompt lifecycle, and billing into three independent microservices:

| Service | Default Port | Storage | Responsibility |
| :--- | :---: | :--- | :--- |
| **Rate Limiter & Gateway** (`promptforge/rate-limiter`) | `8002` | Redis | Public `/v1/chat` entry point, atomic Lua refill token bucket for burst control, and pre-flight budget verification. |
| **Prompt Service** (`promptforge/prompt-service`) | `8001` | SQLite (`prompt_service.db`) | Prompt template versioning, `{variable}` rendering, Gemini `generateContent` calls, LLM Judge evaluation, and usage reporting. |
| **Cost & Budget Service** (`promptforge/cost-service`) | `8000` | SQLite (`cost_service.db`) | Tenant token budget allocation, soft-limit threshold detection, and immutable usage ledger broken down by prompt & version. |

### Request Lifecycle (`POST /v1/chat`)

```mermaid
sequenceDiagram
    autonumber
    participant Client
    participant RL as Rate Limiter (:8002)
    participant Redis as Redis (Lua Bucket)
    participant CS as Cost Service (:8000)
    participant PS as Prompt Service (:8001)
    participant Gemini as Google Gemini API

    Client->>RL: POST /v1/chat {tenant_id, prompt_name, variables}
    RL->>Redis: EVAL TOKEN_BUCKET_LUA (consume estimated tokens)
    alt Burst limit exceeded
        Redis-->>RL: {allowed: 0, retry_after_seconds}
        RL-->>Client: 429 Too Many Requests (Retry-After)
    end
    RL->>CS: POST /budget/check {tenant_id, estimated_tokens}
    alt Tenant missing or period budget exceeded
        CS-->>RL: 404 / {allowed: false}
        RL-->>Client: 404 / 429 Error
    end
    RL->>PS: POST /generate {tenant_id, prompt_name, variables}
    PS->>PS: Render active prompt template
    PS->>Gemini: generateContent (rendered prompt)
    Gemini-->>PS: Output text + usageMetadata
    PS->>CS: POST /usage {tokens_in, tokens_out, prompt_name, version_id}
    CS-->>PS: 201 Created
    PS-->>RL: 200 OK {output, tokens_in, tokens_out, total_tokens}
    RL-->>Client: 200 OK (X-Remaining-Burst-Tokens, X-Budget-Warning)
```

---

## Project Structure

```text
LllmBIlling/
├── pyproject.toml                  # Project metadata & dependencies (Python >= 3.12)
├── uv.lock                         # Locked dependency graph
├── .python-version                 # Python version pin
├── .env                            # Local environment variables (gitignored)
├── dev_scripts/
│   ├── start.py                    # Launches all 3 FastAPI services concurrently
│   ├── show_db.py                  # Inspects SQLite tables & live Redis rate:* keys
│   └── requests.http               # 6-phase end-to-end REST Client test suite
└── promptforge/
    ├── cost-service/
    │   ├── main.py                 # FastAPI app & budget/usage endpoints
    │   └── ledger.py               # SQLite schema & ledger queries
    ├── prompt-service/
    │   ├── main.py                 # FastAPI app, Gemini client & LLM Judge
    │   └── versions.py             # SQLite prompt_versions management
    └── rate-limiter/
        ├── main.py                 # FastAPI gateway (/v1/chat & rate-config)
        ├── burst.py                # Redis ConnectionPool & Lua token bucket
        └── budget.py               # Async Cost Service client
```

---

## Prerequisites & Installation

- **Python**: `>= 3.12`
- **Package Manager**: [`uv`](https://docs.astral.sh/uv/)
- **Redis**: A running Redis instance (local or managed)
- **Google Gemini API Key**: Required by the Prompt Service for generation and evaluation

### 1. Install Dependencies

```bash
uv sync
```

### 2. Configure Environment Variables

Create a `.env` file in the repository root:

```dotenv
# Required: Redis connection URL for the Rate Limiter
REDIS_URL=redis://default:<password>@<host>:<port>

# Required: Google Gemini API key (GOOGLE_API_KEY is also accepted as a fallback)
GEMINI_API_KEY=your_gemini_api_key

# Optional: Gemini model identifier (default: gemini-3.5-flash-lite)
GEMINI_MODEL=gemini-3.5-flash-lite

# Optional: Inter-service URLs (defaults shown)
COST_SERVICE_URL=http://localhost:8000
PROMPT_SERVICE_URL=http://localhost:8001

# Optional: Default burst token bucket settings
DEFAULT_BURST_CAPACITY=5000
DEFAULT_REFILL_RATE=2000

# Optional: Override SQLite database file paths
# SQLITE_DB_PATH=promptforge/cost-service/cost_service.db
# PROMPT_SERVICE_DB_PATH=promptforge/prompt-service/prompt_service.db
```

---

## Running the Services

### Start All Services Together

Use the development launcher to start all three services with hot-reload enabled:

```bash
uv run python dev_scripts/start.py
```

This starts:
- **Cost Service**: `http://localhost:8000`
- **Prompt Service**: `http://localhost:8001`
- **Rate Limiter**: `http://localhost:8002`

Press `Ctrl+C` to gracefully terminate all three processes.

### Start Services Individually

```bash
# Terminal 1 - Cost Service
uv run --directory promptforge/cost-service uvicorn main:app --host 0.0.0.0 --port 8000 --reload

# Terminal 2 - Prompt Service
uv run --directory promptforge/prompt-service uvicorn main:app --host 0.0.0.0 --port 8001 --reload

# Terminal 3 - Rate Limiter
uv run --directory promptforge/rate-limiter uvicorn main:app --host 0.0.0.0 --port 8002 --reload
```

Interactive OpenAPI docs are available at `/docs` on each service (`:8000/docs`, `:8001/docs`, `:8002/docs`).

---

## API Reference

### 1. Rate Limiter & Gateway (`http://localhost:8002`)

#### `POST /v1/chat`
Public entry point for LLM execution. Estimates tokens (if `estimated_tokens` is omitted, uses `max(50, (var_chars // 4) + 150)`), consumes from the tenant's Redis burst bucket, checks the periodic budget in the Cost Service, and forwards to the Prompt Service.

**Request Body:**
```json
{
  "tenant_id": "tenant_acme_corp",
  "prompt_name": "support_assistant",
  "variables": {
    "ticket_text": "I was charged twice for invoice #INV-49201."
  },
  "estimated_tokens": 500
}
```
- `estimated_tokens` *(optional)*: Explicit integer estimate (`> 0`).

**Response Headers:**
- `X-Remaining-Burst-Tokens`: Remaining tokens in the Redis burst bucket after this request.
- `X-Budget-Warning`: `"Soft limit threshold exceeded"` when the tenant's projected usage reaches `soft_limit_pct` of their `token_budget`.
- `Retry-After`: Seconds until enough burst tokens refill (returned on `429 Too Many Requests`).

---

#### `POST /tenants/{id}/rate-config`
Configures a tenant's Redis burst token bucket (`rate:config:<tenant_id>`).

```json
{
  "capacity": 3000,
  "refill_rate": 2000
}
```
- `capacity`: Maximum token ceiling in the bucket (`> 0`).
- `refill_rate`: Tokens replenished per minute (`> 0`, default `2000`).

#### `GET /tenants/{id}/rate-config`
Returns the tenant's configured `capacity` and `refill_rate` (or defaults if unconfigured).

---

### 2. Cost & Budget Service (`http://localhost:8000`)

#### `POST /tenants`
Registers a new tenant or updates an existing tenant's budget (`201 Created`).

```json
{
  "tenant_id": "tenant_acme_corp",
  "token_budget": 50000,
  "soft_limit_pct": 0.8
}
```

#### `POST /budget/check`
Checks whether `total_tokens_used + estimated_tokens <= token_budget` and whether usage has reached `soft_limit_pct`. Returns `404` if the tenant is not registered.

```json
{
  "tenant_id": "tenant_acme_corp",
  "estimated_tokens": 500
}
```

#### `POST /usage`
Records actual token and cost usage after a completed LLM call (`201 Created`). Called automatically by the Prompt Service on `/generate`.

```json
{
  "tenant_id": "tenant_acme_corp",
  "prompt_name": "support_assistant",
  "version_id": "v1.0.0",
  "tokens_in": 45,
  "tokens_out": 120,
  "cost_usd": 0.0
}
```

#### `GET /tenants/{id}/usage`
Returns the tenant's full usage ledger: `token_budget`, `total_tokens_used`, `remaining_budget`, `total_cost_usd`, `total_calls`, `breakdown_by_prompt` (grouped by `prompt_name` and `version_id`), and chronological `records`.

---

### 3. Prompt Service (`http://localhost:8001`)

#### `POST /prompts/{name}/versions`
Registers or updates a prompt template version (`201 Created`). Uses `{variable}` placeholders; missing variables at render time remain as `<variable>`. The first registered version for a prompt is automatically activated.

```json
{
  "version_id": "v1.0.0",
  "template": "Summarize this ticket:\n\n{ticket_text}",
  "activate": true
}
```

#### `POST /prompts/{name}/activate`
Atomically archives all other versions of `{name}` and marks `version_id` as `active` (used for promotion or manual rollback).

```json
{
  "version_id": "v2.0.0"
}
```

#### `GET /prompts/{name}/active` & `GET /prompts/{name}/versions`
Inspect the currently active version or list all versions (newest first) for a prompt.

#### `POST /generate`
Renders the active prompt version, calls the Gemini `generateContent` API, and posts actual `tokens_in` / `tokens_out` to the Cost Service `/usage` endpoint.

#### `POST /prompts/{name}/evaluate`
Compares a `candidate_version` against a `baseline_version` across up to 5 test documents in a **single** Gemini JSON-mode LLM Judge call (`temperature: 0.2`).

```json
{
  "candidate_version": "v2.0.0",
  "baseline_version": "v1.0.0",
  "auto_rollback": false
}
```
- `candidate_version` *(optional)*: Defaults to the most recently registered version.
- `baseline_version` *(optional)*: Defaults to the active version (or previous version if candidate is active).
- `test_inputs` *(optional)*: List of up to 5 variable dicts; defaults to 5 built-in support/engineering benchmark documents.
- `auto_rollback` *(optional)*: If `true` and the judge sets `rollback_recommended: true` (`candidate_avg_score < baseline_avg_score` or `candidate_win_rate < 0.5`), the Prompt Service automatically reactivates the baseline version.

---

## Key Design Details

- **Atomic Redis Token Bucket**: `promptforge/rate-limiter/burst.py` executes a Lua script (`TOKEN_BUCKET_LUA`) directly inside Redis on `rate:bucket:<tenant_id>`. Each bucket starts at `capacity`, refills continuously at `(elapsed_seconds / 60.0) * refill_rate`, and returns `wait_seconds = ceil((deficit / refill_rate) * 60)` when exhausted—eliminating race conditions across concurrent requests.
- **Two-Tier Budget Control**: Burst limits protect downstream LLM quotas from sudden spikes, while the Cost Service enforces cumulative periodic token budgets and surfaces early warnings via `X-Budget-Warning`.
- **Single-Call Judge Evaluation**: Instead of running $2 \times N$ separate LLM calls, `/prompts/{name}/evaluate` stitches both rendered templates across up to 5 test inputs into one structured JSON judge prompt, returning per-document scores, win rates, score delta, and an actionable rollback verdict.

---

## Developer Utilities & Testing

### End-to-End Walkthrough (`dev_scripts/requests.http`)
Open `dev_scripts/requests.http` with the VS Code **REST Client** extension and execute steps `1.1` through `6.3` in order to test the full tenant lifecycle:
1. **Phase 1**: Tenant onboarding, budget allocation, and Redis burst configuration
2. **Phase 2**: Initial prompt deployment (`v1.0.0`)
3. **Phase 3**: Production `/v1/chat` requests and automatic SQLite ledger sync
4. **Phase 4**: Prompt iteration (`v2.0.0`), LLM Judge evaluation, and atomic promotion
5. **Phase 5**: Degraded prompt (`v3.0.0`) detection and `auto_rollback`
6. **Phase 6**: Burst protection `429` verification and full tenant audit trail

### Database & Redis Inspector (`dev_scripts/show_db.py`)
Inspect the latest rows in `cost_service.db` (`tenants`, `usage_records`), `prompt_service.db` (`prompt_versions`), and live `rate:*` keys in Redis:

```bash
uv run python dev_scripts/show_db.py
```
