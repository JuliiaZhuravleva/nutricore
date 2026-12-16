"""Stage 9, fix by words: a reply to a meal that no fixed phrasing catches is read by
the model into checked commands on that meal's dishes. The model is a fake; the
router, the checks, the meal changes, the line and the one «↩️ Вернуть» are real.
"""

from __future__ import annotations

import logging

import pytest
from sqlalchemy import select

from app.crud.crud_meal_item import crud_meal_item
from app.models import MealItem, MessagePlan
from app.services import capture, meal_fix
from app.services import telegram as tg
from app.services.meal_fix import CHANGE, GRAMS, REMOVE, SHARE, Act, Seen
from tests.test_capture_corrections import _mapped, tap  # noqa: F401
from tests.test_capture_router import Session, _kb, _meal_now  # noqa: F401
from tests.test_message_plans import (  # noqa: F401 (fixtures)
    clock,
    db,
    owner,
    reader,
    run,
    said,
    text,
)


@pytest.fixture(autouse=True)
def _fresh_screens(monkeypatch):
    # The card delivery keeps what each message shows, across event loops.
    monkeypatch.setattr(tg._card_delivery, "_screens", {})


SEEN = Seen(
    meal_id=1,
    item_ids=(11, 12, 13),
    names=("паста карбонара", "салат", "хлеб"),
    grams=(300.0, None, None),
)


def _check(answer: str, message: str, seen: Seen = SEEN) -> meal_fix.Fixed:
    return meal_fix.check(*meal_fix.parse(answer), message, seen)


# --- the words ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "words, fix",
    [
        ("гречка", False),
        ("чай зелёный", False),
        ("суп", False),
        ("без сметаны", True),
        ("в салате было масло", True),
        ("пасты половину", True),
        ("хлеба не было", True),
    ],
)
def test_which_replies_go_to_the_model(words, fix):
    assert meal_fix.asks_fix(words) is fix


def test_the_prompts_own_example_passes_the_checks():
    answer = meal_fix.SYSTEM.split("Answer:\n", 1)[1]
    fixed = _check(answer, "хлеба не было, а в салате было масло, пасты была половина")
    assert fixed.bad == []
    assert fixed.acts == [
        Act(REMOVE, 3),
        Act(CHANGE, 2, name="салат с маслом"),
        Act(SHARE, 1, value=0.5),
    ]


@pytest.mark.parametrize(
    "answer, message, why",
    [
        ('add "сыр"', "в салате было масло", "never says «сыр»"),
        ('change #2 "салат" to "салат с сыром"', "салат был с маслом", "«сыром»"),
        ('remove #7 "суп"', "супа не было", "no dish #7"),
        ('grams #1 "паста" 200', "пасты было поменьше", "never says that number"),
        ('share #2 "салат" 1/2', "салата половина", "no weight"),
        ('share #1 "паста" 1/2', "паста была другая", "names no share"),
        ('share #1 "паста" 0.37', "пасты треть", "not a plain fraction"),
        ('change #2 "салат" to "салат"', "салат был салат", "the same name"),
        ("drop everything", "всё не так", "not a command"),
        ('remove #3 "гречка"', "гречки не было", "dish #3 is «хлеб»"),
        ('remove #3 "хлеб"', "в салате было масло", "never names dish #3"),
        ("remove #3", "в салате было масло", "never names dish #3"),
        ('remove #2 "салат"', "салат был очень вкусный", "never says it was not"),
        ('add "сметана"', "салат был без сметаны", "says without «сметана»"),
        (
            'change #2 "салат" to "салат со сметаной"',
            "салат был без сметаны",
            "says without «сметаной»",
        ),
        # review 2026-12-16: the word, not a piece of another one
        ('share #1 "паста" 1/2', "паста получилась суховатая", "names no share"),
        ('share #1 "паста" 2', "пасты была половина", "another share"),
        ('grams #1 "паста" 2', "пасты 2 тарелки было", "in grams"),
        ('remove #1 "паста"', "паста была не горячая", "never says it was not"),
        ('remove #2 "салат"', "салат был без соли", "never says it was not"),
    ],
)
def test_a_line_the_message_does_not_bear_is_refused(answer, message, why):
    fixed = _check(answer, message)
    assert fixed.acts == []
    assert len(fixed.bad) == 1 and why in fixed.bad[0][1]


