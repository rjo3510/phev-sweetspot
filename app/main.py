"""FastAPI application: serves the UI and the JSON API."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
from contextlib import asynccontextmanager

from fastapi import Cookie, Depends, FastAPI, HTTPException, Response
from fastapi.requests import Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.orm import Session

from . import auth, calc, crud, fuel_price, models, schemas
from .database import Base, SessionLocal, engine, get_db

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
COOKIE_NAME = "edit_session"
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "").lower() in ("1", "true", "yes")
# Publish the interactive API docs (/docs,/redoc,/openapi.json)? Off by default; the
# write-endpoint schema is not interesting to the public. Set ENABLE_DOCS=1 for dev.
ENABLE_DOCS = os.environ.get("ENABLE_DOCS", "").lower() in ("1", "true", "yes")

@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Startup work (log line, migrations, seed) before the first request, then the daily
    TCS fuel-price read in the background (fuel_price.py), cancelled at shutdown.
    on_startup() is defined further down, next to the migrations it runs."""
    on_startup()
    task = asyncio.create_task(fuel_price.run_forever()) if fuel_price.ENABLED else None
    yield
    if task:
        task.cancel()


app = FastAPI(
    title="PHEV Charging Calculator",
    lifespan=lifespan,
    docs_url="/docs" if ENABLE_DOCS else None,
    redoc_url="/redoc" if ENABLE_DOCS else None,
    openapi_url="/openapi.json" if ENABLE_DOCS else None,
)
app.mount("/static", StaticFiles(directory=os.path.join(BASE_DIR, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))

# Self-protection headers. All scripts are self-hosted (/static/vendor + theme.js + app.js) with no
# inline <script> or on*-handlers, so script-src can be strict 'self'. Only inline STYLE
# attributes (e.g. the legend swatches) need 'unsafe-inline'. frame-ancestors blocks
# clickjacking. No external origins are used (assets + API are same-origin).
_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Content-Security-Policy", _CSP)
    if COOKIE_SECURE:  # only meaningful when served over HTTPS
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    return response


def _static_version() -> str:
    """Short hash of the editable assets, appended as ?v= to bust browser caches
    after a deploy (StaticFiles sends no Cache-Control, so Safari caches CSS/JS)."""
    h = hashlib.md5()
    for rel in ("css/styles.css", "js/app.js", "js/theme.js",
                "vendor/chart.umd.min.js", "vendor/chartjs-plugin-annotation.min.js"):
        try:
            with open(os.path.join(BASE_DIR, "static", rel), "rb") as f:
                h.update(f.read())
        except OSError:
            pass
    return h.hexdigest()[:8]


STATIC_VERSION = _static_version()

# Git commit the image was built from (set by CI; "dev" locally). Shown in the footer.
APP_VERSION = os.environ.get("APP_VERSION", "dev")
# When the image was built (CI, ISO 8601 UTC via BUILD_DATE → APP_BUILD_DATE); "" locally.
APP_BUILD_DATE = os.environ.get("APP_BUILD_DATE", "")


def build_date_local(iso_utc: str) -> str:
    """'2026-09-22T07:41:51Z' (CI, UTC) → '22.09.2026 09:41' on the Zurich clock for
    the startup log line (the footer shows the SHA only); '' when the build carries no date (a local dev build)."""
    if not iso_utc:
        return ""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    try:
        dt = datetime.fromisoformat(iso_utc.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo("Europe/Zurich")).strftime("%d.%m.%Y %H:%M")


BUILD_DATE_LOCAL = build_date_local(APP_BUILD_DATE)


# --- Auth: read-only for everyone, writes require the owner password ----------
def require_editor(edit_session: str | None = Cookie(default=None)) -> bool:
    """Dependency guarding write endpoints. 401 unless a valid edit session exists."""
    if not auth.is_editor(edit_session):
        raise HTTPException(status_code=401, detail="Editing requires login")
    return True


def _client_ip(request: Request) -> str:
    """Real client IP for the per-client login throttle. The leftmost X-Forwarded-For
    value is client-supplied and spoofable; prefer Cloudflare's CF-Connecting-IP, else
    the rightmost XFF entry (the peer our proxy saw). Falls back to the socket peer.
    Keying on the proxy IP would make one shared bucket (and let anyone lock the owner
    out), so derive the actual client here."""
    cf = request.headers.get("cf-connecting-ip")
    if cf:
        return cf.strip()
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        parts = [p.strip() for p in fwd.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return request.client.host if request.client else "?"


# Simple in-memory per-IP rate limit for login attempts (brute-force protection).
_login_attempts: dict[str, list[float]] = {}
_LOGIN_WINDOW = 300.0   # seconds
_LOGIN_MAX = 8          # FAILED attempts per window per client IP


def _login_rate_ok(ip: str) -> bool:
    now = time.time()
    # Prune stale entries (and empty buckets) so the dict can't grow unbounded.
    for k in list(_login_attempts.keys()):
        _login_attempts[k] = [t for t in _login_attempts[k] if now - t < _LOGIN_WINDOW]
        if not _login_attempts[k]:
            del _login_attempts[k]
    return len(_login_attempts.get(ip, [])) < _LOGIN_MAX


def _migrate_legacy_fuel_price() -> None:
    """Upgrade databases created before fuel price became a global setting.

    Older `scenarios` tables carry a NOT NULL `fuel_price` column. Carry that value
    into the new `settings` row, then drop the column so new scenarios can be inserted.
    """
    with engine.begin() as conn:
        cols = [row[1] for row in conn.execute(text("PRAGMA table_info(scenarios)"))]
        if "fuel_price" not in cols:
            return
        old = conn.execute(text("SELECT fuel_price FROM scenarios ORDER BY id LIMIT 1")).fetchone()
        has_settings = conn.execute(text("SELECT 1 FROM settings LIMIT 1")).fetchone()
        if old is not None and not has_settings:
            conn.execute(text("INSERT INTO settings (id, fuel_price) VALUES (1, :p)"), {"p": old[0]})
        conn.execute(text("ALTER TABLE scenarios DROP COLUMN fuel_price"))


def _migrate_bilingual_names() -> None:
    """Upgrade databases that have a single `name` column to `name_de` / `name_en`.

    Adds the two columns, seeds both from the old `name`, then drops `name`.
    """
    for table in ("scenarios", "charging_locations"):
        with engine.begin() as conn:
            cols = [row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))]
            if "name" not in cols:
                continue  # already migrated, or a fresh DB created with the new schema
            if "name_de" not in cols:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN name_de VARCHAR"))
            if "name_en" not in cols:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN name_en VARCHAR"))
            conn.execute(text(f"UPDATE {table} SET name_de = name WHERE COALESCE(name_de, '') = ''"))
            conn.execute(text(f"UPDATE {table} SET name_en = name WHERE COALESCE(name_en, '') = ''"))
            conn.execute(text(f"ALTER TABLE {table} DROP COLUMN name"))


