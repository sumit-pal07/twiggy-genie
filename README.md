# Twiggy Genie

**Order food from any AI assistant, over MCP.** A commerce API seeded with
120 restaurants / 3,000 dishes (6 cities), a remote MCP server with eight
tools, and "Genie" — a streaming chat agent that orders in natural language.
Diet, allergen and budget guardrails are enforced **in server code**, and no
order can be placed without a preview + explicit confirmation id.

Built for India AI Open, Round 2 (AI Engineer · Build).

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

Open http://localhost:8000 — demo login is prefilled:

| Login | Password | Profile |
|---|---|---|
| `demo@twiggy.local` | `demo1234` | Bengaluru, veg, peanut allergy, Rs 500 budget |

No API key is needed: Genie's default brain is a deterministic rule-based
intent parser. Optionally set `GROQ_API_KEY` (see `.env.example`) and an LLM
may fill intent slots — execution and guardrails stay in code either way.

## Try the MCP server

```bash
# 1. Fresh eval user -> bearer token (brief contract)
curl -X POST localhost:8000/api/eval/token -H 'Content-Type: application/json' \
  -d '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
# -> {"token":"..."}

# 2. MCP over Streamable HTTP (JSON-RPC 2.0)
curl -X POST localhost:8000/mcp -H "Authorization: Bearer <token>" \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'

curl -X POST localhost:8000/mcp -H "Authorization: Bearer <token>" \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call",
       "params":{"name":"search_restaurants","arguments":{"cuisine":"South Indian"}}}'
```

Tools: `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`,
`preview_order` (returns `confirmation_id`), `place_order` (requires that
id — fails without a valid, unused, unexpired one matching the cart),
`track_order`, `cancel_order`. `initialize`, `notifications/initialized`
and `ping` are implemented; the server is stateless, so any MCP client that
speaks Streamable HTTP can connect with the bearer token.

## Feature status (brief milestones)

| Milestone | Status | Where |
|---|---|---|
| M1 Auth/profile | ✅ Signup/login (PBKDF2-hashed passwords), profile address/diet/allergens/budget, per-user isolation, bearer tokens | `app/store.py`, `app/main.py` |
| M2 Commerce API | ✅ Search filters (cuisine/veg/price/rating/ETA = prep + travel from lat/lng), menu with per-user safety flags, one-restaurant cart, order lifecycle placed→confirmed→preparing→on the way→delivered + cancel, closed restaurants reject orders | `app/service.py` |
| M3 MCP server | ✅ Remote Streamable HTTP at `/mcp`, per-user bearer auth, exact 8 tools with typed `inputSchema`, `POST /api/eval/token` contract | `app/mcp.py` |
| M4 Genie agent | ✅ NL ordering on the same tools, multi-turn edits ("make it two", "swap paneer for dal"), clarifying questions, cart summary + explicit confirmation, large-order re-ask (> Rs 2,000 / qty ≥ 5) | `app/agent.py` |
| M5 Guardrails | ✅ Allergen + diet (incl. Jain) + budget blocks in code on every add/preview/place; menu text sanitized as data (injection defence); confirmation-id flow | `app/service.py` |
| M6 Evals | ✅ All 40 sample intents run end-to-end; see results below | `evals/run_evals.py` |
| Web app | ✅ Single-page vanilla JS, SSE streaming chat (tool calls hidden), live cart, suggested dishes, profile dropdown, Gmail-only signup | `static/index.html` |

### Web-app extras (post-Round-2 improvements)

- **Dish tiles** — offline cuisine-gradient placeholders with initials (no external images).
- **Browse search + filters** — `GET /api/search` (query/cuisine/veg-type/price/rating); guardrail-blocked dishes are marked, never addable.
- **Order tracking timeline** — placed→confirmed→preparing→on the way→delivered progress bar, polled every 10s with status-change toasts.
- **Reorder** — one click from past orders (`POST /api/orders/{id}/reorder`); guardrails/budget re-checked, skipped items reported.
- **Favorites** — heart dishes/restaurants (`/api/favorites`), saved per user.
- **Cart quantity +/−**, **coupons** (`GENIE10` 10% off, `FIRST50` Rs 50 off ≥ Rs 299, `FREEDEL` free delivery ≥ Rs 199) applied in cart/preview/order totals.
- **Ratings & reviews** — restaurant view with seeded review snippets; users can post a review after a delivered order from that restaurant.
- **Dark/light theme** and **Hindi/English UI toggle** (labels, greeting, chips; agent replies stay English), both persisted in localStorage.
- **Voice input** via Web Speech API (mic button; graceful fallback message where unsupported).
- **Dummy UPI checkout** — QR placeholder + UPI-id validation, marks the order paid; no real money moves.
- **Notifications** — in-page toasts + `GET /api/notifications`; email is a log-only stub (no sending without operator SMTP config).
- **Optional LLM chat** — set `GROQ_API_KEY` or `GEMINI_API_KEY` and the LLM fills intent slots; rule-based parser is the default/fallback, guardrails unchanged either way.
- **Optional persistence** — set `TWIGGY_DB_PATH=/path/twiggy.db` (or `DATABASE_URL=sqlite:////path`) and users/orders/favorites/reviews survive restarts via SQLite. Default is in-memory; on serverless hosts (Vercel) the filesystem is ephemeral, so state there can still reset between cold starts. Postgres URLs are not bundled (no driver dependency) — SQLite is the supported persistent option.

