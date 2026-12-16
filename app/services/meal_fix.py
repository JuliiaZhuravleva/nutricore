"""Fix by words: a reply to a meal that no fixed phrasing catches («в салате было
масло», «хлеба не было, а суп был без сметаны», «половину пасты») is read by the
model into a few command lines on that meal's dishes; code checks every line before
anything changes (stage 9, ``docs/stages/09-fix-by-words.md``).

The model sees the meal's dishes by number and the message, never an id. A line that
names a dish the meal has not, or a word the message and the dish never said, is
refused; one more call is asked with the reasons, then what still fails is left out
and said so. All the changes of one message come back with one «↩️ Вернуть».
"""

from __future__ import annotations

import logging
import os
import re
import traceback
from dataclasses import dataclass, field
from typing import Optional


logger = logging.getLogger(__name__)

ADD, CHANGE, REMOVE, GRAMS, SHARE, NONE = (
    "add",
    "change",
    "remove",
    "grams",
    "share",
    "none",
)
ACTS_MAX = 4  # the undo button carries every event id: 64 bytes hold four
GRAMS_MAX = 3000.0
SHARES = (0.25, 1 / 3, 0.5, 2 / 3, 0.75, 1.5, 2.0, 3.0)

# --- the person's words ---------------------------------------------------------------

_WORD = re.compile(r"[a-zа-я0-9]+")
# Words a dish name may carry that the message need not say.
_GLUE = {"с", "со", "и", "без", "на", "из", "в", "во", "по", "под"}
# A reply of these is about the meal's dishes, not one more dish (cheap: no model for
# «гречка» or «чай зелёный»).
_FIX_WORDS = {
    "не",
    "нет",
    "без",
    "был",
    "была",
    "было",
    "были",
    "вместо",
    "меньше",
    "больше",
    "поменьше",
    "побольше",
    "пол",
    "треть",
    "четверть",
    "вдвое",
    "это",
    "только",
    "оказался",
    "оказалась",
    "оказалось",
}
_FIX_STEMS = ("половин", "полпорц", "полтарел", "двойн", "полтор", "четверт")
_SHARE_WORDS = (
    ("пол", (0.5,)),  # «пол тарелки», «пол-порции»: the word alone
    ("половин", (0.5,)),
    ("полпорц", (0.5,)),
    ("полтарел", (0.5,)),
    ("трет", (1 / 3, 2 / 3)),
    ("четверт", (0.25, 0.75)),
    ("вдвое", (2.0,)),
    ("двойн", (2.0,)),
    ("полтор", (1.5,)),
)
# a count, not grams: «2 куска», «3 ложки»
_NOT_GRAMS = r"шт|тарел|порц|кус|лож|стак|чаш|упак|пач|бан|бут|ломт|раз|кг"


def _plain(text: str) -> str:
    return (text or "").casefold().replace("ё", "е")


def _words(text: str) -> list:
    return _WORD.findall(_plain(text))


def asks_fix(text: str) -> bool:
    """A reply that says something about the meal's dishes rather than names one more:
    three words or more, or a word of change («без», «не», «половина»)."""
    words = _words(text)
    if len(words) >= 3:
        return True
    return any(w in _FIX_WORDS or w.startswith(_FIX_STEMS) for w in words)


def _stem(word: str) -> str:
    return word[:5] if len(word) > 5 else word


def _said(word: str, sources: list) -> bool:
    """The word, or one of its forms («маслом» for «масло»), is in the sources."""
    if word in _GLUE or word.isdigit():
        return word in _GLUE or any(word == s for s in sources)
    stem = _stem(word)
    return any(
        _stem(s) == stem or (len(s) >= 4 and word.startswith(s)) or _form_of(word, s)
        for s in sources
    )


def _form_of(word: str, other: str) -> bool:
    """One word with another ending: «хлеб» and «хлеба», «паста» and «пасты»."""
    short = min(len(word), len(other))
    if short < 3 or abs(len(word) - len(other)) > 2:
        return False
    same = 0
    while same < short and word[same] == other[same]:
        same += 1
    return same >= max(3, short - 1)


