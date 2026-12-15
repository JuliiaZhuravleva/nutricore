# Stage 9 — change a meal by any words in a reply

Owner's ask of 2026-12-16: «надо делать, по крайней мере если я говорю что исправить в
приёме пищи». Before this, a reply to a meal's message was read by fixed phrasings only:
a time, grams, «ещё X / добавь X / забыл X», «ещё порцию», «не X, а Y», «это был Y»,
«убери X», «X был с/без/из/на Y». Any other reply became one more dish named by the
whole text («в салате было масло» next to the salad).

## What it does

- A text reply to a meal's message that the fixed phrasings do not catch, and that says
  something about the dishes (three words or more, or a word of change: «без», «не»,
  «половина», «было»…), goes to one cheap model call (`meal_fix.read`). One or two
  words («гречка», «и чай») are still added as a dish, with no model call.
- The model sees the meal's dishes by number and the message, never an id, and answers
  command lines: `add`, `change #n`, `remove #n`, `grams #n`, `share #n`, `none`.
- Code checks every line before it touches the meal (`meal_fix.check`). A line is
  refused when the message does not bear it:
  - the dish number does not exist, or the name next to it is another dish's;
  - the message never names the numbered dish (a meal of one dish needs no name);
  - a removal the message gives no «не», «нет», «без» or «убери» for;
  - the new or added words are not in the message (a word form counts: «хлеб» and
    «хлеба»);
  - words the message puts after «без» added as eaten («суп был без сметаны» never
    gives «сметана» or «суп со сметаной»);
  - grams the message does not say, a share the message does not name, a share of a
    dish with no weight;
  - the same dish twice, more than four lines, a change to the same name.
  Refused lines go back once with the reasons. The second answer keeps the first
  answer's good lines it does not touch; if it fails, the first good lines stand. Still
  refused lines are left out and the screen says «❓ Не всё получилось разобрать: остальное поправь через «🔍 Открыть».».
- The changes are applied at once, as one result, with «✅ ОК», «↩️ Вернуть» and
  «🔍 Открыть». «↩️ Вернуть» takes back every change of that reply together, and only
  while none of them was changed again since (`meal_items.undo_together`).
- A meal with no dishes (from before dishes) has nothing to number: its words are added
  as a dish, as before.
- A new dish gets its numbers like any added dish (a model reading), in sequence, so the
  meal's revision check holds.
- Nothing understood → «В приёме … ничего не изменено: не получилось понять, что поменять. Можно написать иначе или поправить через «🔍 Открыть».» with
  «🔍 Открыть». A model error → «Не получилось разобрать сообщение.» with «🔁 Ещё раз».

## Not in it

- A loose message without a reply is still read by the fixed phrasings only (within the
  correction window after a meal). Reading those by the model would send ordinary food
  messages to the wrong place.
- A photo reply is not read as a fix. A voice reply goes the way its words would go typed.
- The model's lines were not calibrated on real calls before release: the checks refuse
  what the message does not say, so a wrong guess changes nothing. Real answers are in
  `ai_call_logs` (60 days) to look at later.

## Checks

`tests/test_fix_by_words.py`: the grammar, each refusal, the prompt's own example passing
the check, the whole flow on a fake model (two changes and undo-all, a share, a refusal
twice, a partial result, none, a model error, a later change stopping the undo, a meal gone
before the reading, new dishes filled in sequence, a meal without dishes, the second try merging with the
first and failing after it, the logs of a refused undo and of an unfilled dish). `tests/test_two_people.py` probes
`ml:uu` with another person's events.
