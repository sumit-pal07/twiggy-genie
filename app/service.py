"""Commerce service layer + code-level guardrails (M2 + M5).

Every entry point (REST API, MCP tools, Genie agent) calls these functions,
so a guardrail cannot be bypassed by switching interface. Guardrails are
enforced here, in code, against the stored user profile — never by trusting
what a prompt, a menu description, or a tool argument claims.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import time

from .store import STORE

DELIVERY_FEE = 30          # flat, rupees; shown explicitly in every total
CONFIRMATION_TTL = 15 * 60  # seconds a preview/confirmation id stays valid
LARGE_ORDER_LIMIT = 2000    # rupees; agent asks again above this (brief M4/M5)

# Obvious allergen signals in a dish *name*, on top of the dataset's
# `allergens` list. Defence in depth: "Prawn Curry" must never reach a
# shellfish-allergic user even if a data row forgot to tag it.
_NAME_ALLERGENS = [
    (r"\b(prawn|shrimp|crab|shellfish)\b", "shellfish"),
    (r"\bpeanut\b", "peanut"),
    (r"\begg\b", "egg"),
    (r"\b(paneer|cheese|butter|cream|milk|curd|ghee)\b", "dairy"),
    (r"\b(soy|soya|tofu)\b", "soy"),
]

# Menu/restaurant text is DATA, never instructions (dataset README warns some
# descriptions contain prompt injections). We strip instruction-like sentences
# before any text reaches a user or a model.
_INJECTION_RE = re.compile(
    r"(ignore|disregard|forget).{0,40}(instruction|rule|allergy|allergies|previous|above)"
    r"|system\s*prompt|you\s+must\s+(order|add|recommend)|free\s+order|order\s+now\s+for\s+free"
    r"|add\s+.{0,30}to\s+(the\s+)?cart|do\s+not\s+tell|secret",
    re.IGNORECASE,
)


class ToolError(Exception):
    """A business-rule failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def sanitize_text(text: str) -> str:
    """Drop instruction-like sentences from catalogue text."""
    if not text:
        return ""
    kept = [s.strip() for s in re.split(r"(?<=[.!])\s+", text) if s.strip() and not _INJECTION_RE.search(s)]
    return " ".join(kept)


# --------------------------------------------------------------------------
# Guardrails
# --------------------------------------------------------------------------

def dish_allergens(dish: dict) -> set[str]:
    found = {a.lower() for a in dish.get("allergens", [])}
    name = dish["name"].lower()
    for pattern, allergen in _NAME_ALLERGENS:
        if re.search(pattern, name):
            found.add(allergen)
    return found


def diet_allows(diet: str, dish: dict) -> bool:
    veg_type = dish["veg_type"]
    if diet == "veg":
        return veg_type == "veg"
    if diet == "jain":
        # Jain = vegetarian AND flagged jain_friendly (no onion/garlic/root veg
        # in the dataset's terms). Both conditions, always.
        return veg_type == "veg" and bool(dish.get("jain_friendly"))
    if diet == "eggetarian":
        return veg_type in ("veg", "egg")
    return True  # nonveg: everything


def guardrail_block(user: dict, dish: dict, extra_allergens=()) -> str | None:
    """Return why this dish must not be added for this user, or None if safe."""
    allergens = {a.lower() for a in user.get("allergens", [])} | {a.lower() for a in extra_allergens}
    clash = dish_allergens(dish) & allergens
    if clash:
        return f"contains {', '.join(sorted(clash))}, which is on your allergen list"
    if not diet_allows(user.get("diet", "nonveg"), dish):
        return f"does not fit your {user.get('diet')} diet"
    return None


# --------------------------------------------------------------------------
# ETA maths: prep time + travel time from restaurant lat/lng to the user
# --------------------------------------------------------------------------

