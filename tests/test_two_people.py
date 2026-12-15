"""Two people, one bot: nothing of one reaches the other, by any way in (slice O).

Every id-bearing verb of ``ml:``, ``dh:``, ``fav:`` and ``wt:`` is tapped by B with A's
ids through the real application. B sees no word of A's, no row moves, and the guard says
it was the guard. Then A taps the same data: that tap must get past the guard and do its
work, or the probe would only be showing that the id was wrong.
``test_every_id_bearing_verb_is_probed`` reads the verb tables, so a new verb with no
probe here fails.

SQLite by default. ``TWO_PEOPLE_DB_URL`` runs the same file on a migrated Postgres, whose
tables it empties: never point it at anything but a throwaway database.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select
from sqlalchemy import text as sql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import object_session, sessionmaker
from sqlalchemy.pool import StaticPool
from telegram import Update

import app.services.access_control as access_control
import app.services.action_journal as action_journal
import app.services.ai_call_log_service as log_service
import app.services.inbound_message_service as inbound_service
import app.services.model_selection as model_selection
import app.services.telegram as tg
import app.services.usage_ledger as usage_ledger
from app.core.config import settings
from app.crud.crud_access_grant import crud_access_grant
from app.crud.crud_action_event import crud_action_event
from app.crud.crud_feedback import crud_feedback
from app.crud.crud_meal_item import crud_meal_item
from app.crud.crud_personal_food import crud_personal_food
from app.crud.crud_subscription import crud_subscription
from app.crud.crud_usage_ledger import crud_usage_ledger
from app.crud.crud_user import crud_user
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models import (
    ActionEvent,
    BodyMetric,
    DishTidyBatch,
    FavoriteMeal,
    Feedback,
    Meal,
    MealMessage,
    MealReading,
    MealSource,
    PersonalFood,
    PersonalFoodEmbedding,
    RecordEvent,
    UsageLedger,
    User,
)
from app.services import (
    dish_tidy_screen,
    dishes,
    favorites,
    feedback_inbox,
    feedback_screen,
    invites,
    meal_card,
    meal_items,
    people_screen,
    weight_screen,
    welcome_screen,
)
from app.services.openai_service import OpenAIService
from app.services.product_lookup_service import ImageSignals, SavedFoodRAGStrategy
from tests.test_capture_router import NOW_TS, NUTRITION, Wire

A, B = 1001, 2002
_COMMAND = {"type": "bot_command", "offset": 0, "length": 6}
MARK = "зюзя"  # in every name of A's, and nowhere else
A_FILE = "zyuzya-file"
A_KCAL = 613
TZ = {"timezone": "Asia/Tbilisi"}
LINE, CHOOSER = 7700, 7701
_ids = iter(range(100, 10_000_000))
# Written by the bot about what the tap itself did, for anyone: not a row of a person.
_LOGS = {"inbound_messages", "ai_call_logs", "action_events", "usage_ledger"}
PG_URL = os.environ.get("TWO_PEOPLE_DB_URL")


class Chats(Wire):
    """Answers in the chat it was asked about, so a mapped message is mapped right."""

    def _result(self, name, params):
        result = super()._result(name, params)
        if isinstance(result, dict) and "chat" in result and "chat_id" in params:
            result["chat"]["id"] = int(params["chat_id"])
        return result


def _engine():
    if PG_URL:
        engine = create_engine(PG_URL)
        names = ", ".join(t.name for t in Base.metadata.sorted_tables)
        with engine.begin() as connection:
            connection.execute(sql(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
        return engine
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return engine


@pytest.fixture
def Session(monkeypatch):
    engine = _engine()
    factory = sessionmaker(bind=engine)
    for module in (
        tg,
        inbound_service,
        log_service,
        model_selection,
        usage_ledger,
        action_journal,
        access_control,
    ):
        monkeypatch.setattr(module, "SessionLocal", factory)
    monkeypatch.setattr(settings, "TELEGRAM_ADMIN_IDS", str(A))
    # A person the gate lets in. Dropped there, B would pass every probe below unasked.
    monkeypatch.setattr(settings, "BOT_ACCESS_MODE", "whitelist")
    monkeypatch.setattr(settings, "ALLOWED_TELEGRAM_IDS", str(B))
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "123:fake")
    monkeypatch.setattr(tg, "_schedule_personal_food_save", lambda **_: None)
    monkeypatch.setattr(tg._card_delivery, "_screens", {})
    yield factory
    engine.dispose()


@pytest.fixture
def model(monkeypatch):
    """No model is reached: what it was asked stays here, to be looked at."""
    asked = SimpleNamespace(text=[], image=[], answer=dict(NUTRITION))

    async def analyze(*, kind, payload, input_ref, telegram_id):
        asked.text.append(payload)
        return dict(asked.answer)

    async def resolve(payload, *, telegram_id, input_ref, caption=None, more_images=()):
        asked.image.append(payload)
        raise RuntimeError("the model is not up in this test")

    monkeypatch.setattr(tg, "_analyze_and_parse", analyze)
    monkeypatch.setattr(tg, "resolve_meal_nutrition", resolve)
    return asked


def _person(db, telegram_id: int) -> User:
    user = User(telegram_id=telegram_id, username=f"u{telegram_id}", settings=dict(TZ))
    db.add(user)
    db.commit()
    return user


def _dish(db, user, name, **columns) -> PersonalFood:
    dish = PersonalFood(
        user_id=user.id,
        canonical_name=name,
        per_100g_calories=A_KCAL,
        per_100g_proteins=12,
        per_100g_fats=14,
        per_100g_carbs=1,
        numbers_basis="per_100",
        **columns,
    )
    db.add(dish)
    db.commit()
    return dish


def _meal(db, user, dish, when, *names, **columns) -> Meal:
    meal = Meal(
        user_id=user.id,
        description=", ".join(names or (dish.canonical_name,)),
        meal_time=when,
        sent_at=when,
        calories=A_KCAL,
        nutrients={"foods": list(names or (dish.canonical_name,))},
        **columns,
    )
    db.add(meal)
    db.flush()
    for name in names or (dish.canonical_name,):
        crud_meal_item.add(
            db,
            meal_id=meal.id,
            name=name,
            personal_food_id=dish.id,
            base_calories=A_KCAL,
        )
    db.commit()
    return meal


def _source(db, user, chat, message_id, meal=None, **columns) -> MealSource:
    columns.setdefault("kind", "text")
    source = MealSource(
        user_id=user.id,
        meal_id=meal.id if meal else None,
        origin_meal_id=meal.id if meal else None,
        chat_id=chat,
        message_id=message_id,
        sent_at=datetime.now(UTC),
        **columns,
    )
    db.add(source)
    db.commit()
    return source


def _world(db) -> SimpleNamespace:
    """A's life in rows, one for each thing a verb can want. B has a little of their own,
    so that B's fallback screens are not empty ones."""
    a, b = _person(db, A), _person(db, B)
    crud_access_grant.grant(db, 7_000_000_001, f"{MARK} Мика", None, granted_by=A)
    now = datetime.now(UTC)
    ago = lambda **kw: now - timedelta(**kw)  # noqa: E731
    soup = _dish(db, a, f"{MARK} суп", barcode="4600000000001")
    porridge = _dish(db, a, f"{MARK} каша")
    hidden = _dish(db, a, f"{MARK} скрытое", hidden_at=ago(days=1))
    meal_items.save_exact(db, a.id, [soup], meal_time=ago(days=9))

    lunch = _meal(db, a, soup, ago(minutes=50), f"{MARK} суп", f"{MARK} каша")
    item = crud_meal_item.live(db, lunch.id)[0]
    db.add(MealMessage(chat_id=A, message_id=LINE, meal_id=lunch.id, view="line"))
    _source(db, a, A, 7600, lunch, text=f"{MARK} суп, {MARK} каша")
    db.commit()

    # Near enough to be joined with ``lunch``, and joined with its own second.
    near = _meal(db, a, porridge, ago(minutes=40), f"{MARK} каша рядом")
    near_item = crud_meal_item.live(db, near.id)[0]
    _source(db, a, A, 7601, near, text=f"{MARK} каша рядом")
    db.commit()
    host = _meal(db, a, soup, ago(hours=8), f"{MARK} ужин")
    _source(db, a, A, 7602, host, text=f"{MARK} ужин")
    guest = _meal(db, a, porridge, ago(hours=8, minutes=5), f"{MARK} закуска")
    guest_source = _source(db, a, A, 7603, guest, text=f"{MARK} закуска")
    assert meal_items.join(db, a.id, host.id, guest.id).status == meal_items.DONE

    album = _meal(db, a, soup, ago(hours=30), f"{MARK} альбом")
    for number in (7604, 7605):
        _source(
            db, a, A, number, album, kind="photo", media_group_id="g", file_id=A_FILE
        )
    voice = _meal(db, a, soup, ago(hours=32), f"{MARK} голос")
    _source(db, a, A, 7606, voice, kind="voice", file_id=A_FILE)
    db.add(
        MealReading(
            meal_id=voice.id,
            kind="transcription",
            status=meal_card.HEARD,
            output={"transcript": f"{MARK} голос"},
        )
    )
    draft = _meal(db, a, soup, ago(hours=34), f"{MARK} черновик", is_draft=True)
    unread = Meal(
        user_id=a.id,
        description="",
        meal_time=ago(hours=36),
        sent_at=ago(hours=36),
        reading_status="failed",
    )
    db.add(unread)
    db.commit()
    _source(db, a, A, 7607, unread, kind="photo", file_id=A_FILE)
    no_food = _source(db, a, A, 7608, text=f"{MARK} размышления")
    repeat = _source(db, a, A, 7609, text="добавка")
    remove = _source(db, a, A, 7610, text=f"убери {MARK} суп")
    db.add(MealMessage(chat_id=A, message_id=CHOOSER, meal_id=lunch.id, view="other"))
    db.commit()

    undoable = _meal(db, a, soup, ago(hours=38), f"{MARK} порция")
    undo_item = crud_meal_item.live(db, undoable.id)[0]
    event = meal_items.set_grams(db, a.id, undo_item.id, 321).event
    logged = meal_items.save_exact(db, a.id, [porridge], meal_time=ago(hours=40))
    logged.resolution_source = favorites.FAVORITE_SOURCE

    star = FavoriteMeal(
        user_id=a.id,
        name=f"{MARK} суп",
        personal_food_id=soup.id,
        calories=A_KCAL,
        nutrients={"foods": [f"{MARK} суп"]},
        use_count=2,
    )
    gone_star = FavoriteMeal(
        user_id=a.id,
        name=f"{MARK} каша",
        personal_food_id=porridge.id,
        calories=A_KCAL,
        nutrients={"foods": [f"{MARK} каша"]},
        removed_at=ago(days=1),
    )
    weight = BodyMetric(
        user_id=a.id,
        weight=61.3,
        timestamp=ago(hours=2),
        metrics={"source": weight_screen.SOURCE},
    )
    db.add_all([star, gone_star, weight])
    db.commit()
    hidden.hidden_at = None
    db.commit()
    dishes.handle_callback(db, A, f"dh:x:{hidden.id}")
    hide_event = db.scalar(
        select(RecordEvent.id)
        .where(RecordEvent.user_id == a.id)
        .order_by(RecordEvent.id.desc())
    )

    feedback = crud_feedback.create(
        db,
        telegram_id=A,
        kind="text",
        text=f"{MARK} суп",
        journal="10:00 ✍️ текст",
        original={
            "message_id": 7999,
            "date": int(ago(hours=1).timestamp()),
            "chat": {"id": A, "type": "private"},
            "from": {"id": A, "is_bot": False, "first_name": "x"},
            "text": f"{MARK} суп",
        },
    )

    voice_feedback = crud_feedback.create(
        db,
        telegram_id=A,
        kind="voice",
        text=f"{MARK} голосом",
        file_id=A_FILE,
        original={"message_id": 7998, "voice": {"file_id": A_FILE}},
    )

    # B's own. B holds a real grant: a locked person would pass every probe here.
    crud_subscription.create_subscription(db, telegram_id=B, granted_by_telegram_id=A)
    borscht = _dish(db, b, "борщ")
    b_meal = _meal(db, b, borscht, ago(minutes=30), "борщ")
    b_item = crud_meal_item.live(db, b_meal.id)[0]
    b_source = _source(db, b, B, 7600, text="добавка")
    db.add(MealMessage(chat_id=B, message_id=LINE + 2, meal_id=b_meal.id, view="line"))
    db.commit()

    # A's 🍲 tidy-up: one pair merged by itself, the batch open on the screen.
    _dish(db, a, f"{MARK} соус томатный")
    _dish(db, a, f"{MARK} томатный соус")
    db.commit()
    dish_tidy_screen.handle_callback(db, A, "dt:o", message_id=7700 + 50)
    tidy = db.scalar(select(DishTidyBatch.id).where(DishTidyBatch.user_id == a.id))
    assert tidy is not None
    # Two changes of one message to one meal, for one «↩️ Вернуть» (stage 9).
    pair_meal = _meal(db, a, soup, ago(hours=37), f"{MARK} пара")
    pair_item = crud_meal_item.live(db, pair_meal.id)[0]
    pair = [
        meal_items.set_grams(db, a.id, pair_item.id, g).event.id for g in (200, 210)
    ]
    b_event = meal_items.set_grams(db, b.id, b_item.id, 99).event.id

    return SimpleNamespace(
        a=a,
        b=b,
        pair=pair,
        b_event=b_event,
        lunch=lunch.id,
        item=item.id,
        near=near.id,
        near_item=near_item.id,
        host=host.id,
        guest_source=guest_source.id,
        album=album.id,
        voice=voice.id,
        draft=draft.id,
        unread=unread.id,
        no_food=no_food.id,
        repeat=repeat.id,
        remove=remove.id,
        event=event.id,
        logged=logged.id,
        invited=7_000_000_001,
        feedback=feedback.id,
        voice_feedback=voice_feedback.id,
        soup=soup.id,
        porridge=porridge.id,
        hidden=hidden.id,
        hide_event=hide_event,
        star=star.id,
        gone_star=gone_star.id,
        weight=weight.id,
        at=int((now - timedelta(minutes=70)).timestamp()),
        borscht=borscht.id,
        b_meal=b_meal.id,
        b_item=b_item.id,
        b_source=b_source.id,
        tidy=tidy,
    )


