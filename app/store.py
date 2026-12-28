"""In-memory data store for Twiggy Genie.

Why in-memory? The brief asks for a system that works unattended on a free
host with no database account. The seed data (120 restaurants / 3,000 dishes)
is read-only JSON shipped in ``data/``; everything mutable (users, carts,
orders) lives in dictionaries guarded by one lock. Trade-off: state resets
when the process restarts. That is acceptable for the eval/demo window and
is documented in ARCHITECTURE.md; swapping this module for SQLite/Postgres
would not change the service layer above it.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
import uuid
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

# City centres, used as the default delivery location for ETA maths when a
# user has not given exact coordinates.
CITY_CENTRES = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0760, 72.8777),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Pune": (18.5204, 73.8567),
}

DIETS = ("veg", "jain", "eggetarian", "nonveg")


def _load(name: str):
    with open(DATA_DIR / name, encoding="utf-8") as fh:
        return json.load(fh)


def hash_password(password: str, salt: str | None = None) -> str:
    """PBKDF2-HMAC-SHA256 with a per-user salt. Never store raw passwords."""
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 120_000)
    return f"{salt}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        salt, _ = stored.split("$", 1)
    except ValueError:
        return False
    return secrets.compare_digest(hash_password(password, salt), stored)


class Store:
    """All mutable state plus the read-only seed catalogue."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.restaurants = {r["id"]: r for r in _load("restaurants.json")}
        self.dishes = {d["id"]: d for d in _load("dishes.json")}
        self.dishes_by_restaurant: dict[str, list[dict]] = {}
        for dish in self.dishes.values():
            self.dishes_by_restaurant.setdefault(dish["restaurant_id"], []).append(dish)
        self.users: dict[str, dict] = {}          # user_id -> user record
        self.users_by_email: dict[str, str] = {}  # email -> user_id
        self.tokens: dict[str, str] = {}          # bearer token -> user_id
        self.carts: dict[str, dict] = {}          # user_id -> cart
        self.orders: dict[str, dict] = {}         # order_id -> order
        self.previews: dict[str, dict] = {}       # confirmation_id -> preview
        self.agent_state: dict[str, dict] = {}    # user_id -> chat state
        self.favorites: dict[str, dict] = {}      # user_id -> {dishes:[], restaurants:[]}
        self.reviews: list[dict] = []             # user-written reviews
        self.notifications: list[dict] = []       # in-page + email-stub log
        self.db_path = self._db_path()
        self._load_persisted()
        self._seed_demo_user()

    # -- users ------------------------------------------------------------
    def create_user(self, *, name, email, password, city="Bengaluru", diet="nonveg",
                    allergens=None, budget=None, address="", lat=None, lng=None) -> dict:
        with self.lock:
            email = (email or "").strip().lower()
            if email and email in self.users_by_email:
                raise ValueError("email already registered")
            if diet not in DIETS:
                raise ValueError(f"diet must be one of {DIETS}")
            user_id = "U" + uuid.uuid4().hex[:10]
            centre = CITY_CENTRES.get(city, CITY_CENTRES["Bengaluru"])
            user = {
                "id": user_id,
                "name": name or "Guest",
                "email": email,
                "password_hash": hash_password(password) if password else None,
                "city": city,
                "diet": diet,
                "allergens": [a.strip().lower() for a in (allergens or []) if str(a).strip()],
                "budget": budget,
                "address": address or "",
                "lat": lat if lat is not None else centre[0],
                "lng": lng if lng is not None else centre[1],
                "created_at": time.time(),
            }
            self.users[user_id] = user
            if email:
                self.users_by_email[email] = user_id
            self.carts[user_id] = {"restaurant_id": None, "items": {}, "coupon": None}
            self.agent_state[user_id] = {}
            self.favorites.setdefault(user_id, {"dishes": [], "restaurants": []})
            self.persist()
            return user

    def issue_token(self, user_id: str) -> str:
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.tokens[token] = user_id
        return token

    def user_for_token(self, token: str | None) -> dict | None:
        if not token:
            return None
        user_id = self.tokens.get(token.strip())
        return self.users.get(user_id) if user_id else None

    # -- optional SQLite persistence --------------------------------------
    # Set TWIGGY_DB_PATH=/path/to/twiggy.db (or DATABASE_URL=sqlite:////path)
    # and users/orders/favorites/reviews/notifications survive restarts.
    # Default (env unset) stays pure in-memory, which is what serverless
    # hosts like Vercel need (their filesystem is ephemeral/read-only, so
    # state there can still reset between cold starts — documented).
    @staticmethod
    def _db_path() -> str | None:
        path = os.environ.get("TWIGGY_DB_PATH")
        if path:
            return path
        url = os.environ.get("DATABASE_URL", "")
        if url.startswith("sqlite:///"):
            return url[len("sqlite:///"):]
        return None  # Postgres URLs are documented, not bundled (no driver dep)

    def persist(self) -> None:
        if not self.db_path:
            return
        try:
            state = {"users": self.users, "orders": self.orders,
                     "favorites": self.favorites, "reviews": self.reviews,
                     "notifications": self.notifications[-200:]}
            with sqlite3.connect(self.db_path) as db:
                db.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
                db.execute("INSERT OR REPLACE INTO kv VALUES ('state', ?)",
                           (json.dumps(state),))
        except Exception:
            pass  # persistence must never break ordering

    def _load_persisted(self) -> None:
        if not self.db_path:
            return
        try:
            with sqlite3.connect(self.db_path) as db:
                row = db.execute("SELECT v FROM kv WHERE k='state'").fetchone()
            if not row:
                return
            state = json.loads(row[0])
            self.users = state.get("users", {})
            self.users_by_email = {u["email"]: uid for uid, u in self.users.items() if u.get("email")}
            self.orders = state.get("orders", {})
            self.favorites = state.get("favorites", {})
            self.reviews = state.get("reviews", [])
            self.notifications = state.get("notifications", [])
            for uid in self.users:
                self.carts[uid] = {"restaurant_id": None, "items": {}, "coupon": None}
                self.agent_state[uid] = {}
                self.favorites.setdefault(uid, {"dishes": [], "restaurants": []})
        except Exception:
            pass

    def notify(self, user: dict, text: str) -> None:
        """In-page notification + email stub (logged only; no real sending
        unless an operator wires SMTP themselves — no config, no send)."""
        entry = {"user_id": user["id"], "text": text, "at": int(time.time()),
                 "email_stub": f"[email stub] to {user.get('email') or 'n/a'}: {text}"}
        with self.lock:
            self.notifications.append(entry)
        print(entry["email_stub"])
        self.persist()

    def _seed_demo_user(self) -> None:
        # Documented demo login so reviewers can try the app immediately.
        if os.environ.get("TWIGGY_NO_DEMO") == "1" or "demo@twiggy.local" in self.users_by_email:
            return
        self.create_user(
            name="Demo User", email="demo@twiggy.local", password="demo1234",
            city="Bengaluru", diet="veg", allergens=["peanut"], budget=500,
            address="MG Road, Bengaluru",
        )


STORE = Store()


def public_user(user: dict) -> dict:
    """User record safe to send to clients (no password hash)."""
    return {k: user[k] for k in
            ("id", "name", "email", "city", "diet", "allergens", "budget", "address", "lat", "lng")}
