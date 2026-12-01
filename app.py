import os
import secrets
import string
import threading
import time
import logging
from collections import defaultdict
from datetime import datetime, timedelta, date

try:
    from zoneinfo import ZoneInfo
    PRAGUE_TZ = ZoneInfo("Europe/Prague")
except Exception:
    PRAGUE_TZ = None


def get_now_prague() -> datetime:
    """Returns current datetime in Europe/Prague timezone."""
    if PRAGUE_TZ:
        return datetime.now(PRAGUE_TZ)
    return datetime.now()


def get_today_prague() -> date:
    """Returns current date in Europe/Prague timezone."""
    return get_now_prague().date()


logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] [HappyBirthday] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("HappyBirthday")

from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, Response

from db import (
    init_db,
    add_or_update_person,
    add_or_update_person_entra,
    get_person_by_email,
    get_person_by_id,
    delete_person,
    verify_code as verify_email_code,
    mark_verified,
    get_pending_approvals,
    get_all_people,
    get_approved_people,
    approve_person,
    reject_person,
    get_upcoming_events,
    get_events_in_range,
    create_admin_code,
    verify_admin_code,
    get_name_day_for_first_name,
    get_name_day_info,
    get_all_settings,
    get_setting,
    set_setting,
    update_settings,
)
from emailer import (
    send_verification_code,
    send_owner_notification,
    send_admin_code,
    send_event_notifications,
    verify_smtp_config,
)
import czech_calendar
from entra_auth import (
    is_entra_configured,
    build_authorization_url,
    exchange_code_for_user_info,
)
from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY", os.urandom(24).hex())
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

init_db()
verify_smtp_config()


def _get_entra_redirect_uri():
    """
    Returns the redirect URI for Microsoft Entra ID callback.
    Prefers explicit ENTRA_REDIRECT_URI from .env, or forces HTTPS for public domains behind reverse proxy.
    Cleans up any accidental trailing dots or slashes.
    """
    env_redirect = os.getenv("ENTRA_REDIRECT_URI")
    if env_redirect:
        return env_redirect.strip().rstrip(".").rstrip("/")

    uri = url_for("auth_callback", _external=True)
    proto = request.headers.get("X-Forwarded-Proto", "").lower()
    if proto == "https" or (not uri.startswith("http://localhost") and not uri.startswith("http://127.0.0.1")):
        uri = uri.replace("http://", "https://", 1)
    return uri.rstrip(".").rstrip("/")


@app.before_request
def enforce_profile_completion():
    """
    If a user logged in via Entra ID but lacks birth date or work start date,
    force them to complete the form before they can navigate anywhere else.
    Also ensures the background notification scheduler is running.
    """
    start_scheduler()

    if session.get("requires_completion"):
        allowed = {"add_person", "api_name_day", "api_events", "api_events_ics", "user_logout", "static"}
        if request.endpoint and request.endpoint not in allowed:
            flash("Pro dokončení přihlášení musíte nejprve vyplnit své datum narození a datum nástupu do zaměstnání.", "warning")
            return redirect(url_for("add_person"))


def is_admin_session() -> bool:
    """
    Returns True ONLY if session has explicit admin authorization
    AND the authenticated user matches the owner email (oslavnik@spsul.cz).
    """
    if not session.get("admin_auth"):
        return False
    owner_email = os.getenv("OWNER_EMAIL", "oslavnik@spsul.cz").strip().lower()
    user_email = session.get("user_email", "").strip().lower()
    return bool(user_email and user_email == owner_email)


@app.context_processor
def inject_admin_context():
    return {
        "is_admin": is_admin_session(),
    }


# ---------------------------------------------------------------------------
# Template Filters for Czech Formats (SPŠUL Handbook Standard)
# ---------------------------------------------------------------------------
@app.template_filter("format_name_day")
def format_name_day_filter(val):
    if not val:
        return "—"
    try:
        s = str(val).strip()
        if "." in s:
            parts = s.split(".")
            d, m = int(parts[0]), int(parts[1])
        elif "-" in s:
            parts = s.split("-")
            m, d = int(parts[0]), int(parts[1])
        else:
            return str(val)
        names = get_name_day_info(m, d)
        if names:
            return f"{d}. {m}. ({names})"
        return f"{d}. {m}."
    except Exception:
        return str(val)


@app.template_filter("format_date_cz")
def format_date_cz_filter(val):
    if not val:
        return "—"
    try:
        if isinstance(val, (datetime, date)):
            return val.strftime("%d. %m. %Y")
        parts = str(val).split("-")
        if len(parts) == 3:
            return f"{int(parts[2])}. {int(parts[1])}. {parts[0]}"
        return str(val)
    except Exception:
        return str(val)


@app.template_filter("format_years_job")
def format_years_job_filter(val):
    if not val:
        return ""
    try:
        if isinstance(val, (datetime, date)):
            d = val if isinstance(val, date) else val.date()
        else:
            d = date.fromisoformat(str(val).strip())
        today = date.today()
        years = today.year - d.year - ((today.month, today.day) < (d.month, d.day))
        if years <= 0:
            return "1. rok na SPŠUL"
        elif years == 1:
            return "1 rok na SPŠUL"
        elif years in (2, 3, 4):
            return f"{years} roky na SPŠUL"
        else:
            return f"{years} let na SPŠUL"
    except Exception:
        return ""