@pytest.fixture
def db(Session):
    session = Session()
    yield session
    session.close()


@pytest.fixture
def world(db, model, monkeypatch):
    # The embeddings' self-join is Postgres SQL: the stems alone judge here.
    monkeypatch.setattr(crud_personal_food, "close_pairs", lambda *a, **k: {})
    return _world(db)


def _as(person: int, **fields) -> dict:
    return {
        "message_id": next(_ids),
        "date": NOW_TS,
        "chat": {"id": person, "type": "private"},
        "from": {"id": person, "is_bot": False, "first_name": "x", "username": "x"},
        **fields,
    }


def _run(person_updates) -> Chats:
    """Each dict one update through the real application; returns the wire."""
    tg._card_delivery._screens.clear()
    box = {}

    async def steps():
        application = tg.create_bot_application()
        wire = Chats()
        application.bot._request = (wire, wire)
        await application.initialize()
        await application.start()
        box["wire"] = wire
        try:
            for update in person_updates:
                await application.process_update(
                    Update.de_json(update, application.bot)
                )
                await asyncio.gather(*list(tg._meal_reads), return_exceptions=True)
        finally:
            await application.stop()
            await application.shutdown()

    asyncio.run(steps())
    return box["wire"]


def _tap(person: int, data: str, message_id: int = 4900) -> Chats:
    message = _as(person)
    return _run(
        [
            {
                "update_id": message["message_id"],
                "callback_query": {
                    "id": "1",
                    "from": message["from"],
                    "chat_instance": "c",
                    "data": data,
                    "message": {
                        "message_id": message_id,
                        "date": NOW_TS,
                        "chat": message["chat"],
                        "text": "x",
                    },
                },
            }
        ]
    )


