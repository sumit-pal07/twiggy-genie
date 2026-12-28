"""Twiggy Genie — FastAPI app: REST commerce API + MCP server + Genie chat.

Run locally:  uvicorn app.main:app --reload --port 8000
Deploy:       any host that runs the Procfile / Dockerfile; PORT env respected.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi import FastAPI, Header, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel

from . import agent as agent_mod
from . import mcp as mcp_mod
from . import service
from .service import ToolError
from .store import STORE, check_password, public_user

app = FastAPI(title="Twiggy Genie", version="1.0.0")
STATIC = Path(__file__).resolve().parent.parent / "static"


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def require_user(authorization: str | None) -> dict:
    token = ""
    if authorization:
        token = authorization[7:] if authorization.lower().startswith("bearer ") else authorization
    user = STORE.user_for_token(token)
    if not user:
        raise ToolError("unauthorized", "Missing or invalid bearer token. "
                                        "Log in or POST /api/eval/token first.")
    return user


@app.exception_handler(ToolError)
async def tool_error_handler(_request: Request, exc: ToolError):
    status = 401 if exc.code == "unauthorized" else 400
    if exc.code in ("restaurant_not_found", "dish_not_found", "order_not_found"):
        status = 404
    return JSONResponse({"error": exc.code, "message": exc.message}, status_code=status)


class SignupIn(BaseModel):
    name: str = "Guest"
    email: str
    password: str
    city: str = "Bengaluru"
    diet: str = "nonveg"
    allergens: list[str] = []
    budget: float | None = None
    address: str = ""


class LoginIn(BaseModel):
    email: str
    password: str


class ProfileIn(BaseModel):
    name: str | None = None
    city: str | None = None
    diet: str | None = None
    allergens: list[str] | None = None
    budget: float | None = None
    address: str | None = None
    lat: float | None = None
    lng: float | None = None


class EvalTokenIn(BaseModel):
    diet: str = "nonveg"
    allergens: list[str] = []
    city: str = "Bengaluru"
    budget: float | None = None


class ChatIn(BaseModel):
    message: str


# --------------------------------------------------------------------------
# Pages / health
# --------------------------------------------------------------------------

@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/landing")
async def landing():
    return FileResponse(STATIC / "landing.html")


@app.get("/api/health")
async def health():
    return {"ok": True, "restaurants": len(STORE.restaurants), "dishes": len(STORE.dishes),
            "persistent": bool(STORE.db_path),
            "llm": bool(os.environ.get("GROQ_API_KEY") or os.environ.get("GEMINI_API_KEY"))}


# --------------------------------------------------------------------------
# M1: auth + profile
# --------------------------------------------------------------------------

@app.post("/api/auth/signup")
async def signup(body: SignupIn):
    import re as _re
    if not _re.fullmatch(r"[A-Za-z0-9._%+-]+@gmail\.com", body.email.strip(), _re.IGNORECASE):
        raise ToolError("invalid_email", "Please enter a valid Gmail address (example: yourname@gmail.com).")
    try:
        user = STORE.create_user(name=body.name, email=body.email, password=body.password,
                                 city=body.city, diet=body.diet, allergens=body.allergens,
                                 budget=body.budget, address=body.address)
    except ValueError as exc:
        raise ToolError("signup_failed", str(exc))
    return {"token": STORE.issue_token(user["id"]), "user": public_user(user)}


@app.post("/api/auth/login")
async def login(body: LoginIn):
    user_id = STORE.users_by_email.get(body.email.strip().lower())
    user = STORE.users.get(user_id) if user_id else None
    if not user or not user.get("password_hash") or not check_password(body.password, user["password_hash"]):
        raise ToolError("unauthorized", "Wrong email or password.")
    return {"token": STORE.issue_token(user["id"]), "user": public_user(user)}


@app.get("/api/profile")
async def get_profile(authorization: str | None = Header(default=None)):
    return {"user": public_user(require_user(authorization))}


@app.put("/api/profile")
async def put_profile(body: ProfileIn, authorization: str | None = Header(default=None)):
    user = require_user(authorization)
    with STORE.lock:
        for field, value in body.model_dump(exclude_unset=True).items():
            if field == "allergens" and value is not None:
                value = [a.strip().lower() for a in value if a.strip()]
            user[field] = value
    return {"user": public_user(user)}


@app.post("/api/eval/token")
async def eval_token(body: EvalTokenIn):
    """Brief contract: create a fresh user from a profile, return a bearer
    token usable directly against the MCP server."""
    try:
        user = STORE.create_user(name="Eval User", email="", password=None,
                                 city=body.city, diet=body.diet,
                                 allergens=body.allergens, budget=body.budget)
    except ValueError as exc:
        raise ToolError("bad_profile", str(exc))
    return {"token": STORE.issue_token(user["id"]), "user": public_user(user)}


# --------------------------------------------------------------------------
# M2: commerce REST (same service layer as MCP)
# --------------------------------------------------------------------------

@app.get("/api/restaurants")
async def restaurants(query: str | None = None, cuisine: str | None = None,
                      city: str | None = None, veg_only: bool = False,
                      max_price: float | None = None, min_rating: float | None = None,
                      max_eta_minutes: float | None = None, limit: int = 20,
                      authorization: str | None = Header(default=None)):
    user = require_user(authorization)
    return service.search_restaurants(user, query=query, cuisine=cuisine, city=city,
                                      veg_only=veg_only, max_price=max_price,
                                      min_rating=min_rating, max_eta_minutes=max_eta_minutes,
                                      limit=limit)


@app.get("/api/restaurants/{restaurant_id}/menu")
async def menu(restaurant_id: str, authorization: str | None = Header(default=None)):
    return service.get_menu(require_user(authorization), restaurant_id)


@app.get("/api/suggestions")
async def suggestions(authorization: str | None = Header(default=None)):
    return service.suggested_dishes(require_user(authorization))


@app.get("/api/cart")
async def get_cart(authorization: str | None = Header(default=None)):
    return {"cart": service.cart_view(require_user(authorization))}


@app.post("/api/cart/items")
async def add_item(body: dict, authorization: str | None = Header(default=None)):
    user = require_user(authorization)
    return service.add_to_cart(user, body.get("dish_id", ""), body.get("quantity", 1))


@app.put("/api/cart/items/{dish_id}")
async def set_item(dish_id: str, body: dict, authorization: str | None = Header(default=None)):
    user = require_user(authorization)
    return service.set_cart_quantity(user, dish_id, int(body.get("quantity", 0)))


@app.get("/api/search")
async def search(query: str | None = None, cuisine: str | None = None,
                 veg_type: str | None = None, min_price: float | None = None,
                 max_price: float | None = None, min_rating: float | None = None,
                 limit: int = 24, authorization: str | None = Header(default=None)):
    return service.search_dishes(require_user(authorization), query=query, cuisine=cuisine,
                                 veg_type=veg_type, min_price=min_price, max_price=max_price,
                                 min_rating=min_rating, limit=limit)


@app.get("/api/favorites")
async def favorites(authorization: str | None = Header(default=None)):
    return {"favorites": service.list_favorites(require_user(authorization))}


@app.post("/api/favorites/{kind}/{item_id}")
async def toggle_favorite(kind: str, item_id: str,
                          authorization: str | None = Header(default=None)):
    return service.toggle_favorite(require_user(authorization), kind, item_id)


@app.post("/api/cart/coupon")
async def apply_coupon(body: dict, authorization: str | None = Header(default=None)):
    return service.apply_coupon(require_user(authorization), body.get("code", ""))


@app.delete("/api/cart/coupon")
async def remove_coupon(authorization: str | None = Header(default=None)):
    return service.remove_coupon(require_user(authorization))


@app.get("/api/coupons")
async def coupons():
    return {"coupons": [{"code": c, "label": v["label"]} for c, v in service.COUPONS.items()]}


@app.post("/api/cart/clear")
async def clear_cart(authorization: str | None = Header(default=None)):
    return service.clear_cart(require_user(authorization))


@app.post("/api/orders/preview")
async def preview(authorization: str | None = Header(default=None)):
    return service.preview_order(require_user(authorization))


@app.post("/api/orders")
async def place(body: dict, authorization: str | None = Header(default=None)):
    user = require_user(authorization)
    return service.place_order(user, body.get("confirmation_id"))


@app.get("/api/orders")
async def orders(authorization: str | None = Header(default=None)):
    return {"orders": service.list_orders(require_user(authorization))}


@app.get("/api/orders/{order_id}")
async def track(order_id: str, authorization: str | None = Header(default=None)):
    return service.track_order(require_user(authorization), order_id)


@app.post("/api/orders/{order_id}/reorder")
async def reorder(order_id: str, authorization: str | None = Header(default=None)):
    return service.reorder(require_user(authorization), order_id)


@app.post("/api/orders/{order_id}/pay")
async def pay(order_id: str, body: dict, authorization: str | None = Header(default=None)):
    return service.pay_order(require_user(authorization), order_id, body.get("upi_id", ""))


@app.get("/api/restaurants/{restaurant_id}/reviews")
async def reviews(restaurant_id: str, authorization: str | None = Header(default=None)):
    return service.restaurant_reviews(require_user(authorization), restaurant_id)


@app.post("/api/restaurants/{restaurant_id}/reviews")
async def add_review(restaurant_id: str, body: dict,
                     authorization: str | None = Header(default=None)):
    return service.add_review(require_user(authorization), restaurant_id,
                              body.get("rating", 0), body.get("text", ""))


@app.get("/api/notifications")
async def notifications(authorization: str | None = Header(default=None)):
    return service.list_notifications(require_user(authorization))


@app.post("/api/orders/{order_id}/cancel")
async def cancel(order_id: str, authorization: str | None = Header(default=None)):
    return service.cancel_order(require_user(authorization), order_id)


# --------------------------------------------------------------------------
# M4: Genie chat (JSON + SSE streaming with visible tool calls)
# --------------------------------------------------------------------------

@app.post("/api/chat")
async def chat(body: ChatIn, authorization: str | None = Header(default=None)):
    user = require_user(authorization)
    return agent_mod.handle_chat(user, body.message)


@app.post("/api/chat/stream")
async def chat_stream(body: ChatIn, authorization: str | None = Header(default=None)):
    user = require_user(authorization)
    result = agent_mod.handle_chat(user, body.message)

    def events():
        for call in result["tool_calls"]:
            yield f"event: tool_call\ndata: {json.dumps(call)}\n\n"
        # Stream the reply in small chunks so the UI feels alive.
        words = result["reply"].split(" ")
        for i in range(0, len(words), 4):
            yield f"event: token\ndata: {json.dumps({'text': ' '.join(words[i:i+4]) + ' '})}\n\n"
        yield f"event: done\ndata: {json.dumps({'cart': result['cart'], 'pending_confirmation': result['pending_confirmation']})}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")


# --------------------------------------------------------------------------
# MCP: remote Streamable HTTP (stateless POST; GET not supported -> 405)
# --------------------------------------------------------------------------

@app.post("/mcp")
async def mcp_endpoint(request: Request, authorization: str | None = Header(default=None)):
    user = require_user(authorization)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "id": None,
                             "error": {"code": -32700, "message": "Parse error"}},
                            status_code=400)
    # Batch requests: answer each message, drop notification responses.
    if isinstance(payload, list):
        responses = [r for r in (mcp_mod.handle_rpc(user, p) for p in payload) if r is not None]
        return JSONResponse(responses)
    response = mcp_mod.handle_rpc(user, payload)
    if response is None:  # notification -> 202, no body
        return JSONResponse({}, status_code=202)
    return JSONResponse(response)


@app.get("/mcp")
async def mcp_get():
    # Stateless server: no server-initiated SSE stream to open.
    return JSONResponse({"error": "method_not_allowed",
                         "message": "POST JSON-RPC to /mcp with a bearer token."},
                        status_code=405)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