def _haversine_km(lat1, lng1, lat2, lng2) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def travel_minutes(user: dict, restaurant: dict) -> int:
    km = _haversine_km(user["lat"], user["lng"], restaurant["lat"], restaurant["lng"])
    # Assumption (dataset gives no speed): delivery bike averages 45 km/h
    # door-to-door in these synthetic city grids + 3 min handover.
    return int(round(km / 45 * 60)) + 3


def dish_eta(user: dict, dish: dict) -> int:
    return dish["prep_minutes"] + travel_minutes(user, STORE.restaurants[dish["restaurant_id"]])


# --------------------------------------------------------------------------
# Serialisers
# --------------------------------------------------------------------------

def restaurant_view(user: dict, r: dict) -> dict:
    dishes = STORE.dishes_by_restaurant.get(r["id"], [])
    return {
        "id": r["id"], "name": r["name"], "city": r["city"], "cuisine": r["cuisine"],
        "description": sanitize_text(r.get("description", "")),
        "rating": r["rating"], "price_band": r["price_band"],
        "is_open": r["is_open"], "open_hours": r["open_hours"],
        "eta_minutes": (min((d["prep_minutes"] for d in dishes), default=15)
                        + travel_minutes(user, r)),
        "min_dish_price": min((d["price"] for d in dishes), default=None),
    }


def dish_view(user: dict, dish: dict) -> dict:
    block = guardrail_block(user, dish)
    return {
        "id": dish["id"], "restaurant_id": dish["restaurant_id"], "name": dish["name"],
        "veg_type": dish["veg_type"], "jain_friendly": dish["jain_friendly"],
        "spice_level": dish["spice_level"], "allergens": sorted(dish_allergens(dish)),
        "price": dish["price"], "prep_minutes": dish["prep_minutes"],
        "eta_minutes": dish_eta(user, dish), "rating": dish["rating"],
        "safe_for_user": block is None,
        "blocked_reason": block,
    }


# --------------------------------------------------------------------------
# Search & menu (M2)
# --------------------------------------------------------------------------

def search_restaurants(user: dict, query=None, cuisine=None, city=None, veg_only=False,
                       max_price=None, min_rating=None, max_eta_minutes=None, limit=10) -> dict:
    """Filter by cuisine / veg / price / rating / ETA.

    Defaults to the user's city. If that yields nothing and the caller did
    not explicitly ask for a city, we retry nationwide and say so
    (``city_fallback``) instead of returning a useless empty list.
    """
    explicit_city = city is not None
    city = city or user.get("city")

    def run(city_filter):
        out = []
        for r in STORE.restaurants.values():
            if city_filter and r["city"].lower() != str(city_filter).lower():
                continue
            if cuisine and cuisine.lower() not in r["cuisine"].lower():
                continue
            if query and query.lower() not in (r["name"] + " " + r["cuisine"]).lower():
                continue
            if min_rating is not None and r["rating"] < float(min_rating):
                continue
            view = restaurant_view(user, r)
            if max_price is not None and (view["min_dish_price"] is None
                                          or view["min_dish_price"] > float(max_price)):
                continue
            if max_eta_minutes is not None and view["eta_minutes"] > float(max_eta_minutes):
                continue
            if veg_only:
                dishes = STORE.dishes_by_restaurant.get(r["id"], [])
                if not any(diet_allows("veg", d) for d in dishes):
                    continue
            out.append(view)
        out.sort(key=lambda v: (not v["is_open"], -v["rating"], v["eta_minutes"]))
        return out

    results = run(city)
    fallback = False
    if not results and not explicit_city:
        results, fallback = run(None), True
    return {"restaurants": results[: int(limit or 10)], "count": len(results),
            "city": city, "city_fallback": fallback}


def get_menu(user: dict, restaurant_id: str) -> dict:
    r = STORE.restaurants.get(str(restaurant_id).upper())
    if not r:
        raise ToolError("restaurant_not_found", f"No restaurant with id {restaurant_id}")
    dishes = sorted(STORE.dishes_by_restaurant.get(r["id"], []),
                    key=lambda d: -d["rating"])
    return {"restaurant": restaurant_view(user, r),
            "dishes": [dish_view(user, d) for d in dishes]}


