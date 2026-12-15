# Stage 7 — «Может, было что-то из привычного?» (usual foods for a day recorded in part)

Status: **built** (2026-12-15) on `feat/morning-usual-foods`. The owner chose where it
lives: inside the ☀️ morning question, after the answer «✍️ Частично» or «✋ Почти нет»
(stage 6, D10–D14). The owner took the planned answers to Q1–Q3 (§8).

## 1. What it is

The morning question asks how much of yesterday is recorded. When the answer says «not all»,
the same message offers a short list of the person's usual foods. A tap ticks one, a second
tap unticks it, and one button records the ticked ones on that day, without a clock. Nothing
calls a model: every dish copies numbers it already has, as a ⭐ does.

Why there: the person has just said that the day is incomplete, so the offer answers their
own words. No new message, no new push, no new rule about «how much is enough». The bot never
judges a day as incomplete by itself (R10: a reminder never names an absence).

Not in it: the evening reminder keeps its four ⭐ chips. «🍽 Обычное» on the day card on
request is a possible later step, not planned.

## 2. The flow

```
☀️ Записи за вчера, пн 14 декабря
Вчерашняя еда вся в записях?
Если ответить «да», «частично» или промолчать, день посчитаю как обычно.
Почти нет — понедельник не войдёт в средние за 7 дней, а в итогах будет с пометкой.
[👍 Да] [✍️ Частично] [✋ Почти нет]
[✖ Не спрашивать утром]
```

Tap «✍️ Частично» (or «✋ Почти нет») → the same message, edited:

```
✓ Ответ сохранён: частично.
Понедельник считается как обычно.

Может, было что-то из привычного? Отмеченное запишу на понедельник, без времени.
[овсянка с бананом]
[✅ кофе с молоком]
[творог 5%]
[суп чечевичный]
[✅ яблоко]
[хлеб цельнозерновой]
[➕ Записать (2)]
[✏️ Изменить ответ]
```

With nothing ticked, «✅ ОК» stands where «➕ Записать» would be.

- One dish per row: the names are too long for three per row (≈12 characters before
  Telegram cuts them with «…»). A name longer than 28 characters is cut by us at a word.
- A tap ticks or unticks a dish: «✅ » in front of it, same message, an empty callback
  answer.
- «➕ Записать (N)» shows only when N ≥ 1, and then «✅ ОК» is not there. Fresh eyes, 4 of 4
  viewers: beside «✅ Записать» the «✅ ОК» read as «confirm», and a tap on it would have
  closed the message and dropped the ticks unseen. The marks are the drawn set's
  (`test_emoji_set.py`): ✅ for a tick, ➕ for «Записать».
- «✅ ОК» (nothing ticked) closes it: the list goes and the answer stays, as today.
- Fewer than 3 dishes to offer → no list and no line: the answer screen stays as it is now.
- «👍 Да» and no answer → no list.

Tap «➕ Записать (2)» → the same message:

```
✓ Записано на понедельник, без времени:
• кофе с молоком
• яблоко
[✅ ОК] [↩️ Отменить]
```

- Hanging-undo rule: ✅ ОК comes first, and a tap on it takes the buttons away.
- «↩️ Отменить» deletes what this tap recorded and goes back to the list with the same
  ticks.
- The answer itself (частично / почти нет) does not change. «Почти нет» keeps the day out
  of the 7-day averages until the person changes the answer with ✏️. The records are theirs,
  the answer is theirs.

Text fallback: the same lines. Every screen is short enough for `test_no_wall_of_text.py`;
all three screens go on its list.

## 3. Which dishes: «usual on full days»

From the owner's words: rather what turns up on days recorded more fully than from ⭐ alone.

- **Window:** the last 28 local days before the day asked about (`RANK_DAYS`, as the
  evening chips).
- **A full day** in the window:
  - its morning answer is «👍 Да»; or
  - it has no answer and its count of meals is at least the person's median over the days
    in the window that have records.
  - Days answered «Частично» or «Почти нет» are not full.
- **A dish** is a `personal_food_id` on live rows: not deleted, not a draft, the item not
  removed.
- **Score** = the number of full days the dish was on. Ties go to: all days it was on,
  then ⭐ first, then the most recent day.
- **Kept:** a score of at least 2. Already on the day asked about → left out.
- **Too few** (fewer than 3 kept): fill from all days in the window, at least 2 days each.
  Still fewer than 3 → no list.
- **At most 6.**
- **The portion:** `meal_items.dish_portion`, as every dish written by name: the dish's
  usual portion, else its latest item's own numbers, else its source meal. A dish with no
  numbers is left out of the list.
- **Order** is fixed when the list is first shown, and stored (§5). A tick never reorders it.

Why not ⭐ alone: ⭐ holds what someone thought to save, not what they eat. Why full days:
on a day recorded in part, its dishes are the remembered ones, not the usual ones.

