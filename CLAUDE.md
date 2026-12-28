# CLAUDE.md

Shared instructions for every Claude Code session on this repo (both developers).

## Goal

A WhatsApp ordering bot for restaurants in Germany. Restaurants take orders
directly over WhatsApp instead of paying 13–30% commission to Lieferando /
Uber Eats. Current target: an MVP that one real restaurant can use daily.

## Stack and layout

- Python, Flask, Meta WhatsApp Cloud API (direct, no Twilio), Anthropic SDK, SQLite.
- `app.py` — Flask `/webhook`: signature check, stores messages in the inbox, 200 at once;
  worker: restaurant from `phone_number_id`, pre-filter, cancel, hours, calls Claude,
  runs the flow, saves the order, notifies the owner.
- `whatsapp_cloud.py` — Cloud API: webhook parsing, X-Hub-Signature-256, message payloads, send.
- `tenants.py` — the `Restaurant` object built per request (settings + active menu).
- `admin.py` — CLI: add restaurant, numbers, menu import, settings, usage.
- `order_flow.py` — the order state machine
  (`CART → VARIANT → ADDRESS → CONFIRM → DONE`). No Flask/HTTP/DB imports.
- `opening_hours.py` — when orders are taken: hours per weekday, closed days, pauses. Pure date logic; a shift
  belongs to the day it starts on.
- `delivery.py` — delivery area by postal code, fee, minimum per area, pickup, cash or card. Pure.
- `allergens.py` — allergen codes and names, the "Allergene" keyword, the list and the warning. Pure.
- `owner_commands.py` — owner replies (`kabul 12 30`, `red 12`) and the customer's cancel command.
- `panel.py`, `templates/panel/`, `static/panel.css` — the owner's settings page (login link, session, forms), no JavaScript.
- `panel_menu.py` — its menu pages (products, sold out). `menu_edit.py` — the changes to the menu document. Pure.
- `panel_campaigns.py`, `campaign_edit.py` — the same for campaigns. `panel_changes.py` — list of changes, undo.
- `panel_summary.py` — accepted orders per month and the commission saved (estimate).
- `campaigns.py` — discounts and campaign names. `amounts.py` — money as text. Pure.
- `db.py` — all SQL (SQLite): restaurants, senders, menus, conversations, orders, inbox, usage. Path: `DB_PATH`, default `data/bot.db`.
- `menu.json` — sample menu; imported into the DB with `admin.py`, not read at runtime.
- `tests/` — pytest. Claude is a fake client (`tests/conftest.py`), no keys needed.

## Commands

```bash
pip install -r requirements.txt pytest
python -m pytest -q          # must pass before every PR
python app.py                # local server on :5000 (needs .env)
```

## Architecture rules (do not break)

1. **The model interprets, the code decides.** Claude only fills the
   `interpret_message` tool schema. Prices, discounts, totals, minimum order,
   product/variant validity are computed in code from `menu.json`. Never let a
   model output reach a price, a discount or a saved order unchecked.
2. **The flow lives in `order_flow.py`, not in the prompt.** New steps are new
   states/transitions with tests, not new prompt instructions. What is sold out
   (`menu["unavailable"]`) stays out of the prompt: the code refuses it, the cache stays valid.
3. **Customer-facing text is fixed templates** (TR/DE/EN). The model never
   writes free text to the customer.
   Allergens: every answer comes from the menu data. Missing data is said to be missing,
   never "none", and no text calls a product safe.
4. **Order-only bot.** Meta bans general-purpose AI assistants on the WhatsApp
   Business API (since 2026-01-15). Off-topic requests get a short refusal,
   never an open chat.
5. **Security on the webhook.** Keep the `X-Hub-Signature-256` check on
   (`META_SIGNATURE_CHECK=off` only in tests/local). Keep the injection
   pre-filter before any model call.
6. **Germany defaults.** Time zone `Europe/Berlin` (per restaurant),
   currency EUR, store money as numbers and format only for display.
7. **Multi-tenant.** One deployment serves many restaurants, resolved from the
   Meta `phone_number_id` of each message. Every `db.py` function that touches tenant data takes
   `restaurant_id` as its first, required argument; no SQL outside `db.py`;
   no restaurant setting in env vars or module globals. Add an isolation test
   in `tests/test_tenancy.py` for every new table or query.
8. **Personal data (DSGVO).** Phone numbers and addresses are personal data.
   Do not log them beyond what the order needs, never commit `.env` or `data/`.
   The owner's panel shows no customer data, and takes the restaurant only from the session.
9. **No order gets lost silently.** Saving an order and deleting the
   conversation stay in one transaction (`db.save_order`). Anything that must
   happen after saving is recorded in the order row (`followup_at`,
   `followup_step`) and done by the worker, so a crash only delays it.
   The same goes for a change or cancellation the owner must hear about
   (`update_kind`, `update_due`): use `tell_owner_update`, never a bare `send_text`,
   which is lost when the owner's 24 h window is closed.
   Notes are only ever added to, unless the customer corrects them; an allergy
   note only goes if the customer's own message mentions one.
10. **Cost awareness.** Every outgoing WhatsApp message outside the free tier
   costs money; templates are charged per message. Do not add chatty extra messages.

## Working style

- Small PRs, one topic each, with tests for every new state, command or rule.
- Read the code before changing it; README is user-facing, keep it in sync.
- Pricing and Meta policy change: verify with a web search, do
  not rely on memory.

## Agent roles and workflow

Role definitions live in `.claude/agents/`. Use them by name, e.g.
"use the architect and restaurant-owner agents on this idea".

| Agent | Job |
|---|---|
| `architect` | Data model, multi-tenant, scaling, tradeoffs. Writes plans, no code. |
| `restaurant-owner` | Busy döner shop owner: would I use this, is it better than Lieferando? |
| `compliance-cost` | Meta/WhatsApp policy and pricing, DSGVO, German law. Per-feature cost. |
| `red-team` | Attacks plans and PRs. Must find at least 3 serious problems. No praise. |
| `qa` | Adversarial customer conversations (mixed TR/DE, mind changes, junk) and edge-case tests. |

Flow for a new idea:

1. **Idea** → `architect` + `restaurant-owner` + `compliance-cost` in parallel.
2. `red-team` reads all three reports and attacks them.
3. **A human decides.** Agents give options, never the final call.
4. Code (normal session, following this file).
5. Before merge: `qa` adds breaking tests, `red-team` reviews the diff
   (plus `/code-review` and `/security-review`).

Agents tend to agree with each other and with you. If a report has no real
objection, ask again with "find what is wrong".
