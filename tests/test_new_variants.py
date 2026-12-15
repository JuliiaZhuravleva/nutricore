"""02.12: a dish described closer than a saved one becomes its own, and the line says
so; past meals keep their own numbers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.crud.crud_meal_item import crud_meal_item
from app.crud.crud_personal_food import crud_personal_food
from app.db.base import Base
from app.models import Meal, User
from app.schemas.meal import MealCreate
from app.services import capture, meal_card, meal_items

EATEN = datetime(2026, 12, 2, 14, 0, tzinfo=UTC)
LINE = "🍲 «коктейль с казеином» — отдельное блюдо, не «протеиновый коктейль»"


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as session:
        yield session
    engine.dispose()


@pytest.fixture
def owner(db):
    user = User(telegram_id=42, username="owner", settings={"timezone": "UTC"})
    db.add(user)
    db.commit()
    return user


def _meal(db, user, names, calories=300.0) -> Meal:
    nutrients = {
        "foods": names,
        "calories": calories,
        "protein": 25.0,
        "fats": 5.0,
        "carbs": 20.0,
    }
    return meal_items.save_meal(
        db,
        MealCreate(
            description=", ".join(names),
            meal_time=EATEN,
            sent_at=EATEN,
            calories=calories,
            proteins=25.0,
            fats=5.0,
            carbohydrates=20.0,
            nutrients=nutrients,
            resolution_source="text",
        ),
        user.id,
    )


def _older(db, user, name):
    """A dish made days before, as an earlier meal left it."""
    dish = crud_personal_food.add_dish(db, user_id=user.id, name=name)
    dish.created_at = datetime.now(UTC) - timedelta(days=3)
    dish.times_used = 4
    db.commit()
    return dish


def test_a_variant_beside_a_saved_dish_says_it_stands_apart(db, owner):
    _older(db, owner, "протеиновый коктейль")
    meal = _meal(db, owner, ["коктейль с казеином"])
    text = capture._record_text(db, meal, owner)
    assert f"<i>{LINE}</i>" in text.split("\n")


def test_nothing_is_said_without_a_neighbour_or_when_the_dish_is_known(db, owner):
    _older(db, owner, "протеиновый коктейль")
    # control: a first «гречка» has no dish of its kind next to it
    assert "отдельное блюдо" not in capture._record_text(
        db, _meal(db, owner, ["гречка"]), owner
    )
    # control: the saved dish itself is no new dish
    known = _meal(db, owner, ["протеиновый коктейль"])
    assert "отдельное блюдо" not in capture._record_text(db, known, owner)
    # control: the variant is new once, its second meal is not
    first = _meal(db, owner, ["коктейль с казеином"])
    assert LINE in capture._record_text(db, first, owner)
    second = _meal(db, owner, ["коктейль с казеином"])
    assert "отдельное блюдо" not in capture._record_text(db, second, owner)


def test_a_plate_with_a_variant_says_it_too(db, owner):
    _older(db, owner, "протеиновый коктейль")
    meal = _meal(db, owner, ["коктейль с казеином", "банан"])
    assert LINE in capture._record_text(db, meal, owner)


def test_a_later_meal_of_the_same_name_leaves_the_past_as_it_was(db, owner):
    first = _meal(db, owner, ["протеиновый коктейль"], calories=200.0)
    _meal(db, owner, ["протеиновый коктейль"], calories=320.0)
    _meal(db, owner, ["коктейль с казеином"], calories=410.0)
    db.expire_all()
    (item,) = crud_meal_item.live(db, first.id)
    assert float(db.get(Meal, first.id).calories) == 200.0
    assert float(item.base_calories) == 200.0


@pytest.mark.parametrize(
    "older, new",
    [
        ("суп с курицей", "плов с курицей"),  # a shared word that is no head
        ("куриная грудка", "куриный суп"),  # a shared kind, not the same dish
        ("салат для обеда", "плов для обеда"),  # a short word links nothing
    ],
)
def test_control_dishes_of_another_head_say_nothing(db, owner, older, new):
    _older(db, owner, older)
    meal = _meal(db, owner, [new])
    assert "отдельное блюдо" not in capture._record_text(db, meal, owner)


def test_a_three_letter_head_is_a_dish_too(db, owner):
    _older(db, owner, "суп")
    meal = _meal(db, owner, ["суп с фрикадельками"])
    assert "🍲 «суп с фрикадельками» — отдельное блюдо, не «суп»" in (
        capture._record_text(db, meal, owner)
    )


def test_the_neighbour_named_is_the_one_eaten_most(db, owner):
    _older(db, owner, "коктейль банановый").times_used = 1
    _older(db, owner, "протеиновый коктейль").times_used = 9
    db.commit()
    meal = _meal(db, owner, ["коктейль с казеином"])
    assert LINE in capture._record_text(db, meal, owner)


def test_one_new_dish_twice_in_a_meal_is_said_once(db, owner):
    _older(db, owner, "протеиновый коктейль")
    meal = _meal(db, owner, ["коктейль с казеином", "коктейль с казеином"])
    assert capture._record_text(db, meal, owner).count("отдельное блюдо") == 1


def test_at_most_two_new_dishes_are_said(db, owner):
    for name in ("протеиновый коктейль", "овощной салат", "куриный суп"):
        _older(db, owner, name)
    meal = _meal(db, owner, ["коктейль с казеином", "салат с тунцом", "суп с рисом"])
    assert capture._record_text(db, meal, owner).count("отдельное блюдо") == 2


def test_a_name_with_html_signs_is_escaped(db, owner):
    _older(db, owner, "протеиновый коктейль")
    meal = _meal(db, owner, ["коктейль M&M's <банан>"])
    text = capture._record_text(db, meal, owner)
    assert "M&amp;M" in text and "&lt;банан&gt;" in text
    assert "<банан>" not in text


def test_a_failing_neighbour_search_still_says_the_record(
    db, owner, monkeypatch, caplog
):
    _older(db, owner, "протеиновый коктейль")
    meal = _meal(db, owner, ["коктейль с казеином"])

    def broken(*_args, **_kwargs):
        raise RuntimeError("base is down")

    monkeypatch.setattr(meal_items, "new_variants", broken)
    text = capture._record_text(db, meal, owner)
    assert "коктейль с казеином" in text and "отдельное блюдо" not in text
    assert "new dishes line skipped" in caplog.text


def test_back_to_the_bot_answer_keeps_the_line(db, owner):
    _older(db, owner, "протеиновый коктейль")
    meal = _meal(db, owner, ["коктейль с казеином"])
    screen = meal_card.handle_callback(db, owner.telegram_id, f"ml:r:{meal.id}")
    assert f"<i>{LINE}</i>" in screen.text.split("\n")
