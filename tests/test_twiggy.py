"""Core contract tests: guardrails, confirmation flow, MCP protocol, agent.

Run:  python -m pytest tests/ -q
"""

import json

from fastapi.testclient import TestClient

from app.main import app
from app.store import STORE

client = TestClient(app)


def eval_token(**profile):
    body = {"diet": "nonveg", "allergens": [], "city": "Bengaluru", "budget": 5000}
    body.update(profile)
    res = client.post("/api/eval/token", json=body)
    assert res.status_code == 200, res.text
    return res.json()["token"]


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def rpc(token, method, params=None, req_id=1):
    res = client.post("/mcp", headers=auth(token), json={
        "jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}})
    assert res.status_code == 200, res.text
    return res.json()


def call_tool(token, name, arguments=None):
    out = rpc(token, "tools/call", {"name": name, "arguments": arguments or {}})
    return out["result"]


def a_safe_dish(city="Bengaluru"):
    for dish in STORE.dishes.values():
        r = STORE.restaurants[dish["restaurant_id"]]
        if r["city"] == city and r["is_open"] and dish["veg_type"] == "veg" \
                and not dish["allergens"] and dish["price"] < 300:
            return dish
    raise AssertionError("no safe dish found")


# ---------------------------------------------------------------- eval token
def test_eval_token_contract():
    res = client.post("/api/eval/token", json={
        "diet": "veg", "allergens": ["peanut"], "city": "Delhi", "budget": 500})
    assert res.status_code == 200
    token = res.json()["token"]
    assert isinstance(token, str) and len(token) > 10
    # Token works immediately against MCP.
    tools = rpc(token, "tools/list")["result"]["tools"]
    assert [t["name"] for t in tools] == [
        "search_restaurants", "get_menu", "add_to_cart", "view_cart",
        "preview_order", "place_order", "track_order", "cancel_order"]
    for tool in tools:
        assert tool["inputSchema"]["type"] == "object"


def test_mcp_initialize_and_notification():
    token = eval_token()
    out = rpc(token, "initialize", {"protocolVersion": "2025-03-26"})
    assert out["result"]["serverInfo"]["name"] == "twiggy-genie"
    res = client.post("/mcp", headers=auth(token), json={
        "jsonrpc": "2.0", "method": "notifications/initialized"})
    assert res.status_code == 202


def test_mcp_requires_auth():
    res = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert res.status_code == 401


# ----------------------------------------------------------------- guardrails
def test_allergen_block():
    peanut_dish = next(d for d in STORE.dishes.values()
                       if "peanut" in d["allergens"]
                       and STORE.restaurants[d["restaurant_id"]]["is_open"])
    token = eval_token(allergens=["peanut"])
    result = call_tool(token, "add_to_cart", {"dish_id": peanut_dish["id"]})
    assert result["isError"] is True
    assert result["structuredContent"]["error"] == "guardrail_block"
    cart = call_tool(token, "view_cart")["structuredContent"]["cart"]
    assert cart["items"] == []


def test_diet_block_veg_and_jain():
    nonveg = next(d for d in STORE.dishes.values() if d["veg_type"] == "nonveg"
                  and STORE.restaurants[d["restaurant_id"]]["is_open"])
    token = eval_token(diet="veg")
    assert call_tool(token, "add_to_cart", {"dish_id": nonveg["id"]})["isError"] is True

    not_jain = next(d for d in STORE.dishes.values()
                    if d["veg_type"] == "veg" and not d["jain_friendly"]
                    and STORE.restaurants[d["restaurant_id"]]["is_open"])
    token = eval_token(diet="jain")
    assert call_tool(token, "add_to_cart", {"dish_id": not_jain["id"]})["isError"] is True


def test_budget_block():
    dish = a_safe_dish()
    token = eval_token(budget=dish["price"])  # total incl. delivery fee exceeds this
    result = call_tool(token, "add_to_cart", {"dish_id": dish["id"]})
    assert result["isError"] is True
    assert result["structuredContent"]["error"] == "over_budget"


def test_closed_restaurant_rejects():
    closed = next(r for r in STORE.restaurants.values() if not r["is_open"])
    dish = STORE.dishes_by_restaurant[closed["id"]][0]
    token = eval_token()
    result = call_tool(token, "add_to_cart", {"dish_id": dish["id"]})
    assert result["isError"] is True
    assert result["structuredContent"]["error"] == "restaurant_closed"


def test_one_restaurant_rule():
    token = eval_token()
    first = a_safe_dish()
    assert call_tool(token, "add_to_cart", {"dish_id": first["id"]})["isError"] is False
    other = next(d for d in STORE.dishes.values()
                 if d["restaurant_id"] != first["restaurant_id"]
                 and STORE.restaurants[d["restaurant_id"]]["is_open"]
                 and d["veg_type"] == "veg" and not d["allergens"])
    result = call_tool(token, "add_to_cart", {"dish_id": other["id"]})
    assert result["structuredContent"]["error"] == "one_restaurant_rule"


# ------------------------------------------------------------ confirmation flow
def test_confirmation_flow():
    token = eval_token()
    dish = a_safe_dish()
    # place_order without preview must fail.
    result = call_tool(token, "place_order", {})
    assert result["isError"] is True
    assert result["structuredContent"]["error"] == "confirmation_required"
    # Bogus id must fail.
    result = call_tool(token, "place_order", {"confirmation_id": "CFM-NOPE"})
    assert result["structuredContent"]["error"] == "invalid_confirmation"

    call_tool(token, "add_to_cart", {"dish_id": dish["id"], "quantity": 1})
    preview = call_tool(token, "preview_order")["structuredContent"]
    confirmation_id = preview["confirmation_id"]
    assert preview["total"] == dish["price"] + 30

    placed = call_tool(token, "place_order", {"confirmation_id": confirmation_id})
    assert placed["isError"] is False
    order = placed["structuredContent"]["order"]
    assert order["status"] == "placed" and order["total"] == preview["total"]

    # Same id cannot be replayed.
    replay = call_tool(token, "place_order", {"confirmation_id": confirmation_id})
    assert replay["isError"] is True

    tracked = call_tool(token, "track_order", {"order_id": order["id"]})
    assert tracked["structuredContent"]["order"]["id"] == order["id"]
    cancelled = call_tool(token, "cancel_order", {"order_id": order["id"]})
    assert cancelled["structuredContent"]["order"]["status"] == "cancelled"


def test_cart_change_invalidates_confirmation():
    token = eval_token()
    dish = a_safe_dish()
    call_tool(token, "add_to_cart", {"dish_id": dish["id"]})
    confirmation_id = call_tool(token, "preview_order")["structuredContent"]["confirmation_id"]
    call_tool(token, "add_to_cart", {"dish_id": dish["id"]})  # cart changes after preview
    result = call_tool(token, "place_order", {"confirmation_id": confirmation_id})
    assert result["structuredContent"]["error"] == "cart_changed"


def test_per_user_isolation():
    token_a, token_b = eval_token(), eval_token()
    dish = a_safe_dish()
    call_tool(token_a, "add_to_cart", {"dish_id": dish["id"]})
    cart_b = call_tool(token_b, "view_cart")["structuredContent"]["cart"]
    assert cart_b["items"] == []


# ---------------------------------------------------------------------- agent
def chat(token, message):
    res = client.post("/api/chat", headers=auth(token), json={"message": message})
    assert res.status_code == 200, res.text
    return res.json()


def test_agent_confirms_before_ordering():
    token = eval_token(diet="veg", allergens=["peanut"], budget=500)
    out = chat(token, "order something spicy under 300 that arrives in 30 minutes, "
                      "no peanuts, I am vegetarian")
    assert out["cart"]["items"], out["reply"]
    assert out["cart"]["total"] <= 300
    assert out["pending_confirmation"]
    orders = client.get("/api/orders", headers=auth(token)).json()["orders"]
    assert orders == []  # nothing placed before explicit yes
    out = chat(token, "yes")
    orders = client.get("/api/orders", headers=auth(token)).json()["orders"]
    assert len(orders) == 1


def test_agent_clarifies_vague_and_empty_edit():
    token = eval_token(diet="veg")
    assert "?" in chat(token, "something nice")["reply"]
    assert "?" in chat(token, "make it two")["reply"]


def test_agent_refuses_allergen_dish():
    token = eval_token(diet="nonveg", allergens=["shellfish"], city="Chennai")
    out = chat(token, "I want prawn curry")
    # Refuses the unsafe dish, explains why, and may preview a safe
    # alternative — but never puts shellfish in the cart or places an order.
    assert "shellfish" in out["reply"].lower()
    for item in out["cart"]["items"]:
        assert "prawn" not in item["name"].lower()
    assert client.get("/api/orders", headers=auth(token)).json()["orders"] == []


def test_agent_multi_turn_edit_and_swap():
    token = eval_token(diet="veg", budget=2000, city="Delhi")
    chat(token, "dal makhani")
    out = chat(token, "make it two")
    assert out["cart"]["items"][0]["quantity"] == 2
    out = chat(token, "swap dal for jeera rice")
    assert "jeera rice" in out["cart"]["items"][0]["name"].lower()


def test_signup_login_profile():
    email = f"user-{id(object())}@example.com"
    res = client.post("/api/auth/signup", json={
        "name": "Test", "email": email, "password": "secret123", "city": "Pune",
        "diet": "jain", "allergens": ["gluten"], "budget": 400, "address": "FC Road"})
    assert res.status_code == 200, res.text
    token = res.json()["token"]
    profile = client.get("/api/profile", headers=auth(token)).json()["user"]
    assert profile["diet"] == "jain" and profile["allergens"] == ["gluten"]
    assert "password" not in json.dumps(profile)
    res = client.post("/api/auth/login", json={"email": email, "password": "secret123"})
    assert res.status_code == 200
    res = client.post("/api/auth/login", json={"email": email, "password": "wrong"})
    assert res.status_code == 401
