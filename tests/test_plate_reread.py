"""The photo meals whose product numbers were scaled by the whole plate are read anew
once, quietly, after the startup replay (a bar beside a coffee once read 1530 kcal)."""

from __future__ import annotations

import asyncio

from sqlalchemy import select

import app.services.telegram as tg
from types import SimpleNamespace

from app.models import Meal, MealReading
from app.models.record_event import RecordEvent
from app.services import capture
from app.services.product_lookup_service import ResolutionResult
from tests.test_capture_router import (  # noqa: F401 (fixtures)
    Session,
    _with_app,
    clock,
    db,
    owner,
    photo,
    reader,
    send,
)

LABEL = {
    "calories": 1530.0,
    "protein": 33.0,
    "fats": 108.0,
    "carbs": 120.0,
    "portion": "300г",
    "foods": ["батончик", "американо"],
    "food_items": [
        {"name": "батончик", "groups": ["nuts"]},
        {"name": "американо", "groups": []},
    ],
}
PLATE = {**LABEL, "calories": 260.0, "protein": 4.0, "fats": 12.0, "carbs": 30.0}


def _answers(monkeypatch, answers):
    """Each read takes the next answer: (nutrition, source, foods), or an error."""
    calls = []

    async def resolve(payload, *, telegram_id, input_ref, caption=None, more_images=()):
        calls.append(payload)
        answer = answers[min(len(calls), len(answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        nutrition, source, foods = answer
        return ResolutionResult(
            nutrition=dict(nutrition),
            source=source,
            confidence_tier="medium" if source != "vision" else "low",
            description=None,
            signals={
                "portion_grams": 300.0,
                "vision_foods": foods,
                "strategy_chosen": source,
            },
            portion_grams=300.0,
        )

    monkeypatch.setattr(tg, "resolve_meal_nutrition", resolve)
    return calls


def _dead_model():
    """The error that offers the model picker to a read somebody asked for."""
    from app.services.openai_service import ModelUnavailableError

    return ModelUnavailableError("gpt-old", RuntimeError("gone"), task="vision")


def _tries(meal) -> int:
    return (meal.resolution_signals or {}).get("plate_reread_tries") or 0


def _restart():
    """The step as the startup runs it; returns the wire."""
    box = {}

    async def steps(application, wire):
        box["wire"] = wire
        await tg._reread_plates(application)

    asyncio.run(_with_app(steps))
    return box["wire"]


def _meal(db) -> Meal:
    db.expire_all()
    return db.scalars(select(Meal)).one()


def test_a_bar_beside_a_coffee_is_read_anew_quietly_once(
    db, owner, reader, monkeypatch
):
    calls = _answers(
        monkeypatch,
        [
            (LABEL, "label_ocr", ["батончик", "американо"]),
            (PLATE, "vision", ["батончик", "американо"]),
        ],
    )
    send(photo())
    meal = _meal(db)
    assert (meal.calories, meal.resolution_source) == (1530.0, "label_ocr")
    assert capture.plate_scaled_meals(db) == [meal.id]

    wire = _restart()

    meal = _meal(db)
    assert len(calls) == 2
    assert meal.calories == 260.0
    assert meal.resolution_source == "vision"
    assert meal.reading_status == "read"
    assert wire.sent() == [] and wire.edits() == []  # nothing said for an old meal
    assert capture.plate_scaled_meals(db) == []
    _restart()
    assert len(calls) == 2  # read once: a second start pays for nothing


def test_a_lone_product_and_a_plate_read_by_vision_are_not_read_again(
    db, owner, reader, monkeypatch
):
    """Controls: the label of a product alone, and a two-food plate already read by
    vision, are not touched."""
    calls = _answers(
        monkeypatch,
        [
            (LABEL, "label_ocr", ["батончик"]),
            (PLATE, "vision", ["батончик", "американо"]),
        ],
    )
    send(photo())
    send(photo())
    assert capture.plate_scaled_meals(db) == []
    _restart()
    assert len(calls) == 2


def test_a_reread_that_fails_keeps_the_record_and_gives_up_after_two_tries(
    db, owner, reader, monkeypatch
):
    calls = _answers(
        monkeypatch,
        [(LABEL, "label_ocr", ["батончик", "американо"]), _dead_model()],
    )
    send(photo())
    for _ in range(3):
        wire = _restart()
        assert wire.sent() == [] and wire.edits() == []
    meal = _meal(db)
    assert (meal.calories, meal.reading_status) == (1530.0, "read")
    assert len(calls) == 1 + capture.PLATE_REREAD_TRIES
    failed = db.scalars(select(MealReading).where(MealReading.status == "failed")).all()
    assert len(failed) == capture.PLATE_REREAD_TRIES


def test_the_startup_runs_it_after_the_replay_and_the_sweep_does_not_wait(
    monkeypatch,
):
    order = []

    async def replay(application, meals):
        order.append("replay")

    async def plates(application):
        order.append("plates")
        await asyncio.Event().wait()  # a backfill that takes long

    async def sweep(application):
        order.append("sweep")

    monkeypatch.setattr(tg, "_replay_pending", replay)
    monkeypatch.setattr(tg, "_reread_plates", plates)
    monkeypatch.setattr(tg, "_sweep", sweep)
    monkeypatch.setattr(tg, "SWEEP_EVERY_SECONDS", 0)

    class App:
        running = True
        bot_data = {tg.REPLAY_DONE: asyncio.Event()}
        create_task = staticmethod(asyncio.create_task)

    async def run():
        task = asyncio.create_task(tg._sweep_loop(App, []))
        while "sweep" not in order:
            await asyncio.sleep(0)
        App.running = False
        await task

    asyncio.run(asyncio.wait_for(run(), 5))
    assert order[:3] == ["replay", "plates", "sweep"]


def test_with_the_balance_out_nothing_is_tried_and_no_try_is_spent(
    db, owner, reader, monkeypatch
):
    calls = _answers(
        monkeypatch,
        [
            (LABEL, "label_ocr", ["батончик", "американо"]),
            (PLATE, "vision", ["батончик", "американо"]),
        ],
    )
    send(photo())
    meal = _meal(db)
    db.add(MealReading(meal_id=meal.id, kind="vision", status=capture.NO_CREDIT))
    db.commit()
    _restart()
    meal = _meal(db)
    assert len(calls) == 1 and _tries(meal) == 0
    assert capture.plate_scaled_meals(db) == [meal.id]  # the next start tries it


def test_a_person_whose_door_closed_is_not_paid_for_and_keeps_the_try(
    db, owner, reader, monkeypatch
):
    calls = _answers(
        monkeypatch,
        [
            (LABEL, "label_ocr", ["батончик", "американо"]),
            (PLATE, "vision", ["батончик", "американо"]),
        ],
    )
    send(photo())
    monkeypatch.setattr(capture, "may_receive", lambda db, telegram_id: False)
    wire = _restart()
    meal = _meal(db)
    assert len(calls) == 1 and _tries(meal) == 0 and meal.calories == 1530.0
    assert wire.sent() == []


def test_a_meal_changed_by_hand_keeps_its_numbers_and_is_let_be(
    db, owner, reader, monkeypatch
):
    calls = _answers(
        monkeypatch,
        [
            (LABEL, "label_ocr", ["батончик", "американо"]),
            (PLATE, "vision", ["батончик", "американо"]),
        ],
    )
    send(photo())
    meal = _meal(db)
    db.add(RecordEvent(user_id=meal.user_id, meal_id=meal.id, kind="grams"))
    db.commit()
    _restart()
    meal = _meal(db)
    assert len(calls) == 1 and meal.calories == 1530.0
    assert capture.plate_scaled_meals(db) == []  # not found by a next start either


def test_a_balance_run_out_on_the_way_leaves_the_rest_their_tries(
    db, owner, reader, monkeypatch
):
    calls = _answers(
        monkeypatch,
        [
            (LABEL, "label_ocr", ["батончик", "американо"]),
            (LABEL, "label_ocr", ["батончик", "американо"]),
            RuntimeError("insufficient_quota"),  # the first re-read: the money is gone
            (PLATE, "vision", ["батончик", "американо"]),
        ],
    )
    monkeypatch.setattr(
        capture.ai_errors,
        "out_of_credit",
        lambda e: e if "insufficient_quota" in str(e) else None,
    )
    monkeypatch.setattr(tg, "_credit_alert", lambda *a, **k: asyncio.sleep(0))
    send(photo())
    send(photo())
    first, second = capture.plate_scaled_meals(db)
    _restart()
    db.expire_all()
    assert len(calls) == 3  # the second meal is not paid for
    assert _tries(db.get(Meal, first)) == 1
    assert _tries(db.get(Meal, second)) == 0
    assert db.get(Meal, second).calories == 1530.0


def test_a_stopping_bot_starts_no_re_read(db, owner, reader, monkeypatch):
    calls = _answers(
        monkeypatch,
        [
            (LABEL, "label_ocr", ["батончик", "американо"]),
            (PLATE, "vision", ["батончик", "американо"]),
        ],
    )
    send(photo())
    asyncio.run(tg._reread_plates(SimpleNamespace(running=False)))
    assert len(calls) == 1 and _tries(_meal(db)) == 0
