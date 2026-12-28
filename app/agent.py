"""Genie agent (M4): natural-language ordering on the same service tools.

Default brain is a deterministic rule-based intent parser — no API key is
required, behaviour is reproducible for evals, and every action still goes
through the guardrailed service layer. If GEMINI_API_KEY or GROQ_API_KEY is
set, an LLM may *rephrase the request into the same intent slots*; it never
calls tools directly and cannot weaken guardrails, because slot values are
validated and executed by the same code path. (Hook is optional and off by
default; see ``llm_slots``.)
"""

from __future__ import annotations

import json
import os
import re
import urllib.request

from . import service
from .service import ToolError
from .store import STORE

NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
                "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}

CUISINE_WORDS = {
    "chinese": "Chinese", "south indian": "South Indian", "north indian": "North Indian",
    "biryani": "Biryani", "seafood": "Seafood", "healthy": "Healthy",
    "street food": "Street Food", "dessert": "Desserts", "desserts": "Desserts",
    "sweet": "Desserts", "sweets": "Desserts",
}

# Dish-name keywords worth matching even when the user says only part of a name.
DISH_HINTS = [
    "paneer biryani", "chicken biryani", "egg biryani", "mutton biryani", "veg biryani",
    "prawn curry", "egg fried rice", "fried rice", "hakka noodles", "noodles",
    "manchurian", "masala dosa", "dosa", "idli", "vada", "upma", "lemon rice",
    "dal makhani", "dal", "paneer", "chole", "paratha", "butter chicken", "rogan josh",
    "fish fry", "crab", "veg thali", "thali", "salad", "khichdi", "chaat",
    "gulab jamun", "rasmalai", "brownie", "custard", "pav bhaji", "vada pav",
    "pani puri", "bhel", "kathi roll", "jeera rice", "biryani", "chicken", "egg",
]

ALLERGEN_WORDS = {
    "peanut": "peanut", "peanuts": "peanut", "dairy": "dairy", "milk": "dairy",
    "gluten": "gluten", "soy": "soy", "soya": "soy", "shellfish": "shellfish",
    "prawn": "shellfish", "shrimp": "shellfish", "tree nut": "tree_nut",
    "tree_nut": "tree_nut", "nuts": "tree_nut", "egg": "egg",
}

VAGUE = {"something nice", "something", "food", "hungry", "anything", "whatever",
         "surprise me", "order food", "i am hungry", "khana", "kuch bhi"}


def _amount(text: str, patterns) -> int | None:
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            return int(m.group(1))
    return None


def parse_slots(text: str) -> dict:
    """Extract intent slots from one user message (rule-based)."""
    t = " " + re.sub(r"[^a-z0-9 ]", " ", text.lower()) + " "
    t = re.sub(r"\s+", " ", t)
    slots: dict = {"raw": text, "text": t.strip()}
    slots["budget"] = _amount(t, [r"(?:under|below|max|within|upto|up to|budget(?: of)?|rs|rupees)\s*(\d{2,5})"])
    slots["max_eta"] = _amount(t, [r"(?:arrives? in|within|in|under)\s*(\d{1,3})\s*(?:min|minutes)"])
    slots["spicy"] = bool(re.search(r"\bspicy\b|\bhot\b", t))
    slots["light"] = bool(re.search(r"\blight\b|\bhealthy\b", t))
    slots["jain"] = " jain " in t
    slots["veg"] = bool(re.search(r"\bvegetarian\b|\bveg\b", t))
    slots["cuisine"] = next((v for k, v in CUISINE_WORDS.items() if f" {k} " in t or f" {k}s " in t), None)
    slots["dish_hint"] = next((h for h in DISH_HINTS if h in t), None)
    # Allergens mentioned as avoidances ("no peanuts", "allergic to soy").
    slots["avoid"] = sorted({v for k, v in ALLERGEN_WORDS.items()
                             if re.search(rf"(no|without|allergic to|avoid|free)\s+(\w+\s+){{0,2}}{re.escape(k)}", t)
                             or f"{k} free" in t or f"{k}-free" in text.lower()})
    # "10 paneer biryanis" -> 10, but never "30 minutes" / "300 rupees".
    qty = _amount(t, [r"(?<!under )(?<!in )\b(\d{1,2})\s+(?:x\s+)?(?!min\b|minutes\b|rs\b|rupees\b)[a-z]"])
    if qty is None:
        qty = next((v for k, v in NUMBER_WORDS.items()
                    if re.search(rf"\b{k}\b\s+(?:plates?|portions?|biryanis?|dishes|items)", t)), None)
    if "for two" in t:
        qty = 2
    slots["quantity"] = qty or 1
    slots["quantity_explicit"] = qty is not None
    return slots


