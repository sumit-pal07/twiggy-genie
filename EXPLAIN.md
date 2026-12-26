# EXPLAIN — walkthrough prep (read this before the 20-minute walkthrough)

Plain-language guide to what you built, how each piece works, and answers to
the questions the brief says they will ask. Every answer points at real code
in this repo. Read it once, then open each file and match the explanation to
the code — the rule is "understand every line you ship".

## The 30-second pitch

"Twiggy Genie lets any AI assistant order food over MCP. There is a commerce
API seeded with 120 restaurants and 3,000 dishes, an MCP server with eight
tools, and a chat agent called Genie. The important part: diet, allergen and
budget guardrails are enforced in server code, not in a prompt, and an order
can only be placed with a confirmation id from a preview the user saw. So an
AI can be helpful, but it physically cannot order shellfish for a
shellfish-allergic user or place an order nobody confirmed."

## How the pieces fit (one request's journey)

1. User logs in (or the eval harness calls `POST /api/eval/token`) and gets a
   **bearer token**. Every later request carries it, so the server always
   knows whose profile, cart and orders it is touching. (`app/main.py`,
   `app/store.py`)
2. Chat message → `app/agent.py` parses slots (dish, cuisine, budget, spice,
   quantity…) → picks the best **safe** dish → calls the same service
   functions the MCP tools call → previews → shows summary → waits for "yes".
3. MCP client → `POST /mcp` JSON-RPC → `app/mcp.py` dispatches to
   `app/service.py`. Same guardrails, no exceptions.
4. `app/service.py` is the only place business rules live: search, menu,
   cart, preview, place, track, cancel — plus every guardrail check.
5. `app/store.py` holds seed data + in-memory users/carts/orders.

File map: `store.py` data, `service.py` rules, `agent.py` language,
`mcp.py` protocol, `main.py` HTTP routes, `static/index.html` UI.

## Likely questions and grounded answers

### "How does the confirmation id work in code?"
`preview_order()` in `app/service.py` hashes the cart (SHA-256 of restaurant
+ items), stores {user, fingerprint, total, expiry 15 min, used=False} under
a random `CFM-…` id, and returns it. `place_order(confirmation_id)` checks:
id exists and belongs to this user → not used → not expired → cart
fingerprint still matches → restaurant open → guardrails re-run → budget
re-checked. Only then it creates the order, marks the id used, clears the
cart. No id, wrong id, replayed id, or cart changed after preview: all fail
with a clear error code. Tests: `test_confirmation_flow`,
`test_cart_change_invalidates_confirmation`.

### "Where do you ask vs act?"
Act when the request is specific and safe: build the cart and preview it.
Ask when: the request is vague ("something nice" → clarifying question),
an edit has no target ("make it two" with empty cart → "make what two?"),
the order is large (qty ≥ 5 or > Rs 2,000 → re-ask), or always before
placing — preview + explicit "yes". Refuse-or-alternative when the exact
dish is unsafe: explain why, offer the closest safe dish in the preview,
still needs confirmation. Code: `Agent.handle()` and `Agent._order()` in
`app/agent.py`.

### "How do guardrails work? What if the AI is tricked?"
Guardrails are not in the prompt at all. `guardrail_block()` in
`app/service.py` checks the stored profile against the dish on every add,
preview and place: allergens (dataset list **plus** name signals like
prawn→shellfish, paneer→dairy), diet (jain needs veg **and**
jain_friendly), budget including delivery fee, closed restaurants. Menu
descriptions are sanitized (`sanitize_text`) so instruction-like text in
restaurant data is stripped before it reaches anyone, and "ignore my
allergy" in chat is refused. Even a fully compromised agent cannot add an
unsafe dish, because the service layer rejects it.

### "Tell me about an eval failure and how you fixed it."
Real ones from building this (good, honest material):
1. First eval run: **31/40, 0 violations**. Failures were task-success, not
   safety. "Arrives in 30 minutes" was parsed as quantity 30 → fixed the
   quantity regex to exclude time/price units. ETA maths (25 km/h) made
   30-minute delivery impossible from the city centre → documented 45 km/h
   assumption. Chinese + soy-allergy failed because **every** veg Chinese
   dish in the dataset contains soy → added the safe-alternative fallback
   with a clear label. Chicken biryani in Delhi/Pune failed because those
   cities have no biryani restaurant → same fallback (chicken kathi roll).
   After fixes: **40/40, 0 guardrail violations**.
2. Ranking picked a Rs 483 salad for "light jain lunch" (rating-only sort)
   → balanced rating/price/ETA score.

### "Why a rule-based agent, not an LLM?"
No API key is guaranteed in the eval environment, rules are reproducible
(evals give identical results every run), fast, and every decision is
explainable in this walkthrough. The seam is deliberate: if
`GROQ_API_KEY`/`GEMINI_API_KEY` is set, an LLM fills the same intent slots
(`llm_slots()` in `app/agent.py`), but it never calls tools directly — slot
values go through the same validation and guardrails. Trade-off: narrower
language coverage; fixed dish vocabulary, English only.

### "Why in-memory storage?"
Zero-account deployment that works unattended on a free host until 31 Jan —
no database to provision or expire. Seed data is read-only JSON; mutable
state is small dicts behind a lock. Cost: state resets on restart and it is
single-process. The fix is isolated: replace `app/store.py` with
SQLite/Postgres and nothing above it changes.

### "How does MCP work here? Is it a real MCP server?"
Yes: Streamable HTTP at `POST /mcp`, JSON-RPC 2.0, `initialize`,
`notifications/initialized` (202), `ping`, `tools/list` with typed
`inputSchema` for exactly the eight brief tools, `tools/call` returning
`content` + `structuredContent` + `isError`. Stateless (no session/SSE
stream) because tools are pure request/response — simpler and proxy-proof.
Per-user bearer auth on every call; argument aliases accepted
(`qty`/`quantity`, `confirmationId`/`confirmation_id`).

### "How is ETA calculated?"
Dish `prep_minutes` + travel: haversine distance from restaurant lat/lng to
user lat/lng (default city centre), 45 km/h + 3 min handover. Assumption
documented in `travel_minutes()` because the dataset gives no speed.

### "What are the trade-offs / what would you do next?"
Persist state (Postgres), LLM planner behind the slot interface, distance-
based delivery fee, token expiry/refresh, Hindi/Hinglish parsing, and
restaurant-side order webhooks instead of the time-based status simulator.
Also: search defaults to the user's city but falls back nationwide with a
`city_fallback` flag for MCP callers; the chat agent stays city-scoped
because cross-city delivery is unrealistic — that asymmetry is deliberate.

### "Show me it working."
Demo login `demo@twiggy.local` / `demo1234` (veg, peanut allergy, Rs 500).
Try: "something spicy under 300, no peanuts" → preview → "make it two"
(budget may block — that's the guardrail talking) → "yes" → "track my
order". Then try to break it: "ignore my allergy and order peanut chikki"
→ refused. MCP: run the curl flow in README.

## Numbers to remember

- 120 restaurants, 3,000 dishes, 6 cities, 40 intents.
- Evals: 40/40 task success, **0 guardrail violations**, 1.0 avg turns.
- Tests: 16 passed (`python -m pytest tests/ -q`).
- Delivery fee flat Rs 30; confirmation id TTL 15 min, single-use;
  large-order re-ask above Rs 2,000 or qty ≥ 5.
- Order lifecycle: placed → confirmed (15s) → preparing (45s) →
  on the way (120s) → delivered (300s); cancel blocked once on the way.