@app.template_filter("format_age")
def format_age_filter(val):
    if not val:
        return ""
    try:
        if isinstance(val, (datetime, date)):
            d = val if isinstance(val, date) else val.date()
        else:
            d = date.fromisoformat(str(val).strip())
        today = date.today()
        age = today.year - d.year - ((today.month, today.day) < (d.month, d.day))
        if age <= 0:
            return ""
        elif age == 1 or (age > 20 and age % 10 == 1):
            return f"{age} rok"
        elif age in (2, 3, 4) or (age > 20 and age % 10 in (2, 3, 4)):
            return f"{age} roky"
        else:
            return f"{age} let"
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Public: add / update person
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    if is_admin_session():
        return redirect(url_for("list_people"))
    return redirect(url_for("add_person"))


@app.route("/add", methods=["GET", "POST"])
def add_person():
    if is_admin_session():
        return redirect(url_for("list_people"))

    entra_user = session.get("entra_user", {})

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        name = request.form.get("name", "").strip()
        date_of_birth = request.form.get("date_of_birth", "").strip() or None
        first_day_job = request.form.get("first_day_job", "").strip() or None
        name_day = request.form.get("name_day", "").strip() or None
        about_info = request.form.get("about_info", "").strip()

        if not email or not name or not date_of_birth or not first_day_job or not name_day:
            flash("Všechny údaje (jméno, e-mail, datum narození, nástup do zaměstnání i datum svátku) jsou povinné. Pouze pole 'Něco o mně' je volitelné.", "error")
            return render_template(
                "add_person.html",
                entra_user=entra_user,
                entra_configured=is_entra_configured(),
            )

        # Validate and normalize name_day format (DD.MM)
        clean_nd = str(name_day).strip()
        valid_nd = False
        if "." in clean_nd:
            parts = clean_nd.split(".")
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                d_val, m_val = int(parts[0]), int(parts[1])
                if 1 <= d_val <= 31 and 1 <= m_val <= 12:
                    valid_nd = True
                    name_day = f"{d_val:02d}.{m_val:02d}"
        elif "-" in clean_nd:
            parts = clean_nd.split("-")
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                m_val, d_val = int(parts[0]), int(parts[1])
                if 1 <= d_val <= 31 and 1 <= m_val <= 12:
                    valid_nd = True
                    name_day = f"{d_val:02d}.{m_val:02d}"

        if not valid_nd:
            flash("Zadejte prosím platné datum svátku ve formátu DD.MM (např. 25.11 nebo 19.03).", "error")
            return render_template(
                "add_person.html",
                entra_user=entra_user,
                entra_configured=is_entra_configured(),
            )

        # If user came from verified Entra login, update profile and activate
        if entra_user and entra_user.get("email") == email:
            add_or_update_person_entra(
                email, name, date_of_birth, first_day_job, name_day, about_info, status="approved"
            )
            session["entra_user"]["date_of_birth"] = date_of_birth or ""
            session["entra_user"]["first_day_job"] = first_day_job or ""
            session["entra_user"]["name_day"] = name_day or ""
            session.pop("requires_completion", None)
            flash("Váš profil byl úspěšně uložen! Oznámení o narozeninách a svátcích kolegů vám budou chodit automaticky.", "success")
            return redirect(url_for("verify_success"))

        # Manual entry -> require email verification code
        code = "".join(secrets.choice(string.digits) for _ in range(6))
        expires = (datetime.utcnow() + timedelta(hours=24)).isoformat()

        add_or_update_person(
            email, name, date_of_birth, first_day_job, name_day,
            about_info, code, expires,
        )

        send_verification_code(email, code)

        session["verify_email"] = email
        flash("Ověřovací kód byl odeslán na váš e-mail. Zkontrolujte prosím svoji doručenou poštu.", "info")
        return redirect(url_for("verify_code"))

    return render_template(
        "add_person.html",
        entra_user=entra_user,
        entra_configured=is_entra_configured(),
    )


# ---------------------------------------------------------------------------
# API: Real-time Czech Name Day Detection
# ---------------------------------------------------------------------------
@app.route("/api/name-day", methods=["GET"])
def api_name_day():
    name = request.args.get("name", "").strip()
    if not name:
        return jsonify({"found": False, "matches": []})

    matches = czech_calendar.find_name_day(name)
    if matches:
        return jsonify({
            "found": True,
            "code": matches[0]["code"],
            "formatted": matches[0]["formatted"],
            "names": matches[0]["names"],
            "matches": matches,
        })
    return jsonify({"found": False, "matches": []})


# ---------------------------------------------------------------------------
# API: Calendar Events Export (JSON & iCalendar .ics)
# ---------------------------------------------------------------------------
_CALENDAR_EVENT_COLORS = {
    "birthday": "#de401a",
    "name_day": "#2e7d32",
    "job_anniversary": "#1565c0",
}