def _migrate_drop_settings_updated_at() -> None:
    """Drop `settings.fuel_price_updated_at` — the price-freshness feature is gone.

    Only ever held a timestamp, no user data. Idempotent: a database that never had
    the column (or already lost it) is left alone.
    """
    with engine.begin() as conn:
        cols = [row[1] for row in conn.execute(text("PRAGMA table_info(settings)"))]
        if "fuel_price_updated_at" not in cols:
            return
        conn.execute(text("ALTER TABLE settings DROP COLUMN fuel_price_updated_at"))


def _migrate_electric_share() -> None:
    """Add `scenarios.electric_share` (% of km driven electric), backfilled to 100.

    100 = every km electric = exactly what the app assumed before the column
    existed, so a deploy changes nothing visible. Idempotent.
    """
    with engine.begin() as conn:
        cols = [row[1] for row in conn.execute(text("PRAGMA table_info(scenarios)"))]
        if "electric_share" in cols:
            return
        conn.execute(text(
            "ALTER TABLE scenarios ADD COLUMN electric_share INTEGER NOT NULL DEFAULT 100"))


def _migrate_settings_tcs() -> None:
    """Add `settings.tcs_price` / `settings.tcs_tried` for the daily TCS read
    (fuel_price.py). Both start empty: the first read then sets the fuel price. Idempotent."""
    with engine.begin() as conn:
        cols = [row[1] for row in conn.execute(text("PRAGMA table_info(settings)"))]
        if "tcs_price" not in cols:
            conn.execute(text("ALTER TABLE settings ADD COLUMN tcs_price REAL"))
        if "tcs_tried" not in cols:
            conn.execute(text("ALTER TABLE settings ADD COLUMN tcs_tried VARCHAR"))


