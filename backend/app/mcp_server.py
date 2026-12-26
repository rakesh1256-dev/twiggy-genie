from contextlib import asynccontextmanager
from contextvars import ContextVar
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .database import SessionLocal
from .models import User
from .services import (
    add_to_cart_service,
    cancel_order_service,
    get_menu_service,
    place_order_service,
    preview_order_service,
    search_restaurants_service,
    track_order_service,
    view_cart_service,
)

# Stores the authenticated user's ID for the current MCP HTTP request
_current_user_id: ContextVar[str | None] = ContextVar("current_user_id", default=None)

mcp = FastMCP(
    "Twiggy Genie MCP",
    stateless_http=True,
    streamable_http_path="/",
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


def _get_user(db) -> User:
    user_id = _current_user_id.get()
    if not user_id:
        raise ValueError("Unauthorized: missing or invalid Bearer token.")
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise ValueError("Unauthorized: user not found.")
    return user


# -------------------- 8 Required MCP Tools --------------------
@mcp.tool()
def search_restaurants(
    query: str | None = None,
    city: str | None = None,
    cuisine: str | None = None,
    diet: str | None = None,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    only_open: bool = False,
    limit: int = 10,
) -> dict:
    """Search Twiggy restaurants filtered by city, cuisine, diet, price, rating, and ETA.
    Automatically respects the authenticated user's diet and allergen profile."""
    db = SessionLocal()
    try:
        user = _get_user(db)
        results = search_restaurants_service(
            db=db,
            user=user,
            query=query,
            city=city,
            cuisine=cuisine,
            diet=diet,
            max_price=max_price,
            min_rating=min_rating,
            max_eta_minutes=max_eta_minutes,
            only_open=only_open,
            limit=max(1, min(limit, 30)),
        )
        return {"count": len(results), "restaurants": results}
    finally:
        db.close()


@mcp.tool()
def get_menu(restaurant_id: str) -> dict:
    """Get a restaurant's details and full dish menu (e.g. restaurant_id='R001').
    Each dish is marked safe_for_user according to the user's diet and allergens."""
    db = SessionLocal()
    try:
        user = _get_user(db)
        menu = get_menu_service(db, restaurant_id, user=user)
        if not menu:
            return {"error": f"Restaurant '{restaurant_id}' not found."}
        return menu
    finally:
        db.close()


@mcp.tool()
def add_to_cart(dish_id: str, quantity: int = 1) -> dict:
    """Add a dish to the authenticated user's cart (e.g. dish_id='D0001').
    Enforces hard diet, allergen, and open-restaurant guardrails in code."""
    db = SessionLocal()
    try:
        user = _get_user(db)
        cart, error = add_to_cart_service(db, user, dish_id, quantity)
        if error:
            return {"ok": False, "error": error}
        return {"ok": True, "cart": cart}
    finally:
        db.close()


@mcp.tool()
def view_cart() -> dict:
    """View the authenticated user's current cart, subtotal, and safety flags."""
    db = SessionLocal()
    try:
        user = _get_user(db)
        return view_cart_service(db, user)
    finally:
        db.close()


@mcp.tool()
def preview_order() -> dict:
    """Preview the current cart and generate a temporary confirmation_id required by place_order.
    Flags high-value orders above ₹2,000 that require explicit user confirmation."""
    db = SessionLocal()
    try:
        user = _get_user(db)
        preview, error = preview_order_service(db, user)
        if error:
            return {"ok": False, "error": error}
        return {"ok": True, "preview": preview}
    finally:
        db.close()


@mcp.tool()
def place_order(confirmation_id: str, confirm_high_value: bool = False) -> dict:
    """Place an order using a valid, unexpired confirmation_id returned by preview_order.
    If the order exceeds ₹2,000, confirm_high_value must be true after explicit user confirmation."""
    db = SessionLocal()
    try:
        user = _get_user(db)
        order, error = place_order_service(db, user, confirmation_id, confirm_high_value)
        if error:
            return {"ok": False, "error": error}
        return {"ok": True, "order": order}
    finally:
        db.close()


@mcp.tool()
def track_order(order_id: str) -> dict:
    """Track an order's live status (PLACED -> ACCEPTED -> PREPARING -> OUT_FOR_DELIVERY -> DELIVERED)."""
    db = SessionLocal()
    try:
        user = _get_user(db)
        order, error = track_order_service(db, user, order_id)
        if error:
            return {"ok": False, "error": error}
        return {"ok": True, "order": order}
    finally:
        db.close()


@mcp.tool()
def cancel_order(order_id: str) -> dict:
    """Cancel an order belonging to the authenticated user (before OUT_FOR_DELIVERY)."""
    db = SessionLocal()
    try:
        user = _get_user(db)
        order, error = cancel_order_service(db, user, order_id)
        if error:
            return {"ok": False, "error": error}
        return {"ok": True, "order": order}
    finally:
        db.close()


# -------------------- Bearer Auth Middleware --------------------
class BearerAuthMCPMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Allow CORS preflight requests through
        if scope.get("method") == "OPTIONS":
            await self.app(scope, receive, send)
            return

        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        auth_header = headers.get("authorization", "")
        if not auth_header.lower().startswith("bearer "):
            resp = JSONResponse({"error": "Missing Authorization: Bearer <token> header"}, status_code=401)
            await resp(scope, receive, send)
            return

        token = auth_header.split(" ", 1)[1].strip()
        db = SessionLocal()
        try:
            user = db.query(User).filter(User.api_token == token).first()
            if not user:
                resp = JSONResponse({"error": "Invalid Bearer token"}, status_code=401)
                await resp(scope, receive, send)
                return
            user_id = user.id
        finally:
            db.close()

        ctx_token = _current_user_id.set(user_id)
        try:
            await self.app(scope, receive, send)
        finally:
            _current_user_id.reset(ctx_token)


def get_mcp_asgi_app() -> ASGIApp:
    return BearerAuthMCPMiddleware(mcp.streamable_http_app())


@asynccontextmanager
async def mcp_lifespan(app):
    async with mcp.session_manager.run():
        yield