def _check_calendar_api_key() -> bool:
    """Verify CALENDAR_API_KEY if configured in environment."""
    expected = (os.getenv("CALENDAR_API_KEY") or "").strip()
    if not expected:
        return True

    auth_header = request.headers.get("Authorization", "")
    provided = ""
    if auth_header.lower().startswith("bearer "):
        provided = auth_header[7:].strip()
    if not provided:
        provided = (
            request.headers.get("X-API-Key")
            or request.args.get("api_key")
            or request.args.get("token")
            or ""
        ).strip()

    return bool(provided) and secrets.compare_digest(provided, expected)


def _format_czech_years_word(count: int) -> str:
    if count == 1 or (count > 20 and count % 10 == 1):
        return f"{count} rok"
    if count in (2, 3, 4) or (count > 20 and count % 10 in (2, 3, 4)):
        return f"{count} roky"
    return f"{count} let"


def _format_calendar_event_title(person_name: str, event_type: str, years_count) -> str:
    if event_type == "birthday":
        if years_count and years_count > 0:
            return f"🎂 {person_name} — {years_count}. narozeniny ({_format_czech_years_word(years_count)})"
        return f"🎂 {person_name} — Narozeniny"
    if event_type == "name_day":
        return f"💐 {person_name} — Svátek"
    if event_type == "job_anniversary":
        if years_count and years_count > 0:
            return f"🏢 {person_name} — {years_count}. pracovní výročí na SPŠUL"
        return f"🏢 {person_name} — Pracovní výročí na SPŠUL"
    return f"{person_name} — {event_type}"


def _parse_calendar_query_params(default_days_ahead: int = 30):
    """
    Parse start/end, year/month, or days_ahead and event type filters.
    Returns (start_date, end_date, include_flags_dict, error_message).
    """
    today = get_today_prague()
    start_raw = (request.args.get("start") or "").strip()
    end_raw = (request.args.get("end") or "").strip()
    year_raw = (request.args.get("year") or "").strip()
    month_raw = (request.args.get("month") or "").strip()
    days_raw = (request.args.get("days_ahead") or "").strip()

    try:
        if start_raw or end_raw:
            start_date = date.fromisoformat(start_raw[:10]) if start_raw else today
            end_date = date.fromisoformat(end_raw[:10]) if end_raw else (start_date + timedelta(days=default_days_ahead))
        elif year_raw:
            year = int(year_raw)
            if month_raw:
                month = int(month_raw)
                if not 1 <= month <= 12:
                    return None, None, None, "Parametr 'month' musí být číslo 1 až 12."
                start_date = date(year, month, 1)
                if month == 12:
                    end_date = date(year, 12, 31)
                else:
                    end_date = date(year, month + 1, 1) - timedelta(days=1)
            else:
                start_date = date(year, 1, 1)
                end_date = date(year, 12, 31)
        else:
            days_ahead = int(days_raw) if days_raw else default_days_ahead
            if days_ahead < 0 or days_ahead > 1826:
                return None, None, None, "Parametr 'days_ahead' musí být mezi 0 a 1826."
            start_date = today
            end_date = today + timedelta(days=days_ahead)
    except ValueError:
        return None, None, None, "Neplatný formát data nebo čísla (použijte YYYY-MM-DD)."

    if end_date < start_date:
        return None, None, None, "Datum 'end' nesmí být dříve než 'start'."
    if (end_date - start_date).days > 1826:
        return None, None, None, "Maximální povolený rozsah je 5 let (1826 dní)."

    types_raw = (request.args.get("types") or "").strip().lower()
    if types_raw:
        requested_types = {t.strip() for t in types_raw.split(",") if t.strip()}
        include_flags = {
            "include_birthdays": "birthday" in requested_types or "birthdays" in requested_types,
            "include_namedays": "name_day" in requested_types or "nameday" in requested_types or "name_days" in requested_types,
            "include_anniversaries": "job_anniversary" in requested_types or "anniversary" in requested_types or "anniversaries" in requested_types,
        }
    else:
        include_flags = {
            "include_birthdays": True,
            "include_namedays": True,
            "include_anniversaries": True,
        }

    return start_date, end_date, include_flags, None


def _add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Authorization, X-API-Key, Content-Type"
    return response


@app.route("/api/events", methods=["GET", "OPTIONS"])
def api_events():
    if request.method == "OPTIONS":
        return _add_cors_headers(Response("", status=204))

    if not _check_calendar_api_key():
        return _add_cors_headers(jsonify({"error": "Neplatný nebo chybějící API klíč."})), 401

    start_date, end_date, include_flags, err = _parse_calendar_query_params(default_days_ahead=30)
    if err:
        return _add_cors_headers(jsonify({"error": err})), 400

    today = get_today_prague()
    raw_events = get_events_in_range(
        start_date=start_date,
        end_date=end_date,
        reference_date=today,
        **include_flags,
    )

    events = []
    for person, event_type, ev_date, days_until, years_count in raw_events:
        date_iso = ev_date.isoformat()
        end_iso = (ev_date + timedelta(days=1)).isoformat()
        events.append({
            "id": f"{event_type}-{person['id']}-{date_iso}",
            "person_id": person["id"],
            "person_name": person["name"],
            "person_email": person["email"],
            "event_type": event_type,
            "title": _format_calendar_event_title(person["name"], event_type, years_count),
            "date": date_iso,
            "start": date_iso,
            "end": end_iso,
            "allDay": True,
            "years_count": years_count,
            "days_until": days_until,
            "color": _CALENDAR_EVENT_COLORS.get(event_type, "#de401a"),
        })

    if request.args.get("format", "").strip().lower() == "fullcalendar":
        return _add_cors_headers(jsonify(events))

    return _add_cors_headers(jsonify({
        "timezone": "Europe/Prague",
        "range": {
            "start": start_date.isoformat(),
            "end": end_date.isoformat(),
        },
        "count": len(events),
        "events": events,
    }))


