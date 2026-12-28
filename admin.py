"""
Admin CLI: add restaurants, route numbers, import menus, read usage.

    python admin.py add-restaurant --slug lezzet-bochum --name "Lezzet Durağı" \
        --sender +4923412345 --phone-number-id 1234567890 \
        --owner-phone +4915112345678 --menu menu.json
    python admin.py import-menu --slug lezzet-bochum --menu menu.json
    python admin.py export-menu --slug lezzet-bochum > menu.json     (with the owner's changes)
    python admin.py pdf-updated --slug lezzet-bochum                 (a new menu PDF is in place)
    python admin.py set --slug lezzet-bochum owner_template_name=new_order owner_template_lang=tr
    python admin.py set-token --slug lezzet-bochum   (only for a number in the restaurant's own WABA)
    python admin.py add-sender --slug lezzet-bochum --sender +4923499999 --phone-number-id 987...
    python admin.py remove-sender --sender +4923412345
    python admin.py list
    python admin.py set-hours --slug lezzet-bochum mon=closed fri=11:00-02:00 sat=default
    python admin.py set-delivery --slug lezzet-bochum 44787=0 44789=1.50 44801=2.50:20 44795=off
    python admin.py close --slug lezzet-bochum --from 2026-12-31 --to 2027-01-02
    python admin.py close --slug lezzet-bochum --minutes 60
    python admin.py closures --slug lezzet-bochum
    python admin.py reopen --slug lezzet-bochum --id 3
    python admin.py items --slug lezzet-bochum
    python admin.py sold-out --slug lezzet-bochum --item 6           (today; --until-back for longer)
    python admin.py available --slug lezzet-bochum --item 6
    python admin.py usage --slug lezzet-bochum --month 2026-12
    python admin.py import-legacy-orders --slug lezzet-bochum

Uses the same DB_PATH as the bot. Run it on the server (docker exec ...).
"""

import argparse
import getpass
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone

import allergens
import db
import delivery
import opening_hours
import panel_summary
import tenants

SETTABLE = [f for f in db.RESTAURANT_FIELDS
            if f not in ("slug", "meta_access_token")]
# Settings that may be cleared with "key=" (NULL in the database).
EXPORTED = "exported_from"  # key that export-menu adds and import-menu checks
NULLABLE = ("open_time", "close_time", "pdf_url", "owner_template_name", "owner_template_lang",
            "contact_phone", "pickup_address")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    sys.exit(1)