@pytest.mark.parametrize(
    "answer, message",
    [
        ('remove #3 "хлеб"', "хлеба не было"),
        ('remove #3 "хлеб"', "хлеб я не ела"),
        ('remove #3 "хлеб"', "всё было, но без хлеба"),
        ('remove #3 "хлеб"', "убери хлеб"),
        ('remove #3 "хлеб"', "хлеба нет"),
        ('share #1 "паста" 1/2', "пасты пол тарелки"),
        ('share #1 "паста" 1/3', "пасты треть"),
        ('grams #1 "паста" 200', "пасты 200 г"),
        ('grams #1 "паста" 200', "пасты было 200."),
    ],
)
def test_control_what_the_message_does_say_passes(answer, message):
    fixed = _check(answer, message)
    assert fixed.bad == [] and len(fixed.acts) == 1, fixed.bad


def test_a_shortened_name_of_the_numbered_dish_is_its_own():
    fixed = _check('remove #1 "Паста"', "пасты не было")
    assert fixed.acts == [Act(REMOVE, 1)] and fixed.bad == []


def test_a_form_of_the_word_counts_as_said():
    fixed = _check('change #2 "салат" to "салат с маслом"', "в салате было масло")
    assert fixed.acts == [Act(CHANGE, 2, name="салат с маслом")]


def test_a_short_name_matches_its_longer_form():
    assert _check('add "суп"', "и тарелка супа").acts == [Act(meal_fix.ADD, name="суп")]
    assert _check('add "хлеб"', "и кусок хлеба").bad == []


def test_without_kept_in_the_new_name_is_what_the_message_says():
    fixed = _check('change #2 "салат" to "салат без сметаны"', "салат был без сметаны")
    assert fixed.acts == [Act(CHANGE, 2, name="салат без сметаны")]


def test_a_meal_of_one_dish_needs_no_name_of_it():
    one = Seen(meal_id=1, item_ids=(11,), names=("паста",), grams=(300.0,))
    assert _check('share #1 "паста" 1/2', "съела половину", one).acts == [
        Act(SHARE, 1, value=0.5)
    ]


def _fake_answers(monkeypatch, answers: list):
    from app.services import plan_service

    async def ask(svc, messages, telegram_id, input_ref):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return {"answer": answer}

    monkeypatch.setattr(plan_service, "_ask", ask)


def _read(text: str) -> meal_fix.Fixed:
    import asyncio

    return asyncio.run(meal_fix.read(None, text, SEEN, telegram_id=1, input_ref="t"))


FIRST = 'remove #3 "хлеб"\nchange #2 "салат" to "салат с маслом"\nadd "сыр"'
SAID = "хлеба не было, а в салате было масло, пасты половина"


def test_the_second_try_keeps_the_good_lines_of_the_first(monkeypatch):
    _fake_answers(monkeypatch, [FIRST, 'share #1 "паста карбонара" 1/2'])
    fixed = _read(SAID)
    assert fixed.acts == [
        Act(SHARE, 1, value=0.5),
        Act(REMOVE, 3),
        Act(CHANGE, 2, name="салат с маслом"),
    ]
    assert fixed.bad == []


def test_the_second_try_may_correct_a_good_line(monkeypatch):
    _fake_answers(monkeypatch, [FIRST, 'change #2 "салат" to "салат и масло"'])
    fixed = _read(SAID)
    assert fixed.acts == [Act(CHANGE, 2, name="салат и масло"), Act(REMOVE, 3)]


def test_a_failed_second_try_leaves_the_first_good_lines(monkeypatch, caplog):
    _fake_answers(monkeypatch, [FIRST, TimeoutError()])
    fixed = _read(SAID)
    assert fixed.acts == [Act(REMOVE, 3), Act(CHANGE, 2, name="салат с маслом")]
    assert fixed.bad and "the second try failed" in caplog.text


