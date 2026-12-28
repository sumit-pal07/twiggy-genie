"""Tests for web-app features added after Round 2: search/filters,
favorites, coupons, reorder, reviews, dummy UPI payment, notifications."""

from fastapi.testclient import TestClient

from app.main import app
from app.store import STORE

client = TestClient(app)


def token(**profile):
    body = {"diet": "nonveg", "allergens": [], "city": "Bengaluru", "budget": 5000}
    body.update(profile)
    res = client.post("/api/eval/token", json=body)
    assert res.status_code == 200, res.text
    return res.json()["token"]


def auth(t):
    return {"Authorization": f"Bearer {t}"}


def first_open_dish(city="Bengaluru", min_price=0):
    for dish in STORE.dishes.values():
        r = STORE.restaurants[dish["restaurant_id"]]
        if r["city"] == city and r["is_open"] and dish["price"] >= min_price:
            return dish
    raise AssertionError("no dish")


def place_one(t, dish):
    assert client.post("/api/cart/items", headers=auth(t),
                       json={"dish_id": dish["id"], "quantity": 1}).status_code == 200
    preview = client.post("/api/orders/preview", headers=auth(t)).json()
    res = client.post("/api/orders", headers=auth(t),
                      json={"confirmation_id": preview["confirmation_id"]})
    assert res.status_code == 200, res.text
    return res.json()["order"]


def test_search_filters_and_guardrail_marking():
    t = token(diet="veg", allergens=["peanut"])
    res = client.get("/api/search", headers=auth(t),
                     params={"veg_type": "veg", "max_price": 400, "min_rating": 4})
    assert res.status_code == 200
    dishes = res.json()["dishes"]
    assert dishes and res.json()["cuisines"]
    assert all(d["veg_type"] == "veg" and d["price"] <= 400 and d["rating"] >= 4
               for d in dishes)
    assert all("safe_for_user" in d for d in dishes)
    res = client.get("/api/search", headers=auth(t), params={"query": "biryani"})
    assert all("biryani" in (d["name"] + d["cuisine"] + d["restaurant_name"]).lower()
               for d in res.json()["dishes"])


def test_favorites_toggle_and_list():
    t = token()
    dish = first_open_dish()
    res = client.post(f"/api/favorites/dishes/{dish['id']}", headers=auth(t))
    assert res.json()["added"] is True
    favs = client.get("/api/favorites", headers=auth(t)).json()["favorites"]
    assert dish["id"] in favs["dish_ids"] and favs["dishes"]
    res = client.post(f"/api/favorites/dishes/{dish['id']}", headers=auth(t))
    assert res.json()["added"] is False
    assert client.post("/api/favorites/dishes/D9999", headers=auth(t)).status_code == 400


def test_coupon_discount_in_preview_and_order():
    t = token()
    dish = first_open_dish(min_price=300)
    client.post("/api/cart/items", headers=auth(t),
                json={"dish_id": dish["id"], "quantity": 1})
    bad = client.post("/api/cart/coupon", headers=auth(t), json={"code": "NOPE"})
    assert bad.status_code == 400
    res = client.post("/api/cart/coupon", headers=auth(t), json={"code": "first50"})
    assert res.status_code == 200, res.text
    cart = res.json()["cart"]
    assert cart["discount"] == 50 and cart["coupon"] == "FIRST50"
    assert cart["total"] == cart["subtotal"] + cart["delivery_fee"] - 50
    preview = client.post("/api/orders/preview", headers=auth(t)).json()
    order = client.post("/api/orders", headers=auth(t),
                        json={"confirmation_id": preview["confirmation_id"]}).json()["order"]
    assert order["discount"] == 50 and order["total"] == cart["total"]


def test_reorder_and_dummy_upi_payment_and_notifications():
    t = token()
    dish = first_open_dish()
    order = place_one(t, dish)
    assert order["paid"] is False
    bad = client.post(f"/api/orders/{order['id']}/pay", headers=auth(t),
                      json={"upi_id": "not-upi"})
    assert bad.status_code == 400
    paid = client.post(f"/api/orders/{order['id']}/pay", headers=auth(t),
                       json={"upi_id": "sumit@okhdfcbank"})
    assert paid.json()["order"]["paid"] is True
    res = client.post(f"/api/orders/{order['id']}/reorder", headers=auth(t))
    assert res.status_code == 200, res.text
    assert res.json()["added"] and res.json()["cart"]["items"]
    notes = client.get("/api/notifications", headers=auth(t)).json()["notifications"]
    assert any(order["id"] in n["text"] for n in notes)


def test_reviews_seeded_and_delivered_gate():
    t = token()
    dish = first_open_dish()
    rid = dish["restaurant_id"]
    res = client.get(f"/api/restaurants/{rid}/reviews", headers=auth(t))
    assert res.status_code == 200 and len(res.json()["reviews"]) >= 3
    blocked = client.post(f"/api/restaurants/{rid}/reviews", headers=auth(t),
                          json={"rating": 5, "text": "Great"})
    assert blocked.status_code == 400  # no delivered order yet
