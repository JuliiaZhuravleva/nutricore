"""One voice about food at different times is several meals.

A voice comes as sentences, so a sentence's end parts clauses; «сейчас» and «только
что» say the moment it is said; «вчера … это вечером» is yesterday evening; and a
several-dish meal keeps each dish's amount («пирожок, 2 шт»).
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from app.services import food_groups
from app.services import meal_words as mw
from app.services import plan_words as pw
from app.services.meal_items import _amounts

ZONE = ZoneInfo("Asia/Tbilisi")
SENT = datetime(2026, 12, 9, 0, 16, tzinfo=UTC)  # 04:16 local: a voice in the night
VOICE = (
    "Вчера я ещё ел. Два пирожка. С капустой и яйцом. Это вечером "
    "ещё я съел бутерброд с Сыром плавленым. Потом я ещё съел одно печенье, "
    "ещё немного орехов. Потом ещё лаваш вот с этим паштетом. И "
    "сейчас я съел ещё пачку крекеров"
)
SPANS = [
    "Вчера я ещё ел. Два пирожка. С капустой и яйцом. Это вечером",
    "ещё я съел бутерброд с Сыром плавленым.",
    "Потом я ещё съел одно печенье, ещё немного орехов.",
    "Потом ещё лаваш вот с этим паштетом.",
    "сейчас я съел ещё пачку крекеров",
]


def _local(moment):
    return moment.astimezone(ZONE).replace(tzinfo=None)


def test_a_night_voice_goes_to_the_planner():
    assert mw.says_several(VOICE, SENT, ZONE)
    assert pw.wants_plan(VOICE, SENT, ZONE) == pw.MEALS


def test_its_parts_get_yesterday_evening_yesterday_and_now():
    said = mw.part_times(SPANS, SENT, ZONE)
    assert [(_local(s.moment), s.precision) for s in said] == [
        (datetime(2026, 12, 8, 20), mw.APPROX),
        (datetime(2026, 12, 8, 12), mw.DAY_ONLY),
        (datetime(2026, 12, 8, 12), mw.DAY_ONLY),
        (datetime(2026, 12, 8, 12), mw.DAY_ONLY),
        (datetime(2026, 12, 9, 4, 16), mw.EXACT),
    ]
    assert "вечером" not in said[0].rest and "пирожка" in said[0].rest
    assert said[4].rest == "я съел ещё пачку крекеров"


def test_now_parts_a_message_but_a_meal_of_its_own_keeps_its_sent_time():
    for words in ("вчера суп, сейчас гречка", "утром каша, только что яблоко"):
        assert mw.says_several(words, SENT, ZONE), words
    (now,) = mw.part_times(["прямо сейчас кофе"], SENT, ZONE)
    assert (now.moment, now.precision, now.rest) == (SENT, mw.EXACT, "кофе")
    # control: alone, «сейчас» is no said time, the meal is at its sent moment as sent
    for words in ("сейчас ем гречку", "только что съела суп"):
        assert mw.time_words(words, SENT, ZONE) is None, words


def test_sentence_ends_part_but_a_number_point_does_not():
    assert mw.clauses("суп. Каша") == ["суп", " Каша"]
    for one in ("вес 72.4 кг", "утром каша.", "1. каша\n2. суп"):  # control: no cut
        assert mw.clauses(one) == [one], one
    # review 2026-12-16: a sentence that ends on its time still ends
    for words in ("Сырники в 9. Суп в 14.", "Вчера ужин в 20:00. Сейчас крекеры"):
        assert mw.says_several(words, SENT, ZONE), words


def test_one_time_over_several_sentences_stays_one_meal():
    # control: sentence ends alone never part a meal, only differing times do
    for words in (
        "Вчера вечером ела суп. Очень вкусный. С хлебом",
        "Суп с фасолью. Хлеб. Чай",
        "Сейчас доела пиццу. Две куски",
    ):
        assert not mw.says_several(words, SENT, ZONE), words
        assert pw.wants_plan(words, SENT, ZONE) is None, words


def test_the_model_amount_is_kept_short_and_only_as_text():
    items = food_groups.clean_items(
        [
            {"name": "пирожок", "groups": [], "amount": " 2 шт "},
            {"name": "крекеры", "groups": [], "amount": "пачка" * 20},
            {"name": "ролл", "groups": [], "amount": None},
            {"name": "кофе", "groups": [], "amount": 2},
            {"name": "чай", "groups": []},
            {"name": "паста", "groups": [], "amount": "200 г"},
            {"name": "молоко", "groups": [], "amount": "~250 мл"},
        ]
    )
    assert items[0]["amount"] == "2 шт"
    assert len(items[1]["amount"]) == food_groups.AMOUNT_MAX
    assert all("amount" not in item for item in items[2:])
    assert _amounts({"food_items": items}) == {
        "пирожок": "2 шт",
        "крекеры": items[1]["amount"],
    }


def test_speech_and_something_are_no_now():
    # «только что-то» is «something», «сейчас вспомнила» is speech: no time at all
    for words in ("утром съела только что-то лёгкое", "вчера вечером ела суп"):
        (said,) = mw.part_times([words], SENT, ZONE)
        assert said.precision == mw.APPROX, words
    words = "вчера вечером ела суп, сейчас вспомнила, ещё был хлеб"
    assert not mw.says_several(words, SENT, ZONE)
    for words in ("только что вспомнила: каша", "сейчас скажу, что ела"):
        assert len(mw.said_moments(words, SENT, ZONE)) == 0, words
    # control: food said «сейчас» still parts the message
    assert mw.says_several("вчера вечером суп, сейчас ем хлеб", SENT, ZONE)