def test_a_failed_second_try_with_nothing_good_is_a_model_error(monkeypatch):
    _fake_answers(monkeypatch, ['add "сыр"', TimeoutError()])
    with pytest.raises(TimeoutError):
        _read(SAID)


def test_one_dish_is_changed_once_and_four_changes_at_most():
    fixed = _check(
        'remove #3 "хлеб"\nchange #3 "хлеб" to "батон"', "хлеба не было, был батон"
    )
    assert fixed.acts == [Act(REMOVE, 3)]
    assert "changed twice" in fixed.bad[0][1]
    many = "\n".join(f'add "{w}"' for w in ("чай", "сок", "кофе", "морс", "кефир"))
    fixed = _check(many, "ещё чай сок кофе морс кефир")
    assert len(fixed.acts) == meal_fix.ACTS_MAX
    assert fixed.bad == [('add "кефир"', "more than four changes")]


def test_none_alone_is_none_and_a_change_beats_it():
    assert _check("none", "спасибо, всё верно").none
    fixed = _check('none\ngrams #1 "паста" 200', "пасты было 200")
    assert not fixed.none and fixed.acts == [Act(GRAMS, 1, value=200.0)]


# --- through the bot ------------------------------------------------------------------


def _names(db, meal) -> list:
    db.expire_all()
    return [i.name for i in crud_meal_item.live(db, meal.id)]


def _reply(db, meal, words: str):
    return run(said(text(words, reply_to_message=_mapped(db, meal))))


def _last_line(wire) -> dict:
    """What the «читаю…» line became: its last edit (the meal's own line is edited
    too, to show the new state)."""
    first = wire.sent_ids[0]
    edits = [p for p in wire.edits() if p.get("message_id") == first]
    return edits[-1] if edits else wire.sent()[0]


def test_two_changes_in_one_reply_and_one_way_back(db, owner, reader, clock):
    meal = _meal_now(db, owner, names=("салат", "хлеб", "суп"))
    reader.plan = 'change #1 "салат" to "салат с маслом"\nremove #2 "хлеб"'
    wire = _reply(db, meal, "в салате было масло, а хлеба не было")

    assert _names(db, meal) == ["салат с маслом", "суп"]
    line = _last_line(wire)
    assert line["text"].startswith("<b>Изменено в приёме пн 26 октября, ")
    assert "🔄 салат → салат с маслом" in line["text"]
    assert "➖ хлеб" in line["text"]
    undo = _kb(line)[1][0]
    assert undo.startswith(meal_fix.UNDO_ALL_PREFIX)
    assert _kb(line)[1][1] == f"ml:o:{meal.id}:r"
    assert len(reader.planned) == 1
    plan = db.scalars(select(MessagePlan)).one()
    assert plan.status == "done" and plan.want == "fix"

    back = tap(undo)
    assert _names(db, meal) == ["салат", "хлеб", "суп"]
    assert "✓ Возвращено" in back.edits()[0]["text"]
    # A second tap changes nothing and says nothing went back.
    tg._card_delivery._screens.clear()  # a new run is a new bot: start the map anew
    again = tap(undo)
    assert _names(db, meal) == ["салат", "хлеб", "суп"]
    assert "Возвращено" not in again.edits()[0]["text"]


def test_a_share_of_a_weighed_dish_and_its_own_undo(db, owner, reader, clock):
    meal = _meal_now(db, owner, names=("паста", "салат"))
    item = db.scalars(select(MealItem).where(MealItem.name == "паста")).one()
    item.grams = 300
    db.commit()
    reader.plan = 'share #1 "паста" 1/2'
    wire = _reply(db, meal, "пасты была половина")

    db.refresh(item)
    assert item.grams == 150
    line = _last_line(wire)
    assert line["text"].startswith("Паста в приёме пн 26 октября, ")
    assert line["text"].endswith(": 150 г.")
    assert _kb(line)[1][0].startswith("ml:u:")
    tap(_kb(line)[1][0])
    db.refresh(item)
    assert item.grams == 300


