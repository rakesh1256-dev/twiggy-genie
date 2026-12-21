import json
from pathlib import Path
from .database import Base, SessionLocal, engine
from .models import Dish, Restaurant

# Points to twiggy-genie/data/ regardless of where you run the command from
DATA_DIR = Path(__file__).resolve().parents[2] / "data"


def seed():
    print("Creating tables if they don't exist...")
    Base.metadata.create_all(bind=engine)

    db = SessionLocal()
    try:
        restaurants_path = DATA_DIR / "restaurants.json"
        dishes_path = DATA_DIR / "dishes.json"

        with open(restaurants_path, encoding="utf-8") as f:
            restaurants_data = json.load(f)

        with open(dishes_path, encoding="utf-8") as f:
            dishes_data = json.load(f)

        # Upsert restaurants so re-running this script never duplicates rows
        for r in restaurants_data:
            db.merge(
                Restaurant(
                    id=r["id"],
                    name=r["name"],
                    city=r["city"],
                    cuisine=r["cuisine"],
                    description=r.get("description", ""),
                    lat=r["lat"],
                    lng=r["lng"],
                    rating=r["rating"],
                    open_hours=r.get("open_hours", "10:00-23:00"),
                    is_open=bool(r.get("is_open", True)),
                    price_band=int(r.get("price_band", 2)),
                )
            )
        db.commit()

        for d in dishes_data:
            db.merge(
                Dish(
                    id=d["id"],
                    restaurant_id=d["restaurant_id"],
                    name=d["name"],
                    veg_type=d["veg_type"],
                    jain_friendly=bool(d.get("jain_friendly", False)),
                    spice_level=int(d.get("spice_level", 2)),
                    allergens=d.get("allergens", []),
                    price=int(d["price"]),
                    prep_minutes=int(d.get("prep_minutes", 20)),
                    rating=float(d.get("rating", 4.0)),
                )
            )
        db.commit()

        r_count = db.query(Restaurant).count()
        d_count = db.query(Dish).count()
        print(f"Seed complete! Restaurants: {r_count}, Dishes: {d_count}")
    finally:
        db.close()


if __name__ == "__main__":
    seed()