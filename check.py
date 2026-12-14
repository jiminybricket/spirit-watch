#!/usr/bin/env python3
"""
Spirit of Tasmania availability watcher.

Asks the same availability API the booking website uses, looks for any
Geelong -> Devonport sailing in your date window that is no longer sold out
(for your passengers + vehicle), and pushes an alert to every phone
subscribed to your ntfy topic.

Standard library only - no installs needed.

Environment variables:
  NTFY_TOPIC          (required) your private ntfy topic name
  TEST_NOTIFY=1       send a test alert with the current status, then exit
  RUN_FOR_SECONDS     keep checking for this long in one run (default 540)
  CHECK_EVERY_SECONDS gap between checks inside one run   (default 120)
  STATE_FILE          where to remember what was already alerted (default state.json)
  FIXTURE             path to a saved API response (offline testing only)
  DRY_RUN=1           print alerts instead of sending them
"""
import json
import os
import sys
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

API_URL = "https://book.spiritoftasmania.com.au/api/ibp/prices"
API_VERSION_HEADER = "20250910"  # sent by the booking site as JsBreakingChangeVersion
MY_BOOKING_URL = "https://www.spiritoftasmania.com.au/my-booking"
MELB = ZoneInfo("Australia/Melbourne")
HERE = os.path.dirname(os.path.abspath(__file__))

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
STATE_FILE = os.environ.get("STATE_FILE", os.path.join(HERE, "state.json"))
DRY_RUN = os.environ.get("DRY_RUN") == "1"


# ---------------------------------------------------------------- helpers
def now_melb():
    return datetime.now(MELB)


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)


def log(msg):
    print(f"[{now_melb():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------- API
def build_query(cfg, query_date):
    return {
        "fromPort": cfg["from_port"],
        "date": query_date,
        "adultCount": cfg["adults"],
        "childCount": 0,
        "pensionerCount": 0,
        "infantCount": 0,
        "petCount": 0,
        "pushbikeWithRebateCount": 0,
        "pushbikeNoRebateCount": 0,
        "vehiclesQuery": [
            {
                "type": "Vehicle",
                "vehicle": cfg["vehicle"],
                "motorbike": {"type": None},
                "motorhome": {
                    "towedVehicle": {"type": None, "isFifthWheeler": False},
                    "isMotorisedUnitGreaterThanCampervanThreshold": None,
                },
                "nonBookableVehicle": {"name": ""},
                "skipRego": None,
            }
        ],
        "dateViewMode": "Month",
        "bookingId": str(uuid.uuid4()),
        "isReturnQuery": False,
        "isReturnSailing": False,
        "offerCode": "",
    }


def fetch_month(cfg, query_date):
    fixture = os.environ.get("FIXTURE")
    if fixture:
        return load_json(fixture, {})
    body = json.dumps(build_query(cfg, query_date)).encode()
    req = urllib.request.Request(
        API_URL,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "JsBreakingChangeVersion": API_VERSION_HEADER,
            "Origin": "https://book.spiritoftasmania.com.au",
            "Referer": "https://book.spiritoftasmania.com.au/book/search",
            "User-Agent": "Mozilla/5.0 (personal availability watcher; 1 request every few minutes)",
        },
    )
    with urllib.request.urlopen(req, timeout=45) as r:
        return json.loads(r.read().decode())


def query_dates(cfg):
    """One month-view request covers ~5 weeks; ask once per month in the window."""
    start = date.fromisoformat(cfg["earliest_date"])
    end = date.fromisoformat(cfg["latest_date"])
    dates, d = [start.isoformat()], start
    while (d.year, d.month) != (end.year, end.month):
        d = (d.replace(day=1) + timedelta(days=32)).replace(day=1)
        dates.append(d.isoformat())
    return dates