def test_a_model_error_offers_retry_and_changes_nothing(db, owner, reader, clock):
    meal = _meal_now(db, owner, names=("салат", "хлеб"))
    reader.plan = None
    wire = _reply(db, meal, "в салате было масло")
    assert _names(db, meal) == ["салат", "хлеб"]
    assert _last_line(wire)["text"] == capture.PLAN_FAILED
    assert _kb(_last_line(wire))[0][0].startswith("pl:")


def test_lines_that_fail_the_checks_twice_change_nothing(db, owner, reader, clock):
    meal = _meal_now(db, owner, names=("салат", "хлеб"))
    reader.plan = 'add "сыр"'
    wire = _reply(db, meal, "в салате было масло")
    assert _names(db, meal) == ["салат", "хлеб"]
    assert len(reader.planned) == 2  # one more try with the reasons
    assert "never says «сыр»" in reader.planned[1][-1]["content"]
    line = _last_line(wire)
    assert line["text"].startswith("<b>Ничего не изменено</b> в приёме пн 26 октября, ")
    assert line["text"].endswith(
        "\nНе получилось понять, что поменять. Можно написать иначе или поправить "
        "через «🔍 Открыть»."
    )
    assert _kb(line)[-1][-1] == f"ml:o:{meal.id}:r"


def test_part_done_says_the_rest_is_left_out(db, owner, reader, clock):
    meal = _meal_now(db, owner, names=("салат", "хлеб"))
    reader.plan = 'remove #2 "хлеб"\nadd "сыр"'
    wire = _reply(db, meal, "хлеба не было, а был творог")
    assert _names(db, meal) == ["салат"]
    text_ = _last_line(wire)["text"]
    assert text_.startswith("Убрано из приёма пн 26 октября, ")
    assert text_.endswith(meal_fix.LEFT_OUT)


def test_none_says_nothing_changed(db, owner, reader, clock):
    meal = _meal_now(db, owner, names=("салат",))
    reader.plan = "none"
    wire = _reply(db, meal, "было вкусно, спасибо большое")
    assert _names(db, meal) == ["салат"]
    assert "Ничего не изменено" in _last_line(wire)["text"]


def test_a_dish_name_in_reply_is_still_one_more_dish(db, owner, reader, clock):
    meal = _meal_now(db, owner, names=("суп",))
    reader.plan = "none"
    _reply(db, meal, "гречка")
    assert _names(db, meal) == ["суп", "гречка"]
    assert reader.planned == []


def test_words_to_a_meal_without_dishes_are_added_as_before(db, owner, reader, clock):
    meal = _meal_now(db, owner, names=("суп",))
    for item in crud_meal_item.live(db, meal.id):
        db.delete(item)
    db.commit()
    reader.plan = "none"
    _reply(db, meal, "и кусок хлеба")
    assert reader.planned == []
    assert "хлеб" in " ".join(_names(db, meal))


def test_a_fixed_phrasing_still_needs_no_model(db, owner, reader, clock):
    meal = _meal_now(db, owner, names=("рис", "курица"))
    reader.plan = "none"
    _reply(db, meal, "не курица, а индейка")
    assert _names(db, meal) == ["рис", "индейка"]
    assert reader.planned == []


def test_new_dishes_get_numbers_and_the_way_back_still_holds(db, owner, reader, clock):
    meal = _meal_now(db, owner, names=("салат", "хлеб"))
    reader.plan = 'add "компот"\nadd "сырник"\nremove #2 "хлеб"'
    wire = _reply(db, meal, "и компот был, и сырник, а хлеба не было")

    db.expire_all()
    new = db.scalars(
        select(MealItem).where(MealItem.name.in_(("компот", "сырник")))
    ).all()
    assert {i.name for i in new} == {"компот", "сырник"}
    # Both filled, one after another, though each moves the meal one rev on.
    assert {i.numbers_source for i in new} == {"model"}
    assert len(reader.text) == 2

    undo = _kb(_last_line(wire))[1][0]
    assert undo.startswith(meal_fix.UNDO_ALL_PREFIX)
    back = tap(undo)
    assert _names(db, meal) == ["салат", "хлеб"]
    assert "✓ Возвращено" in back.edits()[0]["text"]


