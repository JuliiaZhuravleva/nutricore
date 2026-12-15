# Stage 8 — open a meal, see where its numbers came from, change it by words

Owner's notes of 2026-12-01, 12-02 and 12-04 (inbox). What exists on 2026-12-15, walked
in the sim:

- After a meal is logged, its message has «✏️ Исправить» and «🕐 Время». «✏️ Исправить»
  opens the meal card (dishes, «🔢 Цифры», each dish a button), so the detail is there,
  but the label says «fix», not «look». The diary is «📊 Статистика» → «🍽 Приёмы».
- A dish's card says where its numbers came from (barcode, label, «из твоих блюд», an
  estimate by photo or text). A dish on a plate of several says only «Цифры посчитаны на
  всю тарелку».
- The bot never says whether a typed dish was taken from «🍲 Блюда» or made a new one.
- A reply to the meal's message is parsed by words: a time, grams, «ещё X», «убери X»,
  «не X, а Y». Anything else is added as a new dish: «салат был с маслом» becomes a
  dish named «салат был с маслом» next to the salad.
- Kept for good: the person's words, the photo (Telegram file id), each reading's parsed
  answer, the web search's product name and numbers. Kept 60 days only: the model's raw
  answer, the web search's full text included. No reading describes the photo in words.
- The usual diet («🌱 Растения», «🥚 Без мяса») changes hints only; a reading never sees
  it, so «котлета» is read as meat unless the words say otherwise.

Past meals keep their own numbers: items copy them, and a merge moves items with their
names and numbers as they were (`dish_ops.merge`). A new dish or a variant cannot change
an old meal; slice B adds a test that holds it.

## Slices, in order

**A. «🔍 Открыть» (12-01).** The logged message's «✏️ Исправить» becomes «🔍 Открыть»:
the same card, where looking and fixing both happen. A dish on a plate of several shows
what is known of it: the amount said («2 шт», since the 12-09 fix), the dish in «🍲 Блюда»
it is linked to, and the plate line. No new screen.

**B. Taken from «🍲 Блюда» or new (12-02).** The logged line says it, one short line
each, only when there is something to say: «🍲 Из твоих блюд: протеиновый коктейль» /
«🆕 Новое в блюдах: коктейль с казеином». The reading rule gets sharper: an entry that
names more than a saved dish (a brand, an ingredient, a variant) is not that dish; it
becomes its own dish, named with what was said. Variants grouped under one dish in
«🍲 Блюда» wait (they need their own screen).

**C. Source data kept for good (12-04, question 2).** The web search's answer text is
kept on the meal (capped), not only in the 60-day log. The photo reading adds one short
sentence of what is in the photo, in the same call (no extra call). Shown nowhere yet;
slice D reads them.

**D. Change by words (12-04, question 3).** A reply to a meal's message that is not a
time, grams or a clear «ещё / убери / не X, а Y» goes to the model with everything known
about the meal: the words, each dish with its amount, grams, numbers and source, the
photo sentence, the web answer. It answers with changes: a dish re-read under a new name
(«салат» → «салат с маслом», new numbers), a dish added or removed, or «not about this
meal» (then it is a new meal, as today). Applied through record events, so «↩️ Отменить»
works; the answer says what changed: «✏️ Салат → салат с маслом». One model call, which
replaces today's read of the added words, so no extra cost.

**E. The diet and meat dishes (12-04, question 1).** Owner's call, asked with options;
nothing is built before the answer.

Each slice: tests that fail on the old code, the sim walk, fresh eyes on a changed
screen, then a release with a NEWS line when people would notice.