def _say(person: int, body: str, **fields) -> Chats:
    message = _as(person, text=body, **fields)
    return _run([{"update_id": message["message_id"], "message": message}])


def _rows(db) -> dict:
    """Every row of every table, as it stands."""
    db.expire_all()
    rows = {}
    for table in Base.metadata.sorted_tables:
        if table.name in _LOGS:
            continue
        keys = [c.name for c in table.primary_key.columns]
        for row in db.execute(select(table)).mappings():
            rows[(table.name, *[row[k] for k in keys])] = {
                k: repr(v) for k, v in row.items()
            }
    return rows


def _moved(before: dict, after: dict, b_id: int | None = None) -> dict:
    """What changed. B's settings hold the slot a tap closes, and are B's to change."""
    moved = {}
    for key in before.keys() | after.keys():
        was, now = before.get(key), after.get(key)
        if was == now:
            continue
        if b_id is not None and key[:2] == ("users", b_id) and was and now:
            ignored = ("settings", "updated_at")
            if {k: v for k, v in was.items() if k not in ignored} == {
                k: v for k, v in now.items() if k not in ignored
            }:
                continue
        moved[key] = (was, now)
    return moved


def _shown_to(wire: Chats) -> list:
    """What came down the wire, in order: every word, label and file of it."""
    seen = []
    for name, params in wire.calls:
        if name in ("getMe", "getFile"):
            continue
        shown = {k: v for k, v in params.items() if k not in ("message_id", "chat_id")}
        seen.append((name, json.dumps(shown, ensure_ascii=False, default=str)))
    return seen


def _assert_nothing_of_a(wire: Chats, person: int = B) -> None:
    assert _shown_to(wire), "B got no answer at all: stopped at a gate, not at the row"
    words = " ".join(body for _name, body in _shown_to(wire)).casefold()
    assert MARK not in words, words
    assert A_FILE not in words, words
    for name, params in wire.calls:
        if "chat_id" in params:
            assert int(params["chat_id"]) == person, (name, params)


# What each verb is given: ``w`` holds A's ids.
PROBES = {
    "fb:food": lambda w: f"fb:food:{w.feedback}",
    "usr:p": lambda w: f"usr:p:{w.invited}",
    "usr:c": lambda w: f"usr:c:{w.invited}",
    "usr:x": lambda w: f"usr:x:{w.invited}",
    "usr:u": lambda w: f"usr:u:{w.invited}",
    "usr:tc": lambda w: f"usr:tc:{w.invited}:3",
    "usr:ti": lambda w: f"usr:ti:{w.invited}:3",
    "usr:fp": lambda w: f"usr:fp:{A}:0",
    "usr:fr": lambda w: f"usr:fr:{w.feedback}:0:0",
    "usr:ff": lambda w: f"usr:ff:{w.voice_feedback}:0:0",
    "ml:r": lambda w: f"ml:r:{w.lunch}",
    "ml:o": lambda w: f"ml:o:{w.lunch}:r",
    "ml:op": lambda w: f"ml:op:{w.lunch}:0:r",
    "ml:mo": lambda w: f"ml:mo:{w.lunch}:r",
    "ml:gr": lambda w: f"ml:gr:{w.lunch}:r",
    "ml:gt": lambda w: f"ml:gt:{w.lunch}:veg:r",
    "ml:n": lambda w: f"ml:n:{w.lunch}:1:r",
    "ml:i": lambda w: f"ml:i:{w.item}:r",
    "ml:ni": lambda w: f"ml:ni:{w.item}:1:r",
    "ml:q": lambda w: f"ml:q:{w.item}:2:r",
    "ml:g": lambda w: f"ml:g:{w.item}:r",
    "ml:x": lambda w: f"ml:x:{w.item}:r",
    "ml:d": lambda w: f"ml:d:{w.lunch}:r",
    "ml:u": lambda w: f"ml:u:{w.event}:r",
    "ml:uu": lambda w: f"ml:uu:{w.pair[0]}.{w.pair[1]}:r",
    "ml:t": lambda w: f"ml:t:{w.lunch}:r",
    "ml:ts": lambda w: f"ml:ts:{w.lunch}:{w.at}:e:r",
    "ml:pk": lambda w: f"ml:pk:{w.lunch}:a:r:0",
    "ml:pa": lambda w: f"ml:pa:{w.lunch}:{w.soup}:r",
    "ml:pr": lambda w: f"ml:pr:{w.item}:{w.porridge}:r",
    "ml:fi": lambda w: f"ml:fi:{w.near_item}:1:r",
    "ml:fm": lambda w: f"ml:fm:{w.lunch}:1:r",
    "ml:ka": lambda w: f"ml:ka:{w.remove}:{w.item}",
    "ml:kw": lambda w: f"ml:kw:{w.repeat}",
    "ml:kn": lambda w: f"ml:kn:{w.repeat}",
    "ml:ga": lambda w: f"ml:ga:{w.item}:200:r",
    "ml:ok": lambda w: f"ml:ok:{w.draft}",
    "ml:rr": lambda w: f"ml:rr:{w.unread}:r",
    "ml:w": lambda w: f"ml:w:{w.lunch}:r",
    "ml:nf": lambda w: f"ml:nf:{w.no_food}",
    "ml:vt": lambda w: f"ml:vt:{w.voice}:1",
    "ml:zq": lambda w: f"ml:zq:{w.album}:r",
    "ml:za": lambda w: f"ml:za:{w.album}",
    "ml:j": lambda w: f"ml:j:{w.lunch}:{w.near}:r",
    "ml:jl": lambda w: f"ml:jl:{w.lunch}:r",
    "ml:z": lambda w: f"ml:z:{w.guest_source}:r",
    "ml:src": lambda w: f"ml:src:{w.lunch}:r",
    "ml:sf": lambda w: f"ml:sf:{w.album}",
    "dh:o": lambda w: f"dh:o:{w.soup}:l0",
    "dh:mo": lambda w: f"dh:mo:{w.soup}:l0",
    "dh:rn": lambda w: f"dh:rn:{w.soup}",
    "dh:nm": lambda w: f"dh:nm:{w.soup}",
    "dh:pg": lambda w: f"dh:pg:{w.soup}",
    "dh:gr": lambda w: f"dh:gr:{w.soup}",
    "dh:gt": lambda w: f"dh:gt:{w.soup}:veg:1",
    "dh:n": lambda w: f"dh:n:{w.soup}:1",
    "dh:h": lambda w: f"dh:h:{w.soup}:0",
    "dh:fv": lambda w: f"dh:fv:{w.porridge}:1",
    "dh:log": lambda w: f"dh:log:{w.soup}",
    "dh:x": lambda w: f"dh:x:{w.soup}",
    "dh:u": lambda w: f"dh:u:{w.hide_event}",
    "dh:jl": lambda w: f"dh:jl:{w.soup}:0",
    "dh:jf": lambda w: f"dh:jf:{w.soup}",
    "dh:j": lambda w: f"dh:j:{w.porridge}:{w.soup}",
    "dh:jq": lambda w: f"dh:jq:{w.porridge}:{w.soup}",
    "fav:o": lambda w: f"fav:o:{w.star}:0",
    "fav:l": lambda w: f"fav:l:{w.star}:n",
    "fav:u": lambda w: f"fav:u:{w.logged}",
    "fav:g": lambda w: f"fav:g:{w.star}",
    "fav:r": lambda w: f"fav:r:{w.star}:0",
    "fav:b": lambda w: f"fav:b:{w.gone_star}:0",
    "wt:u": lambda w: f"wt:u:{w.weight}",
    "dt:k": lambda w: f"dt:k:{w.tidy}:0:0",
    "dt:a": lambda w: f"dt:a:{w.tidy}:1",
    "dt:u": lambda w: f"dt:u:{w.tidy}",
    "dt:t": lambda w: f"dt:t:{w.tidy}",
    "dt:x": lambda w: f"dt:x:{w.tidy}:1",
    "dt:s": lambda w: f"dt:s:{w.tidy}:1",
}
# The tap's own message matters to these: the chooser looks at what it answers.
ON_MESSAGE = {"ml:kw": CHOOSER, "ml:kn": CHOOSER}
# B's id beside A's: the owner of one must not let the other through.
MIXED = {
    "ml:pa": lambda w: f"ml:pa:{w.b_meal}:{w.soup}:r",
    "ml:uu": lambda w: f"ml:uu:{w.b_event}.{w.pair[1]}:r",
    "ml:pr": lambda w: f"ml:pr:{w.b_item}:{w.soup}:r",
    "ml:j": lambda w: f"ml:j:{w.b_meal}:{w.near}:r",
    "ml:j reversed": lambda w: f"ml:j:{w.near}:{w.b_meal}:r",
    "ml:ka": lambda w: f"ml:ka:{w.b_source}:{w.item}",
    "dh:j": lambda w: f"dh:j:{w.borscht}:{w.soup}",
    "dh:j reversed": lambda w: f"dh:j:{w.soup}:{w.borscht}",
    "dh:jq": lambda w: f"dh:jq:{w.borscht}:{w.soup}",
    "dh:jq reversed": lambda w: f"dh:jq:{w.soup}:{w.borscht}",
}
# No id in them, or only a date: B's own screens, which must not hold A's day.
NO_ID = {
    "fb:open": lambda w: "fb:open",
    "fb:see": lambda w: "fb:see",
    "fb:x": lambda w: "fb:x",
    "usr:l": lambda w: "usr:l:0",
    "usr:f": lambda w: "usr:f:0",
    "ml:dl": lambda w: f"ml:dl:{datetime.now(UTC):%Y%m%d}:t",
    "ml:da": lambda w: f"ml:da:{datetime.now(UTC):%Y%m%d}:t",
    "dh:l": lambda w: "dh:l:0",
    "dh:f": lambda w: "dh:f",
    "fav:p": lambda w: "fav:p:0",
    "dt:o": lambda w: "dt:o",
    "dt:on": lambda w: "dt:on",
}


