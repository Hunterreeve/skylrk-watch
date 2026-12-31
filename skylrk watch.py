#!/usr/bin/env python3
"""
SKYLRK stock watcher (works for any Shopify store).

Checks https://skylrk.com/products.json and sends a push notification when:
  - a new product or variant appears (new drop)
  - a sold-out variant comes back in stock (restock)
  - a price changes
Optionally also when something sells out (set NOTIFY_SOLD_OUT=1).

Before a new-drop or restock alert goes out, the watcher waits a few seconds
and checks the item's own product page to make sure it is really there.

Items matching a line in picks.txt get their own URGENT alert with red lights.

Point it at another Shopify store with STORE / STORE_NAME / STATE_FILE.
If that store is behind Shopify's "Enter store using password" page, the
watcher just remembers it is locked and sends an alert the moment it opens.

Notifications go to ntfy.sh (free phone push app) and/or a Discord webhook.
Uses only the Python standard library — nothing to install.

Usage:
  python skylrk_watch.py            # check once (good for cron / GitHub Actions)
  python skylrk_watch.py --loop     # check every 15 minutes forever
  python skylrk_watch.py --test     # send a test notification

Environment variables:
  NTFY_TOPIC        your private ntfy topic name (e.g. skylrk-hunter-8f3k2)
  DISCORD_WEBHOOK   optional Discord webhook URL
  NOTIFY_SOLD_OUT   set to 1 to also get sold-out alerts
  STATE_FILE        where to remember the last check (default: state.json)
  PICKS_FILE        list of must-have items (default: picks.txt)
  STORE             store address (default: https://skylrk.com)
  STORE_NAME        name used in notifications (default: SKYLRK)
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

STORE = (os.environ.get("STORE", "").strip() or "https://skylrk.com").rstrip("/")
STORE_NAME = os.environ.get("STORE_NAME", "").strip() or "SKYLRK"
INTERVAL_SECONDS = 15 * 60
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
PICKS_FILE = os.environ.get("PICKS_FILE", "picks.txt")
PICKS_STORE = "https://skylrk.com"  # picks only apply to this store
RED_LIGHTS = "\U0001F6A8" * 3
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "").strip()
NOTIFY_SOLD_OUT = os.environ.get("NOTIFY_SOLD_OUT", "0") == "1"
HEADERS = {"User-Agent": "Mozilla/5.0 (skylrk-stock-watcher; personal use)"}


LOCKED_STATE = {"_locked": True}


class StoreLocked(Exception):
    """The store is behind Shopify's password page."""


class StoreUnreachable(Exception):
    """The store refused or didn't answer, even after retries."""


RETRY_WAITS = (5, 15)  # seconds to wait before the 2nd and 3rd attempts
VERIFY_WAIT = 20       # seconds to wait before double-checking an item
VERIFY_BUDGET = 40     # max seconds to spend on double-checks in one run
FAILS_ALERT_AT = 6     # consecutive skipped checks (~30 min) before alerting


def open_with_retries(req):
    """Open a request, retrying blips like 403/429/5xx and timeouts."""
    for attempt in range(len(RETRY_WAITS) + 1):
        try:
            return urllib.request.urlopen(req, timeout=20)
        except urllib.error.HTTPError as e:
            # A password-protected Shopify store answers 401 Unauthorized.
            if e.code == 401:
                raise StoreLocked() from None
            if e.code not in (403, 429) and e.code < 500:
                raise
            reason = f"HTTP {e.code}"
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            reason = str(getattr(e, "reason", e))
        if attempt < len(RETRY_WAITS):
            print(f"{STORE_NAME}: {reason}, retrying in {RETRY_WAITS[attempt]}s")
            time.sleep(RETRY_WAITS[attempt])
    raise StoreUnreachable(reason)


def http_get_json(url):
    req = urllib.request.Request(url, headers=HEADERS)
    resp = open_with_retries(req)
    with resp:
        # Some locked stores redirect to /password with a normal 200 instead.
        final_path = urllib.parse.urlparse(resp.geturl()).path.rstrip("/")
        if final_path.endswith("/password"):
            raise StoreLocked()
        return json.loads(resp.read().decode("utf-8"))


def fetch_inventory():
    """Return {variant_id: {...}} for every variant in the store.

    Raises StoreLocked if the store is behind the password page.
    """
    inventory = {}
    page = 1
    while True:
        data = http_get_json(f"{STORE}/products.json?limit=250&page={page}")
        products = data.get("products", [])
        if not products:
            break
        for p in products:
            for v in p.get("variants", []):
                vt = v.get("title") or ""
                name = p["title"] if vt in ("", "Default Title") else f"{p['title']} – {vt}"
                inventory[str(v["id"])] = {
                    "name": name,
                    "available": bool(v.get("available")),
                    "price": v.get("price"),
                    "url": f"{STORE}/products/{p['handle']}?variant={v['id']}",
                }
        page += 1
        if page > 20:  # safety stop
            break
    return inventory


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def save_state(inventory):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(inventory, f, indent=1, sort_keys=True)


