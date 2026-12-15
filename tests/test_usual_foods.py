"""Stage 7: the usual foods under a «not all» ☀️ morning answer — which dishes, the
screen, the ticks, the record without a clock and its undo.

On an in-memory SQLite DB (and on Postgres when ``TWO_PEOPLE_DB_URL`` names a migrated
throwaway one, whose tables it empties). No model and no network. Wednesday 11 November
2026 in Tbilisi (UTC+4) asks about Tuesday the 10th; every clock is passed in, none read.
"""

import os
import re
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy import text as sql
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.crud.crud_morning_answer import crud_morning_answer
from app.crud.crud_subscription import crud_subscription
from app.db.base import Base
from app.models.favorite_meal import FavoriteMeal
from app.models.meal import Meal
from app.models.meal_item import MealItem
from app.models.morning_answer import MorningAnswer
from app.models.personal_food import PersonalFood
from app.models.user import User
from app.services import close_row, morning, stats_screen, usual_foods
from app.services.usual_foods import UsualDish

ZONE = ZoneInfo("Asia/Tbilisi")
TODAY = date(2026, 11, 11)  # a Wednesday
YESTERDAY = date(2026, 11, 10)  # a Tuesday: the day asked about
PG_URL = os.environ.get("TWO_PEOPLE_DB_URL")
BACKENDS = pytest.mark.parametrize(
    "factory",
    [
        "sqlite",
        pytest.param(
            "postgres",
            marks=pytest.mark.skipif(not PG_URL, reason="TWO_PEOPLE_DB_URL unset"),
        ),
    ],
    indirect=True,
)


def _utc(day, hour, minute=0, zone=ZONE):
    return datetime.combine(day, time(hour, minute), tzinfo=zone).astimezone(UTC)


AT_10 = _utc(TODAY, 10, 5)