A «Да» answer alone is too rare to define full days (most mornings go unanswered or say
«частично»), which is why the median meal count stands in.

## 4. How it is recorded

- **One meal for one «Записать»**, with N items. The diary shows one entry; the undo removes
  one entry.
- Written by `meal_items.save_exact`, the path every dish named exactly takes
  (`resolution_source="exact_name"`), so items, numbers and totals are the same as there.
- The meal is dated at noon of the day asked about, `time_precision="day_only"`, as a
  reminder chip records it, and `time_source="reminder"` (a day the bot asked about).
- In `resolution_signals`: `morning_answer_id`, next to the `dish_ids` that `save_exact`
  writes.
- **One record per answer**, until it is undone. A second «Записать» (a double tap, or a
  tick or write from the keyboard Telegram still showed before «Записано» replaced it)
  finds the live meal of that row and shows it again instead of writing a second one. A
  time window would not catch the stale keyboard.
- The «✓ Записано» message holds its meal, as a ⭐ from a reminder does
  (`capture.tapped`): a reply to it is about that meal. After ↩️ Отменить it holds none.

## 5. Data

- `morning_answers.suggested` (JSON, nullable): the dish ids in the order shown, written once,
  the first time the list is drawn. One small migration (one head).
- The ticks travel in the callback data as a hex mask, as `dish_tidy_screen` does:
  `mq:t:<row>:<mask>` (tick), `mq:w:<row>:<mask>` (record), `mq:u:<row>:<meal>:<mask>`
  (undo). Six
  dishes need one hex character for the mask, so the data stays far under 64 bytes.
- The meal that a «Записать» made is found by `resolution_signals.morning_answer_id`. No
  second column.

## 6. Rules it keeps

- No paid call. Nothing that is sent or tapped makes a request to a model.
- Gender-neutral copy: «Может, было что-то из привычного?», never «ел» or «ела».
- No count of what is missing, no «only», no kcal on these screens.
- Another person's row → the existing «not yours» answer (`_own_row`).
- A stale message (a day older than 7) → records still work. Its day is in the text, so
  nobody is surprised.
- Logs carry ids and counts only, never a dish name.

## 7. Slices

1. **S1 — the ranking**, `app/services/usual_foods.py`: `full_days(...)` and
   `usual_foods(db, user, day, zone) -> list[UsualDish]`. Tests on SQLite and on the two-person
   Postgres case:
   - an answered «Да» day counts; «Частично» and «Почти нет» days do not;
   - the median boundary;
   - dishes on the asked day are left out;
   - drafts, deleted meals and removed items are ignored;
   - the fallback to all days;
   - fewer than 3 → empty;
   - another person's meals never count;
   - ⭐ breaks ties.
   - The test clock is frozen in the module (memory: fixed date vs wall clock).
2. **S2 — the screen and the record**, in `morning.py` plus the migration:
   - tick, record, undo and ✅ ОК;
   - ✏️ Изменить ответ to «Да» hides the list;
   - one record per answer (double tap, stale keyboard), and the reply link;
   - the record lands on the right local day for a non-Tbilisi zone;
   - the 7-day averages, as a control: a «Почти нет» day stays out after a record.
   - Then a sim walk (`scripts/sim.sh`) of all three screens, and ux-fresh-eyes on the real
     messages. The three screens go on the `test_no_wall_of_text.py` list.
3. **Release** via `nutricore-release`; a NEWS item only with the owner's OK on the text.

## 8. Decided with the owner (2026-12-15)

- **Q1.** «✋ Почти нет» stays as answered after something is recorded; ✏️ changes it.
- **Q2.** Up to six dishes; fewer than three → nothing.
- **Q3.** The portion as last time, through `dish_portion` (§3).

## 9. Left for later

- Three of four viewers in the last round: ticks without «Записать» can feel done. Nothing is lost (the
  ticks stay in the message), so it stays as is.
- «✏️ Изменить ответ» under the list reads to some as «edit the ticks»; it changes the
  answer. Stage-6 copy (`с пометкой`, `считается как обычно`) was called stiff; only the
  «Да или частично — тоже» line, which all four viewers stumbled on, was rewritten here.
- ↩️ Отменить removes the whole meal even if it was changed in the diary after the record
  (a dish added, the day moved). The other undos compare the meal with its state at the
  time; this one checks only whose it is and which answer made it.
- The median that judges an unanswered day counts only meals with at least one saved dish.
  It ranks dishes; it does not decide what is written.
- From the deep review (15.12), structure only, no behaviour: the two meal queries
  (`usual_foods._rows`, `morning._written`) sit in services, as the evening ⭐ query in
  `reminders` does, and nearly repeat it; one `crud` query could serve both. The list's
  write and undo could leave `morning.py` for a module of their own, which would also
  drop the local `reminders` import. A stale «Записать» that finds the record already
  there still says «Записано».
