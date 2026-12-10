"""Today's Swiss petrol price from the TCS, as in driveio (Rolf 10.12.2026).

The TCS has no API: its page carries the price in its HTML ("Reiseziel 95 98 Diesel
95-E10 Schweiz 1.99 2.1 2.34 Unveraendert gueltig seit: 06.11.2026"). The page, the regex
and the plausibility range are driveio's (`app/services/fuel_price.py` there).

Read in the background (`run_forever()`, started by the lifespan): at startup, then once
an hour, until one read of the day succeeded. A NEW TCS price becomes the stored fuel
price (`settings.fuel_price`); a price the owner typed by hand stays until the TCS
publishes a different one (`settings.tcs_price` is the last price read). A failed read
leaves the stored price standing and logs a warning — the app works offline as before.
No date reaches the UI: the app states the price, nothing about its age (CLAUDE.md).
`TCS_FETCH=0` switches the reads off (tests, offline dev).
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import urllib.request
from datetime import date, datetime
from zoneinfo import ZoneInfo

from . import crud
from .database import SessionLocal

logger = logging.getLogger("uvicorn.error")

TCS_URL = ("https://www.tcs.ch/de/camping-reisen/reiseinformationen/wissenswertes/"
           "fahrkosten-gebuehren/benzinpreise.php")
ENABLED = os.environ.get("TCS_FETCH", "1").lower() not in ("0", "false", "no")
INTERVAL = 3600          # seconds between checks; only the first success of a day reads
_MAX_BYTES = 4_000_000   # the page is ~0.5 MB; anything far beyond is not that page
# A price outside this range is a misread page, not a price.
_PLAUSIBLE = (1.0, 4.0)
# The date's day is not zero-padded since 05.12.2026 ("seit: 4.12.2026").
_ROW = re.compile(r"Diesel\s+95-E10\s+Schweiz\s+(\d+\.\d+)\s+\d+(?:\.\d+)?\s+\d+(?:\.\d+)?"
                  r"\s+Unver\S*\s+g\S*ltig\s+seit:\s+(\d{1,2}\.\d{1,2}\.\d{4})")


def parse(page: str):
    """(CHF per litre of unleaded 95, the date the TCS gives it since) from the TCS page,
    or None when the row is not found or the price is implausible."""
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page, flags=re.S | re.I)
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text)))
    m = _ROW.search(text)
    if not m:
        return None
    price = float(m.group(1))
    if not _PLAUSIBLE[0] <= price <= _PLAUSIBLE[1]:
        return None
    return price, datetime.strptime(m.group(2), "%d.%m.%Y").date()


def fetch() -> str:
    """The TCS page as text (raises on a connection error or a non-200 answer)."""
    req = urllib.request.Request(TCS_URL, headers={"User-Agent": "Mozilla/5.0 (phev-sweetspot)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read(_MAX_BYTES).decode(r.headers.get_content_charset() or "utf-8", "replace")


def _today() -> date:
    return datetime.now(ZoneInfo("Europe/Zurich")).date()


def refresh(today: date | None = None) -> str:
    """One check: read the page unless today's read already succeeded; store a new
    price. Returns a short word for the log/tests: skipped | failed | unchanged | updated."""
    today = today or _today()
    db = SessionLocal()
    try:
        s = crud.get_settings(db)
        if s.tcs_tried == today.isoformat():
            return "skipped"
        try:
            got = parse(fetch())
        except Exception as e:  # noqa: BLE001 — any failure only means: keep the last price
            logger.warning("fuel price: TCS page not read (%s) — keeping %.2f",
                           str(e)[:120] or type(e).__name__, s.fuel_price)
            return "failed"
        if not got:
            logger.warning("fuel price: Swiss row not found on the TCS page (page changed?) "
                           "— keeping %.2f", s.fuel_price)
            return "failed"
        price, since = got
        s.tcs_tried = today.isoformat()
        word = "unchanged"
        if s.tcs_price is None or abs(s.tcs_price - price) > 1e-9:
            s.tcs_price = price
            s.fuel_price = price
            word = "updated"
        db.commit()
        logger.info("fuel price: TCS %.2f CHF/l (since %s) — %s", price,
                    since.strftime("%d.%m.%Y"), word)
        return word
    finally:
        db.close()


async def run_forever() -> None:
    """The background loop the lifespan starts (and cancels at shutdown)."""
    while True:
        try:
            await asyncio.to_thread(refresh)
        except Exception:  # noqa: BLE001 — a DB hiccup must not end the loop
            logger.exception("fuel price: check failed")
        await asyncio.sleep(INTERVAL)
