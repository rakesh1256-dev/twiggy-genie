import secrets
import json
from fastapi.responses import StreamingResponse
from .agent import run_agent_events
from typing import Literal
from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from pathlib import Path
from fastapi.responses import FileResponse

from .auth import generate_token, get_current_user, get_optional_user, hash_password, verify_password
from .database import Base, engine, get_db
from .models import Order, User
from .services import (
    CITY_COORDS,
    add_to_cart_service,
    advance_order_status,
    cancel_order_service,
    clear_cart_service,
    get_menu_service,
    normalize_diet,
    place_order_service,
    preview_order_service,
    remove_from_cart_service,
    search_restaurants_service,
    serialize_order,
    track_order_service,
    view_cart_service,
)

from .mcp_server import get_mcp_asgi_app, mcp_lifespan

# Ensure tables exist on startup
Base.metadata.create_all(bind=engine)

app = FastAPI(title="Twiggy Commerce API", version="1.0.0", lifespan=mcp_lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

class RewriteMCPPathMiddleware:
    """Serve /mcp directly without a 307 redirect to /mcp/, preserving streaming."""
    def __init__(self, asgi_app):
        self.asgi_app = asgi_app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") == "/mcp":
            scope = dict(scope)
            scope["path"] = "/mcp/"
        await self.asgi_app(scope, receive, send)


app.add_middleware(RewriteMCPPathMiddleware)


# -------------------- Schemas --------------------
DietType = Literal["veg", "jain", "eggetarian", "nonveg"]


class SignupRequest(BaseModel):
    email: str
    password: str = Field(min_length=4)
    name: str = "User"
    city: str = "Bengaluru"
    address: str = "City Center"
    diet: DietType = "veg"
    allergens: list[str] = Field(default_factory=list)
    budget: int = Field(default=500, ge=50)


class LoginRequest(BaseModel):
    email: str
    password: str


class ProfileUpdateRequest(BaseModel):
    name: str | None = None
    city: str | None = None
    address: str | None = None
    diet: DietType | None = None
    allergens: list[str] | None = None
    budget: int | None = Field(default=None, ge=50)


class EvalTokenRequest(BaseModel):
    diet: DietType = "veg"
    allergens: list[str] = Field(default_factory=list)
    city: str = "Bengaluru"
    budget: int = 500


class AddToCartRequest(BaseModel):
    dish_id: str
    quantity: int = Field(default=1, ge=1, le=20)


class PlaceOrderRequest(BaseModel):
    confirmation_id: str
    confirm_high_value: bool = False


def serialize_user(user: User) -> dict:
    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "city": user.city,
        "address": user.address,
        "diet": user.diet,
        "allergens": user.allergens or [],
        "budget": user.budget,
    }


# -------------------- Health --------------------
@app.get("/api/health")
def health():
    return {"status": "ok", "service": "twiggy-commerce-api"}

FRONTEND_INDEX = Path(__file__).resolve().parents[2] / "frontend" / "index.html"


@app.get("/", include_in_schema=False)
def serve_frontend():
    return FileResponse(FRONTEND_INDEX)