def on_startup() -> None:
    logging.getLogger("uvicorn.error").info("PHEV Charging Calculator — build %s %s",
                                            APP_VERSION[:7], BUILD_DATE_LOCAL)
    Base.metadata.create_all(bind=engine)
    _migrate_legacy_fuel_price()
    _migrate_bilingual_names()
    _migrate_drop_settings_updated_at()
    _migrate_electric_share()
    _migrate_settings_tcs()
    db = SessionLocal()
    try:
        crud.seed_if_empty(db)
    finally:
        db.close()
    if auth.EDITING_DISABLED:
        auth.logger.warning(
            "OWNER_PASSWORD_HASH is not set (and ALLOW_DEFAULT_PASSWORD is off) — "
            "EDITING IS DISABLED, the app runs as a read-only public calculator. "
            "Set OWNER_PASSWORD_HASH to enable editing (run: python -m app.auth).")
    elif auth.USING_DEFAULT_PASSWORD:
        auth.logger.warning(
            "ALLOW_DEFAULT_PASSWORD is set and OWNER_PASSWORD_HASH is not — using the "
            "default dev password '%s'. NEVER do this on a public deploy; set "
            "OWNER_PASSWORD_HASH instead (run: python -m app.auth).",
            auth.DEFAULT_DEV_PASSWORD)


# --- Page --------------------------------------------------------------------
# What a link preview (forum, messenger) and a search result show. Crawlers run no
# JS, so title/description/preview image are rendered here; app.js takes over after.
PAGE_META = {
    "en": {"title": "PHEV Charging Calculator",
           "desc": "Is charging your plug-in hybrid cheaper than filling up? Enter fuel and "
                   "electricity prices and see the break-even price at a glance."},
    "de": {"title": "PHEV Kostenvergleich",
           "desc": "Lohnt sich Laden beim Plug-in-Hybrid? Benzin- und Strompreis eingeben — "
                   "der Break-even-Preis zeigt auf einen Blick, was günstiger ist."},
}


def page_lang(request: Request) -> str:
    """Language of the server-rendered head: ?lang=de|en (a shared link) first, else
    the first Accept-Language entry, else English. Mirrors pickLang() in app.js."""
    q = (request.query_params.get("lang") or "").lower()
    if q in PAGE_META:
        return q
    first = request.headers.get("accept-language", "").split(",")[0].strip().lower()
    return "de" if first.startswith("de") else "en"


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    lang = page_lang(request)
    base_url = str(request.base_url)          # scheme + host as the proxy forwarded them
    explicit = (request.query_params.get("lang") or "").lower() == lang
    response = templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"v": STATIC_VERSION, "version": APP_VERSION[:7], "version_full": APP_VERSION,
                 "lang": lang, "meta": PAGE_META[lang],
                 "base_url": base_url,
                 "page_url": base_url + (f"?lang={lang}" if explicit else "")},
    )
    response.headers["Vary"] = "Accept-Language"   # the head differs per language
    return response


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(os.path.join(BASE_DIR, "static", "favicon.svg"),
                        media_type="image/svg+xml")


# Crawlers ask for this on every visit; the page is meant to be indexed, the API is not.
@app.get("/robots.txt", include_in_schema=False)
def robots():
    return PlainTextResponse("User-agent: *\nDisallow: /api/\n")


# Google Search Console ownership check; Google re-checks it, so it has to stay.
@app.get("/googlee2309131d057cb71.html", include_in_schema=False)
def google_verification():
    return FileResponse(os.path.join(BASE_DIR, "static", "googlee2309131d057cb71.html"),
                        media_type="text/html")


# Liveness for an external monitor (UptimeRobot) and the Docker HEALTHCHECK, as in driveio.
# No login (a monitor cannot sign in); the body names no secret. 503 when the SQLite file
# cannot be queried, so app down, proxy down and a broken DB all page the same way.
# HEAD explicitly: @app.get answers HEAD with 405, and UptimeRobot's free plan probes
# with HEAD only.
@app.api_route("/health", methods=["GET", "HEAD"], include_in_schema=False)
def health():
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        db_ok = True
    except Exception:  # noqa: BLE001 — any DB failure means "degraded"
        logging.getLogger("uvicorn.error").exception("health: database check failed")
        db_ok = False
    body = {"status": "ok" if db_ok else "degraded", "build": APP_VERSION[:7], "db": db_ok}
    return JSONResponse(body, status_code=200 if db_ok else 503)


# --- Auth --------------------------------------------------------------------
@app.get("/api/me", response_model=schemas.AuthState)
def me(edit_session: str | None = Cookie(default=None)):
    return schemas.AuthState(editor=auth.is_editor(edit_session))


@app.post("/api/login", response_model=schemas.AuthState)
def login(data: schemas.Login, request: Request, response: Response):
    ip = _client_ip(request)
    if not _login_rate_ok(ip):
        raise HTTPException(status_code=429, detail="Too many attempts — try again later")
    if not auth.check_password(data.password):
        _login_attempts.setdefault(ip, []).append(time.time())  # count only FAILURES
        raise HTTPException(status_code=401, detail="Wrong password")
    _login_attempts.pop(ip, None)  # a correct login clears this client's failure count
    response.set_cookie(COOKIE_NAME, auth.make_token(), max_age=auth.SESSION_TTL,
                        httponly=True, samesite="lax", secure=COOKIE_SECURE)
    return schemas.AuthState(editor=True)