def get_sailings(cfg):
    seen = {}
    for qd in query_dates(cfg):
        data = fetch_month(cfg, qd)
        if "results" not in data:
            raise RuntimeError(f"Unexpected API response (no 'results'): {str(data)[:300]}")
        for day in data["results"]:
            for kind, key in (("Day", "daySailings"), ("Night", "nightSailings")):
                for s in day.get(key) or []:
                    s["_kind"] = kind
                    seen[s["departureCode"]] = s
    return list(seen.values())


def min_price(s):
    prices = []
    for p in (s.get("products") or {}).values():
        adv = p.get("totalMinimumPriceAdvice") or {}
        if adv.get("totalMinimumPrice"):
            prices.append(adv["totalMinimumPrice"])
    return min(prices) if prices else None


def relevant(cfg, sailings):
    start, end = cfg["earliest_date"], cfg["latest_date"]
    cutoff = now_melb() + timedelta(hours=cfg.get("min_hours_before_departure", 3))
    out = []
    for s in sailings:
        dep = datetime.fromisoformat(s["departureDateTime"]).replace(tzinfo=MELB)
        if s.get("fromPort") != cfg["from_port"]:
            continue
        if not (start <= dep.date().isoformat() <= end):
            continue
        if dep < cutoff:
            continue
        s["_dep"] = dep
        out.append(s)
    return sorted(out, key=lambda s: s["_dep"])


def deep_link(cfg, dep_date):
    v = cfg["vehicle"]
    params = {
        "origin": cfg["origin_name"],
        "adults": cfg["adults"],
        "departuredate": dep_date,
        "triptype": "OneWay",
        "withvehicle": "true",
        "accessibilityRequirements": "None",
        "v1.make": v["make"],
        "v1.model": v["model"],
        "v1.body": v["bodyShape"],
        "v1.year": v["year"],
        "v1.thingonroof": str(v["isCarryingSomethingOnRoof"]).lower(),
        "v1.heightinm": v["heightInMetres"],
        "v1.height": v["heightCategory"],
        "v1.length": v["lengthCategory"],
        "v1.ishybridelectric": str(v["isElectricOrHybrid"]).lower(),
        "v1.vehicletype": "Vehicle",
        "vout": "v1",
    }
    return "https://book.spiritoftasmania.com.au/book/outbound-date?" + urllib.parse.urlencode(params)


# ---------------------------------------------------------------- notify
def notify(title, message, priority=4, tags="ship", click=None, actions=None):
    if DRY_RUN or not NTFY_TOPIC:
        log(f"(not sent{' - NTFY_TOPIC missing' if not NTFY_TOPIC else ''}) {title} | {message}")
        return
    headers = {"Title": title, "Priority": str(priority), "Tags": tags}
    if click:
        headers["Click"] = click
    if actions:
        headers["Actions"] = actions
    req = urllib.request.Request(
        f"{NTFY_SERVER}/{urllib.parse.quote(NTFY_TOPIC)}",
        data=message.encode("utf-8"),
        method="POST",
        headers=headers,
    )
    for attempt in range(3):
        try:
            urllib.request.urlopen(req, timeout=20).read()
            log(f"Sent alert: {title}")
            return
        except Exception as e:  # keep going even if ntfy hiccups
            log(f"ntfy send failed (attempt {attempt + 1}): {e}")
            time.sleep(3)


def describe(s):
    dep = s["_dep"]
    price = min_price(s)
    p = f" - from ${price:,.0f}" if price else ""
    return f"{dep:%a %d %b} {s['_kind'].lower()} sailing {dep:%-I:%M %p}{p}"