# A message that takes a dish out says so: «не было», «не ела», «без хлеба», «убери».
# A bare «не» is not enough: «суп был не горячий» keeps the soup.
_NO_STEMS = ("убр", "убер", "удал", "лишн")
_NOT_EATEN = ("был", "ел", "съе", "пил", "выпи", "бра", "взя", "ест")


def _says_gone(said: list, seen: Seen, number: int) -> bool:
    dish = [w for w in _words(seen.names[number - 1]) if w not in _GLUE]
    for n, w in enumerate(said):
        after = said[n + 1] if n + 1 < len(said) else ""
        if w.startswith(_NO_STEMS) or w in ("нет", "ни"):
            return True
        if w == "без" and any(_said(d, [after]) for d in dish):
            return True
        if w == "не" and after.startswith(_NOT_EATEN):
            return True
    return False


def _without(said: list) -> list:
    """The words right after «без»: «суп был без сметаны» → ["сметаны"]."""
    return [b for a, b in zip(said, said[1:]) if a == "без"]


def _names_dish(said: list, seen: Seen, number: int) -> bool:
    """The message names dish #n by a word of it; a meal of one dish needs no name."""
    if len(seen.item_ids) == 1:
        return True
    words = [w for w in _words(seen.names[number - 1]) if w not in _GLUE]
    return any(_said(w, said) for w in words)


def _added_against(words: list, said: list) -> list:
    """Words a line adds that the message says were not there («без сметаны»): a
    name that keeps the «без» before them says what the message says."""
    without = _without(said)
    return [
        w
        for n, w in enumerate(words)
        if w not in _GLUE and _said(w, without) and (n == 0 or words[n - 1] != "без")
    ]


def _shares_said(text: str) -> tuple:
    """The shares the message's own words give: «половина» 1/2, «треть» 1/3 or 2/3; a
    number may be any share. Whole words only: «полезный» or «получилось» is none."""
    said = set()
    for w in _words(text):
        if w.isdigit():
            return SHARES
        for stem, values in _SHARE_WORDS:
            if w == stem or (stem != "пол" and w.startswith(stem)):
                said.update(values)
    return tuple(said)


# --- the lines ------------------------------------------------------------------------


@dataclass(frozen=True)
class Act:
    verb: str
    number: Optional[int] = None  # #n of the dish, from 1
    name: str = ""  # add: the dish; change: the new name
    value: float = 0.0  # grams, or the share
    # The dish's name as the model wrote it next to #n: a misnumbered line names
    # another dish, and is refused.
    was: str = field(default="", compare=False)


@dataclass
class Fixed:
    """What one read says. ``acts`` checked; ``bad`` (line, why) refused; ``none``: the
    model said the message changes nothing; ``gone``: the meal is no longer there."""

    acts: list = field(default_factory=list)
    bad: list = field(default_factory=list)
    none: bool = False
    gone: bool = False
    item_ids: tuple = ()  # the dishes as numbered for the model
    meal_id: Optional[int] = None


@dataclass(frozen=True)
class Seen:
    """The meal as the model sees it: its dishes by number."""

    meal_id: int
    item_ids: tuple
    names: tuple
    grams: tuple  # grams of each dish, or None


_QUOTED = r'"([^"]{1,120})"'
_LINES = (
    (ADD, re.compile(rf"add\s+{_QUOTED}")),
    (CHANGE, re.compile(rf"change\s+#(\d{{1,2}})(?:\s+{_QUOTED})?\s+to\s+{_QUOTED}")),
    (REMOVE, re.compile(rf"remove\s+#(\d{{1,2}})(?:\s+{_QUOTED})?")),
    (
        GRAMS,
        re.compile(rf"grams\s+#(\d{{1,2}})(?:\s+{_QUOTED})?\s+(\d{{1,4}}(?:[.,]\d+)?)"),
    ),
    (
        SHARE,
        re.compile(rf"share\s+#(\d{{1,2}})(?:\s+{_QUOTED})?\s+(\d+(?:[./,]\d+)?)"),
    ),
    (NONE, re.compile(r"none")),
)


