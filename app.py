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
    _format_event_label,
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
        allowed = {"add_person", "api_name_day", "api_events", "user_logout", "static"}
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


def _sanitize_real_date(raw_val, allow_future: bool = False):
    """
    Validate an ISO date string (YYYY-MM-DD) and reject placeholder dates like 0001-01-01.
    Returns normalized 'YYYY-MM-DD' string or None if missing/invalid.
    """
    if not raw_val:
        return None
    s = str(raw_val).split("T")[0].strip()
    try:
        parsed = date.fromisoformat(s)
    except ValueError:
        return None
    today = get_today_prague()
    if parsed.year < 1920 or parsed.year > today.year + 5:
        return None
    if not allow_future and parsed > today:
        return None
    return parsed.isoformat()


@app.route("/add", methods=["GET", "POST"])
def add_person():
    if is_admin_session():
        return redirect(url_for("list_people"))

    entra_user = session.get("entra_user", {})
    today_iso = get_today_prague().isoformat()

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        name = request.form.get("name", "").strip()
        raw_dob = request.form.get("date_of_birth", "").strip()
        raw_fdj = request.form.get("first_day_job", "").strip()
        name_day = request.form.get("name_day", "").strip() or None
        about_info = request.form.get("about_info", "").strip()
        notifications_enabled = 1 if request.form.get("notifications_enabled") else 0

        form_data = {
            "name": name,
            "email": email,
            "date_of_birth": raw_dob,
            "first_day_job": raw_fdj,
            "name_day": name_day or "",
            "about_info": about_info,
            "notifications_enabled": notifications_enabled,
        }

        def _render_error():
            return render_template(
                "add_person.html",
                entra_user=entra_user,
                entra_configured=is_entra_configured(),
                form_data=form_data,
                today_iso=today_iso,
                show_manual_form=True,
            )

        date_of_birth = _sanitize_real_date(raw_dob, allow_future=False)
        first_day_job = _sanitize_real_date(raw_fdj, allow_future=True)

        if not email or not name or not raw_dob or not raw_fdj or not name_day:
            flash("Všechny údaje (jméno, e-mail, datum narození, nástup do zaměstnání i datum svátku) jsou povinné. Pouze pole 'Něco o mně' je volitelné.", "error")
            return _render_error()

        if not date_of_birth:
            flash("Zadejte prosím platné datum narození (rok od 1920 do dneška).", "error")
            form_data["date_of_birth"] = ""
            return _render_error()

        if not first_day_job:
            flash("Zadejte prosím platné datum nástupu do zaměstnání (rok od 1920).", "error")
            form_data["first_day_job"] = ""
            return _render_error()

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
            return _render_error()

        # If user came from verified Entra login, update profile and activate
        if entra_user and entra_user.get("email") == email:
            add_or_update_person_entra(
                email, name, date_of_birth, first_day_job, name_day, about_info,
                status="approved", notifications_enabled=notifications_enabled,
            )
            session["entra_user"]["name"] = name
            session["entra_user"]["date_of_birth"] = date_of_birth or ""
            session["entra_user"]["first_day_job"] = first_day_job or ""
            session["entra_user"]["name_day"] = name_day or ""
            session["entra_user"]["about_info"] = about_info
            session["entra_user"]["notifications_enabled"] = notifications_enabled
            session["user_name"] = name
            session.pop("requires_completion", None)
            if notifications_enabled:
                flash("Váš profil byl úspěšně uložen! Oznámení o narozeninách a svátcích kolegů vám budou chodit automaticky.", "success")
            else:
                flash("Váš profil byl úspěšně uložen. E-mailová upozornění máte vypnutá.", "success")
            return redirect(url_for("verify_success"))

        # Manual entry -> require email verification code
        code = "".join(secrets.choice(string.digits) for _ in range(6))
        expires = (datetime.utcnow() + timedelta(hours=24)).isoformat()

        add_or_update_person(
            email, name, date_of_birth, first_day_job, name_day,
            about_info, code, expires, notifications_enabled=notifications_enabled,
        )

        send_verification_code(email, code)

        session["verify_email"] = email
        flash("Ověřovací kód byl odeslán na váš e-mail. Zkontrolujte prosím svoji doručenou poštu.", "info")
        return redirect(url_for("verify_code"))

    # On GET: load existing data from DB if user is signed in so nothing is lost on edit
    prefill_data = None
    lookup_email = (entra_user.get("email") or session.get("user_email") or "").strip().lower()
    if lookup_email:
        db_person = get_person_by_email(lookup_email)
        if db_person:
            db_notif = db_person.get("notifications_enabled")
            prefill_data = {
                "name": db_person.get("name") or entra_user.get("name") or "",
                "email": db_person.get("email") or lookup_email,
                "date_of_birth": _sanitize_real_date(db_person.get("date_of_birth"), allow_future=False) or entra_user.get("date_of_birth") or "",
                "first_day_job": _sanitize_real_date(db_person.get("first_day_job"), allow_future=True) or entra_user.get("first_day_job") or "",
                "name_day": db_person.get("name_day") or entra_user.get("name_day") or "",
                "about_info": db_person.get("about_info") or "",
                "notifications_enabled": 1 if db_notif is None else int(bool(db_notif)),
            }

    return render_template(
        "add_person.html",
        entra_user=entra_user,
        entra_configured=is_entra_configured(),
        form_data=prefill_data,
        today_iso=today_iso,
        show_manual_form=bool(prefill_data or (entra_user and entra_user.get("email"))),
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
# API: Export Approved People Data for External Calendar (Private, API Key required)
# ---------------------------------------------------------------------------
def get_effective_calendar_api_key():
    """
    Returns (api_key, source) where source is 'admin', 'env', or None.
    Prefers the key generated in the admin panel (app_settings), falling back to CALENDAR_API_KEY env var.
    """
    db_key = (get_setting("calendar_api_key") or "").strip()
    if db_key:
        return db_key, "admin"
    env_key = (os.getenv("CALENDAR_API_KEY") or "").strip()
    if env_key:
        return env_key, "env"
    return "", None


def _verify_calendar_api_key():
    """
    Verify calendar API key from DB settings or environment.
    Fails closed: if no key is configured, access is denied (503).
    Returns (ok: bool, status_code: int, error_msg: str | None).
    """
    expected, _source = get_effective_calendar_api_key()
    if not expected:
        return False, 503, "API není nakonfigurováno (chybí API klíč)."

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

    if not provided or not secrets.compare_digest(provided, expected):
        return False, 401, "Neplatný nebo chybějící API klíč."

    return True, 200, None


@app.route("/api/events", methods=["GET"])
@app.route("/api/people", methods=["GET"])
def api_events():
    ok, status_code, error_msg = _verify_calendar_api_key()
    if not ok:
        return jsonify({"error": error_msg}), status_code

    people = get_approved_people()
    data = [
        {
            "id": p["id"],
            "name": p["name"],
            "email": p["email"],
            "date_of_birth": p["date_of_birth"],
            "name_day": p["name_day"],
            "first_day_job": p["first_day_job"],
            "about_info": p["about_info"] or "",
        }
        for p in people
    ]

    return jsonify({
        "count": len(data),
        "people": data,
    })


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

        # Block student accounts (e.g. Entra groups 1ITA, 2ITA, 3ITA, 2ITC, 1ITC, Studenti, Žáci)
        if user_info.get("is_student"):
            session.pop("entra_user", None)
            session.pop("user_email", None)
            session.pop("user_name", None)
            session.pop("requires_completion", None)
            flash("Registrace a přihlášení jsou určeny pouze pro zaměstnance školy. Žákovské účty nemají do aplikace přístup.", "error")
            return redirect(url_for("add_person"))

        # Regular school employee logged in via Entra:
        existing_person = get_person_by_email(email)
        effective_name = (existing_person.get("name") if existing_person and existing_person.get("name") else None) or name
        effective_dob = (
            _sanitize_real_date(existing_person["date_of_birth"], allow_future=False) if existing_person else None
        ) or _sanitize_real_date(dob, allow_future=False)
        effective_fdj = (
            _sanitize_real_date(existing_person["first_day_job"], allow_future=True) if existing_person else None
        ) or _sanitize_real_date(fdj, allow_future=True)
        effective_nd = (existing_person["name_day"] if existing_person and existing_person["name_day"] else None) or code_nd
        effective_about = (existing_person.get("about_info") or "") if existing_person else ""
        raw_notif = existing_person.get("notifications_enabled") if existing_person else 1
        effective_notif = 1 if raw_notif is None else int(bool(raw_notif))

        session["entra_user"] = {
            "email": email,
            "name": effective_name,
            "date_of_birth": effective_dob or "",
            "first_day_job": effective_fdj or "",
            "name_day": effective_nd or "",
            "about_info": effective_about,
            "notifications_enabled": effective_notif,
        }
        session["user_email"] = email
        session["user_name"] = effective_name

        # If birth date or hire date is missing in Entra, force user to complete both!
        if not effective_dob or not effective_fdj:
            session["requires_completion"] = True
            flash(f"Vítejte, {effective_name}! Váš školní účet Microsoft Entra ID nemá vyplněné datum narození a/nebo datum nástupu do zaměstnání. Doplňte prosím obě povinná pole níže pro dokončení aktivace.", "warning")
            return redirect(url_for("add_person"))

        # Both dates are present -> save directly as approved!
        add_or_update_person_entra(
            email=email,
            name=effective_name,
            date_of_birth=effective_dob,
            first_day_job=effective_fdj,
            name_day=effective_nd,
            about_info=effective_about,
            status="approved",
            notifications_enabled=effective_notif,
        )
        session.pop("requires_completion", None)
        flash(f"Vítejte, {effective_name}! Váš profil je aktivní a e-mailová upozornění vám budou chodit.", "success")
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


def _format_days_until_cz(days_until: int) -> str:
    if days_until == 0:
        return "Dnes! 🎉"
    if days_until == 1:
        return "Zítra"
    if days_until in (2, 3, 4):
        return f"Za {days_until} dny"
    return f"Za {days_until} dní"


def _get_closest_events(reference_date: date):
    """Return list of closest upcoming event dicts (all events sharing the minimum days_until)."""
    upcoming = get_upcoming_events(
        days_ahead=366,
        include_birthdays=True,
        include_namedays=True,
        include_anniversaries=True,
        reference_date=reference_date,
    )
    if not upcoming:
        return []

    min_days = min(item[3] for item in upcoming)
    closest = []
    for person, event_type, ev_date, days_until, years_count in upcoming:
        if days_until != min_days:
            continue
        closest.append({
            "person_name": person["name"],
            "person_email": person["email"],
            "event_type": event_type,
            "event_label": _format_event_label({
                "event_type": event_type,
                "years_count": years_count,
            }),
            "date_formatted": ev_date.strftime("%d. %m. %Y"),
            "days_until": days_until,
            "when_label": _format_days_until_cz(days_until),
            "years_count": years_count,
        })
    return closest


@app.route("/admin/dashboard", methods=["GET"])
@admin_required
def admin_dashboard():
    pending = get_pending_approvals()
    all_people = get_all_people()
    settings = get_all_settings()
    now_cz = get_now_prague()
    closest_events = _get_closest_events(now_cz.date())
    api_key, api_key_source = get_effective_calendar_api_key()
    api_events_url = url_for("api_events", _external=True)
    proto = request.headers.get("X-Forwarded-Proto", "").lower()
    if proto == "https" or (not api_events_url.startswith("http://localhost") and not api_events_url.startswith("http://127.0.0.1")):
        api_events_url = api_events_url.replace("http://", "https://", 1)
    return render_template(
        "admin_dashboard.html",
        pending=pending,
        all_people=all_people,
        settings=settings,
        closest_events=closest_events,
        scheduler_running=is_scheduler_running(),
        current_server_time=now_cz.strftime("%d. %m. %Y v %H:%M"),
        next_scheduled_run=get_next_scheduled_run(settings),
        calendar_api_key=api_key,
        calendar_api_key_source=api_key_source,
        api_events_url=api_events_url,
    )


@app.route("/admin/settings/api-key/generate", methods=["POST"])
@admin_required
def admin_generate_api_key():
    new_key = "hb_" + secrets.token_urlsafe(32)
    set_setting("calendar_api_key", new_key)
    flash("Nový API klíč byl vygenerován a aktivován. Zkopírujte si jej do externí aplikace.", "success")
    return redirect(url_for("admin_dashboard"))


@app.route("/admin/settings/api-key/revoke", methods=["POST"])
@admin_required
def admin_revoke_api_key():
    set_setting("calendar_api_key", "")
    env_key = (os.getenv("CALENDAR_API_KEY") or "").strip()
    if env_key:
        flash("API klíč ze správy byl odstraněn. Pozor: na serveru je stále nastaven záložní CALENDAR_API_KEY v .env.", "warning")
    else:
        flash("API klíč byl odstraněn. Přístup k /api/events je nyní zablokován.", "info")
    return redirect(url_for("admin_dashboard"))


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
            rec_notif = recipient.get("notifications_enabled")
            if rec_notif is not None and not int(rec_notif):
                continue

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
