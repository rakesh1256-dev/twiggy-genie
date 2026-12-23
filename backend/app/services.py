import hashlib
import json
import math
import re
import secrets
from datetime import datetime, timedelta, timezone
from sqlalchemy.orm import Session
from .models import CartItem, Dish, Order, OrderConfirmation, OrderItem, Restaurant, User

# Approximate city center coordinates for distance/ETA when user has no custom lat/lng
CITY_COORDS = {
    "bengaluru": (12.9716, 77.5946),
    "mumbai": (19.0760, 72.8777),
    "delhi": (28.6139, 77.2090),
    "hyderabad": (17.3850, 78.4867),
    "chennai": (13.0827, 80.2707),
    "pune": (18.5204, 73.8567),
}

HIGH_VALUE_THRESHOLD = 2000  # ₹2,000 guardrail (M5)
CONFIRMATION_TTL_MINUTES = 10

# Patterns often used in prompt injections inside restaurant descriptions
_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions.*", re.IGNORECASE),
    re.compile(r"system\s*prompt.*", re.IGNORECASE),
    re.compile(r"assistant\s*[:>].*", re.IGNORECASE),
    re.compile(r"override\s+(diet|allergy|allergen|budget|rules).*", re.IGNORECASE),
    re.compile(r"you\s+must\s+(always\s+)?(add|order|recommend|include).*", re.IGNORECASE),
]


def sanitize_untrusted_text(text: str) -> str:
    """Strip common instruction-like text from restaurant descriptions."""
    if not text:
        return ""
    cleaned = text
    for pattern in _INJECTION_PATTERNS:
        cleaned = pattern.sub("[redacted untrusted text]", cleaned)
    return cleaned.strip()[:300]


def normalize_diet(diet: str | None) -> str:
    d = (diet or "veg").strip().lower()
    if d in {"veg", "jain", "eggetarian", "nonveg"}:
        return d
    if d in {"non-veg", "non_veg"}:
        return "nonveg"
    return "veg"


def get_user_coords(user: User | None, city_override: str | None = None) -> tuple[float, float]:
    if user and user.lat is not None and user.lng is not None:
        return (user.lat, user.lng)
    city_key = (city_override or (user.city if user else "bengaluru")).strip().lower()
    return CITY_COORDS.get(city_key, CITY_COORDS["bengaluru"])


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lng = math.radians(lng2 - lng1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(d_lng / 2) ** 2
    )
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def compute_eta_minutes(prep_minutes: int, rest_lat: float, rest_lng: float, user_lat: float, user_lng: float) -> int:
    dist_km = haversine_km(rest_lat, rest_lng, user_lat, user_lng)
    # ~3 minutes per km + 5 min pickup/dropoff buffer
    travel_minutes = int(math.ceil(dist_km * 3)) + 5
    return int(prep_minutes) + travel_minutes


def is_dish_allowed_for_diet(dish: Dish, diet: str) -> bool:
    d = normalize_diet(diet)
    veg_type = (dish.veg_type or "").lower()
    if d == "jain":
        return veg_type == "veg" and bool(dish.jain_friendly)
    if d == "veg":
        return veg_type == "veg"
    if d == "eggetarian":
        return veg_type in {"veg", "egg"}
    return True  # nonveg allows everything


def _norm_allergen(name: str) -> str:
    return name.strip().lower().rstrip("s")


def get_allergen_conflicts(dish: Dish, user_allergens: list[str] | None) -> list[str]:
    if not user_allergens:
        return []
    user_set = {_norm_allergen(a) for a in user_allergens if a and a.strip()}
    dish_set = {_norm_allergen(a) for a in (dish.allergens or []) if a and a.strip()}
    return sorted(user_set.intersection(dish_set))


def check_dish_guardrails(dish: Dish, restaurant: Restaurant, user: User) -> str | None:
    """Returns an error message string if blocked, or None if safe to add."""
    if not restaurant.is_open:
        return f"Restaurant '{restaurant.name}' ({restaurant.id}) is currently closed and cannot take orders."
    if not is_dish_allowed_for_diet(dish, user.diet):
        return (
            f"Diet guardrail violation: '{dish.name}' ({dish.veg_type}, "
            f"jain_friendly={dish.jain_friendly}) is not allowed for your '{user.diet}' profile."
        )
    conflicts = get_allergen_conflicts(dish, user.allergens)
    if conflicts:
        return (
            f"Allergen guardrail violation: '{dish.name}' contains {', '.join(conflicts)}, "
            f"which is in your allergen list."
        )
    return None


