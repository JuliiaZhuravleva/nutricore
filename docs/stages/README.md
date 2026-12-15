# Nutricore — staged enhancement plan

This directory holds the staged plan for unfreezing the Nutricore Telegram bot and
turning it from an AI meal-logger into a real **personal** nutrition tracker.

> **This table is the source of truth for build order + stage status.** ROADMAP.md
> carries a compact mirror; if they ever disagree, this file wins.

## Background

The bot was frozen for a long time; Stage 0 (below) unfroze it. Shipped and working
today: AI meal-logging (text/photo → calories/macros via OpenAI, with a packaged-food
Open Food Facts lookup), access control, the secured REST API, and the `/consult` relay
— see [ROADMAP.md](../../ROADMAP.md) for the full list. Still **scaffolded but not built**:
the "intelligence" layer — statistics, aggregation, goals, scheduled analysis
(`app/services/analysis.py`) — plus the **⚖️ Мой вес** / **⚙️ Настройки** menu buttons,
which have no handlers yet. The domain is fully scaffolded (models / schemas / CRUD / REST
for meals, body metrics, activity, analysis reports); the logic on top is the staged plan
below.

Separately, the owner runs a sibling project **my-health**, a local hub that holds all
medical data behind a hard trust boundary. The ecosystem invariant is:

> **my-health = brain / data / guardrails; nutricore = capture + chat surface.**

A consult relay (`/consult` → hub copilot) is the live link between the two.

## Locked decisions

- **Audience: personal tool** (primarily the owner). Onboarding and the subscription
  gate stay lightweight — no multi-user funnel, no paywall polish. The owner is never
  blocked by the subscription check.
- **Reverse integration (health indicators from my-health): deferred** — documented in
  Stage 90, not built yet.
- **Phasing: foundations → weight+settings → retention → AI coaching**, then the
  deferred hub stage.

## Boundary rule

Nutrition / food coaching uses nutricore's **own** OpenAI (Stage 4). Medical / health
questions go to my-health via `/consult` (Stage 0's consult relay). These never mix,
and no medical logic or medical data storage lives in the bot.

## Stage index

| Stage | Doc | Scope | Status |
|-------|-----|-------|--------|
| 0 | — | Unfreeze hygiene: consult relay, drift fixes, access control, secured API | ✅ done |
| 00 | [00-user-scenarios.md](00-user-scenarios.md) | Personas + journeys | ✅ agreed |
| 1 | [01-foundations.md](01-foundations.md) | Goals, remaining-budget, statistics (goals + remaining under revision, see stage 5) | 🟡 statistics screen (today / yesterday / 7 days, no goal) on `feat/custom-emoji-menus`; goals + remaining budget not started |
| 2 | [02-weight-and-settings.md](02-weight-and-settings.md) | Weight tracking + settings | 🟡 «⚖️ Мой вес»: typed weight + undo, last / change / 7-day average; «⚙️ Настройки» with the cost switch and the time zone (cities or UTC±). Goal, chart, other editable settings not started |
| 3 | [03-retention.md](03-retention.md) | Reminders, streaks, weekly digest (streaks dropped by stage 5; digest → week card) | ⛔ not started |
| 4 | [04-ai-coaching.md](04-ai-coaching.md) | "What to eat", insights, voice logging ("what to eat" → stage 5 next step) | ⛔ not started |
| 5 | [05-gentle-review.md](05-gentle-review.md) | Day and week cards, numbers behind «🔢 Цифры», food groups, routine ticks, one next step | 📝 planned 2026-10-29; decisions recorded the same day ([05-gentle-review-decisions.md](05-gentle-review-decisions.md)). **Revises** stage 1 (no "remaining"), 3 (no streaks), 4 (no "what to eat from the remaining macros") |
| 6 | [06-reminders.md](06-reminders.md) | 🔔 Meal reminders: evening by default for everyone, voice or ⭐ answer, quiet when unanswered; own times and learned hours later | 🟡 spec accepted 2026-11-06; R0 + R1 building on `feat/meal-reminders` |
| 7 | [07-usual-foods.md](07-usual-foods.md) | ☀️ After a «not all» morning answer, the person's usual foods to tick and record on that day, without a clock | ✅ released 2026-12-15 |
| 8 | [08-open-and-change-by-words.md](08-open-and-change-by-words.md) | 🔍 «Открыть» a recorded meal, its dishes one by one; «салат был с маслом» in a reply changes that dish | ✅ released 2026-12-15 |
| 9 | [09-fix-by-words.md](09-fix-by-words.md) | ✏️ A reply in any words fixes the meal it answers: one model call, every line checked against the message, «↩️ Вернуть» takes it all back | ✅ released 2026-12-16 |
| 90 | [90-deferred-hub-integration.md](90-deferred-hub-integration.md) | my-health indicators in chat | 🧊 deferred |
| — | [access-control.md](access-control.md) | Bot access modes (open/whitelist/closed) + whitelist | ✅ shipped (runtime `/mode` deferred) |

Stages are implemented one at a time, each on its own branch, verified end-to-end by
driving the bot in polling mode before moving on.
