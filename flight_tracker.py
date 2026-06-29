"""
Free Google Flights price tracker.

Scrapes Google Flights with Playwright (no paid APIs), filters round-trip
results by your stop/time conditions, finds the cheapest flight that meets
every condition, and emails you if it is at or below your target price.

Round trips on Google Flights are a two-step flow:
  1. The first page shows OUTBOUND options (each with the cheapest possible
     total round-trip price for that outbound).
  2. You pick an outbound, then a RETURN page shows return options, each with
     the real total price for that specific combination.

So this script:
  - reads the outbound page and keeps outbound flights matching your OUTGOING
    conditions (stops + departure/arrival time windows),
  - clicks into the cheapest matching outbounds (up to MAX_OUTBOUNDS_TO_TRY),
  - on each return page keeps return flights matching your INCOMING conditions,
  - tracks the cheapest valid (outbound + return) combination overall.

Configure everything in the CONFIG block below. Email credentials come from a
.env file (never hard-code them) -- see .env.example.
"""

import os
import re
import sys
import smtplib
import urllib.parse
from email.message import EmailMessage

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# ============================================================================
#  CONFIG  --  edit this section, then run:  python flight_tracker.py
# ============================================================================

# --- Route -----------------------------------------------------------------
ORIGIN = "JFK"            # IATA airport code you fly FROM
DESTINATION = "LHR"       # IATA airport code you fly TO

# --- Dates (YYYY-MM-DD) ----------------------------------------------------
DEPART_DATE = "2026-07-15"   # outbound date
RETURN_DATE = "2026-07-22"   # return date

# --- Stops -----------------------------------------------------------------
# 0 = nonstop only, 1 = up to 1 stop, 2 = up to 2 stops, etc.
MAX_STOPS = 1

# --- Outgoing (outbound flight) time windows -------------------------------
# 24-hour "HH:MM" strings, or None to not restrict that bound.
OUTBOUND_EARLIEST_DEPARTURE = "08:00"   # don't leave before this
OUTBOUND_LATEST_DEPARTURE = "20:00"     # don't leave after this
OUTBOUND_EARLIEST_ARRIVAL = None        # don't arrive before this
OUTBOUND_LATEST_ARRIVAL = None          # don't arrive after this

# --- Incoming (return flight) time windows ---------------------------------
RETURN_EARLIEST_DEPARTURE = "10:00"
RETURN_LATEST_DEPARTURE = "22:00"
RETURN_EARLIEST_ARRIVAL = None
RETURN_LATEST_ARRIVAL = None

# --- Price -----------------------------------------------------------------
TARGET_PRICE = 650        # email me only if total price <= this (in CURRENCY)
CURRENCY = "USD"          # currency code Google should price in

# --- Behavior --------------------------------------------------------------
HEADLESS = False          # False = visible browser (recommended; fewer blocks)
MAX_OUTBOUNDS_TO_TRY = 4  # how many cheapest matching outbounds to open
PAGE_TIMEOUT_MS = 45000   # how long to wait for results to render

# ============================================================================
#  END CONFIG  --  you normally don't need to edit below here
# ============================================================================


def hhmm_to_minutes(value):
    """'08:30' -> 510 minutes after midnight. None stays None."""
    if value is None:
        return None
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def parse_clock_to_minutes(text):
    """
    Parse a Google Flights time like '8:00 AM', '1:35 PM', '11:05 PM+1'
    into minutes after midnight. The '+1' (arrives next day) is ignored for
    window comparison. Returns None if it can't be parsed.
    """
    match = re.search(r"(\d{1,2}):(\d{2})\s*([AP]M)", text, re.IGNORECASE)
    if not match:
        return None
    hour = int(match.group(1)) % 12
    minute = int(match.group(2))
    if match.group(3).upper() == "PM":
        hour += 12
    return hour * 60 + minute


def within_window(value_min, earliest_min, latest_min):
    """True if value_min is inside [earliest, latest]; None bounds are open."""
    if value_min is None:
        return False
    if earliest_min is not None and value_min < earliest_min:
        return False
    if latest_min is not None and value_min > latest_min:
        return False
    return True


def build_search_url():
    """Build a Google Flights natural-language search URL for the round trip."""
    query = (
        f"Flights from {ORIGIN} to {DESTINATION} "
        f"on {DEPART_DATE} returning {RETURN_DATE}"
    )
    params = urllib.parse.urlencode(
        {"q": query, "curr": CURRENCY, "hl": "en", "gl": "US"}
    )
    return f"https://www.google.com/travel/flights?{params}"