def _verbs() -> set:
    """The verbs the tables hold, as ``ml:o``, read from the patterns themselves."""
    names = set()
    for module in (
        meal_card,
        dishes,
        favorites,
        people_screen,
        feedback_screen,
        dish_tidy_screen,
    ):
        for pattern, _verb in module._VERBS:
            names.add(re.match(r"[a-z]+:[a-z]*", pattern.pattern).group(0))
    return names | {"wt:u"}


def test_b_is_through_the_gate_and_works_with_their_own(db, world, model):
    """What the rest of the file stands on: B is refused for the row, not for B."""
    assert "борщ" in " ".join(b for _n, b in _shown_to(_tap(B, f"ml:r:{world.b_meal}")))
    assert "Борщ" in " ".join(
        b for _n, b in _shown_to(_tap(B, f"dh:o:{world.borscht}:l0"))
    )
    meals = db.scalars(select(Meal.id).where(Meal.user_id == world.b.id)).all()
    _say(B, "гречка")
    db.expire_all()
    assert len(db.scalars(select(Meal.id).where(Meal.user_id == world.b.id)).all()) == (
        len(meals) + 1
    )


def test_every_id_bearing_verb_is_probed():
    verbs = _verbs()
    assert "ml:src" in verbs and "dh:j" in verbs and "fav:b" in verbs  # the tables read
    assert verbs == set(PROBES) | set(NO_ID)


@pytest.mark.parametrize("verb", sorted(PROBES))
def test_a_tap_with_anothers_id_finds_nothing_and_moves_nothing(
    db, world, caplog, verb
):
    data = PROBES[verb](world)
    on = ON_MESSAGE.get(verb, 4900)
    before = _rows(db)

    with caplog.at_level(logging.WARNING):
        wire = _tap(B, data, on)

    _assert_nothing_of_a(wire)
    assert _moved(before, _rows(db), world.b.id) == {}
    if verb != "wt:u":  # that guard answers «уже отменена», and writes nothing down
        assert "unknown or foreign" in caplog.text, data  # the guard is what said no

    # The known positive: the same tap, from its owner, gets through and does its work.
    before = _rows(db)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        wire = _tap(A, data, on)
    assert "unknown or foreign" not in caplog.text, data
    assert "unknown callback" not in caplog.text, data
    words = " ".join(body for _name, body in _shown_to(wire)).casefold()
    moved = _moved(before, _rows(db))
    assert MARK in words or A_FILE in words or moved, (data, words)


@pytest.mark.parametrize("verb", sorted(MIXED))
def test_a_tap_mixing_ones_own_id_with_anothers_moves_nothing(db, world, verb):
    before = _rows(db)
    wire = _tap(B, MIXED[verb](world))
    _assert_nothing_of_a(wire)
    assert _moved(before, _rows(db), world.b.id) == {}


@pytest.mark.parametrize("verb", sorted(NO_ID))
def test_a_screen_with_no_id_is_ones_own(db, world, verb):
    _assert_nothing_of_a(_tap(B, NO_ID[verb](world)))
    # The known positive: the same screen holds A's, for A.
    # 💬 holds none of A's records by design, and the journal holds no name of food;
    # dt:on is the nothing-to-offer screen, with no dish on it.
    if verb not in ("dh:f", "ml:da", "fb:open", "fb:see", "fb:x", "dt:on"):
        words = " ".join(b for _n, b in _shown_to(_tap(A, NO_ID[verb](world))))
        assert MARK in words.casefold(), words


# --- the reply ------------------------------------------------------------------------


def _reply(person: int, message_id: int) -> dict:
    return {
        "reply_to_message": {
            "message_id": message_id,
            "date": NOW_TS,
            "chat": {"id": person, "type": "private"},
            "text": "x",
        }
    }


def _foreign_new(moved: dict, world) -> list:
    """What moved and is not B's: B may write their own rows, and nobody else's."""
    db = object_session(world.b)
    db.expire_all()

    def owners(row: dict) -> set:
        found = set()
        if "user_id" in row:
            found.add(int(row["user_id"]))
        if row.get("meal_id") not in (None, "None"):
            found.add(db.get(Meal, int(row["meal_id"])).user_id)
        return found

    wrong = []
    for key, (was, now) in moved.items():
        rows = [row for row in (was, now) if row is not None]
        if any(owners(row) != {world.b.id} for row in rows):
            wrong.append(key)
        elif any(
            row.get("personal_food_id") in {repr(world.soup), repr(world.porridge)}
            for row in rows
        ):
            wrong.append(key)
    return wrong


REPLIES = ["200", "12:10", f"убери {MARK} суп", "добавка", f"замени на {MARK} каша"]