def _number(raw: str) -> Optional[float]:
    raw = raw.replace(",", ".")
    try:
        if "/" in raw:
            top, bottom = raw.split("/", 1)
            return float(top) / float(bottom)
        return float(raw)
    except (ValueError, ZeroDivisionError):
        return None


def _one(line: str) -> tuple:
    """(Act, None) or (None, why) for one line of the answer."""
    for verb, pattern in _LINES:
        match = pattern.fullmatch(line)
        if match is None:
            continue
        groups = match.groups()
        if verb == NONE:
            return Act(NONE), None
        if verb == ADD:
            return Act(ADD, name=groups[0].strip()), None
        was = (groups[1] or "").strip()
        if verb == CHANGE:
            return Act(CHANGE, int(groups[0]), name=groups[2].strip(), was=was), None
        if verb == REMOVE:
            return Act(REMOVE, int(groups[0]), was=was), None
        value = _number(groups[2])
        if value is None:
            return None, "not a number"
        return Act(verb, int(groups[0]), value=value, was=was), None
    return None, "not a command of the list"


def parse(answer: Optional[str]) -> tuple:
    """(acts, bad lines) of the raw answer, in order."""
    acts, bad = [], []
    for raw in (answer or "").splitlines():
        line = raw.strip().strip("`").strip()
        line = re.sub(r"^[-*•]\s*", "", line)
        if not line:
            continue
        act, why = _one(line)
        if act is None:
            bad.append((line, why))
        else:
            acts.append(act)
    return acts, bad


def check(acts: list, bad: list, text: str, seen: Seen) -> Fixed:
    """Every act against the message and the meal's dishes."""
    fixed = Fixed(bad=list(bad), item_ids=seen.item_ids, meal_id=seen.meal_id)
    said = _words(text)
    touched = set()
    for act in acts:
        if act.verb == NONE:
            fixed.none = True
            continue
        why = _why_not(act, said, text, seen, touched)
        if why:
            fixed.bad.append((_label(act), why))
            continue
        if act.number is not None:
            touched.add(act.number)
        fixed.acts.append(act)
    if len(fixed.acts) > ACTS_MAX:
        fixed.bad += [(_label(a), "more than four changes") for a in fixed.acts[4:]]
        fixed.acts = fixed.acts[:ACTS_MAX]
    if fixed.acts:
        fixed.none = False
    return fixed


def _same_dish(was: str, name: str) -> bool:
    """The name the model wrote is the dish's, or a part of it (a shortened name)."""
    was, name = " ".join(_plain(was).split()), " ".join(_plain(name).split())
    return bool(was) and (was in name or name in was)


def _why_not(act: Act, said: list, text: str, seen: Seen, touched: set) -> str:
    if act.number is not None:
        if not 1 <= act.number <= len(seen.item_ids):
            return f"there is no dish #{act.number}"
        name = seen.names[act.number - 1]
        if act.was and not _same_dish(act.was, name):
            return f"dish #{act.number} is «{name}», not «{act.was}»"
        if act.number in touched:
            return f"dish #{act.number} is changed twice"
        if not _names_dish(said, seen, act.number):
            return f"the message never names dish #{act.number} «{name}»"
        if act.verb == REMOVE and not _says_gone(said, seen, act.number):
            return "the message never says it was not eaten"
    if act.verb == ADD:
        words = _words(act.name)
        if not words:
            return "an empty name"
        missing = [w for w in words if not _said(w, said)]
        if missing:
            return f"the message never says «{' '.join(missing)}»"
        against = _added_against(words, said)
        if against:
            return f"the message says without «{' '.join(against)}»"
        return ""
    if act.verb == CHANGE:
        old = _words(seen.names[act.number - 1])
        words = _words(act.name)
        if not words:
            return "an empty name"
        if words == old:
            return "the same name"
        missing = [w for w in words if not _said(w, said + old)]
        if missing:
            return f"neither the message nor the dish says «{' '.join(missing)}»"
        against = [w for w in _added_against(words, said) if not _said(w, old)]
        if against:
            return f"the message says without «{' '.join(against)}»"
        return ""
    if act.verb == GRAMS:
        if not 0 < act.value <= GRAMS_MAX:
            return "grams out of range"
        number = rf"(?<!\d){int(act.value)}(?!\d)(?![.,]?\s*(?:{_NOT_GRAMS}))"
        if not re.search(number, _plain(text)):
            return "the message never says that number in grams"
        return ""
    if act.verb == SHARE:
        if not any(abs(act.value - s) < 0.02 for s in SHARES):
            return "a share that is not a plain fraction"
        said_shares = _shares_said(text)
        if not said_shares:
            return "the message names no share"
        if not any(abs(act.value - s) < 0.02 for s in said_shares):
            return "the message names another share"
        if _grams_of(seen, act.number) is None:
            return "the dish has no weight to take a share of"
    return ""