def dismiss_consent(page):
    """Click Google's cookie consent button if it shows up."""
    for label in ("Accept all", "Reject all", "I agree", "Accept"):
        try:
            button = page.get_by_role("button", name=label)
            if button.count() > 0:
                button.first.click(timeout=3000)
                page.wait_for_timeout(1500)
                return
        except PlaywrightTimeoutError:
            pass
        except Exception:
            pass


def looks_like_flight(text):
    """A flight row has a price, at least two clock times, and stop info."""
    has_price = re.search(r"[$€£]\s?[\d,]+", text) is not None
    has_two_times = len(re.findall(r"\d{1,2}:\d{2}\s*[AP]M", text, re.I)) >= 2
    has_stops = re.search(r"nonstop|\d+\s+stop", text, re.I) is not None
    return has_price and has_two_times and has_stops


def parse_flight(text):
    """
    Turn a flight row's visible text into a structured dict, or None if it
    doesn't parse. Text-based parsing survives Google's CSS class churn.
    """
    if not looks_like_flight(text):
        return None

    times = re.findall(r"\d{1,2}:\d{2}\s*[AP]M", text, re.I)
    depart_min = parse_clock_to_minutes(times[0])
    arrive_min = parse_clock_to_minutes(times[1])

    if re.search(r"nonstop", text, re.I):
        stops = 0
    else:
        stop_match = re.search(r"(\d+)\s+stop", text, re.I)
        stops = int(stop_match.group(1)) if stop_match else None

    price_match = re.search(r"[$€£]\s?([\d,]+)", text)
    price = int(price_match.group(1).replace(",", "")) if price_match else None

    return {
        "depart_min": depart_min,
        "arrive_min": arrive_min,
        "stops": stops,
        "price": price,
        "depart_label": times[0],
        "arrive_label": times[1],
        "text": " ".join(text.split()),
    }


def get_flight_rows(page):
    """
    Return the list-item handles that look like flight results, plus their
    parsed data. Filters on text content so it's resilient to class changes.
    """
    page.wait_for_timeout(2500)  # let results settle / lazy-load
    rows = []
    items = page.locator("li").all()
    for item in items:
        try:
            text = item.inner_text(timeout=2000)
        except Exception:
            continue
        parsed = parse_flight(text)
        if parsed:
            rows.append((item, parsed))
    return rows


def passes(flight, max_stops, e_dep, l_dep, e_arr, l_arr):
    """Check a parsed flight against stop + time-window conditions."""
    if flight["stops"] is None or flight["stops"] > max_stops:
        return False
    if not within_window(flight["depart_min"], e_dep, l_dep):
        return False
    # Arrival window only enforced if at least one arrival bound is set.
    if (e_arr is not None or l_arr is not None) and not within_window(
        flight["arrive_min"], e_arr, l_arr
    ):
        return False
    return True