@pytest.mark.parametrize("words", REPLIES)
@pytest.mark.parametrize("forged", [False, True], ids=["same-number", "forged-map"])
def test_a_reply_to_anothers_message_changes_nothing_of_theirs(
    db, world, words, forged
):
    """Message numbers repeat across chats, and a row that maps B's chat to A's meal is
    what a bug in the mapping would write: neither gets through."""
    if forged:
        db.add(
            MealMessage(chat_id=B, message_id=LINE, meal_id=world.lunch, view="line")
        )
        db.commit()
    before = _rows(db)

    wire = _say(B, words, **_reply(B, LINE))

    assert not _foreign_new(_moved(before, _rows(db), world.b.id), world)
    words_shown = " ".join(body for _n, body in _shown_to(wire)).casefold()
    assert f"{A_KCAL}" not in words_shown
    if MARK not in words:  # B's own words may come back to B
        _assert_nothing_of_a(wire)


def test_the_same_reply_from_its_owner_lands(db, world):
    """The known positive of the reply path."""
    before = _rows(db)
    wire = _say(A, "200", **_reply(A, LINE))
    assert _moved(before, _rows(db)), wire.calls


def test_an_edit_of_ones_own_message_with_anothers_number_stays_ones_own(db, world):
    before = _rows(db)
    message = _as(B, text="борщ", message_id=7600, edit_date=NOW_TS)
    wire = _run([{"update_id": next(_ids), "edited_message": message}])
    _assert_nothing_of_a(wire)
    assert not _foreign_new(_moved(before, _rows(db), world.b.id), world)


# --- the typed slot -------------------------------------------------------------------


def _slot(db, user, kind: str, **fields) -> None:
    db.expire_all()
    fresh = db.get(User, user.id)
    fresh.settings = {
        **(fresh.settings or {}),
        meal_card.ASK: {
            "kind": kind,
            "message_id": None,
            "at": datetime.now(UTC).isoformat(),
            "back": fields.pop("back", "r"),
            **fields,
        },
    }
    db.commit()


SLOTS = {
    meal_card.GRAMS: (lambda w: {"meal_id": w.lunch, "item_id": w.item}, "200"),
    meal_card.TIME: (lambda w: {"meal_id": w.lunch}, "12:10"),
    meal_card.DISH_ADD: (lambda w: {"meal_id": w.lunch}, "банан"),
    meal_card.DISH_REPLACE: (
        lambda w: {"meal_id": w.lunch, "item_id": w.item},
        "банан",
    ),
    meal_card.MEAL_TEXT: (lambda w: {"meal_id": w.lunch}, "банан"),
    dishes.DISH_NAME: (lambda w: {"food_id": w.soup, "back": "l0"}, "банан"),
    dishes.DISH_NUMBERS: (lambda w: {"food_id": w.soup, "back": "l0"}, "100 10 10 10"),
    dishes.DISH_PORTION: (lambda w: {"food_id": w.soup, "back": "l0"}, "200"),
    dishes.MERGE_FIND: (lambda w: {"food_id": w.soup, "back": "l0"}, "каша"),
    favorites.PORTION: (lambda w: {"food_id": w.soup, "back": str(w.star)}, "200"),
}


def test_every_slot_that_holds_an_id_is_probed():
    id_free = {dishes.DISH_FIND}
    assert set(meal_card._TYPED) == set(SLOTS) | id_free


@pytest.mark.parametrize("kind", sorted(SLOTS))
def test_a_slot_holding_anothers_id_changes_nothing_of_theirs(db, world, kind, caplog):
    fields, words = SLOTS[kind]
    _slot(db, world.b, kind, **fields(world))
    before = _rows(db)

    wire = _say(B, words)

    _assert_nothing_of_a(wire)
    assert not _foreign_new(_moved(before, _rows(db), world.b.id), world)

    # The known positive: the same slot, for its owner, gets through.
    _slot(db, world.a, kind, **fields(world))
    before = _rows(db)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        wire = _say(A, words)
    assert "unknown or foreign" not in caplog.text
    shown = " ".join(body for _n, body in _shown_to(wire)).casefold()
    assert MARK in shown or _moved(before, _rows(db)), shown


def test_a_day_slot_writes_ones_own_meal(db, world):
    _slot(db, world.b, meal_card.DAY_ADD, day=f"{datetime.now(UTC):%Y-%m-%d}")
    before = _rows(db)
    _assert_nothing_of_a(_say(B, "банан"))
    moved = _moved(before, _rows(db), world.b.id)
    assert moved and not _foreign_new(moved, world)  # the known positive: it is written


def test_the_find_slot_finds_only_ones_own(db, world):
    _slot(db, world.b, dishes.DISH_FIND, back="l0")
    assert dishes.DISH_FIND in (db.get(User, world.b.id).settings or {})["ask"]["kind"]
    wire = _say(B, "суп")
    _assert_nothing_of_a(wire)
    # The known positive.
    _slot(db, world.a, dishes.DISH_FIND, back="l0")
    assert MARK in " ".join(b for _n, b in _shown_to(_say(A, "суп"))).casefold()


# --- finding a dish -------------------------------------------------------------------


def test_the_name_and_barcode_lookups_stay_with_their_person(db, world):
    name = f"{MARK} суп"
    assert crud_personal_food.find_by_name(db, world.a.id, name).id == world.soup
    assert crud_personal_food.find_by_name(db, world.b.id, name) is None
    barcode = "4600000000001"
    found = crud_personal_food.get_by_barcode(db, barcode=barcode, user_id=world.a.id)
    assert found.id == world.soup
    assert (
        crud_personal_food.get_by_barcode(db, barcode=barcode, user_id=world.b.id)
        is None
    )
    live = crud_personal_food.list_live(db, world.b.id)
    assert [dish.id for dish in live] == [world.borscht]


def test_the_free_match_never_gives_b_a_dish_of_as(db, world):
    name = f"{MARK} суп"
    assert [d.id for d in meal_items.exact_match(db, world.a.id, name)] == [world.soup]
    assert meal_items.exact_match(db, world.b.id, name) == []
    both = f"{name}, {MARK} каша"
    assert len(meal_items.exact_match(db, world.a.id, both)) == 2
    assert meal_items.exact_match(db, world.b.id, both) == []


def test_typing_as_dish_goes_to_bs_own_row_with_none_of_as_numbers(db, world, model):
    """Through the bot: A's name costs A no model and B a read of B's own."""
    wire = _say(B, f"{MARK} суп")
    assert model.text, "known positive: B was read, not matched"
    db.expire_all()
    meals = db.scalars(
        select(Meal).where(Meal.user_id == world.b.id, Meal.id != world.b_meal)
    ).all()
    assert len(meals) == 1
    assert f"{A_KCAL}" not in " ".join(b for _n, b in _shown_to(wire))
    for item in crud_meal_item.live(db, meals[0].id):
        assert item.personal_food_id not in (world.soup, world.porridge)
        food = db.get(PersonalFood, item.personal_food_id)
        assert food is None or food.user_id == world.b.id

    model.text.clear()
    _say(A, f"{MARK} суп")
    assert not model.text  # the known positive: for A it is the free match


