"""✨ Что нового: one quiet message after a big release (owner 2026-11-10).

    the news → <b>✨ Что нового</b>, a few lines, a quiet note how to turn it off,
      [✅ ОК] [⚙️ Настроить]; ⚙️ opens 🔔 Напоминания, where «✨ Новости» flips it

On for everyone unless turned off (the owner: «по дефолту присылаем»), silent always.
A news item is written into ``NEWS`` in the release branch that ships what it tells;
the release deploys it and the next run of the task sends it. Only the newest item
goes, once per person, between FROM_HOUR and TO_HOUR on their own clock, and only while
it is fresh: someone back after a month hears nothing about an old release. Someone who
came after it was published is not told about it either: to them it is just the bot.

How a news item reads (the owner, 2026-11-15): plain everyday words, as if telling a
friend; short and informal. A bold head of a few words, then two or three short
sentences with one real example («если у тебя две гречки…»). No product terms (план,
вопрос-пик, рутина как сущность), no list of every case, no word with a gender
(«передумал», «написала»): say it through «можно», «если …». The «2026-11-16-questions»
item is the model. Since 2026-12-15 a text ships without a separate OK from the owner
(«просто делай новости с этого момента сам»), still held to these rules.

As the week's summary: marked before it is sent under a row lock, so overlapping runs
send it once; a failure that certainly did not arrive clears the mark for the next run.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import Forbidden

from app.models.user import User
from app.services import sweep
from app.services.access_control import may_receive
from app.services.card_delivery import may_have_arrived
from app.services.close_row import ok_row
from app.services.day_card import local_time
from app.services.dish_ops import lock_user
from app.services.favorites import Screen
from app.services.settings_screen import user_zone

logger = logging.getLogger(__name__)

NEWS_ON = "news"  # False: no news; on unless turned off
NEWS_SEEN = "news_seen"  # the id of the last news item sent
FROM_HOUR = 10  # local hours a news item may go out in: [FROM_HOUR, TO_HOUR)
TO_HOUR = 21
FRESH_DAYS = 14
SETTINGS_OPEN = "rm:o"  # == reminders.OPEN, which imports this module
TITLE = "<b>✨ Что нового</b>"
FOOT = (
    "<i>Такие сообщения приходят без звука и только после больших обновлений. "
    "Выключить: ⚙️ Настроить.</i>"
)


@dataclass(frozen=True)
class News:
    id: str  # unique and never reused: «2026-11-11-diary»
    published: date
    text: str  # HTML; short, gender-neutral, nothing about any one person


# Oldest first. Add one item per big release, in the branch that ships it.
NEWS: tuple[News, ...] = (
    News(
        id="2026-11-11-diary",
        published=date(2026, 11, 11),
        text=(
            "🗒 <b>Дневник дня.</b> Команда /diary показывает еду за день прямо в "
            "сообщении. Нажми на приём, чтобы увидеть его блюда; ‹ › листают дни. "
            "Нужен свежий Telegram: 13.2 и новее на телефоне, Telegram Desktop 7.4 "
            "и новее на компьютере. Если вместо дневника написано, что сообщение не "
            "поддерживается, обнови приложение.\n\n"
            "🍲 <b>Названия блюд.</b> Блюдо теперь называется коротко и одинаково, "
            "например «гречка с курицей», а не всей фразой, как было сказано. "
            "Сказанное остаётся в записи."
        ),
    ),
    News(
        id="2026-11-12-morning-question",
        published=date(2026, 11, 12),
        text=(
            "☀️ <b>Вопрос утром.</b> В 10:00 бот спрашивает, вся ли вчерашняя еда в "
            "записях. Вопрос приходит без звука и только после дня с записями. Если "
            "ответить «почти нет», этот день не войдёт в средние за 7 дней: так цифры "
            "не считаются по неполному дню. Отвечать не обязательно. Выключить можно "
            "кнопкой «✖ Не спрашивать утром» или в ⚙️ Настройки → 🔔 Напоминания."
        ),
    ),
    News(
        id="2026-11-13-dish-tidy",
        published=date(2026, 11, 13),
        text=(
            "🍲 <b>Порядок в блюдах.</b> По воскресеньям около 12:00 бот без звука "
            "присылает обзор сохранённых блюд. Одинаковые, например «рис белый» и "
            "«белый рис», он объединяет сам и пишет об этом. Похожие и частые "
            "предлагает объединить или добавить в ⭐ Избранное; предложения действуют "
            "неделю. Нажатие на строку ставит или снимает ✓, «✅ Применить отмеченное» "
            "применяет, а «↩️ Отменить» отменяет сделанное. Открыть в любой "
            "момент: 🍲 Блюда → «🍲 Порядок». Выключить: «✖ Не присылать по "
            "воскресеньям» в самом сообщении."
        ),
    ),
    News(
        id="2026-11-14-several-in-one",
        published=date(2026, 11, 14),
        text=(
            "🍲 <b>Несколько приёмов в одном сообщении.</b> «На завтрак овсянка, в "
            "обед суп, вечером сырники» запишется тремя приёмами, каждый со своим "
            "временем. Если что-то из сообщения не записалось, бот так и напишет.\n\n"
            "⭐ <b>Блюда словами.</b> Можно написать «сырки глазированные — одно "
            "блюдо», «добавь гречку в избранное», «переименуй орехи в орехи "
            "жареные» или «убери пиццу из блюд». Бот сделает всё сразу и пришлёт "
            "один ответ с кнопкой «↩️ Отменить». Голосовые понимаются так же, "
            "как текст."
        ),
    ),
    News(
        id="2026-11-15-words-do-more",
        published=date(2026, 11, 15),
        text=(
            "📅 <b>День одним сообщением.</b> «За день: овсянка с бананом, суп, "
            "сырники» запишется тремя приёмами без времени, а «вчера ели: …» — на "
            "вчера. Если у приёма есть время («в 13:30 суп»), оно сохранится.\n\n"
            "⚖️ <b>Вес и рутины словами.</b> «вес 72,4» записывает вес, «отметь "
            "зарядку» или «зарядка сделана» ставит отметку на карточке дня, со "
            "словом «вчера» — на вчера. Можно вместе с едой: «вес 72,4, зарядка "
            "сделана, на завтрак каша» — один ответ с кнопкой «↩️ Отменить».\n\n"
            "🍽 <b>Названия приёмов.</b> В ответе и на карточке приём называется: "
            "завтрак, обед, полдник, ужин или перекус — как сказано в сообщении, "
            "иначе по времени."
        ),
    ),
    News(
        id="2026-11-16-questions",
        published=date(2026, 11, 16),
        text=(
            "❓ <b>Бот теперь переспрашивает.</b>\n"
            "Если у тебя две гречки, а в сообщении просто «гречка», бот спросит "
            "какую, кнопками. Если непонятно, убирать что-то или нет, спросит «да "
            "или нет».\n"
            "Передумать можно кнопкой «↩️ Отменить». А если не отвечать, через два "
            "дня вопрос закроется сам."
        ),
    ),
    News(
        id="2026-12-15-usual-foods",
        published=date(2026, 12, 15),
        text=(
            "🍽 <b>Привычное за вчера.</b>\n"
            "Если на утренний вопрос ответить «✍️ Частично» или «✋ Почти нет», бот "
            "покажет то, что ты обычно ешь, например кефир или овсянку.\n"
            "Отметь, что было, и нажми «➕ Записать»: запишется на вчера, без "
            "времени. Передумать можно кнопкой «↩️ Отменить»."
        ),
    ),
    News(
        id="2026-12-15-open-and-reply",
        published=date(2026, 12, 15),
        text=(
            "🔍 <b>Запись можно открыть.</b>\n"
            "Под записанной едой есть кнопка «🔍 Открыть»: там все блюда, и каждое "
            "можно поправить.\n"
            "А ещё можно просто ответить на запись: «салат был с маслом» — и бот "
            "поменяет салат, а не добавит новое блюдо."
        ),
    ),
    News(
        id="2026-12-16-fix-by-words",
        published=date(2026, 12, 16),
        text=(
            "✏️ <b>Поправить запись своими словами.</b>\n"
            "Ответь на записанную еду как угодно: «хлеба не было, а пасты была "
            "половина». Бот поменяет только то, что есть в сообщении, и напишет, "
            "что именно.\n"
            "Не понравилось — кнопка «↩️ Вернуть» вернёт всё как было."
        ),
    ),
)


def news_on(user: User | None) -> bool:
    return (user.settings or {}).get(NEWS_ON) is not False if user else True


def latest(today: date) -> News | None:
    """The newest item published by ``today`` and still fresh."""
    for news in reversed(NEWS):
        if news.published <= today:
            return news if today - news.published <= timedelta(FRESH_DAYS) else None
    return None


def screen(news: News) -> Screen:
    text = "\n\n".join((TITLE, news.text, FOOT))
    rows = [
        ok_row() + [InlineKeyboardButton("⚙️ Настроить", callback_data=SETTINGS_OPEN)]
    ]
    return Screen(text, InlineKeyboardMarkup(rows))


def _joined_after(user: User, news: News) -> bool:
    created = user.created_at
    if created is None:
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return created.date() > news.published


def _due(db, user: User, now: datetime) -> News | None:
    if not news_on(user) or not may_receive(db, user.telegram_id):
        return None
    local = local_time(now, user_zone(user))
    news = latest(local.date())
    if news is None or (user.settings or {}).get(NEWS_SEEN) == news.id:
        return None
    if _joined_after(user, news) or not FROM_HOUR <= local.hour < TO_HOUR:
        return None
    return news


def users_due(db, now: datetime) -> list:
    """(user, news) for everyone whose news goes out now. One user's bad data must
    not cost everyone else theirs."""
    return sweep.users_due(db, lambda user: _due(db, user, now), logger, "news")


def _mark(db, user: User, value: str | None) -> None:
    # A new dict: SQLAlchemy does not see a JSON value changed in place.
    values = {**(user.settings or {}), NEWS_SEEN: value}
    if value is None:
        del values[NEWS_SEEN]
    user.settings = values
    db.commit()


def _claim(db, user: User, news: News) -> tuple[bool, str | None]:
    """Mark the item under a row lock, reading the mark afresh: runs left queued by
    a restart overlap, and the second must find the first one's mark."""
    lock_user(db, user)
    previous = (user.settings or {}).get(NEWS_SEEN)
    if previous == news.id or not news_on(user):
        db.rollback()
        return False, previous
    _mark(db, user, news.id)
    return True, previous


