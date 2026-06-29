# Free Google Flights Price Tracker

Scrapes Google Flights with [Playwright](https://playwright.dev/python/)
(no paid APIs), filters round-trip results by your stop and time conditions,
finds the cheapest flight that meets every condition, and emails you when the
total price drops to or below your target.

## How it works

Round trips on Google Flights are a two-step flow: the first page lists
**outbound** options, and only after you pick one does it show **return**
options with the real combined price. The script mirrors that: it filters
outbound flights by your *outgoing* conditions, opens the cheapest matches,
filters return flights by your *incoming* conditions, and keeps the cheapest
valid (outbound + return) total.

## Setup

This project's virtual environment already lives in the project root
(`Scripts/`, `Lib/`, `pyvenv.cfg`). Install dependencies into it:

```powershell
# from the project folder, using this project's venv
.\Scripts\python.exe -m pip install -r requirements.txt
.\Scripts\python.exe -m playwright install chromium
```

Then set up email credentials:

```powershell
copy .env.example .env
```

Edit `.env` and fill in your Gmail address and a **Google App Password**
(create one at https://myaccount.google.com/apppasswords — requires 2-Step
Verification). Your normal Gmail password will not work and `.env` is
git-ignored so it never gets committed.

## Configure

Open `flight_tracker.py` and edit the `CONFIG` block at the top: route,
dates, max stops, outgoing/incoming time windows, target price, and currency.

## Run

```powershell
.\Scripts\python.exe flight_tracker.py
```

A Chrome window opens (set `HEADLESS = True` in the config to hide it, but a
visible browser is blocked less often). The script prints what it finds and
emails you only if a valid flight is at or below `TARGET_PRICE`.

## Notes & limitations

- **Scraping Google Flights is inherently fragile.** Google changes its page
  structure and uses bot detection. The parser reads visible text (prices,
  times, "Nonstop"/"N stop") rather than CSS class names to survive most
  changes, but it may still need occasional adjustment.
- If you get no results, try `HEADLESS = False`, widen your time windows, or
  confirm the route/dates actually have flights.
- To run it automatically on a schedule, use Windows Task Scheduler to launch
  `.\Scripts\python.exe flight_tracker.py` at your chosen interval.

## Push to GitHub

After creating an **empty** repo on GitHub, copy its URL and run:

```powershell
git remote add origin https://github.com/<your-username>/flightTracker.git
git branch -M main
git push -u origin main
```