def _grams_of(seen: Seen, number: int) -> Optional[float]:
    return seen.grams[number - 1] if seen.grams else None


def _label(act: Act) -> str:
    if act.verb == ADD:
        return f'add "{act.name}"'
    if act.verb == CHANGE:
        return f'change #{act.number} to "{act.name}"'
    if act.verb in (GRAMS, SHARE):
        return f"{act.verb} #{act.number} {act.value:g}"
    return f"{act.verb} #{act.number}"


# --- the model ------------------------------------------------------------------------

SYSTEM = """You change one meal record by a person's message (Russian).
The user message lists the meal's dishes by number, then the message.

Answer with command lines, one per line, nothing else:
add "<dish>"                  a dish that was eaten and is not in the list
change #<n> "<old>" to "<new>"  the dish was something else, or with/without something
remove #<n> "<old>"           the dish was not eaten
grams #<n> "<old>" <grams>    the message says how many grams of it
share #<n> "<old>" <fraction> only part of it, or more: 1/2, 1/3, 2/3, 1/4, 3/4, 1.5, 2, 3
none                          the message changes nothing in this meal

Rules:
- Use only words the message or the dish says. Never invent a dish or an amount.
- «салат был с маслом» → change #<n> "салат" to "салат с маслом".
- «суп без сметаны» when the dish is «суп со сметаной» → change to "суп".
- «не X, а Y» → change the X dish to Y.
- Keep the dish's own words and add or drop only what the message says.
- One line per dish at most. At most four lines.
- A question, a feeling or a remark that changes no dish → none.

Example. Dishes:
#1 "паста карбонара" 300 г
#2 "салат"
#3 "хлеб"
Message: хлеба не было, а в салате было масло, пасты была половина
Answer:
remove #3 "хлеб"
change #2 "салат" to "салат с маслом"
share #1 "паста карбонара" 1/2
"""

RETRY = """Some lines were refused:
{reasons}
Answer again with the whole list of command lines, or none."""


def _user_message(text: str, seen: Seen) -> str:
    dishes = []
    for number, (name, grams) in enumerate(zip(seen.names, seen.grams), start=1):
        weight = f" {grams:g} г" if grams else ""
        dishes.append(f'#{number} "{name}"{weight}')
    return "Dishes:\n" + "\n".join(dishes) + f"\nMessage:\n{text}"


async def read(svc, text: str, seen: Seen, *, telegram_id, input_ref: str) -> Fixed:
    """The model's lines, checked; one more try when some were refused. Raises on a
    model error or a timeout: the caller shows 🔁."""
    from app.services.plan_service import _ask

    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": _user_message(text, seen)},
    ]
    logged = await _ask(svc, messages, telegram_id, input_ref)
    fixed = check(*parse(logged.get("answer")), text, seen)
    if not fixed.bad:
        return fixed
    reasons = "\n".join(f"- {line}: {why}" for line, why in fixed.bad)
    messages += [
        {"role": "assistant", "content": logged.get("answer") or ""},
        {"role": "user", "content": RETRY.format(reasons=reasons)},
    ]
    try:
        logged = await _ask(svc, messages, telegram_id, input_ref)
    except Exception as e:
        if not fixed.acts:
            raise
        logger.warning(
            "Fix by words: the second try failed (%s), the first stands", _where(e)
        )
        return fixed
    acts, bad = parse(logged.get("answer"))
    again = check(_merged(fixed.acts, acts), bad, text, seen)
    if again.bad:  # the reasons only: the lines hold the person's words
        logger.info(
            "Fix by words: %d lines left out: %s",
            len(again.bad),
            "; ".join(why for _, why in again.bad),
        )
    return again