def _engine(backend: str):
    if backend == "postgres":
        engine = create_engine(PG_URL)
        names = ", ".join(t.name for t in Base.metadata.sorted_tables)
        with engine.begin() as connection:
            connection.execute(sql(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
        return engine
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return engine


@pytest.fixture
def factory(monkeypatch, request):
    monkeypatch.setattr(
        crud_subscription, "is_active_subscription", lambda _db, _id: True
    )
    monkeypatch.setattr(settings, "DEFAULT_TIMEZONE", "Asia/Tbilisi")
    engine = _engine(getattr(request, "param", "sqlite"))
    make = sessionmaker(bind=engine)
    with make() as session:
        session.add(User(id=1, telegram_id=42, settings={}))
        session.add(User(id=2, telegram_id=43, settings={}))
        session.commit()
    yield make
    engine.dispose()


@pytest.fixture
def db(factory):
    with factory() as session:
        yield session


def _user(db, user_id=1) -> User:
    return db.get(User, user_id)


def _dish(db, name, user_id=1, kcal=100.0, grams=200.0) -> PersonalFood:
    dish = PersonalFood(
        user_id=user_id,
        canonical_name=name,
        per_100g_calories=kcal,
        per_100g_proteins=5,
        per_100g_fats=3,
        per_100g_carbs=12,
        usual_grams=grams,
    )
    db.add(dish)
    db.commit()
    return dish


def _meal(db, day, dishes=(), hour=13, user_id=1, **kw) -> Meal:
    when = _utc(day, hour)
    meal = Meal(
        user_id=user_id,
        description=", ".join(d.canonical_name for d in dishes) or "суп",
        meal_time=when,
        sent_at=when,
        calories=300,
        **kw,
    )
    db.add(meal)
    db.flush()
    for position, dish in enumerate(dishes):
        db.add(
            MealItem(
                meal_id=meal.id,
                origin_meal_id=meal.id,
                personal_food_id=dish.id,
                name=dish.canonical_name,
                position=position,
            )
        )
    db.commit()
    return meal


def _day(db, day, meals, user_id=1):
    """``meals``: a list of dish tuples, one meal each, an hour apart."""
    for n, dishes in enumerate(meals):
        _meal(db, day, dishes, hour=8 + n, user_id=user_id)


def _answer(db, day, answer, user_id=1):
    row = crud_morning_answer.claim(
        db, user_id=user_id, day=day, chat_id=42, now=_utc(day + timedelta(days=1), 10)
    )
    row.status, row.answer = "sent", answer
    db.commit()
    return row


def _names(found) -> list[str]:
    return [dish.name for dish in found]


def _picked(db, day=YESTERDAY, user_id=1):
    return usual_foods.usual_foods(db, _user(db, user_id), day, ZONE)


def _ago(n):
    return YESTERDAY - timedelta(days=n)


# --- which dishes -------------------------------------------------------------------


def _three_full_and_two_thin(db):
    """Full days (3 meals) hold oats, kefir, apple; thin days (1 meal) hold cake."""
    oats, kefir, apple, cake = (
        _dish(db, n) for n in ("овсянка", "кефир", "яблоко", "торт")
    )
    for n in (1, 2, 3):
        _day(db, _ago(n), [(oats,), (kefir,), (apple,)])
    for n in (4, 5, 6, 7):
        _day(db, _ago(n), [(cake,)])
    return oats, kefir, apple, cake


@BACKENDS
def test_dishes_of_the_full_days_come_and_a_thin_days_dish_does_not(db):
    _three_full_and_two_thin(db)
    # the median count of meals is 1 (four days of 1, three of 3): every day is full,
    # so the cake's four days beat the others' three
    assert _names(_picked(db))[0] == "торт"
    # a thin day answered «частично» is not full, whatever its count
    for n in (4, 5, 6, 7):
        _answer(db, _ago(n), "part")
    # three dishes from full days are enough: the cake, on none, is not filled in
    assert _names(_picked(db)) == ["овсянка", "кефир", "яблоко"]


def test_a_day_answered_yes_is_full_below_the_median(db):
    oats, kefir, apple, cake = (
        _dish(db, n) for n in ("овсянка", "кефир", "яблоко", "торт")
    )
    for n in (1, 2, 3):
        _day(db, _ago(n), [(oats,), (kefir,), (apple,)])
    for n in (4, 5):
        _day(db, _ago(n), [(cake,)])  # one meal: under the median of 3
    assert "торт" not in _names(_picked(db))
    _answer(db, _ago(4), "all")
    _answer(db, _ago(5), "all")
    assert "торт" in _names(_picked(db))  # two «да» days make it usual


def test_little_days_never_count_as_full(db):
    oats, kefir, apple, cake = _three_full_and_two_thin(db)
    for n in (1, 2, 3):
        _answer(db, _ago(n), "little")
    for n in (4, 5, 6, 7):
        _answer(db, _ago(n), "part")
    # no full day at all: the fallback from all days, the cake on four of them first
    assert _names(_picked(db))[0] == "торт"


def test_what_is_already_on_the_day_is_not_offered(db):
    oats, kefir, apple, cake = _three_full_and_two_thin(db)
    for n in (4, 5, 6, 7):
        _answer(db, _ago(n), "part")
    _day(db, YESTERDAY, [(kefir,)])
    assert "кефир" not in _names(_picked(db))
    # the day asked about is not a day of the window either: its one meal moves no
    # median and no count


def test_drafts_deleted_meals_and_removed_items_are_not_eaten(db):
    oats, kefir, apple, cake = _three_full_and_two_thin(db)
    # Each dish has one live day and one day that must not count: one broken filter
    # would give it a second day, and two days are a habit (the control below).
    draft, deleted, removed = (_dish(db, n) for n in ("суп", "плов", "каша"))
    for n, dish in ((15, draft), (16, deleted), (17, removed)):
        _meal(db, _ago(n), (dish,))  # a day of its own: the median stays put
    _meal(db, _ago(10), (draft,), is_draft=True)
    _meal(db, _ago(11), (deleted,), deleted_at=AT_10)
    meal = _meal(db, _ago(12), (removed,))
    db.query(MealItem).filter(MealItem.meal_id == meal.id).update({"removed_at": AT_10})
    db.commit()
    assert {"суп", "плов", "каша"}.isdisjoint(_names(_picked(db)))
    _meal(db, _ago(18), (draft,))
    assert "суп" in _names(_picked(db))  # the control: two live days do count


def test_one_day_is_not_a_habit_and_the_window_is_28_days(db):
    oats, kefir, apple, cake = _three_full_and_two_thin(db)
    once, old = _dish(db, "раз"), _dish(db, "давно")
    edge = _dish(db, "край")
    _meal(db, _ago(2), (once,))
    _meal(db, _ago(29), (old,))  # 29 days before the day: one day past the window
    _meal(db, _ago(3), (old,))
    _meal(db, _ago(28), (edge,))  # 28 days before the day: its first day
    _meal(db, _ago(3), (edge,))
    names = _names(_picked(db))
    assert {"раз", "давно"}.isdisjoint(names)
    assert "край" in names  # the window is exactly 28 days, both edges pinned


def test_fewer_than_three_is_no_list(db):
    oats, kefir = _dish(db, "овсянка"), _dish(db, "кефир")
    for n in (1, 2):
        _day(db, _ago(n), [(oats,), (kefir,)])
    assert _picked(db) == []
    apple = _dish(db, "яблоко")
    _meal(db, _ago(3), (apple,))
    _meal(db, _ago(4), (apple,))
    assert len(_picked(db)) == 3


def test_at_most_six(db):
    dishes = [_dish(db, f"блюдо {n}") for n in range(9)]
    for n in (1, 2):
        _day(db, _ago(n), [(d,) for d in dishes])
    assert len(_picked(db)) == usual_foods.MAX_SHOWN == 6


def test_a_star_breaks_a_tie_and_a_hidden_or_merged_dish_is_gone(db):
    a, b, c, d = (_dish(db, n) for n in ("а-блюдо", "б-блюдо", "в-блюдо", "г-блюдо"))
    for n in (1, 2):
        _day(db, _ago(n), [(a,), (b,), (c,), (d,)])
    plain = _names(_picked(db))
    last = plain[-1]
    dish = db.query(PersonalFood).filter_by(canonical_name=last).one()
    db.add(FavoriteMeal(user_id=1, name=last, personal_food_id=dish.id))
    db.commit()
    assert _names(_picked(db))[0] == last
    dish.hidden_at = AT_10
    other = db.query(PersonalFood).filter_by(canonical_name=plain[0]).one()
    other.merged_into_id = dish.id
    db.commit()
    assert {last, plain[0]}.isdisjoint(_names(_picked(db)))


def test_a_dish_without_numbers_is_left_out(db):
    oats, kefir, apple, cake = _three_full_and_two_thin(db)
    bare = PersonalFood(user_id=1, canonical_name="без чисел")
    db.add(bare)
    db.commit()
    for n in (1, 2, 3):
        _meal(db, _ago(n), (bare,), hour=20)
    assert "без чисел" not in _names(_picked(db))


@BACKENDS
def test_another_persons_meals_and_answers_never_count(db):
    oats, kefir, apple, cake = _three_full_and_two_thin(db)
    theirs = [_dish(db, f"чужое {n}", user_id=2) for n in range(4)]
    for n in (1, 2, 3, 4):
        _day(db, _ago(n), [(d,) for d in theirs], user_id=2)
        _answer(db, _ago(n), "little", user_id=2)
    mine = _names(_picked(db))
    assert mine[0] == "торт"  # their «почти нет» answers took no day of mine
    assert not any(name.startswith("чужое") for name in mine)
    assert all(name.startswith("чужое") for name in _names(_picked(db, user_id=2)))


def test_the_day_follows_the_persons_zone(db):
    """A meal at 01:00 Tbilisi on Tuesday is Monday evening in London."""
    london = ZoneInfo("Europe/London")
    oats, kefir, apple = (_dish(db, n) for n in ("овсянка", "кефир", "яблоко"))
    for n in (2, 3):
        _day(db, _ago(n), [(oats,), (kefir,), (apple,)])
    late = Meal(
        user_id=1,
        description="кефир",
        meal_time=_utc(YESTERDAY, 1),
        sent_at=_utc(YESTERDAY, 1),
    )
    db.add(late)
    db.flush()
    db.add(
        MealItem(
            meal_id=late.id, origin_meal_id=late.id, personal_food_id=kefir.id, name="x"
        )
    )
    db.commit()
    assert "кефир" not in _names(_picked(db))  # Tuesday in Tbilisi: already on it
    in_london = usual_foods.usual_foods(db, _user(db), YESTERDAY, london)
    assert "кефир" in _names(in_london)  # Monday in London: offered for Tuesday


# --- the screen ---------------------------------------------------------------------


def _asked(db, **kw):
    row = crud_morning_answer.claim(db, user_id=1, day=YESTERDAY, chat_id=42, now=AT_10)
    row.status, row.message_id = "sent", 700
    for key, value in kw.items():
        setattr(row, key, value)
    db.commit()
    return row


def _tap(db, data, now=AT_10, telegram_id=42):
    return morning.handle_callback(db, telegram_id, data, now=now)


def _labels(screen) -> list[str]:
    return [b.text for row in screen.markup.inline_keyboard for b in row]


def _data(screen, label) -> str:
    rows = screen.markup.inline_keyboard
    return next(b.callback_data for row in rows for b in row if b.text == label)


def _ready(db):
    """Four usual dishes, the cake first (every day full at a median of 1 meal); the
    question asked about Tuesday."""
    _three_full_and_two_thin(db)
    return _asked(db)


def _usual_meals(db):
    return (
        db.query(Meal)
        .filter(Meal.resolution_source == "exact_name", Meal.deleted_at.is_(None))
        .all()
    )


@pytest.mark.parametrize("code", ["part", "little"])
def test_a_not_all_answer_shows_the_list_under_it(db, code):
    row = _ready(db)
    screen = _tap(db, f"mq:a:{row.id}:{code}")
    head, ask = screen.text.split("\n\n")
    assert head == morning.answered_view(row).text  # the D14 text, unchanged
    assert ask == (
        "Может, было что-то из привычного? Отмеченное запишу на вторник, без времени."
    )
    assert _labels(screen) == [
        "торт", "овсянка", "кефир", "яблоко", "✅ ОК", "✏️ Изменить ответ",
    ]  # fmt: skip
    assert not screen.toast
    db.refresh(row)
    assert len(row.suggested) == 4


def test_yes_shows_no_list_and_computes_none(db):
    row = _ready(db)
    screen = _tap(db, f"mq:a:{row.id}:all")
    assert _labels(screen) == ["✅ ОК", "✏️ Изменить ответ"]
    db.refresh(row)
    assert row.suggested is None


def test_too_few_dishes_leave_the_answer_screen_as_it_was(db):
    row = _asked(db)
    screen = _tap(db, f"mq:a:{row.id}:part")
    assert screen.text == "✓ Ответ сохранён: частично.\nВторник считается как обычно."
    assert _labels(screen) == ["✅ ОК", "✏️ Изменить ответ"]
    db.refresh(row)
    assert row.suggested == []  # worked out once: not again on every tap


def test_ticks_toggle_and_the_write_button_counts_them(db):
    row = _ready(db)
    screen = _tap(db, f"mq:a:{row.id}:part")
    screen = _tap(db, _data(screen, "кефир"))
    assert _labels(screen) == [
        "торт", "овсянка", "✅ кефир", "яблоко", "➕ Записать (1)", "✏️ Изменить ответ",
    ]  # fmt: skip
    # no ✅ ОК beside the ticks: it read as «confirm» and would drop them unseen
    assert not screen.toast
    screen = _tap(db, _data(screen, "торт"))
    assert "➕ Записать (2)" in _labels(screen)
    screen = _tap(db, _data(screen, "✅ кефир"))
    assert "кефир" in _labels(screen) and "➕ Записать (1)" in _labels(screen)
    screen = _tap(db, _data(screen, "✅ торт"))
    assert not any(label.startswith("➕ Записать") for label in _labels(screen))
    assert "✅ ОК" in _labels(screen)  # no ticks left: the way to close is back
    assert _usual_meals(db) == []  # a tick writes nothing


@BACKENDS
def test_the_order_is_fixed_when_first_drawn(db):
    row = _ready(db)
    first = _labels(_tap(db, f"mq:a:{row.id}:part"))
    apple = db.query(PersonalFood).filter_by(canonical_name="яблоко").one()
    for n in (10, 11, 12, 13, 14):
        _meal(db, _ago(n), (apple,))  # the apple would rank first now
    assert _labels(_tap(db, f"mq:a:{row.id}:little")) == first


@BACKENDS
def test_write_records_the_ticked_dishes_on_the_day_without_a_clock(db):
    row = _ready(db)
    screen = _tap(db, f"mq:a:{row.id}:part")
    screen = _tap(db, _data(screen, "кефир"))
    screen = _tap(db, _data(screen, "торт"))
    screen = _tap(db, _data(screen, "➕ Записать (2)"))
    # in the order shown: the cake first
    assert screen.text == "✓ Записано на вторник, без времени:\n• торт\n• кефир"
    assert _labels(screen) == ["✅ ОК", "↩️ Отменить"]
    assert screen.markup.inline_keyboard[0][0].callback_data == close_row.CALLBACK
    assert screen.toast == "Записано"
    (meal,) = _usual_meals(db)
    assert screen.meal_id == meal.id
    assert meal.time_precision == "day_only" and meal.time_source == "reminder"
    start, end = stats_screen._day_bounds(YESTERDAY, ZONE)
    assert start <= meal.meal_time.replace(tzinfo=UTC) < end
    assert meal.sent_at.replace(tzinfo=UTC) == AT_10
    assert meal.resolution_signals["morning_answer_id"] == row.id
    items = db.query(MealItem).filter_by(meal_id=meal.id).order_by(MealItem.position)
    assert [i.name for i in items] == ["торт", "кефир"]
    # the usual portion of each: 200 g at 100 kcal on 100 g, so 400 for the two
    assert meal.calories == 400
    db.refresh(row)
    assert row.answer == "part"  # the answer is the person's: a record moves it not


def test_little_stays_out_of_the_averages_after_a_record(db):
    row = _ready(db)
    screen = _tap(db, f"mq:a:{row.id}:little")
    screen = _tap(db, _data(screen, "кефир"))
    _tap(db, _data(screen, "➕ Записать (1)"))
    assert morning.little_days(db, _user(db), YESTERDAY, YESTERDAY) == {YESTERDAY}


@BACKENDS
def test_one_answer_records_once_until_its_record_is_undone(db):
    row = _ready(db)
    screen = _tap(db, f"mq:a:{row.id}:part")
    screen = _tap(db, _data(screen, "кефир"))
    write = _data(screen, "➕ Записать (1)")
    first = _tap(db, write)
    again = _tap(db, write, now=AT_10 + timedelta(seconds=5))
    assert len(_usual_meals(db)) == 1 and again.meal_id == first.meal_id
    later = _tap(db, write, now=AT_10 + timedelta(minutes=30))
    assert len(_usual_meals(db)) == 1 and later.meal_id == first.meal_id
    _tap(db, _data(first, "↩️ Отменить"))
    assert _usual_meals(db) == []
    _tap(db, write, now=AT_10 + timedelta(minutes=31))
    assert len(_usual_meals(db)) == 1  # the control: once undone, it records anew


def test_a_stale_keyboard_cannot_write_a_second_record(db):
    """Taps from the list Telegram still showed while «Записано» was on its way."""
    row = _ready(db)
    screen = _tap(db, f"mq:a:{row.id}:part")
    one = _tap(db, _data(screen, "кефир"))
    stale_tick = _data(one, "овсянка")  # would tick a second dish
    written = _tap(db, _data(one, "➕ Записать (1)"))
    two = _tap(db, stale_tick)
    assert two.text == written.text and "↩️ Отменить" in _labels(two)
    assert not any(label.startswith("➕") for label in _labels(two))
    both = _tap(db, f"mq:w:{row.id}:{int(stale_tick.split(':')[-1], 16):x}")
    assert len(_usual_meals(db)) == 1 and both.meal_id == written.meal_id


def test_undo_deletes_the_record_and_brings_back_the_ticks(db):
    row = _ready(db)
    screen = _tap(db, f"mq:a:{row.id}:part")
    screen = _tap(db, _data(screen, "кефир"))
    written = _tap(db, _data(screen, "➕ Записать (1)"))
    back = _tap(db, _data(written, "↩️ Отменить"))
    assert _usual_meals(db) == []
    assert back.toast == "Отменено"
    assert "✅ кефир" in _labels(back) and "➕ Записать (1)" in _labels(back)
    again = _tap(db, _data(written, "↩️ Отменить"))
    assert again.toast == "Эта запись уже отменена"


def test_an_undo_that_finds_the_record_gone_says_so(db, monkeypatch, caplog):
    """A race between the guard's read and the delete: no «Отменено» for nothing."""
    from app.services import meal_items

    row = _ready(db)
    screen = _tap(db, f"mq:a:{row.id}:part")
    written = _tap(db, _data(_tap(db, _data(screen, "кефир")), "➕ Записать (1)"))
    monkeypatch.setattr(
        meal_items, "delete_meal", lambda *a: meal_items.Change(meal_items.STALE)
    )
    with caplog.at_level("WARNING"):
        back = _tap(db, _data(written, "↩️ Отменить"))
    assert back.toast == "Эта запись уже отменена"
    assert "undo found meal" in caplog.text


def test_the_record_is_on_a_non_tbilisi_persons_own_day(db):
    user = _user(db)
    user.settings = {"timezone": "America/New_York"}
    db.commit()
    row = _ready(db)
    screen = _tap(db, f"mq:a:{row.id}:part")
    screen = _tap(db, _data(screen, "кефир"))
    _tap(db, _data(screen, "➕ Записать (1)"))
    (meal,) = _usual_meals(db)
    ny = ZoneInfo("America/New_York")
    assert meal.meal_time.replace(tzinfo=UTC).astimezone(ny).date() == YESTERDAY
    # Noon in New York, not in the default zone or UTC: those fall on the same date.
    assert meal.meal_time.replace(tzinfo=UTC) == datetime(2026, 11, 10, 17, tzinfo=UTC)


def test_a_foreign_or_malformed_tap_writes_nothing(db):
    row = _ready(db)
    screen = _tap(db, f"mq:a:{row.id}:part")
    write = _data(_tap(db, _data(screen, "кефир")), "➕ Записать (1)")
    _tap(db, write, telegram_id=43)  # another person's row
    _tap(db, f"mq:w:{row.id}:ff")  # bits past the list
    _tap(db, f"mq:w:{row.id}:zz")  # not a mask at all
    assert _usual_meals(db) == []
    _tap(db, write)
    assert len(_usual_meals(db)) == 1  # the control: the owner's own tap writes


def test_a_tick_or_write_after_changing_to_yes_is_refused(db, caplog):
    row = _ready(db)
    screen = _tap(db, f"mq:a:{row.id}:part")
    tick = _data(screen, "кефир")
    write = _data(_tap(db, tick), "➕ Записать (1)")
    _tap(db, f"mq:a:{row.id}:all")
    with caplog.at_level("WARNING"):
        stale = _tap(db, tick)
        assert "кефир" not in _labels(stale)
        assert "unknown or foreign data" in caplog.text  # refused, not a quiet redraw
        _tap(db, write)  # the stale list's «Записать», after «Да»
    assert _usual_meals(db) == []


def test_a_long_name_is_cut_at_a_word():
    cut = morning._cut("салат из свежих овощей с оливковым маслом и сыром")
    assert cut.endswith("…") and len(cut) <= morning.NAME_MAX
    assert cut == "салат из свежих овощей с…"
    assert morning._cut("кефир") == "кефир"


def test_every_callback_fits_in_64_bytes(db):
    row = _ready(db)
    _tap(db, f"mq:a:{row.id}:part")
    row.id = 999_999_999_999  # not committed: only the drawing reads it
    screen = morning.answered_view(row, db, 0b1111)
    for line in screen.markup.inline_keyboard:
        for button in line:
            assert len(button.callback_data.encode()) <= 64
    long_undo = f"mq:u:{row.id}:{2**31 - 1}:3f"
    assert len(long_undo.encode()) <= 64 and re.fullmatch(
        morning._VERBS[3][0].pattern, long_undo
    )


def test_the_words_are_neutral_and_short(db):
    row = _ready(db)
    screen = _tap(db, f"mq:a:{row.id}:part")
    written = _tap(db, _data(_tap(db, _data(screen, "кефир")), "➕ Записать (1)"))
    for text in (screen.text, written.text):
        assert not re.search(r"\b(ел|ела|съел|съела|забыл\w*|нужно|надо)\b", text)
        assert all(len(line) <= 130 for line in text.split("\n"))


def test_usual_dish_is_a_plain_pair():
    assert UsualDish(1, "кефир") == UsualDish(1, "кефир")


def test_the_written_message_holds_its_meal_for_a_reply(db, factory, monkeypatch):
    """Through the real callback: a reply to «Записано» means that meal, and after
    ↩️ Отменить it no longer does."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.models.meal_message import MealMessage
    from app.services import telegram as tg

    monkeypatch.setattr(settings, "BOT_ACCESS_MODE", "open", raising=False)
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_IDS", "1")
    monkeypatch.setattr(tg, "SessionLocal", factory)
    row = _ready(db)
    screen = _tap(db, f"mq:a:{row.id}:part")
    write = _data(_tap(db, _data(screen, "кефир")), "➕ Записать (1)")

    def press(data):
        query = SimpleNamespace(
            data=data,
            message=SimpleNamespace(message_id=700, chat_id=42),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        update = SimpleNamespace(
            callback_query=query, effective_user=SimpleNamespace(id=42)
        )
        asyncio.run(tg.morning_callback(update, SimpleNamespace()))
        return query

    query = press(write)
    assert query.edit_message_text.await_args.args[0].startswith("✓ Записано")
    (meal,) = _usual_meals(db)
    db.expire_all()
    mapped = db.query(MealMessage).filter_by(chat_id=42, message_id=700).all()
    assert [m.meal_id for m in mapped] == [meal.id]
    undo = next(
        b.callback_data
        for r in query.edit_message_text.await_args.kwargs[
            "reply_markup"
        ].inline_keyboard
        for b in r
        if b.text == "↩️ Отменить"
    )
    press(undo)
    db.expire_all()
    assert db.query(MealMessage).filter_by(chat_id=42, message_id=700).all() == []


def test_a_failing_list_leaves_the_answer_saved_and_plain(db, monkeypatch, caplog):
    row = _ready(db)

    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(usual_foods, "usual_foods", broken)
    with caplog.at_level("ERROR"):
        screen = _tap(db, f"mq:a:{row.id}:part")
    assert "usual foods failed" in caplog.text
    assert "Ответ сохранён" in screen.text and "кефир" not in _labels(screen)
    db.expire_all()
    fresh = db.get(MorningAnswer, row.id)
    assert fresh.answer == "part" and fresh.suggested is None  # tried again next tap
    monkeypatch.undo()
    assert "кефир" in _labels(_tap(db, f"mq:a:{row.id}:part"))  # the control


def test_a_stale_write_after_the_dish_went_still_shows_the_record(db):
    row = _ready(db)
    screen = _tap(db, f"mq:a:{row.id}:part")
    write = _data(_tap(db, _data(screen, "кефир")), "➕ Записать (1)")
    _tap(db, write)
    kefir = db.query(PersonalFood).filter_by(canonical_name="кефир").one()
    kefir.hidden_at = AT_10
    db.commit()
    again = _tap(db, write)
    assert "↩️ Отменить" in _labels(again)  # the record, not an empty list
    assert len(_usual_meals(db)) == 1