def test_a_later_change_stops_the_way_back(db, owner, reader, clock, caplog):
    caplog.set_level(logging.INFO)
    meal = _meal_now(db, owner, names=("салат", "хлеб", "суп"))
    reader.plan = 'change #1 "салат" to "салат с маслом"\nremove #2 "хлеб"'
    message = _mapped(db, meal)
    wire = run(
        said(text("в салате было масло, а хлеба не было", reply_to_message=message))
    )
    undo = _kb(_last_line(wire))[1][0]
    run(said(text("убери суп", reply_to_message=message)))
    back = tap(undo)
    assert _names(db, meal) == ["салат с маслом"]
    assert "возврат не применён" in back.edits()[0]["text"]
    assert "Undo of 2 changes refused: later change" in caplog.text


def test_a_meal_gone_before_the_read_says_so(db, owner, reader, clock, monkeypatch):
    meal = _meal_now(db, owner, names=("салат",))
    monkeypatch.setattr(meal_fix, "seen_of", lambda db, ask: None)
    reader.plan = 'change #1 "салат" to "салат с маслом"'
    wire = _reply(db, meal, "в салате было масло")
    assert _names(db, meal) == ["салат"]
    assert reader.planned == []
    assert _last_line(wire)["text"] == capture.TARGET_GONE


def test_a_crash_while_changing_still_answers(db, owner, reader, clock, monkeypatch):
    meal = _meal_now(db, owner, names=("салат", "хлеб"))

    def broken(*args, **kwargs):
        raise RuntimeError("db went away")

    monkeypatch.setattr(meal_fix, "_apply", broken)
    reader.plan = 'remove #2 "хлеб"'
    wire = _reply(db, meal, "хлеба там не было")
    assert _last_line(wire)["text"] == capture.PLAN_ANSWER_LOST


def test_a_dish_whose_numbers_do_not_come_is_logged(db, owner, reader, clock, caplog):
    caplog.set_level(logging.INFO)
    meal = _meal_now(db, owner, names=("салат",))
    reader.plan = 'add "компот"'
    reader.answer = {}
    _reply(db, meal, "и компот ещё был")
    item = db.scalars(select(MealItem).where(MealItem.name == "компот")).one()
    assert f"Fixed dish {item.id} left without numbers" in caplog.text


# --- review of 2026-12-16: the guards each have a control ------------------------------


def test_a_forwarded_reply_never_reaches_the_model(db, owner, reader, clock):
    meal = _meal_now(db, owner, names=("салат", "хлеб"))
    reader.plan = 'remove #2 "хлеб"'
    message = text(
        "хлеба не было",
        reply_to_message=_mapped(db, meal),
        forward_origin={"type": "hidden_user", "sender_user_name": "x", "date": 1},
    )
    run(said(message))
    assert reader.planned == []
    assert "хлеб" in _names(db, meal)
    assert db.scalars(select(MessagePlan).where(MessagePlan.want == "fix")).all() == []


def test_a_second_run_of_one_plan_writes_nothing(db, owner, reader, clock, monkeypatch):
    meal = _meal_now(db, owner, names=("салат",))
    real, seconds = meal_fix.execute, []

    def twice(db_, plan_id, fixed, came):
        shown = real(db_, plan_id, fixed, came)
        seconds.append(real(db_, plan_id, fixed, came))
        return shown

    monkeypatch.setattr(meal_fix, "execute", twice)
    reader.plan = 'add "компот"'
    _reply(db, meal, "и компот ещё был")
    assert seconds == [None]
    assert _names(db, meal) == ["салат", "компот"]