def _merged(first: list, second: list) -> list:
    """The second answer, plus the first answer's good lines it does not touch: a
    model asked again often repeats only the line it corrects."""
    numbers = {a.number for a in second if a.number is not None}
    names = {_plain(a.name) for a in second if a.verb == ADD}
    if any(a.verb == NONE for a in second) and not numbers and not names:
        return second
    kept = [
        a
        for a in first
        if (a.number is None or a.number not in numbers)
        and (a.verb != ADD or _plain(a.name) not in names)
    ]
    return second + kept


# --- the meal -------------------------------------------------------------------------


def _weight(item) -> Optional[float]:
    if item.grams:
        return float(item.grams)
    if item.base_grams:
        return float(item.base_grams) * float(item.factor or 1)
    return None


def seen_of(db, ask) -> Optional[Seen]:
    """The replied meal's dishes, numbered. None: no live meal with dishes."""
    from app.crud.crud_meal_item import crud_meal_item
    from app.services import capture

    came = ask.came
    user = capture.user_of(db, came)
    if came.reply_to is None or user is None:
        logger.info("Fix target gone: no reply or no person")
        return None
    meal = capture.replied_meal(db, came.chat_id, came.reply_to, user)
    if meal is None or meal.deleted_at is not None:
        logger.info("Fix target gone: %s", "deleted" if meal else "no meal")
        return None
    items = crud_meal_item.live(db, meal.id)
    if not items:
        logger.info("Fix target gone: meal %s has no dishes", meal.id)
        return None
    return Seen(
        meal_id=meal.id,
        item_ids=tuple(i.id for i in items),
        names=tuple(i.name for i in items),
        grams=tuple(_weight(i) for i in items),
    )


@dataclass
class Shown:
    line: object  # capture.Line
    fills: list = field(default_factory=list)  # meal_card.Fill of each new name


# The screen's words. ✓ marks nothing here: the dish names carry the line.
ONE_ADD = "Добавлено к приёму {when}: {name}."
ONE_CHANGE = "Заменено в приёме {when}: {was} → {new}."
ONE_REMOVE = "Убрано из приёма {when}: {name}."
ONE_GRAMS = "{name} в приёме {when}: {grams} г."
MANY_HEAD = "<b>Изменено в приёме {when}</b>"
MANY_ADD = "➕ {name}"
MANY_CHANGE = "🔄 {was} → {new}"
MANY_REMOVE = "➖ {name}"
MANY_GRAMS = "⚖️ {name}: {grams} г"
LEFT_OUT = (
    "❓ <i>Не всё получилось разобрать: остальное поправь через «🔍 Открыть».</i>"
)
NOTHING = (
    "<b>Ничего не изменено</b> в приёме {when}\n"
    "Не получилось понять, что поменять. Можно написать иначе или поправить через "
    "«🔍 Открыть»."
)
SAME = "В приёме {when} уже так записано."