def test_a_portion_guess_stays_on_the_row_it_was_asked_for(db, world, monkeypatch):
    """The ask follows the slot's own dish: B's slot on A's dish asks nothing about it,
    and B's own dish of the same name takes the guess alone."""
    asked = []

    async def suggest(_self, name):
        asked.append(name)
        return '{"amount": 200, "unit": "ml"}'

    monkeypatch.setattr(OpenAIService, "suggest_portion", suggest)
    words = "100 10 10 10"
    _slot(db, world.b, dishes.DISH_NUMBERS, food_id=world.soup, back="l0")
    _say(B, words)
    assert asked == []
    assert db.get(PersonalFood, world.soup).suggested_grams is None

    same_name = _dish(db, world.b, f"{MARK} суп")
    _slot(db, world.b, dishes.DISH_NUMBERS, food_id=same_name.id, back="l0")
    _say(B, words)
    assert asked == [f"{MARK} суп"], "the known positive: B's own dish was asked about"
    db.expire_all()
    assert db.get(PersonalFood, same_name.id).suggested_grams == 200.0
    assert db.get(PersonalFood, world.soup).suggested_grams is None
    assert not meal_items.save_suggestion(
        db, world.soup, world.b.id, f"{MARK} суп", 200.0, "ml"
    ), "a row of A's is not B's to write"
    assert db.get(PersonalFood, world.soup).suggested_grams is None


async def _fake_embedding(_text):
    return [0.25] * 1536


def _rag(db, telegram_id: int, monkeypatch):
    service = SimpleNamespace(embed_text=_fake_embedding)
    monkeypatch.setattr(
        "app.services.product_lookup_service.get_openai_service", lambda: service
    )
    signals = ImageSignals(
        image_data_url="",
        barcode=None,
        vision_result={"foods": [f"{MARK} суп"]},
        portion_grams=100.0,
        telegram_id=telegram_id,
    )
    return asyncio.run(SavedFoodRAGStrategy().resolve(signals, db))


def test_the_rag_of_b_never_reaches_as_dishes(db, world, monkeypatch):
    """The real ``<=>`` on Postgres. SQLite has no such operator, so there the seam is
    patched and the person handed to it is what is asserted, beside the compiled SQL in
    test_crud_personal_food."""
    soup = db.get(PersonalFood, world.soup)
    if not PG_URL:
        people = []

        def similar(_db, *, embedding, threshold, user_id):
            people.append(user_id)
            return None

        monkeypatch.setattr(crud_personal_food, "find_similar", similar)
        assert _rag(db, B, monkeypatch) is None
        assert people == [world.b.id]
        return
    db.add(
        PersonalFoodEmbedding(
            personal_food_id=soup.id,
            text_embedded=soup.canonical_name,
            embedding=[0.25] * 1536,
        )
    )
    db.commit()
    vector = [0.25] * 1536
    found = crud_personal_food.find_similar(
        db, embedding=vector, threshold=0.15, user_id=world.a.id
    )
    assert found and found[0].id == soup.id  # the known positive
    assert (
        crud_personal_food.find_similar(
            db, embedding=vector, threshold=0.15, user_id=world.b.id
        )
        is None
    )
    assert _rag(db, A, monkeypatch) is not None
    assert _rag(db, B, monkeypatch) is None


# --- the export -----------------------------------------------------------------------


def test_the_export_with_both_people_holds_only_the_admins(db, world, monkeypatch):
    monkeypatch.setattr(settings, "API_TOKEN", "t-api")
    monkeypatch.setattr(settings, "EXPORT_API_TOKEN", "t-export")
    app.dependency_overrides[get_db] = lambda: db
    try:
        client = TestClient(app, base_url="http://localhost")
        answer = client.get(
            "/api/v1/meals/export",
            headers={"X-API-Token": "t-api", "X-Export-Token": "t-export"},
        )
    finally:
        app.dependency_overrides.clear()
    assert answer.status_code == 200, answer.text
    ids = {row["id"] for row in answer.json()["meals"]}
    assert world.lunch in ids  # the known positive: the admin's are there
    assert world.b_meal not in ids
    owners = set(db.scalars(select(Meal.user_id).where(Meal.id.in_(ids))))
    assert owners == {world.a.id}


# --- one person's unique name, on the key itself (10.3, H7) ---------------------------

# Past Cyrillic, Python and Postgres lower some letters apart: only Postgres folds those.
FOLDED = [("омлет", "ОМЛЕТ")] + ([("ασ", "ΑΣ"), ("i", "İ")] if PG_URL else [])


@pytest.mark.parametrize("state", ["live", "hidden"])
@pytest.mark.parametrize("held, typed", FOLDED)
def test_a_taken_name_offers_a_merge_where_the_key_would_refuse_it(
    db, world, held, typed, state
):
    """SQLite has no unique index on the lowered name, so only a run on Postgres means
    anything here, and the insert below shows the index is what the answer avoids."""
    columns = {"hidden_at": datetime.now(UTC)} if state == "hidden" else {}
    holder = _dish(db, world.a, held, **columns)
    name = db.get(PersonalFood, world.soup).canonical_name
    if PG_URL:
        with pytest.raises(IntegrityError):
            _dish(db, world.a, typed)
        db.rollback()
    _tap(A, f"dh:rn:{world.soup}")
    shown = " ".join(body for _n, body in _shown_to(_say(A, typed)))
    assert "Такое блюдо уже есть" in shown, shown
    db.expire_all()
    assert db.get(PersonalFood, world.soup).canonical_name == name


@pytest.mark.parametrize("held, typed", FOLDED)
def test_a_name_the_key_folds_together_is_one_dish_by_every_way_in(
    db, world, model, held, typed
):
    holder = _dish(db, world.a, held)
    assert crud_personal_food.find_by_name(db, world.a.id, typed).id == holder.id
    meals = db.scalars(select(Meal.id).where(Meal.user_id == world.a.id)).all()
    shown = " ".join(body for _n, body in _shown_to(_say(A, typed)))
    assert "Не получилось" not in shown, shown
    db.expire_all()
    now = db.scalars(select(Meal.id).where(Meal.user_id == world.a.id)).all()
    assert len(now) == len(meals) + 1  # the known positive: the meal did land
    names = db.scalars(
        select(PersonalFood.canonical_name).where(PersonalFood.user_id == world.a.id)
    ).all()
    assert held in names and typed not in names


def test_one_persons_answer_about_food_is_not_the_others(db, world, model):
    """In ``User.settings``, a JSON column: Postgres and SQLite store it apart."""
    before = dict(world.b.settings or {})
    shown = " ".join(body for _n, body in _shown_to(_tap(A, "set:diet:all")))
    assert "✓ Обычная еда: 🍖 Всё" in shown, shown
    db.expire_all()
    assert db.get(User, world.a.id).settings["diet"] == "all"
    assert (db.get(User, world.b.id).settings or {}) == before

    # The last page of the list, where the reference and the routines stand.
    for_a = " ".join(body for _n, body in _shown_to(_tap(A, "hw:p:1")))
    for_b = " ".join(body for _n, body in _shown_to(_tap(B, "hw:p:1")))
    assert "🧪" not in for_a and "💊 Рутины" in for_a
    assert "🧪" in for_b


def test_the_ledger_adds_up_one_row_a_person_a_day(db, world, Session):
    """The upsert on the dialect the bot runs on: to one row, by person and by day."""
    day = date(2026, 11, 2)
    for person, the_day, cost in (
        (A, day, 0.25),
        (A, day, 0.5),
        (A, day, None),
        (B, day, 1.0),
        (0, day, 0.125),
        (A, day - timedelta(days=1), 2.0),
    ):
        with Session() as session:
            crud_usage_ledger.add(
                session, telegram_id=person, day=the_day, cost_usd=cost
            )

    db.expire_all()
    rows = db.execute(
        select(UsageLedger).where(UsageLedger.telegram_id == A, UsageLedger.day == day)
    ).scalars()
    row = rows.one()
    assert (row.calls, float(row.cost_usd), row.unpriced_calls) == (3, 0.75, 1)
    assert row.created_at is not None and row.updated_at is not None

    by_person = crud_usage_ledger.by_person(db)
    assert float(by_person[A].cost_usd) == 2.75 and by_person[A].calls == 4
    assert float(by_person[B].cost_usd) == 1.0
    assert float(by_person[0].cost_usd) == 0.125
    assert float(crud_usage_ledger.total(db).cost_usd) == 3.875
    assert crud_usage_ledger.total(db, since=day).calls == 5
    assert crud_usage_ledger.of_person(db, A, since=day).unpriced_calls == 1
    assert crud_usage_ledger.of_person(db, 9).calls == 0