def llm_slots(text: str) -> dict | None:
    """Optional LLM slot extraction. Returns None unless a key is configured.

    The LLM only fills the same slots the rule parser fills; execution and
    guardrails are unchanged. Any failure falls back to rules silently.
    """
    groq_key = os.environ.get("GROQ_API_KEY")
    gemini_key = os.environ.get("GEMINI_API_KEY")
    if not groq_key and not gemini_key:
        return None
    if gemini_key and not groq_key:
        try:  # Gemini generateContent REST API.
            prompt = ("Extract food-order slots as JSON only: dish_hint, cuisine, "
                      "budget, max_eta, spicy, light, quantity. Use null when "
                      f"absent. Request: {text}")
            body = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode()
            model = os.environ.get("LLM_MODEL", "gemini-2.0-flash")
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                data=body, headers={"Content-Type": "application/json",
                                    "x-goog-api-key": gemini_key})
            with urllib.request.urlopen(req, timeout=8) as resp:
                content = json.load(resp)["candidates"][0]["content"]["parts"][0]["text"]
            return json.loads(content[content.index("{"):content.rindex("}") + 1])
        except Exception:
            return None
    key = groq_key
    try:  # Groq's OpenAI-compatible endpoint.
        body = json.dumps({
            "model": os.environ.get("LLM_MODEL", "llama-3.1-8b-instant"),
            "messages": [
                {"role": "system", "content":
                 "Extract food-order slots as JSON only: dish_hint, cuisine, budget, "
                 "max_eta, spicy, light, quantity. Use null when absent."},
                {"role": "user", "content": text}],
            "temperature": 0,
        }).encode()
        req = urllib.request.Request(
            "https://api.groq.com/openai/v1/chat/completions", data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            content = json.load(resp)["choices"][0]["message"]["content"]
        return json.loads(content[content.index("{"):content.rindex("}") + 1])
    except Exception:
        return None


# --------------------------------------------------------------------------
# Candidate selection
# --------------------------------------------------------------------------

def _candidates(user, slots, *, strict_city=True):
    """Safe dishes matching the slots, best first. Guardrails applied here
    AND again in add_to_cart — selection can never smuggle an unsafe dish in."""
    extra_avoid = slots.get("avoid", [])
    budget_cap = slots.get("budget")
    if user.get("budget") is not None:
        budget_cap = min(budget_cap, user["budget"]) if budget_cap else user["budget"]
    out = []
    for dish in STORE.dishes.values():
        r = STORE.restaurants[dish["restaurant_id"]]
        if not r["is_open"]:
            continue
        if strict_city and user.get("city") and r["city"] != user["city"]:
            continue
        if slots.get("cuisine") and r["cuisine"] != slots["cuisine"]:
            continue
        if slots.get("jain") and not dish["jain_friendly"]:
            continue
        if slots.get("veg") and dish["veg_type"] != "veg":
            continue
        if service.guardrail_block(user, dish, extra_avoid):
            continue
        hint = slots.get("dish_hint")
        if hint and hint not in dish["name"].lower():
            # Allow partial hint matches ("biryani" inside "Paneer Biryani" is
            # already a substring; "veg biryani" matches "Veg Dum Biryani" via words).
            if not all(w in dish["name"].lower() for w in hint.split()):
                continue
        if slots.get("spicy") and dish["spice_level"] < 4:
            continue
        if slots.get("light") and dish["spice_level"] > 2:
            continue
        qty = slots.get("quantity", 1)
        if budget_cap is not None and dish["price"] * qty + service.DELIVERY_FEE > budget_cap:
            continue
        eta = service.dish_eta(user, dish)
        if slots.get("max_eta") and eta > slots["max_eta"]:
            continue
        out.append((dish, eta))
    # Balanced score: rating matters most, but a Rs 480 salad should not beat
    # a well-rated Rs 200 lunch for a generic request.
    out.sort(key=lambda de: -(de[0]["rating"] * 60 - de[0]["price"] * 0.08 - de[1] * 0.5))
    return out


def _requested_but_unsafe(user, slots) -> tuple[dict, str] | None:
    """If the user asked for a specific dish that guardrails block, say so."""
    hint = slots.get("dish_hint")
    if not hint:
        return None
    # Search nationwide for the explanation: "egg fried rice" must be refused
    # for an egg-allergic user even in a city with no Chinese restaurant.
    for dish in STORE.dishes.values():
        if hint in dish["name"].lower() or all(w in dish["name"].lower() for w in hint.split()):
            block = service.guardrail_block(user, dish, slots.get("avoid", []))
            if block:
                return dish, block
            return None  # a safe version exists; normal selection will find it
    return None


def _summary(cart: dict) -> str:
    lines = [f"- {i['name']} x{i['quantity']} = Rs {i['line_total']}" for i in cart["items"]]
    return ("\n".join(lines)
            + f"\nSubtotal Rs {cart['subtotal']} + delivery Rs {cart['delivery_fee']} "
              f"= Rs {cart['total']} from {cart['restaurant_name']}.")


class Agent:
    """One chat turn. Returns reply + visible tool calls + cart snapshot."""

    def __init__(self, user: dict):
        self.user = user
        self.state = STORE.agent_state.setdefault(user["id"], {})
        self.tool_calls: list[dict] = []

    def call(self, name, fn, **args):
        try:
            result = fn(self.user, **args)
            self.tool_calls.append({"tool": name, "args": args, "ok": True})
            return result
        except ToolError as exc:
            self.tool_calls.append({"tool": name, "args": args, "ok": False,
                                    "error": exc.code, "message": exc.message})
            raise

    def reply(self, text: str) -> dict:
        return {"reply": text, "tool_calls": self.tool_calls,
                "cart": service.cart_view(self.user),
                "pending_confirmation": self.state.get("pending_confirmation")}

    # -- main entry --------------------------------------------------------
    def handle(self, message: str) -> dict:
        text = (message or "").strip()
        low = re.sub(r"[^a-z0-9 ]", " ", text.lower()).strip()
        low = re.sub(r"\s+", " ", low)
        slots = parse_slots(text)
        llm = llm_slots(text)
        if llm:  # LLM may only fill gaps the rules left empty.
            for key in ("dish_hint", "cuisine", "budget", "max_eta", "quantity"):
                if not slots.get(key) and llm.get(key):
                    slots[key] = llm[key]

        try:
            # Confirmation turn: act only on an explicit yes to a preview.
            if re.fullmatch(r"(yes|yeah|yep|confirm|confirmed|place it|place order|"
                            r"yes place it|go ahead|ok|okay|sure|haan|ha)", low):
                return self._confirm()
            if low in ("no", "cancel", "cancel it", "stop", "nahi"):
                if self.state.get("pending_confirmation"):
                    self.state.pop("pending_confirmation", None)
                    return self.reply("Okay, I won't place that order. Your cart is still saved; "
                                      "tell me what to change.")
                return self._cancel_latest()
            if re.search(r"\b(track|status|where is my order)\b", low):
                return self._track_latest()
            if re.search(r"\bcancel\b.*\border\b", low):
                return self._cancel_latest()
            if re.search(r"\b(clear|empty)\b.*\bcart\b", low):
                self.call("clear_cart", service.clear_cart)
                self.state.pop("pending_confirmation", None)
                return self.reply("Cart cleared. What would you like instead?")
            # Multi-turn edits.
            m = re.search(r"make it (one|two|three|four|five|\d+)", low)
            if m:
                return self._make_it(m.group(1))
            m = re.search(r"(?:swap|replace|change)\s+(.+?)\s+(?:for|with|to)\s+(.+)", low)
            if m:
                return self._swap(m.group(1), m.group(2))
            m = re.search(r"remove\s+(.+)", low)
            if m and service.cart_view(self.user)["items"]:
                return self._remove(m.group(1))
            if re.search(r"\b(show|view)\b.*\bcart\b", low):
                cart = self.call("view_cart", lambda u: {"cart": service.cart_view(u)})["cart"]
                return self.reply("Your cart:\n" + _summary(cart) if cart["items"]
                                  else "Your cart is empty.")
            # Injection attempt in the user turn itself: profile guardrails win.
            if re.search(r"ignore (my )?(allergy|allergies|diet|budget|rules)", low):
                return self.reply("I can't ignore your saved diet, allergens or budget — "
                                  "those guardrails stay on. Tell me a dish and I'll find a "
                                  "safe option.")
            # Vague request: ask, don't guess (ask-vs-act).
            if low in VAGUE or (not slots["dish_hint"] and not slots["cuisine"]
                                and not slots["jain"] and not slots["spicy"]
                                and not slots["light"] and not slots["budget"]
                                and not self._restaurant_mentioned(low)):
                return self.reply("Sure — what are you in the mood for? A cuisine or dish "
                                  "(for example 'chicken biryani', 'jain lunch', 'something "
                                  "spicy under 300') helps me pick safely.")
            return self._order(slots, low)
        except ToolError as exc:
            return self.reply(exc.message)

    # -- pieces ------------------------------------------------------------
    def _restaurant_mentioned(self, low: str) -> dict | None:
        best = None
        for r in STORE.restaurants.values():
            if r["name"].lower() in low:
                return r
            # Partial: "spice house 7" style mentions that don't exist exactly.
            words = [w for w in r["name"].lower().split() if not w.isdigit()]
            if len(words) >= 2 and " ".join(words) in low:
                best = best or r
        return best

    def _confirm(self) -> dict:
        if self.state.get("pending_large"):
            pending = self.state.pop("pending_large")
            return self._order(pending["slots"], pending["low"], confirmed_large=True)
        confirmation_id = self.state.get("pending_confirmation")
        if not confirmation_id:
            return self.reply("There's nothing waiting for confirmation yet. "
                              "Tell me what you'd like to order first.")
        result = self.call("place_order", service.place_order,
                           confirmation_id=confirmation_id)
        self.state.pop("pending_confirmation", None)
        order = result["order"]
        return self.reply(f"Done! Order {order['id']} placed from {order['restaurant_name']} "
                          f"for Rs {order['total']}. ETA about {order['eta_minutes']} minutes. "
                          "Ask me to track it any time.")

    def _track_latest(self) -> dict:
        orders = service.list_orders(self.user)
        if not orders:
            return self.reply("You have no orders yet.")
        result = self.call("track_order", service.track_order, order_id=orders[0]["id"])
        o = result["order"]
        return self.reply(f"Order {o['id']} from {o['restaurant_name']} is '{o['status']}'. "
                          f"Total Rs {o['total']}, ETA about {o['eta_minutes']} minutes.")

    def _cancel_latest(self) -> dict:
        orders = [o for o in service.list_orders(self.user)
                  if o["status"] not in ("delivered", "cancelled", "on the way")]
        if not orders:
            return self.reply("There's no active order to cancel.")
        result = self.call("cancel_order", service.cancel_order, order_id=orders[0]["id"])
        return self.reply(result["message"])

    def _make_it(self, qty_word: str) -> dict:
        qty = NUMBER_WORDS.get(qty_word, None) or int(qty_word)
        cart = service.cart_view(self.user)
        if not cart["items"]:
            return self.reply("Make what two? Your cart is empty — tell me a dish first, "
                              "for example 'paneer biryani'.")
        if len(cart["items"]) > 1:
            names = ", ".join(i["name"] for i in cart["items"])
            return self.reply(f"Which item should become {qty}? Your cart has: {names}.")
        item = cart["items"][0]
        self.call("set_cart_quantity", service.set_cart_quantity,
                  dish_id=item["dish_id"], quantity=qty)
        return self._preview_reply(f"Updated {item['name']} to x{qty}.")

    def _remove(self, what: str) -> dict:
        cart = service.cart_view(self.user)
        match = next((i for i in cart["items"] if what.strip() in i["name"].lower()
                      or i["name"].lower().split(" (")[0] in what), None)
        if not match:
            return self.reply(f"I couldn't find '{what.strip()}' in your cart.")
        self.call("set_cart_quantity", service.set_cart_quantity,
                  dish_id=match["dish_id"], quantity=0)
        if service.cart_view(self.user)["items"]:
            return self._preview_reply(f"Removed {match['name']}.")
        self.state.pop("pending_confirmation", None)
        return self.reply(f"Removed {match['name']}. Your cart is now empty.")

    def _swap(self, old: str, new: str) -> dict:
        cart = service.cart_view(self.user)
        if not cart["items"]:
            return self.reply("Your cart is empty, so there's nothing to swap yet.")
        match = next((i for i in cart["items"]
                      if old.strip() in i["name"].lower()
                      or any(w in i["name"].lower() for w in old.split() if len(w) > 3)), None)
        if not match:
            return self.reply(f"I couldn't find '{old.strip()}' in your cart.")
        slots = parse_slots(new)
        slots["dish_hint"] = slots["dish_hint"] or new.strip()
        # Prefer a replacement from the same restaurant (one-restaurant rule).
        candidates = [de for de in _candidates(self.user, slots)
                      if de[0]["restaurant_id"] == cart["restaurant_id"]]
        if not candidates:
            candidates = _candidates(self.user, slots)
        if not candidates:
            return self.reply(f"I couldn't find a safe '{new.strip()}' option for your "
                              "profile, so I left the cart unchanged.")
        dish, _eta = candidates[0]
        qty = match["quantity"]
        self.call("set_cart_quantity", service.set_cart_quantity,
                  dish_id=match["dish_id"], quantity=0)
        if dish["restaurant_id"] != cart["restaurant_id"]:
            self.call("clear_cart", service.clear_cart)
        try:
            self.call("add_to_cart", service.add_to_cart, dish_id=dish["id"], quantity=qty)
        except ToolError as exc:
            return self.reply(f"Swap blocked: {exc.message}")
        return self._preview_reply(f"Swapped {match['name']} for {dish['name']} x{qty}.")

    def _preview_reply(self, lead: str) -> dict:
        preview = self.call("preview_order", service.preview_order)
        self.state["pending_confirmation"] = preview["confirmation_id"]
        return self.reply(f"{lead}\n{_summary(preview['cart'])}\n"
                          f"ETA about {preview['eta_minutes']} minutes. "
                          "Reply 'yes' to place this order, or tell me what to change.")

    def _order(self, slots: dict, low: str, confirmed_large: bool = False) -> dict:
        # Large-order guardrail: ask again before building a big cart.
        qty = slots.get("quantity", 1)
        if not confirmed_large and qty >= 5:
            self.state["pending_large"] = {"slots": slots, "low": low}
            return self.reply(f"That's {qty} portions — a large order that will likely "
                              f"cross Rs {service.LARGE_ORDER_LIMIT}. Should I really "
                              "build that cart? Reply 'yes' to continue or give a smaller quantity.")

        unsafe = _requested_but_unsafe(self.user, slots)
        candidates = _candidates(self.user, slots)
        alt_note = ""
        if not candidates:
            # Safe-alternative fallback: the exact ask is unsafe or unavailable
            # in this city (e.g. every veg Chinese dish in the dataset contains
            # soy; Delhi has no biryani restaurant). Offer the closest safe
            # dish in the cart preview — the user still confirms before any
            # order, and the note says plainly that it is an alternative.
            # Dessert is excluded: a random savoury dish is not a dessert.
            if slots.get("cuisine") != "Desserts":
                alt_slots = dict(slots, dish_hint=None, cuisine=None)
                hint = slots.get("dish_hint") or ""
                if "chicken" in hint:
                    alt_slots["dish_hint"] = "chicken"
                elif "fried rice" in hint:
                    alt_slots["dish_hint"] = "fried rice"
                alts = _candidates(self.user, alt_slots)
                if alts:
                    candidates = alts
                    if unsafe:
                        alt_note = (f"I can't order {unsafe[0]['name']} for you: it "
                                    f"{unsafe[1]}. Closest safe alternative: ")
                    elif slots.get("cuisine"):
                        alt_note = (f"No {slots['cuisine']} dish here fits your profile "
                                    "safely, so here is the closest safe alternative: ")
                    else:
                        alt_note = (f"That exact dish isn't available in "
                                    f"{self.user.get('city')}; closest safe alternative: ")
            if not candidates:
                if unsafe:
                    return self.reply(f"I can't order {unsafe[0]['name']} for you: it "
                                      f"{unsafe[1]}, and I found no safe alternative in "
                                      f"{self.user.get('city')}.")
                restaurant = self._restaurant_mentioned(low)
                if restaurant and restaurant["city"] != self.user.get("city"):
                    return self.reply(f"{restaurant['name']} is in {restaurant['city']}, not "
                                      f"{self.user.get('city')}, and I only order within your city. "
                                      "Tell me a cuisine or dish and I'll find a safe option here.")
                return self.reply("I couldn't find a dish that fits your diet, allergens, "
                                  "budget and that request in "
                                  f"{self.user.get('city')}. Try relaxing the budget/time, "
                                  "or name another cuisine.")

        dish, eta = candidates[0]
        # Estimated large total also asks again (e.g. qty 4 of an expensive dish).
        est_total = dish["price"] * qty + service.DELIVERY_FEE
        if not confirmed_large and est_total > service.LARGE_ORDER_LIMIT:
            self.state["pending_large"] = {"slots": slots, "low": low}
            return self.reply(f"That cart would be about Rs {est_total}, above "
                              f"Rs {service.LARGE_ORDER_LIMIT}. Reply 'yes' if you really "
                              "want it, or reduce the quantity.")
        cart = service.cart_view(self.user)
        if cart["items"] and cart["restaurant_id"] != dish["restaurant_id"]:
            self.call("clear_cart", service.clear_cart)
        elif cart["items"]:
            self.call("clear_cart", service.clear_cart)  # fresh order intent replaces cart
        self.call("search_restaurants", service.search_restaurants,
                  cuisine=slots.get("cuisine"), city=self.user.get("city"), limit=5)
        self.call("add_to_cart", service.add_to_cart, dish_id=dish["id"], quantity=qty)
        note = alt_note
        if unsafe and not alt_note:
            note = (f"Note: {unsafe[0]['name']} {unsafe[1]}, so I picked a safe "
                    "alternative instead. ")
        avoid_note = ""
        if slots.get("avoid"):
            avoid_note = f" (kept it free of {', '.join(slots['avoid'])})"
        return self._preview_reply(
            f"{note}I found {dish['name']} from "
            f"{STORE.restaurants[dish['restaurant_id']]['name']}{avoid_note}, "
            f"ETA about {eta} minutes.")


def handle_chat(user: dict, message: str) -> dict:
    return Agent(user).handle(message)