def execute(db, plan_id: int, fixed: Fixed, came) -> Optional[Shown]:
    """The checked acts on the meal, the plan row as done, and the line that says it.
    None: the plan is no longer reading (the sweep or a second run got it first)."""
    from app.crud.crud_message_plan import crud_message_plan
    from app.models.meal import Meal
    from app.models.message_plan import MessagePlan
    from app.services import capture, dish_ops
    from app.services.settings_screen import user_zone

    plan = db.get(MessagePlan, plan_id)
    user = capture.user_of(db, came) if plan is not None else None
    if plan is None or user is None:
        return None
    dish_ops.lock_user(db, user)
    db.refresh(plan)
    if plan.status != crud_message_plan.READING:
        db.rollback()
        return None
    meal = db.get(Meal, fixed.meal_id) if fixed.meal_id else None
    if fixed.gone or meal is None or meal.deleted_at is not None:
        crud_message_plan.finish(plan, [], None, {"fix": "gone"})
        db.commit()
        return Shown(capture.Line(capture.TARGET_GONE))
    when = capture._when(meal, user_zone(user))
    if not fixed.acts:
        crud_message_plan.finish(plan, [meal.id], None, {"fix": "none"})
        db.commit()
        line = capture.Line(
            NOTHING.format(when=when),
            capture._fix_markup(meal.id),
            meal_id=meal.id,
            view="other",
        )
        return Shown(line)
    # Done before the changes, each of which commits on its own: a second run finds
    # the plan ended and writes nothing twice.
    commands = {"fix": [_label(a) for a in fixed.acts], "refused": len(fixed.bad)}
    crud_message_plan.finish(plan, [meal.id], None, commands)
    db.commit()
    known, rev = capture._record_text(db, meal, user), meal.rev
    line, new_items, events = _apply(db, user, meal, fixed, when)
    try:  # the changes are written: whatever fails now, the line and its undo stand
        line.retouch = capture._retouch_of(db, user, meal, known, rev)
        capture._keep(db, came, user, meal.id)
    except Exception as e:
        db.rollback()
        logger.error("Fix of meal %s: after the changes, %s", meal.id, _where(e))
    plan = db.get(MessagePlan, plan_id)
    plan.commands = {**commands, "events": events}
    db.commit()
    return Shown(line, _fills(db, meal, new_items, events))


def _fills(db, meal, new_items: list, events: list) -> list:
    """The new names' numbers, asked after the answer. Each is written into the
    newest event, with the rev it will find: they run one after another, each one
    rev on (``telegram._fill_fix_dishes``), so the one «↩️ Вернуть» still holds."""
    from app.services.meal_card import Fill

    db.refresh(meal)
    if meal.deleted_at is not None or not events:
        return []
    fills = []
    for item in new_items:
        db.refresh(item)
        if item.removed_at is None and item.numbers_source == "none":
            fills.append(Fill(item.id, meal.rev, events[-1], item.name))
    return fills


# adds and changes before a remove: the last dish out takes the meal with it
_ORDER = {ADD: 0, CHANGE: 1, GRAMS: 2, SHARE: 2, REMOVE: 3}


def _apply(db, user, meal, fixed: Fixed, when: str) -> tuple:
    """(line, new items without numbers, event ids) of the acts, in a safe order."""
    from app.crud.crud_meal_item import crud_meal_item
    from app.services import capture

    live = {i.id: i for i in crud_meal_item.live(db, meal.id)}
    said, new_items, events, left = [], [], [], 0
    for act in sorted(fixed.acts, key=lambda a: _ORDER[a.verb]):
        item = None
        if act.number is not None:
            item = live.get(fixed.item_ids[act.number - 1])
            if item is None:  # gone or moved since the read
                left += 1
                continue
        try:
            done = _do(db, user, meal, act, item)
        except Exception as e:  # the acts before it are written: say them, keep undo
            db.rollback()
            logger.error("Fix act %s failed: %s", act.verb, _where(e))
            done = None
        if done is None:
            logger.info("Fix act %s left out", act.verb)
            left += 1
            continue
        kind, words, change, new = done
        if kind == "same":
            continue
        said.append((kind, words))
        if change.event is not None:
            events.append(change.event.id)
        if new is not None:
            new_items.append(new)
    unclear = bool(fixed.bad or left)
    if not said and unclear:
        text = NOTHING.format(when=when)
    else:
        text = _text(said, when) + ("\n" + LEFT_OUT if unclear else "")
    if not events:
        markup = capture._fix_markup(meal.id)
    elif len(events) == 1:
        markup = capture._undo_markup(meal.id, events[0])
    else:
        markup = undo_all_markup(meal.id, events)
    return capture.Line(text, markup, meal_id=meal.id, view="other"), new_items, events