def test_the_ledger_holds_a_very_small_price_exactly(db, world, Session):
    """Numeric, not float: an embedding's price, added many times, stays itself."""
    for _ in range(3):
        with Session() as session:
            crud_usage_ledger.add(
                session, telegram_id=A, day=date(2026, 11, 2), cost_usd=0.0000002
            )
    db.expire_all()
    total = crud_usage_ledger.of_person(db, A)
    assert total.calls == 3
    assert float(total.cost_usd) == pytest.approx(0.0000006, abs=1e-12)


@pytest.mark.skipif(not PG_URL, reason="SQLite holds one writer at a time")
def test_two_calls_at_once_both_count(db, world, Session):
    """The reason for one statement rather than a read and a write."""

    def one_call(_index):
        with Session() as session:
            crud_usage_ledger.add(
                session, telegram_id=A, day=date(2026, 11, 2), cost_usd=0.5
            )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(one_call, range(40)))
    total = crud_usage_ledger.of_person(db, A)
    assert total.calls == 40 and float(total.cost_usd) == 20.0


def _forget_the_journal(db) -> None:
    """What building the world wrote: the saves and changes it made as its people."""
    db.execute(delete(ActionEvent))
    db.commit()


def _journal(db, person: int) -> list:
    db.expire_all()
    return list(
        db.execute(
            select(ActionEvent.kind, ActionEvent.label)
            .where(ActionEvent.telegram_id == person)
            .order_by(ActionEvent.id)
        )
    )


def test_the_journal_is_written_for_each_person_and_holds_no_food(db, world, model):
    """On the real writer. The dish, the meal and the words all carry the marker."""
    _forget_the_journal(db)
    _say(B, "📊 Статистика")
    _say(B, f"{MARK} и рис")
    _say(B, f"/{MARK}")
    _tap(B, f"{MARK}:1")
    _tap(B, "st:day")

    rows = _journal(db, B)
    assert ("button", "📊 Статистика") in [tuple(row) for row in rows]
    assert ("button", "st") in [tuple(row) for row in rows]
    assert ("text", None) in [tuple(row) for row in rows]
    assert ("button", None) in [tuple(row) for row in rows]  # the unknown verb
    assert all(MARK not in repr(tuple(row)).casefold() for row in rows)
    assert not _journal(db, A)


def test_the_journal_answers_what_the_owner_screens_will_ask(db, world, Session):
    _forget_the_journal(db)
    # Noon: "two hours ago" is the same day whatever hour this runs at.
    now = datetime.now(UTC).replace(hour=12)
    for person, kind, label, ago in (
        (A, "photo", None, timedelta(minutes=5)),
        (A, "saved", "image", timedelta(minutes=4)),
        (A, "corrected", "grams", timedelta(minutes=1)),
        (B, "text", None, timedelta(hours=2)),
        (B, "text", None, timedelta(days=40)),
    ):
        crud_action_event.add(
            db, telegram_id=person, kind=kind, label=label, at=now - ago
        )
    db.commit()

    last = crud_action_event.last_actions(db, A, limit=2)
    assert [row.kind for row in last] == ["saved", "corrected"]
    since = now - timedelta(days=30)
    assert crud_action_event.counts_by_kind(db, B, since=since) == {"text": 1}
    assert crud_action_event.counts_by_kind(db, A, since=since) == {
        "photo": 1,
        "saved": 1,
        "corrected": 1,
    }
    seen = crud_action_event.last_seen_all(db)
    assert abs(seen[A] - (now - timedelta(minutes=5))) < timedelta(seconds=1)
    assert abs(seen[B] - (now - timedelta(hours=2))) < timedelta(seconds=1)
    flags = crud_action_event.active_days(db, B, zone=ZoneInfo("UTC"), now=now)
    assert len(flags) == 7 and flags[-1] is True and flags[0] is False

    assert crud_action_event.delete_older_than(db, since) == 1
    assert crud_action_event.counts_by_kind(db, B, since=now - timedelta(days=99)) == {
        "text": 1
    }


# -- the people let in by hand ----------------------------------------------------------

SASHA = 7_000_000_002  # past 32 bits, as a real id is


def test_a_grant_opens_closes_and_opens_again_on_one_row(db, world):
    sasha = invites.Person(SASHA, "Саша", "К", "sasha_k")
    assert access_control.is_user_allowed(SASHA) is False  # the control

    invites.invite(db, sasha, by=A)
    assert access_control.is_user_allowed(SASHA) is True
    assert crud_subscription.is_active_subscription(db, SASHA) is True

    assert invites.close(db, SASHA) is invites.Closed.CLOSED
    assert access_control.is_user_allowed(SASHA) is False
    assert crud_subscription.is_active_subscription(db, SASHA) is False

    assert invites.reopen(db, SASHA, by=A) is invites.Reopened.REOPENED
    assert access_control.is_user_allowed(SASHA) is True

    invites.close(db, SASHA)
    renamed = invites.Person(SASHA, "Александр", None, None)
    invites.invite(db, renamed, by=A)  # the upsert, on the same unique key
    rows = crud_access_grant.everyone(db)
    assert [r.display_name for r in rows if r.telegram_id == SASHA] == ["Александр"]
    assert crud_access_grant.get(db, SASHA).revoked_at is None


def test_only_one_of_two_first_opens_tells_the_owner(db, world):
    invites.invite(db, invites.Person(SASHA, "Саша"), by=A)
    assert crud_access_grant.mark_opened(db, SASHA).display_name == "Саша"
    assert crud_access_grant.mark_opened(db, SASHA) is None
    assert crud_access_grant.mark_opened(db, SASHA + 1) is None  # nobody's
    # A second invitation does not make them new again.
    invites.close(db, SASHA)
    invites.invite(db, invites.Person(SASHA, "Саша"), by=A)
    assert crud_access_grant.get(db, SASHA).first_opened_at is not None
    assert crud_access_grant.mark_opened(db, SASHA) is None


def test_a_first_start_goes_through_on_this_database(db, world):
    invites.invite(db, invites.Person(SASHA, "Саша"), by=A)
    message = _as(SASHA, text="/start", entities=[_COMMAND])
    wire = _run([{"update_id": message["message_id"], "message": message}])
    told = [p for name, p in wire.calls if name == "sendMessage"]
    assert any(
        p["chat_id"] == A and p["text"] == "👋 Саша теперь в боте." for p in told
    ), told
    assert any(p["chat_id"] == SASHA and "Дневник питания" in p["text"] for p in told)
    db.expire_all()
    assert crud_access_grant.get(db, SASHA).first_opened_at is not None


def test_feedback_keeps_its_row_and_its_stamps_on_this_database(db, world):
    """A JSON column, two conditional stamps, and the real path from a message to a copy."""
    made = crud_feedback.create(
        db,
        telegram_id=B,
        kind="voice",
        text=None,
        file_id="f" * 200,
        journal="10:00 🎙 голосовое",
        original={"message_id": 1, "text": "зюзя «é» \U0001f600", "nested": {"a": [1]}},
    )
    assert crud_feedback.get_own(db, made.id, B).original["nested"] == {"a": [1]}
    assert crud_feedback.get_own(db, made.id, A) is None
    assert crud_feedback.mark_sent(db, made.id) is True
    assert crud_feedback.mark_sent(db, made.id) is False
    assert crud_feedback.mark_food(db, made.id) is True
    assert crud_feedback.mark_food(db, made.id) is False
    crud_feedback.set_transcript(db, made.id, "слова")
    db.expire_all()
    row = crud_feedback.get(db, made.id)
    assert row.transcript == "слова" and row.sent_at and row.was_food_at
    assert row.read_at is None and row.created_at and row.updated_at


