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

**B. A dish described closer than a saved one (12-02).** The reading rule got sharper:
an entry that names more than a saved dish (a brand, a maker, a flavour, a main
ingredient: «коктейль с казеином» against a saved «протеиновый коктейль») is not that
dish; it becomes its own dish, named and counted from what was said. The logged line
says so only then, in one line: «🍲 «коктейль с казеином» — отдельное блюдо, не
«протеиновый коктейль»» (🍲, as 🆕 is not in the drawn set; wording
after fresh eyes, 15.12). The plate line became «Калории посчитаны на всё вместе,
не по блюдам»: four of four viewers could not read «Цифры посчитаны на всю
тарелку». A first dish with no near neighbour says nothing, and a dish
taken from «🍲 Блюда» needs no line: its name on the record already is the saved one.
Past meals keep their numbers (a new dish is a new row). Variants grouped under one dish
in «🍲 Блюда» wait (they need their own screen).

**C. Source data kept for good (12-04, question 2).** The photo reading adds one short
sentence of what the photo shows (at most 240 characters), in the same call, no extra
call; the per-100 g numbers a web answer gave are kept on the meal too. Both land in the
meal's resolution signals for good, not only in the 60-day log. Shown nowhere yet.

**D. Change by words (12-04, question 3).** A reply to a meal's message of the form
«<dish> был(а) с / без / из / на …» («салат был с маслом», «кофе был без сахара») renames
that one dish («салат» → «салат с маслом»), reads its numbers again in the background, and
answers «Заменено в приёме …: салат → салат с маслом.» with «↩️ Отменить». Only in a reply:
a loose message never changes an earlier meal unasked. Words that name no dish of the
meal, or several, are added as a dish, as before; so are other phrasings («в салате было
масло»). No new model call: the background read is the one any new dish name already
gets. A model reading any phrasing against the whole meal is left for later; it would be
one more call per such reply.

**E. The diet and meat dishes (12-04, question 1).** Owner's call, asked with options;
nothing is built before the answer.

Each slice: tests that fail on the old code, the sim walk, fresh eyes on a changed
screen, then a release with a NEWS line when people would notice.

## After the review (15.12)

- A reply renames a dish only when it says what the dish was with: «омлет был на
  завтрак», «кофе был с утра», «я была на работе» and «салат был с маслом вчера» stay an
  added dish, as before. The dish is found by its whole word up to the last letter, so
  «я» is no «яичница» and «салат» no «салями». The said part ends at a comma, a stop or
  «а»; a dish already named so is not named twice.
- Two dishes are kin by their first noun only: «коктейль с казеином» and «протеиновый
  коктейль» are; «плов с курицей» and «суп с курицей», or «куриный суп» and «куриная
  грудка», are not.
- The «🍲 … — отдельное блюдо» line lives in `meal_card.new_dishes_line`; «⬅️ К ответу
  бота» draws it too, and a failure in it leaves the record without it (logged).
- Left as is: the rename still needs one of the prepositions «с/со/без/из/на»; any
  other wording is the next branch (the model reads the change).
