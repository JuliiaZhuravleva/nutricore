"""04.12: «салат был с маслом» in a reply changes that dish, and adds no new one."""

from __future__ import annotations

import pytest

from app.crud.crud_meal_item import crud_meal_item
from app.models import MealMessage
from app.services import capture
from app.services.meal_words import correction, refine, renamed
from tests.test_capture_router import (  # noqa: F401 (fixtures)
    CHAT,
    NOW_TS,
    Session,
    _meal_now,
    _meals,
    clock,
    db,
    owner,
    reader,
    send,
    text,
)


def _names(db, meal) -> list:
    db.expire_all()
    return [item.name for item in crud_meal_item.live(db, meal.id)]


def _mapped(db, meal, message_id=777):
    db.add(
        MealMessage(chat_id=CHAT, message_id=message_id, meal_id=meal.id, view="line")
    )
    db.commit()
    return {
        "message_id": message_id,
        "date": NOW_TS,
        "chat": {"id": CHAT, "type": "private"},
    }


@pytest.mark.parametrize(
    "words, said",
    [
        ("салат был с маслом", ("салат", "с маслом")),
        ("кофе был без сахара.", ("кофе", "без сахара")),
        ("Омлет была из трёх яиц", ("Омлет", "из трёх яиц")),
        ("чай был на молоке", ("чай", "на молоке")),
    ],
)
def test_the_words_say_the_dish_and_what_it_was_with(words, said):
    assert refine(words) == said


@pytest.mark.parametrize(
    "words",
    [
        "суп был вкусный",
        "салат с маслом",
        "салат был с маслом?",
        "был с маслом",
        # when, where or with whom, not what with (review 15.12)
        "омлет был на завтрак",
        "суп был на обед",
        "кофе был с утра",
        "салат был из столовой",
        "салат был с маслом вчера",
        "я была на работе",
        "я был с друзьями",
        "это было с сыром",
    ],
)
def test_words_with_no_with_part_are_no_change(words):
    assert refine(words) is None


def test_a_loose_message_never_reads_it():
    """Out of a reply the words would change the last meal unasked: they stay a meal."""
    assert correction("салат был с маслом") is None


def test_a_reply_changes_that_dish_and_adds_none(db, owner, reader, clock):
    meal = _meal_now(db, owner, names=("салат", "чай"), minutes_ago=30)
    wire = send(text("салат был с маслом", reply_to_message=_mapped(db, meal)))
    assert _names(db, meal) == ["салат с маслом", "чай"]
    assert len([m for m in _meals(db) if m.deleted_at is None]) == 1
    line = wire.seen()[0]
    assert line.startswith("Заменено в приёме ")
    assert line.endswith(": салат → салат с маслом.")


def test_the_changed_dish_gets_its_numbers_read_again(
    db, owner, reader, clock, monkeypatch
):
    meal = _meal_now(db, owner, names=("салат",), minutes_ago=30)
    seen = []
    real = capture._swap

    def swap(*args, **kwargs):
        line = real(*args, **kwargs)
        seen.append(line.fill)
        return line

    monkeypatch.setattr(capture, "_swap", swap)
    send(text("салат был с маслом", reply_to_message=_mapped(db, meal)))
    assert seen and seen[0] is not None and seen[0].name == "салат с маслом"


@pytest.mark.parametrize(
    "names, words",
    [
        (("салат", "чай"), "я была в кафе"),  # no «с …» after «был»
        (("яичница", "кофе"), "я была на работе"),  # «я» is no «яичница»
        (("салями",), "салат был с маслом"),  # «салат» is no «салями»
        (("омлет",), "омлет был на завтрак"),  # a meal word, not what with
        (("суп",), "салат был с маслом"),  # names no dish of the meal
        (("салат овощной", "салат с тунцом"), "салат был с маслом"),  # several
    ],
)
def test_control_other_words_go_to_the_model(db, owner, reader, clock, names, words):
    # Not the «X был с Y» rule's: since stage 9 the model reads them (here: none).
    meal = _meal_now(db, owner, names=names, minutes_ago=30)
    reader.plan = "none"
    send(text(words, reply_to_message=_mapped(db, meal)))
    assert _names(db, meal) == list(names)
    assert len(reader.planned) == 1


def test_more_said_than_what_with_is_the_models_to_read():
    # review 2026-12-16: the rule once kept «с маслом» and dropped the soup silently
    for words in (
        "салат был с маслом, а суп без сметаны",
        "салат был с маслом. Вкусно",
        "салат был с маслом и очень вкусный",
        "суп был без соли но вкусный",
        "пицца была на двоих",
        "кефир был на ночь",
        "кофе был с мамой",
    ):
        assert refine(words) is None, words
    # control: an end mark alone, or a longer «what with», is still the rule's
    assert refine("салат был с маслом.") == ("салат", "с маслом")
    assert refine("салат был с оливковым маслом!") == ("салат", "с оливковым маслом")


@pytest.mark.parametrize(
    "name, said, new",
    [
        ("суп со сметаной", "без сметаны", "суп без сметаны"),
        ("кофе с сахаром", "без сахара", "кофе без сахара"),
        ("салат без масла", "с маслом", "салат с маслом"),
        ("суп со сметаной и зеленью", "без сметаны", None),  # not at the end: model
        ("салат", "с маслом", "салат с маслом"),
        ("салат с маслом", "с маслом", "салат с маслом"),
        ("салат с маслом", "без сметаны", "салат с маслом без сметаны"),
    ],
)
def test_the_opposite_at_the_names_end_is_replaced(name, said, new):
    assert renamed(name, said) == new


def test_a_reply_that_says_the_opposite_renames_it_right(db, owner, reader, clock):
    meal = _meal_now(db, owner, names=("суп со сметаной", "хлеб"), minutes_ago=30)
    send(text("суп был без сметаны", reply_to_message=_mapped(db, meal)))
    assert _names(db, meal) == ["суп без сметаны", "хлеб"]
    assert reader.planned == []


def test_two_dishes_in_one_reply_go_to_the_model(db, owner, reader, clock):
    meal = _meal_now(db, owner, names=("салат", "суп"), minutes_ago=30)
    reader.plan = "none"
    send(
        text(
            "салат был с маслом, а суп без сметаны", reply_to_message=_mapped(db, meal)
        )
    )
    assert len(reader.planned) == 1
    assert _names(db, meal) == ["салат", "суп"]


def test_a_dish_already_named_so_is_not_named_twice(db, owner, reader, clock):
    meal = _meal_now(db, owner, names=("салат с маслом",), minutes_ago=30)
    send(text("салат был с маслом", reply_to_message=_mapped(db, meal)))
    assert _names(db, meal) == ["салат с маслом"]


def test_another_ending_of_the_name_still_finds_the_dish(db, owner, reader, clock):
    meal = _meal_now(db, owner, names=("омлет", "чай"), minutes_ago=30)
    send(text("омлета был из трёх яиц", reply_to_message=_mapped(db, meal)))
    assert _names(db, meal) == ["омлет из трёх яиц", "чай"]