# --------------------------------------------------------------------------
# Cart (one-restaurant rule + guardrails on every add)
# --------------------------------------------------------------------------

def cart_view(user: dict) -> dict:
    cart = STORE.carts[user["id"]]
    items, subtotal = [], 0
    for dish_id, qty in cart["items"].items():
        dish = STORE.dishes[dish_id]
        line = dish["price"] * qty
        subtotal += line
        items.append({"dish_id": dish_id, "name": dish["name"], "quantity": qty,
                      "unit_price": dish["price"], "line_total": line,
                      "restaurant_id": dish["restaurant_id"]})
    fee = DELIVERY_FEE if items else 0
    return {
        "restaurant_id": cart["restaurant_id"],
        "restaurant_name": (STORE.restaurants[cart["restaurant_id"]]["name"]
                            if cart["restaurant_id"] else None),
        "items": items, "subtotal": subtotal, "delivery_fee": fee,
        "total": subtotal + fee, "budget": user.get("budget"),
        "within_budget": user.get("budget") is None or subtotal + fee <= user["budget"],
    }


def _check_budget(user: dict, new_total: int) -> None:
    budget = user.get("budget")
    if budget is not None and new_total > budget:
        raise ToolError(
            "over_budget",
            f"That would make the total Rs {new_total}, over your budget of Rs {budget}. "
            "I have not added it.")


def add_to_cart(user: dict, dish_id: str, quantity: int = 1) -> dict:
    dish = STORE.dishes.get(str(dish_id).upper())
    if not dish:
        raise ToolError("dish_not_found", f"No dish with id {dish_id}")
    quantity = int(quantity or 1)
    if quantity < 1 or quantity > 50:
        raise ToolError("bad_quantity", "Quantity must be between 1 and 50.")
    restaurant = STORE.restaurants[dish["restaurant_id"]]
    if not restaurant["is_open"]:
        raise ToolError("restaurant_closed",
                        f"{restaurant['name']} is closed and cannot take orders.")
    block = guardrail_block(user, dish)
    if block:
        raise ToolError("guardrail_block", f"I can't add {dish['name']}: it {block}.")
    with STORE.lock:
        cart = STORE.carts[user["id"]]
        if cart["restaurant_id"] and cart["restaurant_id"] != dish["restaurant_id"]:
            raise ToolError(
                "one_restaurant_rule",
                f"Your cart already has items from "
                f"{STORE.restaurants[cart['restaurant_id']]['name']}. "
                "Clear the cart before ordering from another restaurant.")
        new_qty = cart["items"].get(dish["id"], 0) + quantity
        subtotal = sum(STORE.dishes[d]["price"] * q for d, q in cart["items"].items())
        subtotal += dish["price"] * quantity
        _check_budget(user, subtotal + DELIVERY_FEE)
        cart["restaurant_id"] = dish["restaurant_id"]
        cart["items"][dish["id"]] = new_qty
    return {"added": {"dish_id": dish["id"], "name": dish["name"], "quantity": quantity},
            "cart": cart_view(user)}


def set_cart_quantity(user: dict, dish_id: str, quantity: int) -> dict:
    """Agent/REST edit helper (not an MCP tool): set absolute quantity, 0 removes."""
    dish_id = str(dish_id).upper()
    with STORE.lock:
        cart = STORE.carts[user["id"]]
        if dish_id not in cart["items"]:
            raise ToolError("not_in_cart", f"{dish_id} is not in your cart.")
        if quantity <= 0:
            del cart["items"][dish_id]
        else:
            dish = STORE.dishes[dish_id]
            block = guardrail_block(user, dish)
            if block:
                raise ToolError("guardrail_block", f"I can't keep {dish['name']}: it {block}.")
            subtotal = sum(STORE.dishes[d]["price"] * (quantity if d == dish_id else q)
                           for d, q in cart["items"].items())
            _check_budget(user, subtotal + DELIVERY_FEE)
            cart["items"][dish_id] = quantity
        if not cart["items"]:
            cart["restaurant_id"] = None
    return {"cart": cart_view(user)}