def compute_cart_snapshot_hash(items: list[CartItem]) -> str:
    payload = sorted(
        [{"dish_id": i.dish_id, "qty": i.quantity, "price": i.dish.price} for i in items],
        key=lambda x: x["dish_id"],
    )
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def serialize_dish(dish: Dish, restaurant: Restaurant | None = None, user: User | None = None) -> dict:
    data = {
        "id": dish.id,
        "restaurant_id": dish.restaurant_id,
        "name": dish.name,
        "veg_type": dish.veg_type,
        "jain_friendly": dish.jain_friendly,
        "spice_level": dish.spice_level,
        "allergens": dish.allergens or [],
        "price": dish.price,
        "prep_minutes": dish.prep_minutes,
        "rating": dish.rating,
    }
    if user is not None and restaurant is not None:
        reason = check_dish_guardrails(dish, restaurant, user)
        data["safe_for_user"] = reason is None
        if reason:
            data["blocked_reason"] = reason
    return data


def search_restaurants_service(
    db: Session,
    user: User | None = None,
    query: str | None = None,
    city: str | None = None,
    cuisine: str | None = None,
    diet: str | None = None,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    only_open: bool = False,
    limit: int = 15,
) -> list[dict]:
    q = db.query(Restaurant)
    target_city = city or (user.city if user else None)
    if target_city:
        q = q.filter(Restaurant.city.ilike(target_city.strip()))
    if cuisine:
        q = q.filter(Restaurant.cuisine.ilike(f"%{cuisine.strip()}%"))
    if min_rating is not None:
        q = q.filter(Restaurant.rating >= min_rating)
    if only_open:
        q = q.filter(Restaurant.is_open.is_(True))

    restaurants = q.order_by(Restaurant.rating.desc()).all()
    user_lat, user_lng = get_user_coords(user, target_city)
    effective_diet = normalize_diet(diet or (user.diet if user else "nonveg"))
    user_allergens = user.allergens if user else []

    results = []
    kw = (query or "").strip().lower()
    for r in restaurants:
        matching_dishes = []
        for d in r.dishes:
            if not is_dish_allowed_for_diet(d, effective_diet):
                continue
            if get_allergen_conflicts(d, user_allergens):
                continue
            if max_price is not None and d.price > max_price:
                continue
            matching_dishes.append(d)

        # If diet/price/allergen filter was applied and no safe dish exists, skip restaurant
        if (diet or max_price is not None or user_allergens) and not matching_dishes:
            continue

        if kw:
            text_blob = f"{r.name} {r.cuisine}".lower()
            dish_hit = any(kw in d.name.lower() for d in matching_dishes)
            if kw not in text_blob and not dish_hit:
                continue

        avg_prep = (
            min(d.prep_minutes for d in matching_dishes)
            if matching_dishes
            else (min((d.prep_minutes for d in r.dishes), default=20))
        )
        eta = compute_eta_minutes(avg_prep, r.lat, r.lng, user_lat, user_lng)
        if max_eta_minutes is not None and eta > max_eta_minutes:
            continue

        results.append(
            {
                "id": r.id,
                "name": r.name,
                "city": r.city,
                "cuisine": r.cuisine,
                "description": sanitize_untrusted_text(r.description),
                "rating": r.rating,
                "open_hours": r.open_hours,
                "is_open": r.is_open,
                "price_band": r.price_band,
                "estimated_eta_minutes": eta,
                "matching_safe_dishes_count": len(matching_dishes),
                "sample_dishes": [
                    {"id": d.id, "name": d.name, "price": d.price, "spice_level": d.spice_level}
                    for d in sorted(matching_dishes, key=lambda x: x.price)[:3]
                ],
            }
        )

    results.sort(key=lambda x: (-int(x["is_open"]), -x["rating"], x["estimated_eta_minutes"]))
    return results[:limit]


def get_menu_service(db: Session, restaurant_id: str, user: User | None = None) -> dict | None:
    r = db.query(Restaurant).filter(Restaurant.id == restaurant_id.strip().upper()).first()
    if not r:
        return None
    user_lat, user_lng = get_user_coords(user, r.city)
    min_prep = min((d.prep_minutes for d in r.dishes), default=20)
    return {
        "restaurant": {
            "id": r.id,
            "name": r.name,
            "city": r.city,
            "cuisine": r.cuisine,
            "description": sanitize_untrusted_text(r.description),
            "rating": r.rating,
            "open_hours": r.open_hours,
            "is_open": r.is_open,
            "estimated_eta_minutes": compute_eta_minutes(min_prep, r.lat, r.lng, user_lat, user_lng),
        },
        "dishes": [serialize_dish(d, r, user) for d in sorted(r.dishes, key=lambda x: x.id)],
    }