def _where(e: BaseException) -> str:
    """The error's type and innermost place; never its message, which for a database
    error holds the person's row (as ``telegram._failed``)."""
    frames = traceback.extract_tb(e.__traceback__)
    if not frames:
        return type(e).__name__
    where = frames[-1]
    return f"{type(e).__name__} at {os.path.basename(where.filename)}:{where.lineno}"


def _do(db, user, meal, act: Act, item) -> Optional[tuple]:
    """(kind, words, change, the new item when its name is new) of one act, or None
    when it could not be done."""
    from app.services import capture, meal_items
    from app.services.meal_draft import num

    if act.verb == ADD:
        if not meal_items._clean_name(act.name):
            return None
        new = capture._is_new_name(db, user, act.name)
        change = meal_items.add_item(db, user.id, meal.id, name=act.name)
        if change.status != meal_items.DONE:
            return None
        item = change.items[0] if change.items else None
        name = item.name if item is not None else act.name
        return "add", {"name": name}, change, item if new else None
    if act.verb == CHANGE:
        was = item.name
        new = capture._is_new_name(db, user, act.name)
        change = meal_items.replace_item(db, user.id, item.id, name=act.name)
        if change.status == meal_items.SAME:
            return "same", {}, change, None
        if change.status != meal_items.DONE:
            return None
        made = change.items[0] if change.items else None
        name = made.name if made is not None else act.name
        return "change", {"was": was, "new": name}, change, made if new else None
    if act.verb == REMOVE:
        name = item.name
        change = meal_items.remove_item(db, user.id, item.id)
        if change.status not in (meal_items.DONE, meal_items.DELETED):
            return None
        return "remove", {"name": name}, change, None
    grams = act.value
    if act.verb == SHARE:
        weight = _weight(item)
        if weight is None:
            return None
        grams = float(round(weight * act.value))
    if grams <= 0:
        return None
    name = item.name
    change = meal_items.set_grams(db, user.id, item.id, grams)
    if change.status == meal_items.SAME:
        return "same", {}, change, None
    if change.status != meal_items.DONE:
        return None
    return "grams", {"name": name, "grams": num(grams)}, change, None


def _text(said: list, when: str) -> str:
    from app.services.meal_card import _capital, _esc

    if not said:
        return SAME.format(when=when)
    if len(said) == 1:
        kind, words = said[0]
        if kind == "add":
            return ONE_ADD.format(when=when, name=_esc(words["name"]))
        if kind == "change":
            return ONE_CHANGE.format(
                when=when, was=_esc(words["was"]), new=_esc(words["new"])
            )
        if kind == "remove":
            return ONE_REMOVE.format(when=when, name=_esc(words["name"]))
        return ONE_GRAMS.format(
            when=when, name=_esc(_capital(words["name"])), grams=words["grams"]
        )
    lines = [MANY_HEAD.format(when=when)]
    for kind, words in said:
        if kind == "add":
            lines.append(MANY_ADD.format(name=_esc(words["name"])))
        elif kind == "change":
            lines.append(
                MANY_CHANGE.format(was=_esc(words["was"]), new=_esc(words["new"]))
            )
        elif kind == "remove":
            lines.append(MANY_REMOVE.format(name=_esc(words["name"])))
        else:
            lines.append(
                MANY_GRAMS.format(
                    name=_esc(_capital(words["name"])), grams=words["grams"]
                )
            )
    return "\n".join(lines)


UNDO_ALL_PREFIX = "ml:uu:"


def undo_all_markup(meal_id: int, events: list):
    """✅ ОК first, then one «↩️ Вернуть» for every change of the message."""
    from telegram import InlineKeyboardMarkup

    from app.services.capture import FIX, UNDO
    from app.services.close_row import ok_row
    from app.services.meal_card import _button

    ids = ".".join(str(e) for e in events)
    return InlineKeyboardMarkup(
        [
            ok_row(),
            [
                _button(UNDO, f"{UNDO_ALL_PREFIX}{ids}:r"),
                _button(FIX, f"ml:o:{meal_id}:r"),
            ],
        ]
    )