def diff(old, new):
    """Return a list of (kind, item, detail) changes."""
    changes = []
    for vid, item in new.items():
        prev = old.get(vid)
        if prev is None:
            changes.append(("NEW", item, "in stock" if item["available"] else "listed (sold out)"))
            continue
        if item["available"] and not prev["available"]:
            changes.append(("RESTOCK", item, f"${item['price']}"))
        elif NOTIFY_SOLD_OUT and prev["available"] and not item["available"]:
            changes.append(("SOLD OUT", item, ""))
        if item["price"] != prev.get("price"):
            changes.append(("PRICE", item, f"${prev.get('price')} → ${item['price']}"))
    return changes


def fetch_live_variants(item):
    """Ask the item's own product page what is in stock right now.

    Returns {variant_id: available}, {} if the page is gone, or None if the
    store didn't give a usable answer.
    """
    page = item["url"].split("?")[0]
    req = urllib.request.Request(f"{page}.js?t={int(time.time())}",
                                 headers={**HEADERS, "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return {str(v["id"]): bool(v["available"]) for v in data["variants"]}
    except urllib.error.HTTPError as e:
        return {} if e.code in (404, 410) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def double_check(changes, new):
    """Drop NEW/RESTOCK changes that the live product page doesn't back up.

    Rejected items are also corrected in `new`, so they are looked at again on
    the next check. If the store won't answer, the alert is kept but labelled.
    """
    if not any(kind in ("NEW", "RESTOCK") for kind, _, _ in changes):
        return changes
    time.sleep(VERIFY_WAIT)
    deadline = time.monotonic() + VERIFY_BUDGET
    ids = {id(item): vid for vid, item in new.items()}
    pages = {}
    kept, gone = [], set()
    for kind, item, detail in changes:
        if kind not in ("NEW", "RESTOCK"):
            kept.append((kind, item, detail))
            continue
        vid = ids[id(item)]
        page = item["url"].split("?")[0]
        if page not in pages:
            pages[page] = fetch_live_variants(item) if time.monotonic() < deadline else None
        live = pages[page]
        if live is None:
            kept.append((kind, item, f"{detail} (couldn't double-check)"))
        elif kind == "NEW" and vid not in live:
            print(f"Double-check: {item['name']} isn't on the site, no alert")
            gone.add(vid)
        elif item["available"] and not live.get(vid):
            item["available"] = False
            if kind == "NEW":
                kept.append((kind, item, "listed (sold out)"))
            else:
                print(f"Double-check: {item['name']} isn't really in stock, no alert")
        else:
            kept.append((kind, item, detail))
    for vid in gone:
        del new[vid]
    return kept


def words(text):
    """Split a name into comparable words: no case, punctuation or plurals."""
    text = re.sub(r"\bt[\s-]?shirt", "tshirt", text.lower()).replace("gray", "grey")
    return {w[:-1] if len(w) > 3 and w.endswith("s") else w
            for w in re.findall(r"[a-z0-9]+", text)}


def load_picks():
    if STORE != PICKS_STORE:
        return []
    try:
        with open(PICKS_FILE, encoding="utf-8") as f:
            lines = [line.strip() for line in f]
    except OSError as e:  # a missing list must never stop normal alerts
        print("Couldn't read picks:", e)
        return []
    return [w for w in (words(l) for l in lines if not l.startswith("#")) if w]


def is_pick(item, picks):
    name = words(item["name"])
    return any(pick <= name for pick in picks)


def notify(title, message, click_url=None, urgent=False):
    sent = False
    if NTFY_TOPIC:
        req = urllib.request.Request(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=message.encode("utf-8"),
            headers={
                "Title": title.encode("ascii", "ignore").decode(),
                # ntfy shows each rotating_light tag as a red light before the title.
                "Tags": ",".join(["rotating_light"] * 3) if urgent else "shopping_cart",
                "Priority": "high",
                **({"Click": click_url} if click_url else {}),
            },
            method="POST",
        )
        urllib.request.urlopen(req, timeout=30).close()
        sent = True
    if DISCORD_WEBHOOK:
        if urgent:
            title = f"{RED_LIGHTS} {title}"
        body = json.dumps({"content": f"**{title}**\n{message}"}).encode("utf-8")
        req = urllib.request.Request(
            DISCORD_WEBHOOK, data=body,
            headers={"Content-Type": "application/json", **HEADERS}, method="POST",
        )
        urllib.request.urlopen(req, timeout=30).close()
        sent = True
    if not sent:
        print(f"[no notifier configured] {title}: {message}")


def send_changes(changes, urgent=False):
    """Send one alert covering these changes."""
    lines = [f"{kind}: {item['name']} {detail}".strip() for kind, item, detail in changes]
    print("\n".join(lines))
    kinds = sorted({k for k, _, _ in changes})
    title = f"{STORE_NAME} update: {', '.join(kinds)}"
    if urgent:
        title = f"URGENT: {STORE_NAME} pick {', '.join(kinds)}"
    message = "\n".join(lines[:15]) + (f"\n…and {len(lines) - 15} more" if len(lines) > 15 else "")
    # Open the item itself, not the homepage: new drops often aren't linked there.
    # Prefer something that is in stock over a sold-out size or color.
    alerts = [i for k, i, _ in changes if k in ("NEW", "RESTOCK") and i["available"]]
    click = (alerts or [changes[0][1]])[0]["url"]
    notify(title, message, click, urgent)


def check_once():
    old = load_state()
    try:
        new = fetch_inventory()
    except StoreLocked:
        if old is not None and old != LOCKED_STATE:
            notify(f"{STORE_NAME} locked", "The store went back behind its password page.", STORE)
        save_state(LOCKED_STATE)
        print(time.strftime("%Y-%m-%d %H:%M"), f"{STORE_NAME} is locked (password page)")
        return

    if old == LOCKED_STATE:
        save_state(new)
        in_stock = [i for i in new.values() if i["available"]]
        lines = [f"{i['name']} ${i['price']}" for i in in_stock]
        message = f"The password page is down. {len(new)} variants listed, {len(in_stock)} in stock."
        if lines:
            message += "\n" + "\n".join(lines[:12])
            if len(lines) > 12:
                message += f"\n…and {len(lines) - 12} more"
        print(message)
        picks = load_picks()
        hits = [("IN STOCK", i, f"${i['price']}") for i in in_stock if is_pick(i, picks)]
        if hits:
            send_changes(hits, urgent=True)
        notify(f"{STORE_NAME} is OPEN", message, STORE)
        return

    if old is None:
        save_state(new)
        in_stock = sum(1 for i in new.values() if i["available"])
        print(f"Baseline saved: {len(new)} variants, {in_stock} in stock. Alerts start next check.")
        return

    changes = double_check(diff(old, new), new)
    save_state(new)
    if not changes:
        print(time.strftime("%Y-%m-%d %H:%M"), "no changes")
        return

    picks = load_picks()
    urgent, normal = [], []
    for change in changes:
        hit = change[0] in ("NEW", "RESTOCK") and is_pick(change[1], picks)
        (urgent if hit else normal).append(change)
    if urgent:
        send_changes(urgent, urgent=True)
    if normal:
        send_changes(normal)


def main():
    if "--test" in sys.argv:
        notify(f"{STORE_NAME} watcher test", "Notifications are working.", STORE)
        print("Test notification sent.")
        return
    if "--loop" in sys.argv:
        while True:
            try:
                check_once()
            except (urllib.error.URLError, TimeoutError, ValueError, StoreUnreachable) as e:
                print("Check failed, will retry:", e)
            time.sleep(INTERVAL_SECONDS)
    else:
        check_with_skip()


def check_with_skip():
    """One check. If the store keeps refusing, skip quietly instead of failing,
    and only alert once it has been unreachable for about 30 minutes."""
    fails_file = STATE_FILE + ".fails"
    try:
        check_once()
    except StoreUnreachable as e:
        try:
            with open(fails_file, encoding="utf-8") as f:
                fails = int(f.read().strip() or 0) + 1
        except (FileNotFoundError, ValueError):
            fails = 1
        with open(fails_file, "w", encoding="utf-8") as f:
            f.write(str(fails))
        print(f"{STORE_NAME} unreachable ({e}); skipped this check ({fails} in a row)")
        if fails == FAILS_ALERT_AT:
            try:
                notify(f"{STORE_NAME} watcher can't reach the store",
                       f"The last {fails} checks were refused ({e}). "
                       "It keeps trying and will alert as normal once it gets through.",
                       STORE)
            except Exception as ne:  # never fail the run over the warning itself
                print("Couldn't send warning:", ne)
        return
    if os.path.exists(fails_file):
        os.remove(fails_file)


if __name__ == "__main__":
    main()