def load_menu_file(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        menu = json.load(fh)
    problems = tenants.validate_menu(menu)
    if problems:
        fail("menu not imported:\n  " + "\n  ".join(problems))
    return menu


def warn_missing_allergens(menu: dict) -> None:
    missing = [str(i["id"]) for i in menu["items"] if i.get("allergens") is None]
    if missing:
        print(f"warning: no allergens entered for {len(missing)} of {len(menu['items'])} products "
              f"(ids {', '.join(missing)}). Customers are told that the information is missing.")


def restaurant_or_fail(slug: str) -> dict:
    row = db.get_restaurant_by_slug(slug)
    if row is None:
        fail(f"no restaurant with slug {slug!r}")
    return row


def check_settings(fields: dict) -> None:
    for key in ("open_time", "close_time"):
        if fields.get(key) and not TIME_RE.match(fields[key]):
            fail(f"{key} must be HH:MM, got {fields[key]!r}")
    if "owner_lang" in fields and fields["owner_lang"] not in ("de", "tr", "en"):
        fail("owner_lang must be de, tr or en")
    if "owner_notify" in fields and fields["owner_notify"] != "whatsapp":
        # "panel" (no WhatsApp message per order) waits for the owner panel:
        # without it nobody would see the orders.
        fail("owner_notify must be whatsapp (panel is not available until the owner panel ships)")
    if "payment_methods" in fields and fields["payment_methods"] not in ("cash", "card", "cash,card"):
        fail("payment_methods must be cash, card or cash,card")
    if len(fields.get("pickup_address") or "") > 150:
        fail("pickup_address can have 150 characters at most")
    if "timezone" in fields:
        from zoneinfo import ZoneInfo
        try:
            ZoneInfo(fields["timezone"])
        except Exception:
            fail(f"unknown time zone {fields['timezone']!r}")


def check_hours_pair(open_time, close_time) -> None:
    if bool(open_time) != bool(close_time):
        fail("set open_time and close_time together (or neither = always open)")


def cmd_add_restaurant(args) -> None:
    if db.get_restaurant_by_slug(args.slug):
        fail(f"slug {args.slug!r} exists already")
    menu = load_menu_file(args.menu)
    hours = menu.get("working_hours") or {}
    fields = {
        "slug": args.slug,
        "name": args.name or menu.get("restaurant") or args.slug,
        "owner_phone": args.owner_phone,
        "owner_lang": args.owner_lang,
        "timezone": args.timezone or menu.get("timezone") or "Europe/Berlin",
        "currency": menu.get("currency") or "EUR",
        "min_order": float(menu.get("minimum_order") or 0),
        "open_time": hours.get("open"),
        "close_time": hours.get("close"),
        "pdf_url": args.pdf_url,
        "contact_phone": args.contact_phone,
        "pickup_address": args.pickup_address,
        "payment_methods": args.payment_methods,
    }
    check_settings(fields)
    check_hours_pair(fields["open_time"], fields["close_time"])
    try:
        db.check_international(args.sender)
        restaurant_id = db.create_restaurant(**fields)
        db.add_sender(restaurant_id, args.sender, args.phone_number_id)
    except ValueError as exc:
        fail(str(exc))
    menu.pop(EXPORTED, None)  # the menu of another restaurant as a start
    version = db.save_menu(restaurant_id, menu)
    print(f"restaurant {args.slug} created (id {restaurant_id}), number {db.bare_number(args.sender)}, "
          f"menu version {version}")
    warn_missing_allergens(menu)
    if not args.contact_phone:
        print("warning: no contact_phone. Customers with an allergy or a late change are told to call the "
              f"restaurant, without a number: admin.py set --slug {args.slug} contact_phone=+49...")
    if "card" in args.payment_methods:
        print("note: customers can choose to pay by card at the door. Without a card terminal: "
              f"admin.py set --slug {args.slug} payment_methods=cash")
    print("warning: no delivery area yet, the bot accepts every address and charges no fee: "
          f"admin.py set-delivery --slug {args.slug} 44787=0 44789=1.50")


def cmd_import_menu(args) -> None:
    row = restaurant_or_fail(args.slug)
    menu = load_menu_file(args.menu)
    exported, active = menu.pop(EXPORTED, None), db.get_active_menu(row["id"])
    if (exported or db.menu_edited_in_panel(row["id"])) and exported != export_mark(row, active) and not args.force:
        fail("the menu was changed since this file was made, importing it would undo that. Get the current menu with "
             f"admin.py export-menu --slug {args.slug}, change that file and import it, or use --force")
    version = db.save_menu(row["id"], menu)
    print(f"menu version {version} is now active for {args.slug}")
    warn_missing_allergens(menu)
    if tenants.pdf_is_stale(restaurant_or_fail(args.slug), version, menu):
        print("note: the menu PDF differs from this menu and is not sent. With a new file: "
              f"admin.py pdf-updated --slug {args.slug}")
    if db.get_unavailable(row["id"]):
        print(f"note: some products are still marked as sold out, see: admin.py items --slug {args.slug}")
    ignored = tenants.ignored_settings(row, menu)
    if ignored:
        print(f"warning: {', '.join(ignored)} in the menu file differ from the restaurant's "
              f"settings and are ignored. Change them with: admin.py set --slug {args.slug} ...")


def export_mark(row: dict, active) -> str:
    """Names one version of one restaurant's menu, so that no other file passes for it."""
    return f"{row['slug']}, version {active[0]}" if active else ""


def cmd_export_menu(args) -> None:
    row = restaurant_or_fail(args.slug)
    active = db.get_active_menu(row["id"])
    if active is None:
        fail(f"{args.slug} has no menu")
    # import-menu checks that the owner changed nothing after this export.
    print(json.dumps({EXPORTED: export_mark(row, active), **active[1]}, ensure_ascii=False, indent=2))


def cmd_pdf_updated(args) -> None:
    """The panel stops the PDF when the owner changes the menu; a new file has to be reported here."""
    row = restaurant_or_fail(args.slug)
    active = db.get_active_menu(row["id"])
    version = args.menu_version or (active[0] if active else 0)
    if db.get_menu(row["id"], version) is None:
        fail(f"{args.slug} has no menu version {version}")
    db.set_pdf_version(row["id"], version)
    print(f"the menu PDF of {args.slug} counts as made for menu version {version}")
    if tenants.pdf_is_stale(restaurant_or_fail(args.slug), *active):
        print(f"note: the active menu is version {active[0]} and differs from it, so the PDF is not sent")


def cmd_set(args) -> None:
    row = restaurant_or_fail(args.slug)
    fields = {}
    for pair in args.pairs:
        key, sep, value = pair.partition("=")
        if not sep or key not in SETTABLE:
            fail(f"use key=value with key one of: {', '.join(SETTABLE)}")
        if key == "min_order":
            try:
                value = float(value)
            except ValueError:
                fail("min_order must be a number")
            if value < 0:
                fail("min_order cannot be negative")
        elif key == "commission_rate":
            value = panel_summary.parse_rate(value)
            if value is None:
                fail("commission_rate must be a percentage between 1 and 50")
        elif key == "active":
            value = 1 if value.lower() in ("1", "true", "yes", "on") else 0
        elif value == "":
            if key not in NULLABLE:
                fail(f"{key} cannot be empty")
            value = None
        fields[key] = value
    check_settings(fields)
    check_hours_pair(fields.get("open_time", row["open_time"]), fields.get("close_time", row["close_time"]))
    try:
        db.update_restaurant(row["id"], **fields)
    except ValueError as exc:
        fail(str(exc))
    active = db.get_active_menu(row["id"])
    if fields.get("pdf_url") and active:
        db.set_pdf_version(row["id"], active[0])
        print(f"the PDF counts as made for menu version {active[0]}; if it shows an older one: "
              f"admin.py pdf-updated --slug {args.slug} --menu-version N")
    print(f"{args.slug} updated: {', '.join(fields)}")


def cmd_set_hours(args) -> None:
    """Hours of single weekdays: mon=closed, fri=11:00-02:00, sat=default (= open_time/close_time)."""
    row = restaurant_or_fail(args.slug)
    changes = []
    for pair in args.pairs:
        key, _, value = pair.partition("=")
        if key not in opening_hours.DAY_KEYS or not value:
            fail(f"use day=closed, day=11:00-23:00 or day=default with day one of: "
                 f"{', '.join(opening_hours.DAY_KEYS)}")
        times = (None, None)
        if value not in ("closed", "default"):
            open_time, _, close_time = value.partition("-")
            times = (open_time, close_time)
            try:
                opening_hours.check_times(*times)
            except ValueError as exc:
                fail(f"{key}: {exc}")
        changes.append((opening_hours.DAY_KEYS.index(key), value, times))
    for weekday, value, times in changes:
        if value == "default":
            db.clear_opening_hours(row["id"], weekday)
        else:
            db.set_opening_hours(row["id"], weekday, *times)
    weekly = db.get_opening_hours(row["id"])
    general = f"{row['open_time']}-{row['close_time']}" if row["open_time"] else "all day"
    for weekday, key in enumerate(opening_hours.DAY_KEYS):
        times = weekly.get(weekday)
        print(f"  {key}  " + (f"{general} (default)" if times is None
                              else f"{times[0]}-{times[1]}" if times[0] else "closed"))


def cmd_set_delivery(args) -> None:
    """The delivery area: 44787=1.50 (fee), 44801=2.50:20 (fee and own minimum order), 44795=off."""
    row = restaurant_or_fail(args.slug)
    changes = []
    for pair in args.pairs:
        code, _, value = pair.partition("=")
        try:
            if value == "off":
                delivery.check_zone(code, 0, None)
                changes.append((code, None, None))
                continue
            fee, sep, minimum = value.partition(":")
            zone = (code, float(fee), float(minimum) if sep else None)
            delivery.check_zone(*zone)
        except ValueError as exc:
            fail(f"{pair}: {exc}. Use 44787=1.50, 44787=1.50:20 (with its own minimum order) or 44787=off")
        changes.append(zone)
    left = {**dict.fromkeys(db.get_delivery_zones(row["id"]), 0), **{code: fee for code, fee, _ in changes}}
    if changes and not args.everywhere and all(fee is None for fee in left.values()):
        fail("without any postal code the bot accepts every address and charges no fee. If that is meant: --everywhere")
    for code, fee, minimum in changes:
        if fee is None:
            db.remove_delivery_zone(row["id"], code)
        else:
            db.set_delivery_zone(row["id"], code, fee, minimum)
    zones = db.get_delivery_zones(row["id"])
    for code, zone in zones.items():
        own = zone["min_order"]
        print(f"  {code}  fee {zone['fee']:>5.2f}  minimum order "
              + (f"{float(row['min_order']):.2f} (general)" if own is None else f"{own:.2f}"))
    if not zones:
        print("no delivery area: the bot accepts every address and charges no fee")


def parse_day(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        fail(f"dates must look like 2026-12-31, got {value!r}")


def cmd_close(args) -> None:
    row = restaurant_or_fail(args.slug)
    if (args.minutes is None) == (args.first is None) or (args.last and not args.first):
        fail("use --from DATE [--to DATE], or --minutes N")
    try:
        if args.minutes is not None:
            closure_id = db.add_pause(row["id"], timedelta(minutes=args.minutes))
            print(f"{args.slug} takes no orders for {args.minutes} minutes (closure {closure_id})")
            return
        first = parse_day(args.first)
        last = parse_day(args.last) if args.last else first
        if first < datetime.now(tenants.ZoneInfo(row["timezone"])).date():
            fail("the first closed day is in the past")
        closure_id = db.add_closed_days(row["id"], first, last)
    except (ValueError, OverflowError) as exc:
        fail(str(exc))
    print(f"{args.slug} is closed {first} to {last} (closure {closure_id})")


def cmd_closures(args) -> None:
    row = restaurant_or_fail(args.slug)
    tz = tenants.ZoneInfo(row["timezone"])
    now = datetime.now(timezone.utc)
    shown = 0
    for c in db.list_closures(row["id"]):
        if c["first_day"]:
            # Yesterday's closure can still count: it removed a shift that would run past midnight.
            if date.fromisoformat(c["last_day"]) < now.astimezone(tz).date() - timedelta(days=1):
                continue
            text = f"{c['first_day']} to {c['last_day']}"
        else:
            ends = datetime.fromisoformat(c["ends_at"])
            if ends <= now:
                continue
            text = f"paused until {ends.astimezone(tz):%Y-%m-%d %H:%M}"
        print(f"{c['id']:>4}  {text}")
        shown += 1
    if not shown:
        print("no closures")


def cmd_reopen(args) -> None:
    row = restaurant_or_fail(args.slug)
    if not db.remove_closure(row["id"], args.id):
        fail(f"{args.slug} has no closure {args.id}")
    print(f"closure {args.id} removed")


def cmd_items(args) -> None:
    """The active menu with product ids, prices, allergens and what is sold out."""
    row = restaurant_or_fail(args.slug)
    tz = tenants.ZoneInfo(row["timezone"])
    active = db.get_active_menu(row["id"])
    if active is None:
        fail(f"{args.slug} has no menu")
    unavailable = db.get_unavailable(row["id"])
    for item in active[1]["items"]:
        mark = ""
        if int(item["id"]) in unavailable:
            until = unavailable[int(item["id"])]
            mark = "  sold out" + (f" until {until.astimezone(tz):%Y-%m-%d %H:%M}" if until else "")
        listed = item.get("allergens")
        known = "allergens missing" if listed is None else allergens.names(listed, "en") or "no allergens"
        print(f"{item['id']:>4}  {item['name']:<28} {float(item['price']):>7.2f}  {known}{mark}")


def cmd_sold_out(args) -> None:
    row = restaurant_or_fail(args.slug)
    active = db.get_active_menu(row["id"])
    item = next((i for i in active[1]["items"] if int(i["id"]) == args.item), None) if active else None
    if item is None:
        fail(f"no product {args.item} on the menu (see: admin.py items --slug {args.slug})")
    until = None if args.until_back else tenants.build_schedule(row).end_of_day()
    db.set_unavailable(row["id"], args.item, until)
    end = f"{until.astimezone(tenants.ZoneInfo(row['timezone'])):%Y-%m-%d %H:%M}" if until \
        else f"admin.py available --slug {args.slug} --item {args.item}"
    print(f"{item['name']} is sold out until {end}")


def cmd_available(args) -> None:
    row = restaurant_or_fail(args.slug)
    if not db.set_available(row["id"], args.item):
        fail(f"product {args.item} was not marked as sold out")
    print(f"product {args.item} is sold again")


def cmd_set_token(args) -> None:
    """A restaurant whose number is in its own WhatsApp Business Account sends with its own token."""
    row = restaurant_or_fail(args.slug)
    if args.clear:
        db.update_restaurant(row["id"], meta_access_token=None)
        print(f"{args.slug} now uses the platform token (META_ACCESS_TOKEN)")
        return
    token = getpass.getpass("Meta access token for this restaurant's number: ").strip()
    if not token:
        fail("empty token")
    db.update_restaurant(row["id"], meta_access_token=token)
    print(f"{args.slug} now sends with its own Meta token")


def cmd_add_sender(args) -> None:
    row = restaurant_or_fail(args.slug)
    try:
        db.add_sender(row["id"], args.sender, args.phone_number_id)
    except ValueError as exc:
        fail(str(exc))
    print(f"{db.bare_number(args.sender)} -> {args.slug}")


def cmd_remove_sender(args) -> None:
    if not db.deactivate_sender(args.sender):
        fail("number not found")
    print(f"{db.bare_number(args.sender)} deactivated")


def cmd_list(_args) -> None:
    rows = db.list_restaurants()
    if not rows:
        print("no restaurants yet")
    for r in rows:
        state = "active" if r["active"] else "inactive"
        print(f"{r['id']:>3}  {r['slug']:<24} {r['name']:<28} {state:<8} "
              f"menu v{r['menu_version'] or '-'}  numbers: {r['senders'] or '-'}")


def month_range(month: str):
    try:
        start = datetime.strptime(month, "%Y-%m").replace(tzinfo=timezone.utc)
    except ValueError:
        fail("--month must look like 2026-12")
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 \
        else start.replace(month=start.month + 1)
    return start, end


def cmd_usage(args) -> None:
    row = restaurant_or_fail(args.slug)
    month = args.month or datetime.now(timezone.utc).strftime("%Y-%m")
    start, end = month_range(month)
    rows = db.usage_summary(row["id"], start, end)
    print(f"usage for {args.slug}, {month} (UTC). Meta's billing (WhatsApp Manager) is authoritative "
          "for message fees.")
    if not rows:
        print("  nothing recorded")
    for r in rows:
        tokens = (f"  tokens in/out {r['tokens_in']}/{r['tokens_out']}"
                  f"  cache read/write {r['cache_read']}/{r['cache_write']}") \
            if r["kind"] == "claude" else ""
        print(f"  {r['kind']:<9} {r['detail']:<20} {r['quantity']:>6}{tokens}")


def cmd_import_legacy(args) -> None:
    row = restaurant_or_fail(args.slug)
    try:
        count = db.import_legacy_orders(row["id"])
    except ValueError as exc:
        fail(str(exc))
    print(f"{count} old orders copied into {args.slug}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("add-restaurant", help="create a restaurant with its number and menu")
    p.add_argument("--slug", required=True)
    p.add_argument("--name", help="default: 'restaurant' in the menu file")
    p.add_argument("--sender", required=True, help="the restaurant's WhatsApp number, +49...")
    p.add_argument("--phone-number-id", required=True,
                   help="Meta Cloud API phone number ID of that number (WhatsApp Manager / API Setup)")
    p.add_argument("--owner-phone", required=True, help="owner's WhatsApp number, +49...")
    p.add_argument("--owner-lang", default="de", choices=("de", "tr", "en"))
    p.add_argument("--menu", required=True, help="menu JSON file (same shape as menu.json)")
    p.add_argument("--timezone", help="default: 'timezone' in the menu file, else Europe/Berlin")
    p.add_argument("--pdf-url", help="public https link to the menu PDF")
    p.add_argument("--contact-phone", help="number customers are told to call, +49...")
    p.add_argument("--payment-methods", default="cash,card", choices=("cash,card", "cash", "card"),
                   help="what customers can choose from at the door (default: %(default)s)")
    p.add_argument("--pickup-address", help="where customers can collect orders (default: no pickup)")
    p.set_defaults(func=cmd_add_restaurant)

    p = sub.add_parser("import-menu", help="activate a new menu version")
    p.add_argument("--slug", required=True)
    p.add_argument("--menu", required=True)
    p.add_argument("--force", action="store_true", help="also if the owner changed the menu in the panel")
    p.set_defaults(func=cmd_import_menu)

    p = sub.add_parser("export-menu", help="print the active menu, with the owner's changes")
    p.add_argument("--slug", required=True)
    p.set_defaults(func=cmd_export_menu)

    p = sub.add_parser("pdf-updated", help="the menu PDF is up to date again: send it")
    p.add_argument("--slug", required=True)
    p.add_argument("--menu-version", type=int, help="the version it was made for, if not the active one")
    p.set_defaults(func=cmd_pdf_updated)

    p = sub.add_parser("set", help="change settings: key=value ...")
    p.add_argument("--slug", required=True)
    p.add_argument("pairs", nargs="+", metavar="key=value")
    p.set_defaults(func=cmd_set)

    p = sub.add_parser("set-hours", help="hours per weekday: mon=closed fri=11:00-02:00 sat=default")
    p.add_argument("--slug", required=True)
    p.add_argument("pairs", nargs="+", metavar="day=hours")
    p.set_defaults(func=cmd_set_hours)

    p = sub.add_parser("set-delivery", help="delivery area: 44787=1.50 44801=2.50:20 44795=off; no pairs = show it")
    p.add_argument("--slug", required=True)
    p.add_argument("pairs", nargs="*", metavar="postal-code=fee[:minimum]")
    p.add_argument("--everywhere", action="store_true", help="allow removing the last postal code: no area, no fee")
    p.set_defaults(func=cmd_set_delivery)

    p = sub.add_parser("close", help="closed days, or a pause from now on")
    p.add_argument("--slug", required=True)
    p.add_argument("--from", dest="first", metavar="YYYY-MM-DD", help="first closed day")
    p.add_argument("--to", dest="last", metavar="YYYY-MM-DD", help="last closed day (default: the first)")
    p.add_argument("--minutes", type=int, help="no orders for this many minutes from now (up to 1440)")
    p.set_defaults(func=cmd_close)

    p = sub.add_parser("closures", help="list current and planned closures")
    p.add_argument("--slug", required=True)
    p.set_defaults(func=cmd_closures)

    p = sub.add_parser("reopen", help="remove a closure")
    p.add_argument("--slug", required=True)
    p.add_argument("--id", type=int, required=True)
    p.set_defaults(func=cmd_reopen)

    p = sub.add_parser("items", help="products of the active menu with ids, and what is sold out")
    p.add_argument("--slug", required=True)
    p.set_defaults(func=cmd_items)

    p = sub.add_parser("sold-out", help="stop selling a product, for today or until it is back")
    p.add_argument("--slug", required=True)
    p.add_argument("--item", type=int, required=True, help="product id")
    p.add_argument("--until-back", action="store_true", help="until 'available', not only today")
    p.set_defaults(func=cmd_sold_out)

    p = sub.add_parser("available", help="sell a sold-out product again")
    p.add_argument("--slug", required=True)
    p.add_argument("--item", type=int, required=True)
    p.set_defaults(func=cmd_available)

    p = sub.add_parser("set-token", help="own Meta token (number in the restaurant's own WABA)")
    p.add_argument("--slug", required=True)
    p.add_argument("--clear", action="store_true", help="go back to the platform token")
    p.set_defaults(func=cmd_set_token)

    p = sub.add_parser("add-sender", help="route another WhatsApp number to a restaurant")
    p.add_argument("--slug", required=True)
    p.add_argument("--sender", required=True)
    p.add_argument("--phone-number-id", required=True, help="Meta Cloud API phone number ID")
    p.set_defaults(func=cmd_add_sender)

    p = sub.add_parser("remove-sender", help="stop routing a WhatsApp number")
    p.add_argument("--sender", required=True)
    p.set_defaults(func=cmd_remove_sender)

    p = sub.add_parser("list", help="list restaurants")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("usage", help="Claude calls and outbound messages per month")
    p.add_argument("--slug", required=True)
    p.add_argument("--month", help="YYYY-MM, default: this month")
    p.set_defaults(func=cmd_usage)

    p = sub.add_parser("import-legacy-orders", help="copy orders of the single-restaurant version")
    p.add_argument("--slug", required=True)
    p.set_defaults(func=cmd_import_legacy)
    return parser


def main(argv=None) -> None:
    args = build_parser().parse_args(argv)
    db.init_db()
    args.func(args)


if __name__ == "__main__":
    main()
