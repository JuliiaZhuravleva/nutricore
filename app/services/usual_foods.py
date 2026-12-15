"""The person's usual foods, for a day recorded in part (stage 7).

The ☀️ morning question offers them after «✍️ Частично» or «✋ Почти нет»: what turns
up on the days recorded more fully, not only what was saved to ⭐. On a day recorded in
part, its dishes are the ones remembered, not the usual ones.

    a full day: answered «👍 Да»; or not answered, with at least the median count of
      meals of the days with records in the window. «Частично» / «Почти нет»: not full.
    a dish's score: the full days it was on; ties: all days it was on, ⭐ first, the
      latest day it was on.
    kept: on ≥ 2 full days, not already on the day asked about, still a live dish with
      a portion that has numbers; too few → the same from all days; still fewer than
      ``MIN_SHOWN`` → nothing.

Reads only. Nothing here calls a model: the portion is the dish's own, as everywhere a
dish is written by its name. Logs counts only, never a name: a dish is a person's.
"""

from __future__ import annotations

import logging
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, timedelta

from sqlalchemy import select

from app.crud.crud_favorite_meal import crud_favorite_meal
from app.crud.crud_morning_answer import crud_morning_answer
from app.models.meal import Meal
from app.models.meal_item import MealItem
from app.models.personal_food import PersonalFood
from app.models.user import User
from app.services import meal_items, stats_screen
from app.services.day_card import local_time

logger = logging.getLogger(__name__)

WINDOW_DAYS = 28  # as the evening ⭐ chips (reminders.RANK_DAYS)
MIN_DAYS = 2  # a dish on one day is not a habit
MIN_SHOWN = 3  # fewer than this: no list at all
MAX_SHOWN = 6
FULL_ANSWER = "all"
PART_ANSWERS = ("part", "little")


@dataclass(frozen=True)
class UsualDish:
    dish_id: int
    name: str


def _window(day: date) -> tuple[date, date]:
    return day - timedelta(days=WINDOW_DAYS), day - timedelta(days=1)


def _rows(db, user: User, first: date, day: date, zone) -> list[tuple[int, int, date]]:
    """(dish id, meal id, local day) of the live items from ``first`` to ``day``."""
    start, _ = stats_screen._day_bounds(first, zone)
    _, end = stats_screen._day_bounds(day, zone)
    stmt = (
        select(MealItem.personal_food_id, Meal.id, Meal.meal_time)
        .join(Meal, Meal.id == MealItem.meal_id)
        .where(
            Meal.user_id == user.id,
            Meal.deleted_at.is_(None),
            Meal.is_draft.is_(False),
            MealItem.removed_at.is_(None),
            MealItem.personal_food_id.is_not(None),
            # In UTC: SQLite compares the stored text, written in UTC.
            Meal.meal_time >= start.astimezone(UTC),
            Meal.meal_time < end.astimezone(UTC),
        )
    )
    return [
        (dish_id, meal_id, local_time(moment, zone).date())
        for dish_id, meal_id, moment in db.execute(stmt)
    ]


def full_days(db, user: User, meals_by_day: dict, first: date, last: date) -> set:
    """The days of ``meals_by_day`` (day → its meal ids) recorded fully, as above."""
    answers = crud_morning_answer.answers_between(db, user.id, first, last)
    counts = [len(ids) for ids in meals_by_day.values() if ids]
    if not counts:
        return set()
    median = statistics.median(counts)
    full = set()
    for local_day, ids in meals_by_day.items():
        said = answers.get(local_day)
        if said == FULL_ANSWER or (said not in PART_ANSWERS and len(ids) >= median):
            full.add(local_day)
    return full


def _live(dish: PersonalFood | None, user: User) -> bool:
    return (
        dish is not None
        and dish.user_id == user.id
        and dish.hidden_at is None
        and dish.merged_into_id is None
    )


def usual_foods(db, user: User, day: date, zone) -> list[UsualDish]:
    """Up to ``MAX_SHOWN`` dishes for ``day``, best first; [] when fewer than
    ``MIN_SHOWN`` would be left."""
    first, last = _window(day)
    rows = _rows(db, user, first, day, zone)
    on_day = {dish_id for dish_id, _meal, local_day in rows if local_day == day}
    meals_by_day: dict = defaultdict(set)
    days_of: dict = defaultdict(set)
    for dish_id, meal_id, local_day in rows:
        if local_day == day:
            continue
        meals_by_day[local_day].add(meal_id)
        days_of[dish_id].add(local_day)
    full = full_days(db, user, meals_by_day, first, last)

    def key(dish_id: int, starred: bool) -> tuple:
        days = days_of[dish_id]
        return (-len(days & full), -len(days), not starred, -max(days).toordinal())

    picked: list[UsualDish] = []
    for counted in (full, None):  # full days first, then all days
        ranked = []
        for dish_id, days in days_of.items():
            if dish_id in on_day or any(d.dish_id == dish_id for d in picked):
                continue
            if len(days & counted if counted is not None else days) < MIN_DAYS:
                continue
            dish = db.get(PersonalFood, dish_id)
            if not _live(dish, user):
                continue
            starred = crud_favorite_meal.active_of_dish(db, dish_id) is not None
            ranked.append((key(dish_id, starred), dish))
        ranked.sort(key=lambda entry: entry[0])
        for _key, dish in ranked:
            if len(picked) >= MAX_SHOWN:
                break
            if not _has_numbers(db, dish):
                continue  # a record without numbers would say nothing
            picked.append(UsualDish(dish.id, dish.canonical_name))
        if len(picked) >= MIN_SHOWN:
            break
    logger.info(
        "usual foods: %d of %d dishes, %d full days of %d, user %s",
        len(picked),
        len(days_of),
        len(full),
        len(meals_by_day),
        user.id,
    )
    return picked if len(picked) >= MIN_SHOWN else []


def _has_numbers(db, dish: PersonalFood) -> bool:
    numbers = meal_items.dish_portion(db, dish).numbers or {}
    return any(value is not None for value in numbers.values())