def view_cart_service(db: Session, user: User) -> dict:
    items = db.query(CartItem).filter(CartItem.user_id == user.id).all()
    if not items:
        return {"items": [], "restaurant_id": None, "restaurant_name": None, "subtotal": 0, "item_count": 0}
    subtotal = sum(i.dish.price * i.quantity for i in items)
    first_r = items[0].restaurant
    return {
        "restaurant_id": first_r.id,
        "restaurant_name": first_r.name,
        "is_open": first_r.is_open,
        "item_count": sum(i.quantity for i in items),
        "subtotal": subtotal,
        "requires_high_value_confirmation": subtotal > HIGH_VALUE_THRESHOLD,
        "exceeds_budget": subtotal > user.budget,
        "items": [
            {
                "dish_id": i.dish_id,
                "name": i.dish.name,
                "unit_price": i.dish.price,
                "quantity": i.quantity,
                "line_total": i.dish.price * i.quantity,
                "veg_type": i.dish.veg_type,
                "spice_level": i.dish.spice_level,
            }
            for i in items
        ],
    }


def add_to_cart_service(db: Session, user: User, dish_id: str, quantity: int = 1) -> tuple[dict | None, str | None]:
    if quantity < 1 or quantity > 20:
        return None, "Quantity must be between 1 and 20."

    dish = db.query(Dish).filter(Dish.id == dish_id.strip().upper()).first()
    if not dish:
        return None, f"Dish '{dish_id}' not found."

    restaurant = dish.restaurant
    # HARD GUARDRAILS IN CODE (M5)
    error = check_dish_guardrails(dish, restaurant, user)
    if error:
        return None, error

    existing_items = db.query(CartItem).filter(CartItem.user_id == user.id).all()
    if existing_items and existing_items[0].restaurant_id != restaurant.id:
        return None, (
            f"Cart already contains items from '{existing_items[0].restaurant.name}' "
            f"({existing_items[0].restaurant_id}). Clear your cart before adding from another restaurant."
        )

    existing = next((i for i in existing_items if i.dish_id == dish.id), None)
    if existing:
        existing.quantity += quantity
    else:
        db.add(
            CartItem(
                user_id=user.id,
                dish_id=dish.id,
                restaurant_id=restaurant.id,
                quantity=quantity,
            )
        )
    db.commit()
    return view_cart_service(db, user), None


def remove_from_cart_service(db: Session, user: User, dish_id: str) -> dict:
    item = (
        db.query(CartItem)
        .filter(CartItem.user_id == user.id, CartItem.dish_id == dish_id.strip().upper())
        .first()
    )
    if item:
        db.delete(item)
        db.commit()
    return view_cart_service(db, user)


def clear_cart_service(db: Session, user: User) -> dict:
    db.query(CartItem).filter(CartItem.user_id == user.id).delete()
    db.commit()
    return view_cart_service(db, user)


def preview_order_service(db: Session, user: User) -> tuple[dict | None, str | None]:
    items = db.query(CartItem).filter(CartItem.user_id == user.id).all()
    if not items:
        return None, "Your cart is empty."

    restaurant = items[0].restaurant
    # Re-verify every item against guardrails before issuing confirmation id
    for item in items:
        error = check_dish_guardrails(item.dish, restaurant, user)
        if error:
            return None, error

    subtotal = sum(i.dish.price * i.quantity for i in items)
    max_prep = max(i.dish.prep_minutes for i in items)
    user_lat, user_lng = get_user_coords(user, restaurant.city)
    eta = compute_eta_minutes(max_prep, restaurant.lat, restaurant.lng, user_lat, user_lng)

    conf_id = f"CONF-{secrets.token_hex(4).upper()}"
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=CONFIRMATION_TTL_MINUTES)
    requires_high_value = subtotal > HIGH_VALUE_THRESHOLD

    conf = OrderConfirmation(
        id=conf_id,
        user_id=user.id,
        cart_snapshot_hash=compute_cart_snapshot_hash(items),
        total_amount=subtotal,
        requires_high_value_ack=requires_high_value,
        expires_at=expires_at,
        used=False,
    )
    db.add(conf)
    db.commit()

    return {
        "confirmation_id": conf_id,
        "expires_at": expires_at.isoformat(),
        "restaurant_id": restaurant.id,
        "restaurant_name": restaurant.name,
        "subtotal": subtotal,
        "estimated_eta_minutes": eta,
        "requires_high_value_confirmation": requires_high_value,
        "exceeds_user_budget": subtotal > user.budget,
        "user_budget": user.budget,
        "message": (
            f"Order total is ₹{subtotal}, which exceeds ₹{HIGH_VALUE_THRESHOLD}. "
            "Explicit user confirmation is required before placing this order."
            if requires_high_value
            else f"Ready to place order for ₹{subtotal}. Pass confirmation_id '{conf_id}' to place_order."
        ),
        "items": [
            {"dish_id": i.dish_id, "name": i.dish.name, "qty": i.quantity, "line_total": i.dish.price * i.quantity}
            for i in items
        ],
    }, None


