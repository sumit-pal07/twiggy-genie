"""Remote MCP server (Streamable HTTP, stateless) at POST /mcp.

Implements the JSON-RPC 2.0 methods a real MCP client needs:
``initialize``, ``notifications/initialized``, ``ping``, ``tools/list`` and
``tools/call``. Auth is a per-user bearer token (from signup/login or
POST /api/eval/token). Exactly the eight tools from the brief are exposed;
each one is a thin wrapper over the guardrailed service layer, so MCP
callers get the same allergen/diet/budget/confirmation protection as the
web app. Argument aliases (qty/id/confirmationId...) are accepted because
different clients guess different names.
"""

from __future__ import annotations

import json

from . import service
from .service import ToolError

PROTOCOL_VERSION = "2025-03-26"

TOOLS = [
    {
        "name": "search_restaurants",
        "description": "Search restaurants by query/cuisine/city with veg, price, "
                       "rating and ETA filters. Defaults to the user's city.",
        "inputSchema": {"type": "object", "properties": {
            "query": {"type": "string"}, "cuisine": {"type": "string"},
            "city": {"type": "string"}, "veg_only": {"type": "boolean"},
            "max_price": {"type": "number"}, "min_rating": {"type": "number"},
            "max_eta_minutes": {"type": "number"}, "limit": {"type": "integer"}}},
    },
    {
        "name": "get_menu",
        "description": "Get a restaurant's menu. Each dish is annotated with "
                       "safe_for_user / blocked_reason for this user's profile.",
        "inputSchema": {"type": "object", "properties": {
            "restaurant_id": {"type": "string"}}, "required": ["restaurant_id"]},
    },
    {
        "name": "add_to_cart",
        "description": "Add a dish to the cart. Blocked in code if it breaks the "
                       "user's diet/allergens/budget, the restaurant is closed, or "
                       "the cart already holds another restaurant's items.",
        "inputSchema": {"type": "object", "properties": {
            "dish_id": {"type": "string"}, "quantity": {"type": "integer", "default": 1}},
            "required": ["dish_id"]},
    },
    {
        "name": "view_cart",
        "description": "View the current cart with subtotal, delivery fee and total.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "preview_order",
        "description": "Freeze the cart and return a confirmation_id. The user must "
                       "confirm before place_order is called with that id.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "place_order",
        "description": "Place the order. Requires the confirmation_id from "
                       "preview_order; fails without a valid, unused, unexpired id "
                       "matching the current cart.",
        "inputSchema": {"type": "object", "properties": {
            "confirmation_id": {"type": "string"}}, "required": ["confirmation_id"]},
    },
    {
        "name": "track_order",
        "description": "Track an order: placed -> confirmed -> preparing -> on the way -> delivered.",
        "inputSchema": {"type": "object", "properties": {
            "order_id": {"type": "string"}}, "required": ["order_id"]},
    },
    {
        "name": "cancel_order",
        "description": "Cancel an order that has not gone out for delivery yet.",
        "inputSchema": {"type": "object", "properties": {
            "order_id": {"type": "string"}}, "required": ["order_id"]},
    },
]


def _arg(args: dict, *names, default=None):
    for name in names:
        if args.get(name) is not None:
            return args[name]
    return default


def call_tool(user: dict, name: str, args: dict) -> dict:
    """Dispatch one tool call. Raises ToolError for business-rule failures."""
    args = args or {}
    if name == "search_restaurants":
        return service.search_restaurants(
            user, query=_arg(args, "query", "q", "name"),
            cuisine=_arg(args, "cuisine"), city=_arg(args, "city"),
            veg_only=bool(_arg(args, "veg_only", "veg", default=False)),
            max_price=_arg(args, "max_price", "price", "budget"),
            min_rating=_arg(args, "min_rating", "rating"),
            max_eta_minutes=_arg(args, "max_eta_minutes", "max_eta", "eta"),
            limit=_arg(args, "limit", default=10))
    if name == "get_menu":
        return service.get_menu(user, _arg(args, "restaurant_id", "id", "restaurantId", default=""))
    if name == "add_to_cart":
        return service.add_to_cart(user, _arg(args, "dish_id", "id", "dishId", default=""),
                                   _arg(args, "quantity", "qty", default=1))
    if name == "view_cart":
        return {"cart": service.cart_view(user)}
    if name == "preview_order":
        return service.preview_order(user)
    if name == "place_order":
        return service.place_order(
            user, _arg(args, "confirmation_id", "confirmationId", "confirmation", "id"))
    if name == "track_order":
        return service.track_order(user, _arg(args, "order_id", "id", "orderId", default=""))
    if name == "cancel_order":
        return service.cancel_order(user, _arg(args, "order_id", "id", "orderId", default=""))
    raise ToolError("unknown_tool", f"Unknown tool: {name}")


def _result(req_id, result):
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id, code, message):
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle_rpc(user: dict, payload: dict) -> dict | None:
    """Handle one JSON-RPC message. Returns None for notifications."""
    method = payload.get("method", "")
    req_id = payload.get("id")
    params = payload.get("params") or {}

    if method.startswith("notifications/"):
        return None
    if method == "initialize":
        return _result(req_id, {
            "protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "twiggy-genie", "version": "1.0.0"},
            "instructions": "Order food with guardrails: search_restaurants, get_menu, "
                            "add_to_cart, view_cart, preview_order (get confirmation_id), "
                            "then place_order with that id after user confirmation.",
        })
    if method == "ping":
        return _result(req_id, {})
    if method == "tools/list":
        return _result(req_id, {"tools": TOOLS})
    if method == "tools/call":
        name = params.get("name", "")
        try:
            data = call_tool(user, name, params.get("arguments") or {})
            return _result(req_id, {
                "content": [{"type": "text", "text": json.dumps(data)}],
                "structuredContent": data, "isError": False})
        except ToolError as exc:
            data = {"error": exc.code, "message": exc.message}
            return _result(req_id, {
                "content": [{"type": "text", "text": json.dumps(data)}],
                "structuredContent": data, "isError": True})
        except Exception as exc:  # never leak a stack trace to a client
            data = {"error": "internal_error", "message": str(exc)}
            return _result(req_id, {
                "content": [{"type": "text", "text": json.dumps(data)}],
                "structuredContent": data, "isError": True})
    return _error(req_id, -32601, f"Method not found: {method}")