def test_one_failed_change_keeps_the_others_and_their_undo(
    db, owner, reader, clock, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    meal = _meal_now(db, owner, names=("салат", "хлеб"))
    real = meal_fix._do

    def broken_remove(db_, user, meal_, act, item):
        if act.verb == REMOVE:
            raise RuntimeError("db went away")
        return real(db_, user, meal_, act, item)

    monkeypatch.setattr(meal_fix, "_do", broken_remove)
    reader.plan = 'change #1 "салат" to "салат с маслом"\nremove #2 "хлеб"'
    wire = _reply(db, meal, "в салате было масло, а хлеба не было")
    assert _names(db, meal) == ["салат с маслом", "хлеб"]
    line = _last_line(wire)
    assert line["text"].startswith("Заменено в приёме пн 26 октября, ")
    assert line["text"].endswith(meal_fix.LEFT_OUT)
    assert _kb(line)[1][0].startswith("ml:u:")  # its own way back
    assert "Fix act remove failed: RuntimeError at" in caplog.text
    tap(_kb(line)[1][0])
    assert _names(db, meal) == ["салат", "хлеб"]


def _two_changes(db, owner):
    meal = _meal_now(db, owner, names=("салат", "хлеб", "суп"))
    return meal, 'change #1 "салат" to "салат с маслом"\nremove #2 "хлеб"'


def _events_of(db) -> list:
    db.expire_all()
    plan = db.scalars(select(MessagePlan).where(MessagePlan.want == "fix")).one()
    return plan.commands["events"]


def test_undo_together_refuses_a_join_or_split(db, owner, reader, clock, caplog):
    from app.models import RecordEvent
    from app.services import meal_items

    caplog.set_level(logging.INFO)
    meal, reader.plan = _two_changes(db, owner)
    _reply(db, meal, "в салате было масло, а хлеба не было")
    ids = _events_of(db)
    db.get(RecordEvent, ids[0]).kind = "join"
    db.commit()
    assert meal_items.undo_together(db, owner.id, ids).status == meal_items.REFUSED
    assert "Undo of 2 changes refused: kind" in caplog.text
    assert _names(db, meal) == ["салат с маслом", "суп"]


def test_undo_together_refuses_what_no_longer_holds(db, owner, reader, clock, caplog):
    from app.services import meal_items

    caplog.set_level(logging.INFO)
    meal, reader.plan = _two_changes(db, owner)
    _reply(db, meal, "в салате было масло, а хлеба не было")
    ids = _events_of(db)
    salad = db.scalars(select(MealItem).where(MealItem.name == "салат с маслом")).one()
    salad.name = "салат с маслом и солью"  # changed with no event of its own
    db.commit()
    assert meal_items.undo_together(db, owner.id, ids).status == meal_items.REFUSED
    assert "Undo of 2 changes refused: not as written" in caplog.text


def test_undo_together_refuses_another_persons_changes(db, owner, reader, clock):
    from app.services import meal_items

    meal, reader.plan = _two_changes(db, owner)
    _reply(db, meal, "в салате было масло, а хлеба не было")
    ids = _events_of(db)
    assert meal_items.undo_together(db, owner.id + 999, ids).status == meal_items.STALE
    assert _names(db, meal) == ["салат с маслом", "суп"]


def test_a_crash_after_the_changes_keeps_the_line_and_its_undo(
    db, owner, reader, clock, monkeypatch, caplog
):
    meal = _meal_now(db, owner, names=("салат", "хлеб"))

    def broken(*args, **kwargs):
        raise RuntimeError("db went away")

    monkeypatch.setattr(capture, "_retouch_of", broken)
    reader.plan = 'remove #2 "хлеб"'
    wire = _reply(db, meal, "хлеба там не было")
    assert _names(db, meal) == ["салат"]
    line = _last_line(wire)
    assert line["text"] != capture.PLAN_ANSWER_LOST
    assert "after the changes, RuntimeError at" in caplog.text
    tap(_kb(line)[1][0])
    assert _names(db, meal) == ["салат", "хлеб"]