# ---------------------------------------------------------------- main loop
def check_once(cfg, state):
    sailings = relevant(cfg, get_sailings(cfg))
    available = [s for s in sailings if not s.get("isSoldOut")]
    status = ", ".join(
        f"{s['_dep']:%d/%m}:{'OPEN' if not s.get('isSoldOut') else 'full(' + str(s.get('soldOutReason')) + ')'}"
        for s in sailings
    )
    log(f"Checked {len(sailings)} sailings -> {status or 'none in window'}")

    alerted = state.setdefault("alerted", {})
    now_ts = time.time()
    remind = cfg.get("remind_every_minutes", 60) * 60
    open_codes = set()

    for s in available:
        code = s["departureCode"]
        open_codes.add(code)
        last = alerted.get(code)
        if last and now_ts - last < remind:
            continue
        is_pref = s["_dep"].date().isoformat() == cfg["preferred_date"]
        if is_pref:
            title = f"{s['_dep']:%-d %b}".upper() + " IS OPEN! Spirit of Tasmania"
        else:
            title = f"Earlier Spirit sailing open: {s['_dep']:%a %-d %b}"
        msg = (
            f"{describe(s)} now has space for {cfg['adults']} adults + vehicle.\n"
            f"Move your booking fast in My Booking - cancellations get snapped up."
            + ("\n(Reminder - still open)" if last else "")
        )
        link = deep_link(cfg, s["_dep"].date().isoformat())
        notify(
            title,
            msg,
            priority=5 if is_pref else 4,
            tags="rotating_light,ship" if is_pref else "ship",
            click=MY_BOOKING_URL,
            actions=f"view, Change my booking, {MY_BOOKING_URL}; view, See sailing, {link}",
        )
        alerted[code] = now_ts

    # forget sailings that closed again, so a re-opening alerts immediately
    for code in list(alerted):
        if code not in open_codes:
            del alerted[code]

    # once-a-day "still watching" heartbeat at ~8am Melbourne time
    n = now_melb()
    if n.hour == 8 and state.get("last_heartbeat") != n.date().isoformat():
        state["last_heartbeat"] = n.date().isoformat()
        summary = "\n".join(
            f"{s['_dep']:%a %d %b}: {'OPEN' if not s.get('isSoldOut') else 'full'}" for s in sailings
        )
        notify("Spirit watcher: still on the lookout", summary or "No sailings left in the window.",
               priority=2, tags="eyes")
    return sailings


def main():
    cfg = load_json(os.path.join(HERE, "config.json"), None)
    if not cfg:
        sys.exit("config.json missing or invalid")
    state = load_json(STATE_FILE, {})

    if now_melb().date().isoformat() > cfg["latest_date"]:
        log("Date window has passed - nothing to do. You can disable the workflow now.")
        save_state(state)
        return

    if os.environ.get("TEST_NOTIFY") == "1":
        try:
            sailings = check_once(cfg, {})
            lines = [f"{s['_dep']:%a %d %b}: {'OPEN' if not s.get('isSoldOut') else 'full'}" for s in sailings]
            notify("Spirit watcher is set up", "Test alert - you'll get one like this when space opens.\n\n"
                   "Current status:\n" + "\n".join(lines), priority=3, tags="white_check_mark",
                   click=MY_BOOKING_URL)
        except Exception as e:
            notify("Spirit watcher test - API problem", f"Notifications work, but the check failed: {e}", priority=3)
            raise
        save_state(state)
        return

    run_for = int(os.environ.get("RUN_FOR_SECONDS", "540"))
    every = int(os.environ.get("CHECK_EVERY_SECONDS", "120"))
    deadline = time.time() + run_for

    while True:
        try:
            check_once(cfg, state)
            state["consecutive_errors"] = 0
        except Exception as e:
            state["consecutive_errors"] = state.get("consecutive_errors", 0) + 1
            log(f"Check failed ({state['consecutive_errors']} in a row): {e}")
            if state["consecutive_errors"] >= 5 and time.time() - state.get("last_error_alert", 0) > 6 * 3600:
                state["last_error_alert"] = time.time()
                notify("Spirit watcher is having trouble",
                       f"The last {state['consecutive_errors']} checks failed: {str(e)[:200]}\n"
                       "Check the site manually until this clears.", priority=3, tags="warning")
        save_state(state)
        if time.time() + every > deadline:
            break
        time.sleep(every)


if __name__ == "__main__":
    main()