async def _send(db, bot, user: User, news: News) -> str:
    telegram_id = user.telegram_id
    previous = None
    claimed = False
    try:
        claimed, previous = _claim(db, user, news)
        if not claimed:
            return "skipped"
        view = screen(news)
        await bot.send_message(
            chat_id=telegram_id,
            text=view.text,
            parse_mode=ParseMode.HTML,
            reply_markup=view.markup,
            disable_notification=True,
        )
    except Forbidden:
        logger.info("news: %s blocked the bot", telegram_id)
        return "blocked"
    except Exception as error:
        if may_have_arrived(error):
            logger.warning("news: no answer for %s, may have arrived", telegram_id)
            return "failed"
        logger.exception("news: failed for %s, next run retries", telegram_id)
        try:
            db.rollback()
            if claimed:
                lock_user(db, user)  # the row afresh: the rollback expired it
                _mark(db, user, previous)
        except Exception:
            logger.exception("news: mark not cleared for %s", telegram_id)
            db.rollback()
        return "failed"
    return "sent"


async def run(db, bot, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    counts = {"sent": 0, "failed": 0, "blocked": 0}
    for user_id, telegram_id, news in sweep.snapshot(db, users_due(db, now)):
        try:
            user = db.get(User, user_id)
            if user is None:
                continue
            outcome = await _send(db, bot, user, news)
        except Exception:  # one person's row (deleted meanwhile…) must not stop all
            logger.exception("news: could not send to %s", telegram_id)
            db.rollback()
            outcome = "failed"
        if outcome in counts:
            counts[outcome] += 1
    log = logger.error if counts["failed"] else logger.info
    log("news: %s", counts)
    return counts