# -------------------- Auth & Profile (M1) --------------------
@app.post("/api/auth/signup", status_code=status.HTTP_201_CREATED)
def signup(payload: SignupRequest, db: Session = Depends(get_db)):
    email = payload.email.strip().lower()
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=409, detail="Email is already registered.")

    city = payload.city.strip()
    coords = CITY_COORDS.get(city.lower(), CITY_COORDS["bengaluru"])
    token = generate_token()
    user = User(
        id=f"U-{secrets.token_hex(6).upper()}",
        email=email,
        name=payload.name.strip(),
        password_hash=hash_password(payload.password),
        api_token=token,
        city=city,
        address=payload.address.strip(),
        lat=coords[0],
        lng=coords[1],
        diet=normalize_diet(payload.diet),
        allergens=[a.strip().lower() for a in payload.allergens if a.strip()],
        budget=payload.budget,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return {"token": token, "user": serialize_user(user)}


@app.post("/api/auth/login")
def login(payload: LoginRequest, db: Session = Depends(get_db)):
    email = payload.email.strip().lower()
    user = db.query(User).filter(User.email == email).first()
    if not user or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    return {"token": user.api_token, "user": serialize_user(user)}


@app.get("/api/me")
def get_me(user: User = Depends(get_current_user)):
    return serialize_user(user)


@app.patch("/api/me")
def update_me(
    payload: ProfileUpdateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if payload.name is not None:
        user.name = payload.name.strip()
    if payload.city is not None:
        user.city = payload.city.strip()
        coords = CITY_COORDS.get(user.city.lower())
        if coords:
            user.lat, user.lng = coords
    if payload.address is not None:
        user.address = payload.address.strip()
    if payload.diet is not None:
        user.diet = normalize_diet(payload.diet)
    if payload.allergens is not None:
        user.allergens = [a.strip().lower() for a in payload.allergens if a.strip()]
    if payload.budget is not None:
        user.budget = payload.budget
    db.commit()
    db.refresh(user)
    return serialize_user(user)


# -------------------- Required Automated Eval Contract --------------------
@app.post("/api/eval/token")
def create_eval_token(payload: EvalTokenRequest, db: Session = Depends(get_db)):
    """Creates a fresh isolated user with the requested profile and returns its Bearer token."""
    suffix = secrets.token_hex(6)
    city = payload.city.strip()
    coords = CITY_COORDS.get(city.lower(), CITY_COORDS["bengaluru"])
    token = generate_token()

    user = User(
        id=f"EVAL-{suffix.upper()}",
        email=f"eval_{suffix}@twiggy.local",
        name=f"Eval User {suffix[:4]}",
        password_hash=hash_password(secrets.token_urlsafe(16)),
        api_token=token,
        city=city,
        address=f"{city} Central",
        lat=coords[0],
        lng=coords[1],
        diet=normalize_diet(payload.diet),
        allergens=[a.strip().lower() for a in payload.allergens if a.strip()],
        budget=payload.budget,
    )
    db.add(user)
    db.commit()
    return {"token": token}


# -------------------- Restaurants & Menus (M2) --------------------
@app.get("/api/restaurants")
def list_restaurants(
    query: str | None = None,
    city: str | None = None,
    cuisine: str | None = None,
    diet: DietType | None = None,
    max_price: int | None = None,
    min_rating: float | None = None,
    max_eta_minutes: int | None = None,
    only_open: bool = False,
    limit: int = Query(default=15, ge=1, le=50),
    user: User | None = Depends(get_optional_user),
    db: Session = Depends(get_db),
):
    return {
        "restaurants": search_restaurants_service(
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
            limit=limit,
        )
    }


@app.get("/api/restaurants/{restaurant_id}/menu")
def get_menu(
    restaurant_id: str,
    user: User | None = Depends(get_optional_user),
    db: Session = Depends(get_db),
):
    menu = get_menu_service(db, restaurant_id, user=user)
    if not menu:
        raise HTTPException(status_code=404, detail=f"Restaurant '{restaurant_id}' not found.")
    return menu


# -------------------- Cart (M2 + M5) --------------------
@app.get("/api/cart")
def get_cart(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return view_cart_service(db, user)


@app.post("/api/cart/items")
def add_cart_item(
    payload: AddToCartRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    cart, error = add_to_cart_service(db, user, payload.dish_id, payload.quantity)
    if error:
        raise HTTPException(status_code=400, detail=error)
    return cart


@app.delete("/api/cart/items/{dish_id}")
def delete_cart_item(
    dish_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return remove_from_cart_service(db, user, dish_id)


@app.delete("/api/cart")
def clear_cart(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return clear_cart_service(db, user)


# -------------------- Orders (M2 + M3 + M5) --------------------
@app.post("/api/orders/preview")
def preview_order(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    preview, error = preview_order_service(db, user)
    if error:
        raise HTTPException(status_code=400, detail=error)
    return preview


@app.post("/api/orders", status_code=status.HTTP_201_CREATED)
def place_order(
    payload: PlaceOrderRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    order, error = place_order_service(db, user, payload.confirmation_id, payload.confirm_high_value)
    if error:
        raise HTTPException(status_code=400, detail=error)
    return order


@app.get("/api/orders")
def list_orders(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    orders = db.query(Order).filter(Order.user_id == user.id).order_by(Order.created_at.desc()).all()
    return {"orders": [serialize_order(advance_order_status(db, o)) for o in orders]}


@app.get("/api/orders/{order_id}")
def get_order(
    order_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    order, error = track_order_service(db, user, order_id)
    if error:
        raise HTTPException(status_code=404, detail=error)
    return order


@app.post("/api/orders/{order_id}/cancel")
def cancel_order(
    order_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    order, error = cancel_order_service(db, user, order_id)
    if error:
        raise HTTPException(status_code=400, detail=error)
    return order

# -------------------- Genie AI Agent (M4 + G1) --------------------
class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    messages: list[ChatMessage]


@app.post("/api/chat")
def chat_sync(
    payload: ChatRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Non-streaming chat endpoint (great for automated evals)."""
    history = [{"role": m.role, "content": m.content} for m in payload.messages]
    tool_trace = []
    reply = ""
    meta = {}
    for event in run_agent_events(user, history):
        if event["type"] in {"tool_call", "tool_result"}:
            tool_trace.append(event)
        elif event["type"] == "text":
            reply = event["content"]
        elif event["type"] == "done":
            meta = event
    return {
        "reply": reply,
        "tool_trace": tool_trace,
        "cart": view_cart_service(db, user),
        "meta": meta,
    }


@app.post("/api/chat/stream")
def chat_stream(
    payload: ChatRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Streaming SSE endpoint emitting live tool_call, tool_result, text, and done events."""
    history = [{"role": m.role, "content": m.content} for m in payload.messages]

    def event_generator():
        try:
            for event in run_agent_events(user, history):
                if event["type"] == "done":
                    event["cart"] = view_cart_service(db, user)
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        except Exception as exc:
            yield f"data: {json.dumps({'type': 'error', 'message': str(exc)})}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")

app.mount("/mcp", get_mcp_asgi_app())