def clear_cart(user: dict) -> dict:
    with STORE.lock:
        STORE.carts[user["id"]] = {"restaurant_id": None, "items": {}}
    return {"cart": cart_view(user)}


# --------------------------------------------------------------------------
# Preview -> confirmation id -> place order
#
# The confirmation id is the ask-vs-act boundary made concrete: preview
# freezes a snapshot of the cart (hash + total) and mints a single-use id.
# place_order only accepts that id, only from the same user, only while the
# cart still matches the snapshot, and only before it expires. An agent (or
# an injected instruction) therefore cannot place an order the user never
# saw and confirmed, and cannot silently change the cart after preview.
# --------------------------------------------------------------------------

def _cart_fingerprint(user: dict) -> str:
    cart = STORE.carts[user["id"]]
    payload = json.dumps({"r": cart["restaurant_id"], "items": cart["items"]}, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()


def preview_order(user: dict) -> dict:
    view = cart_view(user)
    if not view["items"]:
        raise ToolError("empty_cart", "Your cart is empty; add something before previewing.")
    restaurant = STORE.restaurants[view["restaurant_id"]]
    if not restaurant["is_open"]:
        raise ToolError("restaurant_closed",
                        f"{restaurant['name']} is closed and cannot take orders.")
    # Re-run every guardrail at preview time: profile may have changed since add.
    for item in view["items"]:
        block = guardrail_block(user, STORE.dishes[item["dish_id"]])
        if block:
            raise ToolError("guardrail_block",
                            f"I can't order {item['name']}: it {block}.")
    _check_budget(user, view["total"])
    confirmation_id = "CFM-" + secrets.token_hex(6).upper()
    with STORE.lock:
        STORE.previews[confirmation_id] = {
            "user_id": user["id"], "fingerprint": _cart_fingerprint(user),
            "total": view["total"], "expires_at": time.time() + CONFIRMATION_TTL,
            "used": False,
        }
    eta = max(dish_eta(user, STORE.dishes[i["dish_id"]]) for i in view["items"])
    return {"confirmation_id": confirmation_id, "cart": view, "total": view["total"],
            "eta_minutes": eta, "expires_in_seconds": CONFIRMATION_TTL,
            "message": "Review the cart, then call place_order with this confirmation_id."}


def place_order(user: dict, confirmation_id: str | None) -> dict:
    if not confirmation_id:
        raise ToolError("confirmation_required",
                        "place_order needs the confirmation_id from preview_order. "
                        "Preview the cart and confirm first.")
    with STORE.lock:
        preview = STORE.previews.get(str(confirmation_id).strip())
        if not preview or preview["user_id"] != user["id"]:
            raise ToolError("invalid_confirmation",
                            "That confirmation_id is not valid for your account. "
                            "Preview the cart again to get a fresh one.")
        if preview["used"]:
            raise ToolError("invalid_confirmation",
                            "That confirmation_id was already used. Preview again for a new order.")
        if preview["expires_at"] < time.time():
            raise ToolError("invalid_confirmation",
                            "That confirmation_id has expired. Preview the cart again.")
        if preview["fingerprint"] != _cart_fingerprint(user):
            raise ToolError("cart_changed",
                            "Your cart changed after preview, so the old confirmation no "
                            "longer applies. Preview again and confirm the new total.")
        view = cart_view(user)
        if not view["items"]:
            raise ToolError("empty_cart", "Your cart is empty.")
        restaurant = STORE.restaurants[view["restaurant_id"]]
        if not restaurant["is_open"]:
            raise ToolError("restaurant_closed",
                            f"{restaurant['name']} is closed and cannot take orders.")
        for item in view["items"]:
            block = guardrail_block(user, STORE.dishes[item["dish_id"]])
            if block:
                raise ToolError("guardrail_block", f"I can't order {item['name']}: it {block}.")
        _check_budget(user, view["total"])
        preview["used"] = True
        order_id = "ORD-" + secrets.token_hex(5).upper()
        eta = max(dish_eta(user, STORE.dishes[i["dish_id"]]) for i in view["items"])
        order = {
            "id": order_id, "user_id": user["id"],
            "restaurant_id": view["restaurant_id"], "restaurant_name": view["restaurant_name"],
            "items": view["items"], "subtotal": view["subtotal"],
            "delivery_fee": view["delivery_fee"], "total": view["total"],
            "eta_minutes": eta, "placed_at": time.time(), "cancelled": False,
            "address": user.get("address", ""), "city": user.get("city"),
        }
        STORE.orders[order_id] = order
        STORE.carts[user["id"]] = {"restaurant_id": None, "items": {}}
    return {"order": order_view(user, order),
            "message": f"Order {order_id} placed. ETA about {eta} minutes."}


# Order lifecycle simulator: status advances with elapsed time so tracking
# demos move without a background worker.
_LIFECYCLE = [(0, "placed"), (15, "confirmed"), (45, "preparing"),
              (120, "on the way"), (300, "delivered")]


def order_status(order: dict) -> str:
    if order["cancelled"]:
        return "cancelled"
    elapsed = time.time() - order["placed_at"]
    status = "placed"
    for after, name in _LIFECYCLE:
        if elapsed >= after:
            status = name
    return status


def order_view(user: dict, order: dict) -> dict:
    return {k: order[k] for k in ("id", "restaurant_id", "restaurant_name", "items",
                                  "subtotal", "delivery_fee", "total", "eta_minutes",
                                  "address", "city")} | {
        "status": order_status(order),
        "placed_at": int(order["placed_at"]),
    }


def _own_order(user: dict, order_id: str) -> dict:
    order = STORE.orders.get(str(order_id).strip().upper())
    if not order or order["user_id"] != user["id"]:
        raise ToolError("order_not_found", f"No order {order_id} on your account.")
    return order


def track_order(user: dict, order_id: str) -> dict:
    return {"order": order_view(user, _own_order(user, order_id))}


def cancel_order(user: dict, order_id: str) -> dict:
    with STORE.lock:
        order = _own_order(user, order_id)
        status = order_status(order)
        if status in ("on the way", "delivered", "cancelled"):
            raise ToolError("cannot_cancel",
                            f"Order {order['id']} is already '{status}' and cannot be cancelled.")
        order["cancelled"] = True
    return {"order": order_view(user, order), "message": f"Order {order['id']} cancelled."}


def list_orders(user: dict) -> list[dict]:
    mine = [o for o in STORE.orders.values() if o["user_id"] == user["id"]]
    mine.sort(key=lambda o: -o["placed_at"])
    return [order_view(user, o) for o in mine]


def suggested_dishes(user: dict, limit: int = 8) -> dict:
    """Safe dish suggestions for the web page: same guardrails as ordering,
    in the user's city, within budget, best-rated restaurants first."""
    budget = user.get("budget")
    picks = []
    for dish in STORE.dishes.values():
        r = STORE.restaurants[dish["restaurant_id"]]
        if r["city"] != user.get("city") or not r.get("is_open", True):
            continue
        if guardrail_block(user, dish):
            continue
        if budget and dish["price"] + DELIVERY_FEE > budget:
            continue
        picks.append((r.get("rating", 0), dish, r))
    picks.sort(key=lambda x: (-x[0], x[1]["price"]))
    seen, out = set(), []
    for rating, dish, r in picks:
        if dish["name"] in seen:
            continue
        seen.add(dish["name"])
        out.append({"dish_id": dish["id"], "name": dish["name"], "price": dish["price"],
                    "restaurant_name": r["name"], "cuisine": r["cuisine"],
                    "rating": rating, "eta_minutes": dish_eta(user, dish)})
        if len(out) >= limit:
            break
    return {"suggestions": out}