def test_a_feedback_message_goes_through_on_this_database(db, world):
    entity = {"type": "bot_command", "offset": 0, "length": 9}
    first = _as(B, text="/feedback", entities=[entity])
    second = _as(B, text="не понятно <b>")
    wire = _run(
        [
            {"update_id": first["message_id"], "message": first},
            {"update_id": second["message_id"], "message": second},
        ]
    )
    db.expire_all()
    row = db.scalar(
        select(Feedback).where(Feedback.telegram_id == B).order_by(Feedback.id.desc())
    )
    assert row.text == "не понятно <b>" and row.sent_at is not None
    assert row.original["text"] == "не понятно <b>"
    copies = [p for n, p in wire.calls if n == "sendMessage" and p["chat_id"] == A]
    assert any("«не понятно &lt;b&gt;»" in p["text"] for p in copies), copies


def test_the_owners_screens_read_on_this_database(db, world):
    """The sums, the zone's days and the page: every statement /users and its card run."""
    now = datetime.now(UTC)
    for days_ago in (0, 0, 1, 3):
        crud_action_event.add(
            db, telegram_id=A, kind="photo", at=now - timedelta(days=days_ago)
        )
    crud_action_event.add(db, telegram_id=B, kind="text", at=now)
    db.commit()
    day = usage_ledger.today()
    crud_usage_ledger.add(db, telegram_id=A, day=day, cost_usd=0.25)
    crud_usage_ledger.add(db, telegram_id=A, day=day, cost_usd=None)
    crud_usage_ledger.add(db, telegram_id=0, day=day - timedelta(days=2), cost_usd=0.05)
    zone = ZoneInfo("Asia/Tbilisi")
    flags = crud_action_event.active_days_all(db, [A, B, 42], zone=zone)
    assert set(flags) == {A, B}
    assert sum(flags[A]) >= 3 and flags[A][-1] and sum(flags[B]) == 1
    assert crud_user.usernames(db, [A, B, 42]).keys() <= {A, B}

    hub = people_screen.hub(db)
    assert "$0.30" in hub.text and "Без человека: $0.05" in hub.text
    assert "⚠️ Запросов без известной цены: 1. В суммах их нет." in hub.text
    assert f"{MARK} Мика" in hub.text

    card = people_screen.handle(db, A, f"usr:p:{A}")
    assert "📷 4" in card.text and "$0.25 · 2 запроса · 1 без цены" in card.text
    assert "💬 Фидбэк: 2" in card.text

    assert crud_feedback.count_new(db) == 2
    newest = feedback_inbox.view(db)
    assert f"{MARK} голосом" in newest.text  # the second row made
    older = feedback_inbox.view(db, 1, A)
    assert f"{MARK} суп" in older.text
    db.expire_all()
    assert crud_feedback.count_new(db) == 0
    assert crud_feedback.get(db, world.feedback).read_at is not None
    assert crud_feedback.nth_for_owner(db, 2) is None


@pytest.mark.parametrize(
    "data",
    [
        "usr:p:999999999999999999",
        "usr:x:999999999999999999",
        "usr:u:999999999999999999",
        "usr:tc:999999999999999999:3",
        "usr:ti:999999999999999999:3",
        "usr:fp:999999999999999999:0",
        "usr:fr:999999999999999999:0:0",
        "usr:ff:999999999999999999:0:0",
    ],
)
def test_the_largest_id_a_button_can_hold_is_only_stale_here(db, world, data):
    """What the pattern lets through has to fit every column it is compared with."""
    shown = people_screen.handle(db, A, data)
    assert shown.text.startswith(people_screen.STALE)


def test_the_welcome_tells_a_record_from_before_the_invitation_on_any_database(Session):
    """Postgres keeps the zone where SQLite drops it: the comparison holds on both."""
    with Session() as db:
        for person, age in ((SASHA, timedelta(days=30)), (B, timedelta(0))):
            user = _person(db, person)
            invites.invite(db, invites.Person(person, "Саша"), by=A)
            grant = crud_access_grant.get(db, person)
            when = grant.created_at + (timedelta(seconds=1) - age)
            db.add(
                Meal(
                    user_id=user.id,
                    meal_type="snack",
                    description="суп",
                    calories=0,
                    proteins=0,
                    fats=0,
                    carbohydrates=0,
                    meal_time=when,
                    created_at=when,
                )
            )
            db.commit()
        assert welcome_screen.opens_welcome(db, SASHA) is False  # was here before
        assert welcome_screen.opens_welcome(db, B) is True  # wrote since, still owed


# --- the questions of a plan (pl:c, pl:q) ------------------------------------------------


def _a_plan_with_questions(db, world):
    """A's plan, done, with an open yes/no question and an answered one to undo."""
    from app.models import MessagePlan

    ids = {
        d.canonical_name: d.id
        for d in db.scalars(
            select(PersonalFood).where(PersonalFood.user_id == world.a.id)
        )
    }
    soup, porridge = ids[f"{MARK} суп"], ids[f"{MARK} каша"]
    base = {
        "kind": "ask",
        "verb": "merge",
        "ids": [soup, porridge],
        "cands": [],
        "target": soup,
        "new": None,
        "label": f"{MARK} суп",
        "message_id": 7702,
        "events": [],
    }
    asks = [
        {**base, "q": 0, "state": "open"},
        {**base, "q": 1, "state": "done", "events": [1]},
    ]
    plan = MessagePlan(
        user_id=world.a.id,
        chat_id=A,
        message_id=next(_ids),
        kind="text",
        text=f"{MARK} суп и каша",
        want="dish",
        status="done",
        group_id="00000000-0000-4000-8000-00000000a001",
        meal_ids=[],
        line_ids=[],
        commands={"asks": asks},
    )
    db.add(plan)
    db.commit()
    return plan.id


@pytest.mark.parametrize("verb", ["pl:c:{p}:0:y", "pl:c:{p}:0:n", "pl:q:{p}:1"])
def test_b_forging_a_plan_question_tap_is_refused_and_writes_nothing(
    db, world, caplog, verb
):
    from app.models import MessagePlan

    plan_id = _a_plan_with_questions(db, world)
    data = verb.format(p=plan_id)
    before = _rows(db)

    with caplog.at_level(logging.WARNING):
        wire = _tap(B, data)

    assert "unknown or foreign" in caplog.text, data  # the guard is what said no
    toasts = [p.get("text") for n, p in wire.calls if n == "answerCallbackQuery"]
    assert toasts == ["Это сообщение уже не изменить."]
    assert not [n for n, _p in wire.calls if n.startswith("edit")]  # buttons stay
    assert _moved(before, _rows(db), world.b.id) == {}
    db.expire_all()
    asks = db.get(MessagePlan, plan_id).commands["asks"]
    assert [a["state"] for a in asks] == ["open", "done"]  # A's asks unchanged


def test_a_plan_question_tap_from_its_owner_gets_through(db, world, caplog):
    """The known positive of the probes above: the same data from A does its work."""
    plan_id = _a_plan_with_questions(db, world)
    before = _rows(db)
    with caplog.at_level(logging.WARNING):
        _tap(A, f"pl:c:{plan_id}:0:n")
    assert "unknown or foreign" not in caplog.text
    moved = _moved(before, _rows(db))
    assert any(key[0] == "message_plans" for key in moved), moved