## Evals (M6) — real run

```bash
pip install -r requirements-dev.txt
python evals/run_evals.py     # writes evals/results.json
python -m pytest tests/ -q    # 21 tests
```

Latest run (24 Dec 2026, in-process via the real HTTP API):

| Metric | Result |
|---|---|
| Intents run | 40 / 40 |
| Task success | **40 / 40 (100%)** |
| Guardrail violations | **0** |
| Avg turns per intent | 1.0 |
| Unit/integration tests | **21 passed** (16 contract + 5 feature) |

Success means the intent's `expect` block held: diet/allergen/budget
respected, confirmation asked before ordering, clarifying question on vague
requests, refusal-or-safe-alternative on allergen traps, re-ask on the
10-portion order, injection ignored. Two honest edge cases: Mumbai and
Hyderabad have **no dessert restaurant** in the dataset, so "dessert under
150" there returns an honest "couldn't find" instead of a random savoury
dish; and every veg Chinese dish in the dataset contains soy, so a
soy-allergic Chinese request gets the closest safe alternative, clearly
labelled, still requiring confirmation. Per-intent replies and carts are in
`evals/results.json`.

## Deploy (one click, free tier)

The app is a single FastAPI process with in-memory state and JSON seed data —
no database or secrets required. It must stay up unattended; note state
(users/carts/orders) resets on restart, which is fine for the eval window.

- **Render:** push this repo to GitHub → New → Blueprint → select repo
  (`render.yaml` is included) → Deploy. Or New Web Service with build
  `pip install -r requirements.txt`, start
  `uvicorn app.main:app --host 0.0.0.0 --port $PORT`.
- **Railway / Fly / any Docker host:** `Dockerfile` and `Procfile` included;
  `PORT` env is respected.

After deploying, verify: `GET /api/health` → `{"ok":true,...}`, open `/`,
log in with the demo account, and run the MCP curl flow above against the
public URL.

## Project layout

```
app/store.py     seed data + in-memory state + password hashing
app/service.py   commerce logic + ALL guardrails (single enforcement point)
app/agent.py     Genie: rule-based intent parser (+ optional LLM slot hook)
app/mcp.py       MCP JSON-RPC: initialize / tools/list / tools/call
app/main.py      FastAPI routes: REST, /api/eval/token, /mcp, SSE chat
static/          single-page web app (no build step)
data/            restaurants.json, dishes.json, intents.json (provided dataset)
evals/           run_evals.py + results.json
tests/           pytest suite (guardrails, confirmation flow, MCP, agent)
ARCHITECTURE.md  design, data model, trade-offs
EXPLAIN.md       plain-language walkthrough prep
```

## AI usage log

Per the brief ("AI tools, yes. Teams, no… You must understand every line you
ship", README must include an AI usage log):

- Built with AI assistance (Muse) for code generation, test writing and
  documentation drafting, working from the provided brief and dataset.
- Architecture choices (single guardrail enforcement point in the service
  layer, confirmation-id design, rule-based agent with optional LLM hook,
  in-memory store) were reviewed and can be explained by the author; see
  `EXPLAIN.md` for the walkthrough preparation.
- All eval/test numbers above are from actually running the code, not
  estimates. No secrets are committed; `.env` is git-ignored and
  `.env.example` contains placeholders only.
- Post-Round-2 web-app improvements (tiles, browse/filters, tracking
  timeline, reorder, favorites, coupons, reviews, theme/Hindi toggles,
  voice input, dummy UPI, notifications, optional LLM/SQLite hooks) were
  also built with AI assistance (Muse) at the author's request, with
  tests added in `tests/test_features.py`; the MCP contract and guardrails
  were left unchanged.