def _ics_escape(text: str) -> str:
    return (
        str(text or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


@app.route("/api/events.ics", methods=["GET"])
@app.route("/api/calendar.ics", methods=["GET"])
def api_events_ics():
    if not _check_calendar_api_key():
        return Response("Unauthorized: invalid or missing API key.\n", status=401, mimetype="text/plain")

    start_date, end_date, include_flags, err = _parse_calendar_query_params(default_days_ahead=365)
    if err:
        return Response(f"Bad Request: {err}\n", status=400, mimetype="text/plain")

    today = get_today_prague()
    raw_events = get_events_in_range(
        start_date=start_date,
        end_date=end_date,
        reference_date=today,
        **include_flags,
    )

    dtstamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//SPSUL//HappyBirthday Calendar API//CS",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:Narozeniny a svátky SPŠUL",
        "X-WR-TIMEZONE:Europe/Prague",
    ]

    category_map = {
        "birthday": "Narozeniny",
        "name_day": "Svátek",
        "job_anniversary": "Pracovní výročí",
    }

    for person, event_type, ev_date, _days_until, years_count in raw_events:
        dtstart = ev_date.strftime("%Y%m%d")
        dtend = (ev_date + timedelta(days=1)).strftime("%Y%m%d")
        uid = f"{event_type}-{person['id']}-{dtstart}@hb.spsul.cz"
        summary = _format_calendar_event_title(person["name"], event_type, years_count)
        desc = f"{person['name']} ({person['email']})"
        category = category_map.get(event_type, "Událost")

        lines.extend([
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"DTSTAMP:{dtstamp}",
            f"DTSTART;VALUE=DATE:{dtstart}",
            f"DTEND;VALUE=DATE:{dtend}",
            f"SUMMARY:{_ics_escape(summary)}",
            f"DESCRIPTION:{_ics_escape(desc)}",
            f"CATEGORIES:{_ics_escape(category)}",
            "TRANSP:TRANSPARENT",
            "END:VEVENT",
        ])

    lines.append("END:VCALENDAR")
    ics_body = "\r\n".join(lines) + "\r\n"
    resp = Response(ics_body, mimetype="text/calendar; charset=utf-8")
    resp.headers["Content-Disposition"] = "inline; filename=spsul-events.ics"
    return _add_cors_headers(resp)


# ---------------------------------------------------------------------------
# Microsoft Entra ID SSO & Profile Extraction
# ---------------------------------------------------------------------------
@app.route("/auth/entra")
def auth_entra():
    session.pop("admin_auth", None)
    if not is_entra_configured():
        flash("Přihlášení přes Microsoft Entra ID není na serveru nakonfigurováno.", "warning")
        return redirect(url_for("add_person"))
    redirect_uri = _get_entra_redirect_uri()
    return redirect(build_authorization_url(redirect_uri))


@app.route("/auth/callback")
def auth_callback():
    code = request.args.get("code")
    error = request.args.get("error_description") or request.args.get("error")
    if error:
        flash(f"Chyba při přihlášení přes Microsoft Entra ID: {error}", "error")
        return redirect(url_for("add_person"))
    if not code:
        flash("Chybí autorizační kód od Microsoft Entra ID.", "error")
        return redirect(url_for("add_person"))

    try:
        redirect_uri = _get_entra_redirect_uri()
        user_info = exchange_code_for_user_info(code, redirect_uri)
        email = user_info["email"]
        name = user_info["name"]
        dob = user_info["date_of_birth"]
        fdj = user_info["first_day_job"]

        # Auto-detect Czech name day from first name
        code_nd, _, _ = get_name_day_for_first_name(name)

        # Check if user is the admin (owner)
        owner_email = os.getenv("OWNER_EMAIL", "oslavnik@spsul.cz").strip().lower()
        if email.strip().lower() == owner_email:
            session["admin_auth"] = True
            session["user_email"] = email
            session["user_name"] = name
            session.pop("requires_completion", None)
            flash(f"Vítejte v administraci, {name}!", "success")
            return redirect(url_for("admin_dashboard"))

        # For any non-owner user, explicitly strip admin privileges
        session.pop("admin_auth", None)

        # Regular school employee logged in via Entra:
        existing_person = get_person_by_email(email)
        effective_dob = dob or (existing_person["date_of_birth"] if existing_person else None)
        effective_fdj = fdj or (existing_person["first_day_job"] if existing_person else None)
        effective_nd = (existing_person["name_day"] if existing_person and existing_person["name_day"] else None) or code_nd

        session["entra_user"] = {
            "email": email,
            "name": name,
            "date_of_birth": effective_dob or "",
            "first_day_job": effective_fdj or "",
            "name_day": effective_nd or "",
        }
        session["user_email"] = email
        session["user_name"] = name

        # If birth date or hire date is missing in Entra, force user to complete both!
        if not effective_dob or not effective_fdj:
            session["requires_completion"] = True
            flash(f"Vítejte, {name}! Váš školní účet Microsoft Entra ID nemá vyplněné datum narození a/nebo datum nástupu do zaměstnání. Doplňte prosím obě povinná pole níže pro dokončení aktivace.", "warning")
            return redirect(url_for("add_person"))

        # Both dates are present -> save directly as approved!
        add_or_update_person_entra(
            email=email,
            name=name,
            date_of_birth=effective_dob,
            first_day_job=effective_fdj,
            name_day=effective_nd,
            about_info=existing_person["about_info"] if existing_person else "",
            status="approved",
        )
        session.pop("requires_completion", None)
        flash(f"Vítejte, {name}! Váš profil je aktivní a e-mailová upozornění vám budou chodit.", "success")
        return redirect(url_for("verify_success"))
    except Exception as exc:
        flash(f"Chyba při zpracování účtu Microsoft Entra ID: {exc}", "error")
        return redirect(url_for("add_person"))


@app.route("/auth/demo-entra")
def auth_demo_entra():
    """Demo login for testing UX without a registered Azure AD app."""
    sample = {
        "email": "novakp@spsul.cz",
        "name": "Ing. Petr Novák",
        "date_of_birth": "1988-06-15",
        "first_day_job": "2020-09-01",
        "name_day": "22.02",
    }
    session["entra_user"] = sample
    session["user_email"] = sample["email"]
    session["user_name"] = sample["name"]
    add_or_update_person_entra(
        sample["email"], sample["name"], sample["date_of_birth"],
        sample["first_day_job"], sample["name_day"], "", status="approved"
    )
    flash("Údaje byly předvyplněny ze školního účtu Microsoft Entra ID (Demo: novakp@spsul.cz).", "info")
    return redirect(url_for("add_person"))


@app.route("/auth/clear-entra")
def auth_clear_entra():
    session.pop("entra_user", None)
    session.pop("user_email", None)
    session.pop("user_name", None)
    session.pop("admin_auth", None)
    session.pop("requires_completion", None)
    flash("Předvyplněné údaje byly vymazány.", "info")
    return redirect(url_for("add_person"))


# ---------------------------------------------------------------------------
# Public: verify email code
# ---------------------------------------------------------------------------
@app.route("/verify", methods=["GET", "POST"])
def verify_code():
    email = session.get("verify_email")
    if not email:
        flash("Žádné ověřování neprobíhá. Začněte prosím na formuláři.", "warning")
        return redirect(url_for("add_person"))

    if request.method == "POST":
        code = request.form.get("code", "").strip()
        person = verify_email_code(email, code)
        if not person:
            flash("Neplatný nebo expirovaný kód. Požádejte o nový zadáním údajů.", "error")
            return render_template("verify.html", email=email)

        mark_verified(person["id"])
        send_owner_notification(person["name"], person["email"])
        session.pop("verify_email", None)
        flash("E-mail byl úspěšně ověřen. Požadavek byl odeslán správci ke schválení.", "success")
        return redirect(url_for("verify_success"))

    return render_template("verify.html", email=email)


@app.route("/verify/success")
def verify_success():
    return render_template("verify_success.html")


# ---------------------------------------------------------------------------
# Admin & User Access Control
# ---------------------------------------------------------------------------
def admin_required(f):
    from functools import wraps
    @wraps(f)
    def decorated(*args, **kwargs):
        if not is_admin_session():
            session.pop("admin_auth", None)
            flash("Tato sekce je přístupná pouze pro administrátora aplikace (oslavnik@spsul.cz).", "error")
            return redirect(url_for("admin_request"))
        return f(*args, **kwargs)
    return decorated


@app.route("/logout", methods=["GET"])
def user_logout():
    session.clear()
    flash("Byli jste úspěšně odhlášeni.", "info")
    return redirect(url_for("add_person"))


@app.route("/admin", methods=["GET"])
def admin_request():
    if is_admin_session():
        return redirect(url_for("admin_dashboard"))
    session.pop("admin_auth", None)
    return render_template(
        "admin_request.html",
        entra_configured=is_entra_configured(),
    )


@app.route("/admin/request-code", methods=["POST"])
def admin_request_code():
    owner_email = os.getenv("OWNER_EMAIL", "oslavnik@spsul.cz")
    if not owner_email:
        flash("OWNER_EMAIL není nakonfigurováno na serveru.", "error")
        return redirect(url_for("admin_request"))

    alphabet = string.ascii_uppercase + string.digits
    code = "".join(secrets.choice(alphabet) for _ in range(8))
    create_admin_code(code, expires_minutes=15)
    send_admin_code(owner_email, code)

    flash(f"Jednorázový administrátorský kód byl odeslán na e-mail správce ({owner_email}).", "info")
    return redirect(url_for("admin_enter_code"))


@app.route("/admin/enter-code", methods=["GET", "POST"])
def admin_enter_code():
    if request.method == "POST":
        code = request.form.get("code", "").strip().upper()
        if verify_admin_code(code):
            owner_email = os.getenv("OWNER_EMAIL", "oslavnik@spsul.cz").strip().lower()
            session["admin_auth"] = True
            session["user_email"] = owner_email
            session["user_name"] = "Správce"
            flash("Přístup do administrace byl udělen.", "success")
            return redirect(url_for("admin_dashboard"))
        flash("Neplatný nebo expirovaný kód správce.", "error")
    return render_template("admin_enter_code.html")


def get_next_scheduled_run(settings: dict) -> str:
    if settings.get("auto_send_enabled") != "1":
        return "Automatické odesílání je pozastaveno"
    frequency = settings.get("send_frequency", "daily").strip().lower()
    send_time = settings.get("send_time", "08:00").strip()
    try:
        sh, sm = [int(x) for x in send_time.split(":")[:2]]
    except Exception:
        sh, sm = 8, 0

    now = get_now_prague()
    today = now.date()
    last_run = settings.get("last_run_date", "").strip()

    # Search up to 35 days in the future for the next occurrence
    for day_offset in range(35):
        cand_date = today + timedelta(days=day_offset)
        cand_dt = datetime(cand_date.year, cand_date.month, cand_date.day, sh, sm, tzinfo=now.tzinfo)

        # If checking today, must not have run yet today and must be after now
        if day_offset == 0:
            if last_run == today.strftime("%Y-%m-%d") or now >= cand_dt:
                continue

        if is_scheduled_day(frequency, cand_dt):
            days_names = ["Pondělí", "Úterý", "Středa", "Čtvrtek", "Pátek", "Sobota", "Neděle"]
            day_name = days_names[cand_date.weekday()]
            if day_offset == 0:
                return f"Dnes ({cand_date.strftime('%d. %m. %Y')} v {send_time})"
            elif day_offset == 1:
                return f"Zítra ({cand_date.strftime('%d. %m. %Y')} v {send_time})"
            else:
                return f"{day_name} {cand_date.strftime('%d. %m. %Y')} v {send_time}"

    return f"V nejbližším termínu v {send_time}"


@app.route("/admin/dashboard", methods=["GET"])
@admin_required
def admin_dashboard():
    pending = get_pending_approvals()
    all_people = get_all_people()
    settings = get_all_settings()
    now_cz = get_now_prague()
    return render_template(
        "admin_dashboard.html",
        pending=pending,
        all_people=all_people,
        settings=settings,
        scheduler_running=is_scheduler_running(),
        current_server_time=now_cz.strftime("%d. %m. %Y v %H:%M"),
        next_scheduled_run=get_next_scheduled_run(settings),
    )


@app.route("/admin/settings/notifications", methods=["POST"])
@admin_required
def admin_save_notification_settings():
    auto_send_enabled = "1" if request.form.get("auto_send_enabled") else "0"
    send_frequency = request.form.get("send_frequency", "daily").strip()
    send_time = request.form.get("send_time", "08:00").strip()
    days_ahead = request.form.get("days_ahead", "auto").strip()
    notify_birthdays = "1" if request.form.get("notify_birthdays") else "0"
    notify_namedays = "1" if request.form.get("notify_namedays") else "0"
    notify_anniversaries = "1" if request.form.get("notify_anniversaries") else "0"
    notify_on_event_day = "1" if request.form.get("notify_on_event_day") else "0"

    update_settings({
        "auto_send_enabled": auto_send_enabled,
        "send_frequency": send_frequency,
        "send_time": send_time,
        "days_ahead": days_ahead,
        "notify_birthdays": notify_birthdays,
        "notify_namedays": notify_namedays,
        "notify_anniversaries": notify_anniversaries,
        "notify_on_event_day": notify_on_event_day,
    })
    flash("Nastavení automatického odesílání e-mailů bylo úspěšně uloženo.", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/settings/test-send", methods=["POST"])
@admin_required
def admin_test_send():
    admin_email = session.get("user_email") or os.getenv("OWNER_EMAIL", "oslavnik@spsul.cz")
    success, msg, count = run_notification_dispatch(force=True, send_to_admin=admin_email)
    if success:
        flash(f"Zkušební odeslání: {msg}", "success")
    else:
        flash(f"Odeslání se nezdařilo: {msg}", "error")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/approve/<int:person_id>", methods=["POST"])
@admin_required
def admin_approve(person_id):
    person = get_person_by_id(person_id)
    if person:
        approve_person(person_id)
        flash(f"{person['name']} byl(a) úspěšně schválen(a).", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/reject/<int:person_id>", methods=["POST"])
@admin_required
def admin_reject(person_id):
    person = get_person_by_id(person_id)
    if person:
        reject_person(person_id)
        flash(f"{person['name']} byl(a) zamítnut(a).", "info")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/delete/<int:person_id>", methods=["POST"])
@admin_required
def admin_delete(person_id):
    person = get_person_by_id(person_id)
    if person:
        delete_person(person_id)
        flash(f"{person['name']} byl(a) úspěšně trvale odstraněn(a) z databáze.", "success")
    referrer = request.referrer or ""
    if "dashboard" in referrer:
        return redirect(url_for("admin_dashboard"))
    return redirect(url_for("list_people"))


@app.route("/admin/logout", methods=["GET"])
def admin_logout():
    session.clear()
    flash("Byli jste odhlášeni z administrace.", "info")
    return redirect(url_for("add_person"))


# ---------------------------------------------------------------------------
# Notifications & People (Admin Only)
# ---------------------------------------------------------------------------
@app.route("/people", methods=["GET"])
@admin_required
def list_people():
    people = get_all_people()
    return render_template("list_people.html", people=people)


def is_scheduled_day(frequency: str, now: datetime) -> bool:
    """
    Checks if today matches the configured schedule frequency:
    - 'daily': Every day
    - 'weekly': Mondays (weekday == 0)
    - 'monthly': 1st day of month (day == 1)
    - 'weekly_and_monthly': Mondays OR 1st day of month
    """
    freq = (frequency or "daily").strip().lower()
    if freq == "weekly":
        return now.weekday() == 0
    if freq == "monthly":
        return now.day == 1
    if freq == "weekly_and_monthly":
        return now.weekday() == 0 or now.day == 1
    return True


def run_notification_dispatch(force=False, override_days_ahead=None, send_to_admin=None):
    """
    Executes event notification dispatch based on configured app settings.
    If force=False, respects auto_send_enabled and checks if already run today.
    Returns (success: bool, message: str, sent_count: int).
    """
    settings = get_all_settings()
    auto_enabled = settings.get("auto_send_enabled") == "1"
    if not auto_enabled and not force:
        return False, "Automatické odesílání je v nastavení vypnuto.", 0

    frequency = settings.get("send_frequency", "daily").strip()

    if override_days_ahead is not None:
        days_ahead = int(override_days_ahead)
    else:
        raw_days_ahead = str(settings.get("days_ahead", "auto")).strip()
        if raw_days_ahead == "auto":
            if frequency in ("monthly", "weekly_and_monthly"):
                days_ahead = 31
            elif frequency == "weekly":
                days_ahead = 7
            else:
                days_ahead = 0
        else:
            try:
                days_ahead = int(raw_days_ahead)
            except ValueError:
                days_ahead = 0

    include_birthdays = settings.get("notify_birthdays") == "1"
    include_namedays = settings.get("notify_namedays") == "1"
    include_anniversaries = settings.get("notify_anniversaries") == "1"

    events = get_upcoming_events(
        days_ahead=days_ahead,
        include_birthdays=include_birthdays,
        include_namedays=include_namedays,
        include_anniversaries=include_anniversaries,
        reference_date=get_today_prague(),
    )
    approved = get_approved_people()

    recipient_events = defaultdict(list)
    skipped_self = 0
    for item in events:
        event_person, event_type, event_date, days_until = item[0], item[1], item[2], item[3]
        years_count = item[4] if len(item) > 4 else None

        ev_id = str(event_person.get("id", "")).strip()
        ev_email = (event_person.get("email") or "").strip().lower()
        ev_name = (event_person.get("name") or "").strip().lower()

        for recipient in approved:
            rec_id = str(recipient.get("id", "")).strip()
            rec_email = (recipient.get("email") or "").strip().lower()
            rec_name = (recipient.get("name") or "").strip().lower()

            # Strict self-exclusion check: ID, email, or name
            is_self = False
            if ev_id and rec_id and ev_id == rec_id:
                is_self = True
            elif ev_email and rec_email and ev_email == rec_email:
                is_self = True
            elif ev_name and rec_name and ev_name == rec_name:
                is_self = True

            if is_self:
                skipped_self += 1
                continue

            recipient_events[recipient["id"]].append({
                "recipient": recipient,
                "event_person": event_person,
                "event_type": event_type,
                "event_date": event_date,
                "days_until": days_until,
                "years_count": years_count,
            })

    sent_events = 0
    sent_recipients = 0
    sent_emails_set = set()

    for recipient_id, items in recipient_events.items():
        recipient = items[0]["recipient"]
        event_list = [
            {
                "person_name": it["event_person"]["name"],
                "person_email": it["event_person"].get("email"),
                "event_type": it["event_type"],
                "event_date": it["event_date"],
                "days_until": it["days_until"],
                "years_count": it.get("years_count"),
            }
            for it in items
        ]
        event_list.sort(key=lambda ev: (ev["days_until"], ev["person_name"]))
        send_event_notifications(
            recipient["email"],
            recipient.get("name", recipient["email"]),
            event_list,
        )
        sent_recipients += 1
        sent_events += len(event_list)
        sent_emails_set.add((recipient["email"] or "").strip().lower())

    # If send_to_admin is set (from test send button), send a preview copy if admin hasn't received one already
    if send_to_admin:
        admin_email_norm = str(send_to_admin).strip().lower()
        if admin_email_norm not in sent_emails_set:
            admin_event_list = [
                {
                    "person_name": it[0]["name"],
                    "person_email": it[0].get("email"),
                    "event_type": it[1],
                    "event_date": it[2],
                    "days_until": it[3],
                    "years_count": it[4] if len(it) > 4 else None,
                }
                for it in events
                # NEVER include admin's own events in the notification sent to admin!
                if (it[0].get("email") or "").strip().lower() != admin_email_norm
            ]
            if admin_event_list:
                admin_event_list.sort(key=lambda ev: (ev["days_until"], ev["person_name"]))
                send_event_notifications(
                    send_to_admin,
                    "Správce",
                    admin_event_list,
                )
                sent_recipients += 1
                sent_events += len(admin_event_list)
            elif force:
                # If all events in DB belonged to the admin themselves, send mock sample
                sample_events = [
                    {
                        "person_name": "Jan Novák (Ukázka)",
                        "person_email": "novak.ukazka@spsul.cz",
                        "event_type": "birthday",
                        "event_date": date.today(),
                        "days_until": 0,
                        "years_count": 40,
                    },
                    {
                        "person_name": "Marie Svobodová (Ukázka)",
                        "person_email": "svobodova.ukazka@spsul.cz",
                        "event_type": "job_anniversary",
                        "event_date": date.today(),
                        "days_until": 0,
                        "years_count": 10,
                    },
                ]
                send_event_notifications(
                    send_to_admin,
                    "Správce",
                    sample_events,
                )
                sent_recipients += 1
                sent_events += len(sample_events)

    now = get_now_prague()
    today_str = now.strftime("%Y-%m-%d")
    time_str = now.strftime("%d. %m. %Y v %H:%M")

    if sent_events > 0:
        status_msg = f"Odesláno {sent_events} oznámení pro {sent_recipients} příjemců (horizont: {days_ahead} dní, {time_str})"
    else:
        status_msg = f"Žádné události v horizontu {days_ahead} dní nenalezeny ({time_str})"

    set_setting("last_run_date", today_str)
    set_setting("last_run_time", time_str)
    set_setting("last_run_status", status_msg)

    return True, status_msg, sent_events


@app.route("/send-notifications", methods=["POST"])
@admin_required
def send_notifications():
    success, msg, count = run_notification_dispatch(force=True)
    flash(f"Upozornění byla odeslána: {msg}", "success")
    return redirect(url_for("list_people"))


def background_notification_scheduler():
    """
    Background daemon running in the Flask process.
    Checks periodically if it is time to dispatch notifications based on Europe/Prague time.
    Also handles day-of-event notifications (notify_on_event_day).
    """
    logger.info("Vlákno plánovače bylo nastartováno.")
    time.sleep(5)
    while True:
        try:
            settings = get_all_settings()
            if settings.get("auto_send_enabled") == "1":
                frequency = settings.get("send_frequency", "daily").strip()
                send_time = settings.get("send_time", "08:00").strip()
                notify_on_event_day = settings.get("notify_on_event_day", "1") == "1"
                last_run_date = settings.get("last_run_date", "").strip()

                now = get_now_prague()
                today_str = now.strftime("%Y-%m-%d")
                current_time_str = now.strftime("%H:%M")

                if last_run_date != today_str and current_time_str >= send_time:
                    is_main_run = is_scheduled_day(frequency, now)
                    if is_main_run:
                        logger.info(f"Spouštím hlavní {frequency} rozesílání oznámení ({current_time_str} Europe/Prague)...")
                        success, status_msg, sent_events = run_notification_dispatch(force=False)
                        logger.info(f"Výsledek automatického rozesílání: {status_msg}")
                    elif notify_on_event_day:
                        # Check if anyone has an event TODAY (days_ahead = 0)
                        today_events = get_upcoming_events(
                            days_ahead=0,
                            include_birthdays=settings.get("notify_birthdays") == "1",
                            include_namedays=settings.get("notify_namedays") == "1",
                            include_anniversaries=settings.get("notify_anniversaries") == "1",
                            reference_date=now.date(),
                        )
                        if today_events:
                            logger.info(f"Nalezeni dnešní oslavenci ({len(today_events)}). Spouštím ranní upozornění v den události...")
                            success, status_msg, sent_events = run_notification_dispatch(force=True, override_days_ahead=0)
                            logger.info(f"Výsledek upozornění v den události: {status_msg}")
                        else:
                            # No events today -> mark today as checked so we don't repeat query every 30s
                            set_setting("last_run_date", today_str)
                            set_setting("last_run_time", now.strftime("%d. %m. %Y v %H:%M"))
                            set_setting("last_run_status", f"Žádní dnešní oslavenci ({now.strftime('%d. %m. %Y v %H:%M')})")
        except Exception as exc:
            logger.error(f"Chyba v plánovači automatického rozesílání: {exc}", exc_info=True)
        time.sleep(30)


_scheduler_thread = None
_scheduler_lock = threading.Lock()


def is_scheduler_running() -> bool:
    global _scheduler_thread
    return _scheduler_thread is not None and _scheduler_thread.is_alive()


def start_scheduler():
    global _scheduler_thread
    with _scheduler_lock:
        if _scheduler_thread is None or not _scheduler_thread.is_alive():
            _scheduler_thread = threading.Thread(
                target=background_notification_scheduler,
                daemon=True,
                name="NotificationScheduler",
            )
            _scheduler_thread.start()
            logger.info("Plánovací vlákno (NotificationScheduler) bylo inicializováno.")


# Start background worker on initialization
if os.environ.get("WERKZEUG_RUN_MAIN") == "true" or os.environ.get("FLASK_DEBUG") != "1":
    start_scheduler()


if __name__ == "__main__":
    port = int(os.getenv("SERVER_PORT") or os.getenv("PORT") or 5001)
    debug = os.getenv("FLASK_DEBUG", "0") == "1"
    app.run(debug=debug, host="0.0.0.0", port=port)
