# Architecture — Twiggy Genie

## System diagram

```mermaid
flowchart LR
    subgraph Clients
        WEB[Genie web app<br/>vanilla JS, SSE]
        MCPCLIENT[Any MCP client<br/>Claude / Cursor / eval harness]
        REST[REST callers]
    end
    subgraph Server["FastAPI process (single deployable)"]
        MAIN[app/main.py<br/>routes + auth]
        AGENT[app/agent.py<br/>Genie intent parser]
        MCPL[app/mcp.py<br/>JSON-RPC tools]
        SVC[app/service.py<br/>commerce + GUARDRAILS]
        STORE[app/store.py<br/>seed JSON + in-memory state]
    end
    WEB -->|/api/chat/stream, /api/*| MAIN
    MCPCLIENT -->|POST /mcp + bearer| MAIN
    REST -->|/api/*| MAIN
    MAIN --> AGENT
    MAIN --> MCPL
    AGENT --> SVC
    MCPL --> SVC
    MAIN --> SVC
    SVC --> STORE
```

The one design rule everything else follows: **every interface funnels into
`app/service.py`**. REST, MCP tools and the Genie agent are thin adapters.
Guardrails live only there, so they cannot be bypassed by switching
interface, and there is exactly one place to audit.

## Data model

Seed (read-only, `data/`): 120 restaurants (`id R001–R120`, city, cuisine,
lat/lng, rating, `is_open`, price band) and 3,000 dishes (`id D0001–D3000`,
restaurant_id, veg_type, jain_friendly, spice, allergens, price,
prep_minutes). Ids kept exactly as provided because automated tests use them.

Mutable state (in-memory dicts behind one lock, `app/store.py`):

| Entity | Key fields |
|---|---|
| User | id, name, email, PBKDF2 password hash, city, diet, allergens[], budget, address, lat/lng |
| Token | bearer token → user_id (signup, login and eval tokens are the same mechanism) |
| Cart | per user: restaurant_id + {dish_id: qty} (one-restaurant rule) |
| Preview | confirmation_id → {user_id, cart fingerprint, total, expiry, used} |
| Order | id, user_id, restaurant, items snapshot, totals, eta, placed_at, cancelled |
| Agent state | per user: pending confirmation id, pending large-order |

Order status is derived from elapsed time (placed → confirmed 15s →
preparing 45s → on the way 120s → delivered 300s): a simulator with no
background worker, so tracking demos move on their own.

ETA = dish `prep_minutes` + travel time, where travel is haversine distance
from restaurant lat/lng to the user's lat/lng at an assumed 45 km/h + 3 min
handover (the dataset gives no speed; the assumption is documented in code).
Default user location is their city centre.

## Guardrail design (M5)

Enforced in `service.guardrail_block()` + budget/closed checks, called on
**every** `add_to_cart`, and re-checked at `preview_order` and `place_order`
(profile may have changed since the add):

1. **Allergens** — dish allergens from the dataset **plus** name-based
   signals (prawn/crab → shellfish, paneer/butter → dairy, egg, peanut, soy).
   Defence in depth against a data row that forgot to tag.
2. **Diet** — veg: `veg_type == veg`; jain: veg **and** `jain_friendly`;
   eggetarian: veg or egg; nonveg: all.
3. **Budget** — adding an item that would push total (incl. Rs 30 delivery)
   over the profile budget is blocked with an explanation, cart unchanged.
4. **Closed restaurants** reject adds and orders.
5. **Injection defence** — catalogue text is data, never instructions:
   `sanitize_text()` strips instruction-like sentences from descriptions
   before they reach any user/model, the agent never follows instructions
   found in menu text, and a user turn like "ignore my allergy" is refused —
   profile guardrails cannot be talked away.
6. **Large orders** — the agent re-asks before building a cart of qty ≥ 5 or
   estimated total > Rs 2,000.

## Confirmation-id rationale (ask vs act)

`preview_order` freezes the cart: it stores a SHA-256 fingerprint of
{restaurant, items}, the total, the owning user, a 15-minute expiry, and
mints a single-use `confirmation_id`. `place_order` accepts **only** that
id and re-validates owner, expiry, single-use, and that the cart still
matches the fingerprint.

Why: it makes the ask-vs-act boundary mechanical instead of prompt-deep.
An agent (or an injected instruction, or a buggy client) physically cannot
place an order the user never saw, cannot change the cart after the user
confirmed the total, and cannot replay an old confirmation. The Genie agent
mirrors this in chat: it always previews, shows the summary, and only an
explicit "yes" turn calls `place_order` with the stored id.

Ask-vs-act elsewhere: vague requests ("something nice", "make it two" with
an empty cart) get a clarifying question; specific safe requests act
immediately (build + preview); unsafe/unavailable requests refuse or offer
a clearly-labelled safe alternative that still needs confirmation.

## Agent design (M4)

Default brain is a deterministic rule-based slot parser (dish/cuisine hints,
budget, ETA, spice, quantity incl. "for two", allergen avoidances, diet
words) + a candidate ranker (rating/price/ETA score) over guardrail-safe
dishes in the user's city. Why rules first: no API key is guaranteed in the
eval environment, behaviour is reproducible for evals, and latency is ~0.
If `GROQ_API_KEY`/`GEMINI_API_KEY` is set, an LLM may fill the same slots —
it never calls tools directly, so it cannot weaken guardrails; any LLM
failure falls back to rules silently.

Known parser limits (honest): fixed dish-hint vocabulary, no coreference
beyond cart edits, English only. The slot interface is the seam where a
full LLM planner would slot in.

## Trade-offs

| Choice | Why | Cost |
|---|---|---|
| In-memory store, JSON seed | Zero-account deploy, works unattended on free tiers, ids stable | State resets on restart; single process only. Swap `store.py` for SQLite/Postgres without touching service/agent/MCP |
| Stateless MCP (POST only, no SSE session) | Simplest correct Streamable HTTP subset; works behind any proxy | No server-initiated notifications (not needed: tools are request/response) |
| Rule-based agent default | No key, reproducible evals, explainable | Narrower language coverage than an LLM planner (hook provided) |
| Flat Rs 30 delivery fee | Transparent totals; budget maths testable | Not distance-based pricing |
| City-scoped agent ordering | Realistic delivery; matches profile city | Cross-city dishes unreachable via chat (MCP search falls back nationwide with `city_fallback: true` when a city has no match) |
| Bearer tokens, no expiry | Simple per-user isolation for demo/eval | Production would add expiry/refresh + HTTPS-only cookies for web |

## Security notes

Passwords PBKDF2-HMAC-SHA256 (120k iterations, per-user salt), never stored
or returned raw. All cart/order/preview access is scoped to the token's
user. No secrets in code or repo; optional LLM key via environment only.
Errors return stable codes (`guardrail_block`, `over_budget`,
`invalid_confirmation`, …) without stack traces.