@app.post("/api/logout", response_model=schemas.AuthState)
def logout(response: Response):
    response.delete_cookie(COOKIE_NAME, samesite="lax", secure=COOKIE_SECURE)
    return schemas.AuthState(editor=False)


# --- Scenarios ---------------------------------------------------------------
@app.get("/api/scenarios", response_model=list[schemas.ScenarioRead])
def get_scenarios(db: Session = Depends(get_db)):
    return crud.list_scenarios(db)


@app.post("/api/scenarios", response_model=schemas.ScenarioRead, status_code=201,
          dependencies=[Depends(require_editor)])
def post_scenario(data: schemas.ScenarioCreate, db: Session = Depends(get_db)):
    return crud.create_scenario(db, data)


@app.put("/api/scenarios/{scenario_id}", response_model=schemas.ScenarioRead,
         dependencies=[Depends(require_editor)])
def put_scenario(scenario_id: int, data: schemas.ScenarioCreate,
                 db: Session = Depends(get_db)):
    obj = crud.get_scenario(db, scenario_id)
    if obj is None:
        raise HTTPException(status_code=404, detail="Scenario not found")
    return crud.update_scenario(db, obj, data)


@app.delete("/api/scenarios/{scenario_id}", status_code=204,
            dependencies=[Depends(require_editor)])
def remove_scenario(scenario_id: int, db: Session = Depends(get_db)):
    obj = crud.get_scenario(db, scenario_id)
    if obj is None:
        raise HTTPException(status_code=404, detail="Scenario not found")
    crud.delete_scenario(db, obj)


# --- Charging locations ------------------------------------------------------
@app.get("/api/locations", response_model=list[schemas.ChargingLocationRead])
def get_locations(db: Session = Depends(get_db)):
    return crud.list_locations(db)


@app.post("/api/locations", response_model=schemas.ChargingLocationRead, status_code=201,
          dependencies=[Depends(require_editor)])
def post_location(data: schemas.ChargingLocationCreate, db: Session = Depends(get_db)):
    return crud.create_location(db, data)


@app.put("/api/locations/{location_id}", response_model=schemas.ChargingLocationRead,
         dependencies=[Depends(require_editor)])
def put_location(location_id: int, data: schemas.ChargingLocationCreate,
                 db: Session = Depends(get_db)):
    obj = crud.get_location(db, location_id)
    if obj is None:
        raise HTTPException(status_code=404, detail="Charging location not found")
    return crud.update_location(db, obj, data)


@app.delete("/api/locations/{location_id}", status_code=204,
            dependencies=[Depends(require_editor)])
def remove_location(location_id: int, db: Session = Depends(get_db)):
    obj = crud.get_location(db, location_id)
    if obj is None:
        raise HTTPException(status_code=404, detail="Charging location not found")
    crud.delete_location(db, obj)


# --- Calculation -------------------------------------------------------------
@app.get("/api/calculate", response_model=schemas.CalculationResult)
def calculate(scenario_id: int, location_id: int, db: Session = Depends(get_db)):
    scenario = crud.get_scenario(db, scenario_id)
    if scenario is None:
        raise HTTPException(status_code=404, detail="Scenario not found")
    location = crud.get_location(db, location_id)
    if location is None:
        raise HTTPException(status_code=404, detail="Charging location not found")

    fuel_price = crud.get_settings(db).fuel_price
    result = calc.compute(
        fuel_consumption=scenario.fuel_consumption,
        power_consumption=scenario.power_consumption,
        fuel_price=fuel_price,
        kwh_price=location.price_chf_per_kwh,
        electric_share=scenario.electric_share,
    )
    return schemas.CalculationResult(
        scenario=schemas.ScenarioRead.model_validate(scenario),
        location=schemas.ChargingLocationRead.model_validate(location),
        fuel_price=fuel_price,
        **result.as_dict(),
    )


# --- Settings (global current fuel price) ------------------------------------
@app.get("/api/settings", response_model=schemas.SettingsRead)
def get_settings(db: Session = Depends(get_db)):
    return crud.get_settings(db)


@app.put("/api/settings", response_model=schemas.SettingsRead,
         dependencies=[Depends(require_editor)])
def put_settings(data: schemas.SettingsBase, db: Session = Depends(get_db)):
    return crud.update_settings(db, data)