def scrape_best_flight():
    """Drive the browser and return the cheapest valid combo, or None."""
    out_e_dep = hhmm_to_minutes(OUTBOUND_EARLIEST_DEPARTURE)
    out_l_dep = hhmm_to_minutes(OUTBOUND_LATEST_DEPARTURE)
    out_e_arr = hhmm_to_minutes(OUTBOUND_EARLIEST_ARRIVAL)
    out_l_arr = hhmm_to_minutes(OUTBOUND_LATEST_ARRIVAL)

    ret_e_dep = hhmm_to_minutes(RETURN_EARLIEST_DEPARTURE)
    ret_l_dep = hhmm_to_minutes(RETURN_LATEST_DEPARTURE)
    ret_e_arr = hhmm_to_minutes(RETURN_EARLIEST_ARRIVAL)
    ret_l_arr = hhmm_to_minutes(RETURN_LATEST_ARRIVAL)

    url = build_search_url()
    print(f"Searching: {url}\n")

    best = None  # dict with outbound, return_, total_price

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS)
        context = browser.new_context(
            locale="en-US",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()
        page.set_default_timeout(PAGE_TIMEOUT_MS)

        page.goto(url, wait_until="domcontentloaded")
        dismiss_consent(page)

        try:
            page.wait_for_selector("li", timeout=PAGE_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            print("No results rendered in time. Google may be blocking, or "
                  "the route/dates returned nothing.")
            browser.close()
            return None

        # --- Outbound page ---------------------------------------------------
        outbound_rows = get_flight_rows(page)
        matching_outbounds = [
            (item, f)
            for item, f in outbound_rows
            if passes(f, MAX_STOPS, out_e_dep, out_l_dep, out_e_arr, out_l_arr)
        ]
        matching_outbounds.sort(key=lambda pair: pair[1]["price"] or 10**9)

        print(f"Outbound flights found: {len(outbound_rows)}; "
              f"matching your conditions: {len(matching_outbounds)}")

        if not matching_outbounds:
            browser.close()
            return None

        # --- Try the cheapest matching outbounds, evaluate their returns -----
        for index in range(min(MAX_OUTBOUNDS_TO_TRY, len(matching_outbounds))):
            # Re-fetch the outbound list each loop: clicking navigates away,
            # so previously captured handles go stale once we go back.
            outbound_rows = get_flight_rows(page)
            matching_outbounds = [
                (item, f)
                for item, f in outbound_rows
                if passes(f, MAX_STOPS, out_e_dep, out_l_dep, out_e_arr, out_l_arr)
            ]
            matching_outbounds.sort(key=lambda pair: pair[1]["price"] or 10**9)
            if index >= len(matching_outbounds):
                break

            out_item, out_flight = matching_outbounds[index]
            print(f"\n[{index + 1}] Opening outbound "
                  f"{out_flight['depart_label']} -> {out_flight['arrive_label']}, "
                  f"{out_flight['stops']} stop(s), from {out_flight['price']} {CURRENCY}")

            try:
                out_item.click()
                page.wait_for_timeout(3500)
            except Exception as exc:
                print(f"    Could not open this outbound ({exc}); skipping.")
                page.go_back()
                page.wait_for_timeout(2500)
                continue

            return_rows = get_flight_rows(page)
            matching_returns = [
                f
                for _, f in return_rows
                if passes(f, MAX_STOPS, ret_e_dep, ret_l_dep, ret_e_arr, ret_l_arr)
            ]
            matching_returns.sort(key=lambda f: f["price"] or 10**9)
            print(f"    Return flights found: {len(return_rows)}; "
                  f"matching: {len(matching_returns)}")

            if matching_returns:
                cheapest_return = matching_returns[0]
                total = cheapest_return["price"]  # return page shows total price
                if best is None or (total is not None and total < best["total_price"]):
                    best = {
                        "outbound": out_flight,
                        "return_": cheapest_return,
                        "total_price": total,
                        "url": url,
                    }
                    print(f"    New best total: {total} {CURRENCY}")

            page.go_back()
            page.wait_for_timeout(2500)

        browser.close()

    return best


def send_email(best):
    """Email the flight details. Returns True on success."""
    load_dotenv()
    sender = os.environ.get("EMAIL_ADDRESS")
    app_password = os.environ.get("EMAIL_APP_PASSWORD")
    recipient = os.environ.get("EMAIL_TO", sender)

    if not sender or not app_password:
        print("EMAIL_ADDRESS / EMAIL_APP_PASSWORD not set in .env -- "
              "skipping email. (See .env.example.)")
        return False

    out = best["outbound"]
    ret = best["return_"]
    body = (
        f"Found a {ORIGIN} -> {DESTINATION} round trip under your target!\n\n"
        f"Total price: {best['total_price']} {CURRENCY} "
        f"(target was {TARGET_PRICE} {CURRENCY})\n\n"
        f"Outbound ({DEPART_DATE}):\n"
        f"  {out['depart_label']} -> {out['arrive_label']}, "
        f"{out['stops']} stop(s)\n\n"
        f"Return ({RETURN_DATE}):\n"
        f"  {ret['depart_label']} -> {ret['arrive_label']}, "
        f"{ret['stops']} stop(s)\n\n"
        f"Open Google Flights:\n{best['url']}\n"
    )

    message = EmailMessage()
    message["Subject"] = (
        f"Flight alert: {ORIGIN}->{DESTINATION} "
        f"{best['total_price']} {CURRENCY}"
    )
    message["From"] = sender
    message["To"] = recipient
    message.set_content(body)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(sender, app_password)
        server.send_message(message)
    print(f"Email sent to {recipient}.")
    return True


def main():
    best = scrape_best_flight()

    if best is None:
        print("\nNo flight matched all of your conditions this run.")
        return

    print("\n" + "=" * 60)
    print(f"CHEAPEST VALID COMBO: {best['total_price']} {CURRENCY}")
    print(f"  Outbound: {best['outbound']['depart_label']} -> "
          f"{best['outbound']['arrive_label']} "
          f"({best['outbound']['stops']} stop(s))")
    print(f"  Return:   {best['return_']['depart_label']} -> "
          f"{best['return_']['arrive_label']} "
          f"({best['return_']['stops']} stop(s))")
    print("=" * 60)

    if best["total_price"] is not None and best["total_price"] <= TARGET_PRICE:
        print(f"\nAt or below target ({TARGET_PRICE} {CURRENCY}) -- emailing you.")
        send_email(best)
    else:
        print(f"\nAbove target ({TARGET_PRICE} {CURRENCY}); no email sent.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(1)
