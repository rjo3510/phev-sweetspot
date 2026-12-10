"""Today's Swiss petrol price from the TCS page (app/fuel_price.py, as in driveio):
parsed from the HTML, read once a day, a new TCS price becomes the stored fuel price,
an owner's own price stays until the TCS changes, a failed read keeps the last price."""
import os
import tempfile
from datetime import date

os.environ.setdefault("SWEETSPOT_DB", os.path.join(tempfile.mkdtemp(), "fuel.db"))

from app import crud, fuel_price, main, schemas  # noqa: E402
from app.database import SessionLocal  # noqa: E402

# The row as the TCS page carried it on 09.11.2026 (tags around every cell) — driveio's fixture.
PAGE = """<html><head><script>var x = 'Schweiz 9.99';</script></head><body>
<p>Preis unver&auml;ndert g&uuml;ltig seit: Klick auf Landesflagge.</p>
<table><tr><th>Reiseziel</th><th>95</th><th>98</th><th>Diesel</th><th>95-E10</th></tr>
<tr><td><a>Schweiz</a></td><td>1.99</td><td>2.1</td><td>2.34</td></tr></table>
<p>Unverändert gültig seit: 06.11.2026</p>
<table><tr><td>Deutschland</td><td>1.953</td><td>2.104</td><td>2.066</td><td>1.866</td></tr>
</table></body></html>"""


def test_the_swiss_row_is_read():
    assert fuel_price.parse(PAGE) == (1.99, date(2026, 11, 6))


def test_a_day_without_its_leading_zero_is_read():
    assert fuel_price.parse(PAGE.replace("06.11.2026", "4.12.2026")) == (1.99, date(2026, 12, 4))


def test_a_changed_page_or_an_implausible_price_reads_as_none():
    assert fuel_price.parse(PAGE.replace("Schweiz", "Suisse")) is None
    assert fuel_price.parse(PAGE.replace("1.99", "19.90")) is None


def _settings():
    db = SessionLocal()
    try:
        s = crud.get_settings(db)
        return s.fuel_price, s.tcs_price, s.tcs_tried
    finally:
        db.close()


def _set_owner_price(p):
    db = SessionLocal()
    try:
        crud.update_settings(db, schemas.SettingsBase(fuel_price=p))
    finally:
        db.close()


def _serve(monkeypatch, *pages):
    """fetch() answers the given pages in turn (an Exception is raised); returns the call log."""
    calls = []

    def fake():
        page = pages[min(len(calls), len(pages) - 1)]
        calls.append(1)
        if isinstance(page, Exception):
            raise page
        return page
    monkeypatch.setattr(fuel_price, "fetch", fake)
    return calls


def test_daily_read_owner_override_and_failures(monkeypatch):
    main.on_startup()                      # migrations + seed on the throwaway DB
    _set_owner_price(1.80)
    d1, d2, d3 = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)

    # A failed read keeps the price and is retried at the next check (same day).
    calls = _serve(monkeypatch, OSError("no route"), PAGE)
    assert fuel_price.refresh(d1) == "failed"
    assert _settings() == (1.80, None, None)
    # The first read sets the price; later checks that day do not ask the page again.
    assert fuel_price.refresh(d1) == "updated"
    assert _settings() == (1.99, 1.99, "2026-12-01")
    assert fuel_price.refresh(d1) == "skipped"
    assert len(calls) == 2

    # The owner's own price stays while the TCS price is unchanged ...
    _set_owner_price(1.95)
    _serve(monkeypatch, PAGE)
    assert fuel_price.refresh(d2) == "unchanged"
    assert _settings()[0] == 1.95
    # ... a changed page keeps it too ...
    _serve(monkeypatch, PAGE.replace("Schweiz", "Suisse"))
    assert fuel_price.refresh(d3) == "failed"
    assert _settings()[0] == 1.95
    # ... and a new TCS price replaces it.
    _serve(monkeypatch, PAGE.replace("1.99", "2.04"))
    assert fuel_price.refresh(d3) == "updated"
    assert _settings() == (2.04, 2.04, "2026-12-03")


def test_migration_adds_the_columns_once():
    main._migrate_settings_tcs()
    main._migrate_settings_tcs()          # idempotent
    assert len(_settings()) == 3