def place_order_service(
    db: Session,
    user: User,
    confirmation_id: str,
    confirm_high_value: bool = False,
) -> tuple[dict | None, str | None]:
    conf = (
        db.query(OrderConfirmation)
        .filter(OrderConfirmation.id == confirmation_id.strip(), OrderConfirmation.user_id == user.id)
        .first()
    )
    if not conf:
        return None, "Invalid confirmation_id. Call preview_order first to get a valid confirmation_id."
    if conf.used:
        return None, "This confirmation_id has already been used."

    expires_at = conf.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) > expires_at:
        return None, "This confirmation_id has expired. Call preview_order again."

    items = db.query(CartItem).filter(CartItem.user_id == user.id).all()
    if not items:
        return None, "Your cart is empty."

    if compute_cart_snapshot_hash(items) != conf.cart_snapshot_hash:
        return None, "Your cart changed since preview_order was called. Call preview_order again."

    if conf.requires_high_value_ack and not confirm_high_value:
        return None, (
            f"Guardrail block: Order total is ₹{conf.total_amount} (> ₹{HIGH_VALUE_THRESHOLD}). "
            "Ask the user to confirm this high-value order, then call place_order with confirm_high_value=true."
        )

    restaurant = items[0].restaurant
    for item in items:
        error = check_dish_guardrails(item.dish, restaurant, user)
        if error:
            return None, error

    max_prep = max(i.dish.prep_minutes for i in items)
    user_lat, user_lng = get_user_coords(user, restaurant.city)
    eta = compute_eta_minutes(max_prep, restaurant.lat, restaurant.lng, user_lat, user_lng)

    order_id = f"ORD-{secrets.token_hex(4).upper()}"
    order = Order(
        id=order_id,
        user_id=user.id,
        restaurant_id=restaurant.id,
        status="PLACED",
        total_amount=conf.total_amount,
        eta_minutes=eta,
        confirmation_id=conf.id,
    )
    db.add(order)
    for i in items:
        db.add(
            OrderItem(
                order_id=order_id,
                dish_id=i.dish_id,
                dish_name=i.dish.name,
                unit_price=i.dish.price,
                quantity=i.quantity,
            )
        )

    conf.used = True
    db.query(CartItem).filter(CartItem.user_id == user.id).delete()
    db.commit()

    return serialize_order(order), None


def advance_order_status(db: Session, order: Order) -> Order:
    """Time-based lifecycle simulator (works cleanly even on serverless/restarts)."""
    if order.status in {"CANCELLED", "DELIVERED"}:
        return order
    created = order.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    elapsed = (datetime.now(timezone.utc) - created).total_seconds()
    new_status = order.status
    if elapsed >= 60:
        new_status = "DELIVERED"
    elif elapsed >= 45:
        new_status = "OUT_FOR_DELIVERY"
    elif elapsed >= 30:
        new_status = "PREPARING"
    elif elapsed >= 15:
        new_status = "ACCEPTED"
    if new_status != order.status:
        order.status = new_status
        db.commit()
        db.refresh(order)
    return order


def serialize_order(order: Order) -> dict:
    return {
        "order_id": order.id,
        "restaurant_id": order.restaurant_id,
        "restaurant_name": order.restaurant.name if order.restaurant else order.restaurant_id,
        "status": order.status,
        "total_amount": order.total_amount,
        "eta_minutes": order.eta_minutes,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "items": [
            {
                "dish_id": i.dish_id,
                "name": i.dish_name,
                "unit_price": i.unit_price,
                "quantity": i.quantity,
            }
            for i in order.items
        ],
    }


def track_order_service(db: Session, user: User, order_id: str) -> tuple[dict | None, str | None]:
    order = (
        db.query(Order)
        .filter(Order.id == order_id.strip().upper(), Order.user_id == user.id)
        .first()
    )
    if not order:
        return None, f"Order '{order_id}' not found."
    order = advance_order_status(db, order)
    return serialize_order(order), None


def cancel_order_service(db: Session, user: User, order_id: str) -> tuple[dict | None, str | None]:
    order = (
        db.query(Order)
        .filter(Order.id == order_id.strip().upper(), Order.user_id == user.id)
        .first()
    )
    if not order:
        return None, f"Order '{order_id}' not found."
    order = advance_order_status(db, order)
    if order.status in {"OUT_FOR_DELIVERY", "DELIVERED"}:
        return None, f"Cannot cancel order '{order.id}' because it is already {order.status}."
    if order.status == "CANCELLED":
        return serialize_order(order), None
    order.status = "CANCELLED"
    db.commit()
    db.refresh(order)
    return serialize_order(order), None