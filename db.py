import os
import sqlite3
from datetime import datetime, timedelta, date

import czech_calendar

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip("'\"")
                    if k not in os.environ:
                        os.environ[k] = v

# Falls back to SQLite next to this file (/home/container/birthdays.db on Pterodactyl)
_DEFAULT_SQLITE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "birthdays.db")
DB_URL = os.getenv("DATABASE_URL") or f"sqlite:///{_DEFAULT_SQLITE_PATH}"
USE_SQLITE = DB_URL.startswith("sqlite")

if not USE_SQLITE:
    try:
        import psycopg2
        import psycopg2.extras
    except ImportError:
        # Fallback to local SQLite if psycopg2 is not installed in current Python env
        USE_SQLITE = True
        DB_URL = f"sqlite:///{_DEFAULT_SQLITE_PATH}"


def _sqlite_dict_row(cursor, row):
    return {col[0]: value for col, value in zip(cursor.description, row)}


class _SqliteCursor:
    """Adapts the PostgreSQL-style SQL used in this module to SQLite."""

    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, sql, params=()):
        sql = sql.replace("%s", "?").replace(
            "SERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT"
        )
        return self._cursor.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._cursor, name)


def get_connection():
    if USE_SQLITE:
        conn = sqlite3.connect(DB_URL[len("sqlite:///"):])
        conn.row_factory = _sqlite_dict_row
        return conn
    conn = psycopg2.connect(DB_URL)
    return conn


def _dict_cursor(conn):
    """Return a cursor that yields rows as dicts."""
    if USE_SQLITE:
        return _SqliteCursor(conn.cursor())
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def init_db():
    conn = get_connection()
    c = _dict_cursor(conn)
    c.execute(
        "CREATE TABLE IF NOT EXISTS people ("
        "id SERIAL PRIMARY KEY, "
        "email TEXT UNIQUE NOT NULL, "
        "name TEXT NOT NULL, "
        "date_of_birth TEXT, "
        "first_day_job TEXT, "
        "name_day TEXT, "
        "about_info TEXT, "
        "notifications_enabled INTEGER DEFAULT 1, "
        "status TEXT DEFAULT 'pending_verification', "
        "verification_code TEXT, "
        "code_expires_at TEXT, "
        "created_at TEXT NOT NULL, "
        "updated_at TEXT NOT NULL)"
    )
    if USE_SQLITE:
        c.execute("PRAGMA table_info(people)")
        existing_cols = {row["name"] for row in c.fetchall()}
        if "notifications_enabled" not in existing_cols:
            c.execute("ALTER TABLE people ADD COLUMN notifications_enabled INTEGER DEFAULT 1")
    else:
        c.execute("ALTER TABLE people ADD COLUMN IF NOT EXISTS notifications_enabled INTEGER DEFAULT 1")
    c.execute(
        "CREATE TABLE IF NOT EXISTS admin_codes ("
        "id SERIAL PRIMARY KEY, "
        "code_hash TEXT NOT NULL, "
        "used INTEGER DEFAULT 0, "
        "expires_at TEXT NOT NULL, "
        "created_at TEXT NOT NULL)"
    )
    c.execute(
        "CREATE TABLE IF NOT EXISTS czech_name_days ("
        "id SERIAL PRIMARY KEY, "
        "month INTEGER NOT NULL, "
        "day INTEGER NOT NULL, "
        "names TEXT NOT NULL, "
        "search_names TEXT NOT NULL)"
    )
    c.execute(
        "CREATE TABLE IF NOT EXISTS app_settings ("
        "key TEXT PRIMARY KEY, "
        "value TEXT NOT NULL, "
        "updated_at TEXT NOT NULL)"
    )
    conn.commit()

    # Populate czech_name_days table if empty
    c.execute("SELECT COUNT(*) AS cnt FROM czech_name_days")
    row = c.fetchone()
    count = row["cnt"] if row else 0
    if count == 0:
        for m, d, names in czech_calendar.CZECH_NAME_DAYS:
            search_names = czech_calendar.remove_diacritics(names)
            c.execute(
                "INSERT INTO czech_name_days (month, day, names, search_names) "
                "VALUES (%s, %s, %s, %s)",
                (m, d, names, search_names),
            )
        conn.commit()

    conn.close()


def get_name_day_for_first_name(name):
    """
    Returns (code 'DD.MM', formatted 'D. M.', names '...') for the person's first name,
    or (None, None, None) if not found.
    """
    matches = czech_calendar.find_name_day(name)
    if matches:
        return matches[0]["code"], matches[0]["formatted"], matches[0]["names"]
    return None, None, None


def normalize_name_day(val):
    """Normalizes name day string to 'DD.MM' format."""
    if not val:
        return None
    val = str(val).strip()
    if "." in val:
        try:
            parts = val.split(".")
            return f"{int(parts[0]):02d}.{int(parts[1]):02d}"
        except Exception:
            return val
    elif "-" in val:
        try:
            parts = val.split("-")
            return f"{int(parts[1]):02d}.{int(parts[0]):02d}"
        except Exception:
            return val
    return val


def get_name_day_info(code_or_month, day=None):
    """Returns official names for a date, e.g. code='19.03' (DD.MM), '03-19' (MM-DD), or month=3, day=19."""
    if day is None and isinstance(code_or_month, str):
        s = code_or_month.strip()
        if "." in s:
            try:
                d_str, m_str = s.split(".")[:2]
                day, month = int(d_str), int(m_str)
            except Exception:
                return None
        elif "-" in s:
            try:
                m_str, d_str = s.split("-")[:2]
                month, day = int(m_str), int(d_str)
            except Exception:
                return None
        else:
            return None
    elif isinstance(code_or_month, int) and day is not None:
        month = code_or_month
    else:
        return None

    conn = get_connection()
    c = _dict_cursor(conn)
    c.execute("SELECT names FROM czech_name_days WHERE month = %s AND day = %s", (month, day))
    row = c.fetchone()
    conn.close()
    return row["names"] if row else None


def add_or_update_person(email, name, date_of_birth, first_day_job, name_day, about_info, verification_code, code_expires_at, notifications_enabled=1):
    conn = get_connection()
    c = _dict_cursor(conn)
    now = now_iso()
    notif_val = 1 if notifications_enabled else 0

    # Normalize or auto-detect Czech name day (DD.MM)
    if name_day:
        name_day = normalize_name_day(name_day)
    else:
        auto_code, _, _ = get_name_day_for_first_name(name)
        if auto_code:
            name_day = auto_code

    c.execute("SELECT id FROM people WHERE email = %s", (email,))
    existing = c.fetchone()
    if existing:
        c.execute(
            "UPDATE people SET name = %s, date_of_birth = %s, first_day_job = %s, "
            "name_day = %s, about_info = %s, notifications_enabled = %s, status = 'pending_verification', "
            "verification_code = %s, code_expires_at = %s, updated_at = %s "
            "WHERE email = %s",
            (name, date_of_birth, first_day_job, name_day, about_info, notif_val,
             verification_code, code_expires_at, now, email),
        )
        person_id = existing["id"]
    else:
        c.execute(
            "INSERT INTO people (email, name, date_of_birth, first_day_job, name_day, "
            "about_info, notifications_enabled, status, verification_code, code_expires_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, 'pending_verification', %s, %s, %s, %s) "
            "RETURNING id",
            (email, name, date_of_birth, first_day_job, name_day, about_info, notif_val,
             verification_code, code_expires_at, now, now),
        )
        person_id = c.fetchone()["id"]
    conn.commit()
    conn.close()
    return person_id


def add_or_update_person_entra(email, name, date_of_birth, first_day_job, name_day, about_info, status="approved", notifications_enabled=1):
    """
    Adds or updates a person verified via Microsoft Entra ID SSO.
    Email verification is skipped as Entra accounts are pre-authenticated.
    """
    conn = get_connection()
    c = _dict_cursor(conn)
    now = now_iso()
    notif_val = 1 if notifications_enabled else 0

    # Normalize or auto-detect Czech name day (DD.MM)
    if name_day:
        name_day = normalize_name_day(name_day)
    else:
        auto_code, _, _ = get_name_day_for_first_name(name)
        if auto_code:
            name_day = auto_code

    c.execute("SELECT id, status FROM people WHERE email = %s", (email,))
    existing = c.fetchone()
    if existing:
        new_status = "approved" if existing["status"] == "approved" else status
        c.execute(
            "UPDATE people SET name = %s, date_of_birth = %s, first_day_job = %s, "
            "name_day = %s, about_info = %s, notifications_enabled = %s, status = %s, "
            "verification_code = NULL, code_expires_at = NULL, updated_at = %s "
            "WHERE email = %s",
            (name, date_of_birth, first_day_job, name_day, about_info, notif_val,
             new_status, now, email),
        )
        person_id = existing["id"]
    else:
        c.execute(
            "INSERT INTO people (email, name, date_of_birth, first_day_job, name_day, "
            "about_info, notifications_enabled, status, verification_code, code_expires_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NULL, NULL, %s, %s) "
            "RETURNING id",
            (email, name, date_of_birth, first_day_job, name_day, about_info, notif_val,
             status, now, now),
        )
        person_id = c.fetchone()["id"]
    conn.commit()
    conn.close()
    return person_id


def get_person_by_email(email):
    conn = get_connection()
    c = _dict_cursor(conn)
    c.execute("SELECT * FROM people WHERE email = %s", (email,))
    row = c.fetchone()
    conn.close()
    return row


def get_person_by_id(person_id):
    conn = get_connection()
    c = _dict_cursor(conn)
    c.execute("SELECT * FROM people WHERE id = %s", (person_id,))
    row = c.fetchone()
    conn.close()
    return row


def verify_code(email, code):
    person = get_person_by_email(email)
    if not person:
        return None
    if person["status"] != "pending_verification":
        return None
    if person["verification_code"] != code:
        return None
    if person["code_expires_at"]:
        try:
            expires = datetime.fromisoformat(person["code_expires_at"])
        except ValueError:
            return None
        if datetime.utcnow() > expires:
            return None
    return person


def mark_verified(person_id):
    conn = get_connection()
    c = _dict_cursor(conn)
    now = now_iso()
    c.execute(
        "UPDATE people SET status = 'pending_approval', verification_code = NULL, "
        "code_expires_at = NULL, updated_at = %s WHERE id = %s",
        (now, person_id),
    )
    conn.commit()
    conn.close()

def get_all_people():
    conn = get_connection()
    c = _dict_cursor(conn)
    c.execute("SELECT * FROM people ORDER BY name")
    rows = c.fetchall()
    conn.close()
    return rows


def get_approved_people():
    conn = get_connection()
    c = _dict_cursor(conn)
    c.execute("SELECT * FROM people WHERE status = 'approved' ORDER BY name")
    rows = c.fetchall()
    conn.close()
    return rows


def approve_person(person_id):
    conn = get_connection()
    c = _dict_cursor(conn)
    now = now_iso()
    c.execute(
        "UPDATE people SET status = 'approved', updated_at = %s WHERE id = %s",
        (now, person_id),
    )
    conn.commit()
    conn.close()


def reject_person(person_id):
    conn = get_connection()
    c = _dict_cursor(conn)
    now = now_iso()
    c.execute(
        "UPDATE people SET status = 'rejected', updated_at = %s WHERE id = %s",
        (now, person_id),
    )
    conn.commit()
    conn.close()


def delete_person(person_id):
    """Permanently delete a person from the database."""
    conn = get_connection()
    c = _dict_cursor(conn)
    c.execute("DELETE FROM people WHERE id = %s", (person_id,))
    conn.commit()
    conn.close()


DEFAULT_SETTINGS = {
    "auto_send_enabled": "1",
    "send_frequency": "daily",
    "send_time": "08:00",
    "days_ahead": "auto",
    "notify_birthdays": "1",
    "notify_namedays": "1",
    "notify_anniversaries": "1",
    "notify_on_event_day": "1",
    "last_run_date": "",
    "last_run_time": "",
    "last_run_status": "Zatím nespuštěno",
}


def get_all_settings():
    conn = get_connection()
    c = _dict_cursor(conn)
    c.execute("SELECT key, value FROM app_settings")
    rows = c.fetchall()
    conn.close()
    settings = dict(DEFAULT_SETTINGS)
    for r in rows:
        settings[r["key"]] = r["value"]
    return settings


def get_setting(key, default=None):
    conn = get_connection()
    c = _dict_cursor(conn)
    c.execute("SELECT value FROM app_settings WHERE key = %s", (key,))
    row = c.fetchone()
    conn.close()
    if row:
        return row["value"]
    return DEFAULT_SETTINGS.get(key, default)


def set_setting(key, value):
    conn = get_connection()
    c = _dict_cursor(conn)
    now = now_iso()
    c.execute("SELECT key FROM app_settings WHERE key = %s", (key,))
    if c.fetchone():
        c.execute("UPDATE app_settings SET value = %s, updated_at = %s WHERE key = %s", (str(value), now, key))
    else:
        c.execute("INSERT INTO app_settings (key, value, updated_at) VALUES (%s, %s, %s)", (key, str(value), now))
    conn.commit()
    conn.close()


def update_settings(settings_dict):
    for k, v in settings_dict.items():
        set_setting(k, v)


def _safe_annual_date(year, month, day):
    """Return date(year, month, day), falling back to Feb 28 for Feb 29 in non-leap years."""
    try:
        return date(year, month, day)
    except ValueError:
        if month == 2 and day == 29:
            return date(year, 2, 28)
        raise


def _parse_name_day_month_day(raw_value):
    """Parse name_day string ('DD.MM' or 'MM-DD') into (month, day) ints, or (None, None)."""
    s = str(raw_value or "").strip()
    if "." in s:
        day, month = s.split(".")[:2]
    elif "-" in s:
        month, day = s.split("-")[:2]
    else:
        return None, None
    return int(month), int(day)


def get_events_in_range(
    start_date,
    end_date,
    include_birthdays=True,
    include_namedays=True,
    include_anniversaries=True,
    reference_date=None,
):
    """
    Return all approved people's events falling within [start_date, end_date] (inclusive).
    Each item is (person_dict, event_type, event_date, days_until, years_count).
    """
    if reference_date is not None:
        today = reference_date
    else:
        try:
            from zoneinfo import ZoneInfo
            today = datetime.now(ZoneInfo("Europe/Prague")).date()
        except Exception:
            today = date.today()

    if end_date < start_date:
        return []

    results = []
    people = get_approved_people()
    years = range(start_date.year, end_date.year + 1)

    for p in people:
        events = []
        if include_birthdays and p["date_of_birth"]:
            try:
                dob = date.fromisoformat(p["date_of_birth"])
                for y in years:
                    ev_date = _safe_annual_date(y, dob.month, dob.day)
                    if start_date <= ev_date <= end_date:
                        age = y - dob.year
                        events.append(("birthday", ev_date, (ev_date - today).days, age))
            except ValueError:
                pass

        if include_namedays and p["name_day"]:
            try:
                month, day = _parse_name_day_month_day(p["name_day"])
                if month and day:
                    for y in years:
                        ev_date = _safe_annual_date(y, month, day)
                        if start_date <= ev_date <= end_date:
                            events.append(("name_day", ev_date, (ev_date - today).days, None))
            except (ValueError, AttributeError):
                pass

        if include_anniversaries and p["first_day_job"]:
            try:
                fdj = date.fromisoformat(p["first_day_job"])
                for y in years:
                    ev_date = _safe_annual_date(y, fdj.month, fdj.day)
                    if start_date <= ev_date <= end_date:
                        years_anniv = y - fdj.year
                        events.append(("job_anniversary", ev_date, (ev_date - today).days, years_anniv))
            except ValueError:
                pass

        for event_type, event_date, days_until, years_count in events:
            results.append((dict(p), event_type, event_date, days_until, years_count))

    results.sort(key=lambda item: (item[2], item[0].get("name", ""), item[1]))
    return results


def get_upcoming_events(days_ahead=30, include_birthdays=True, include_namedays=True, include_anniversaries=True, reference_date=None):
    if reference_date is not None:
        today = reference_date
    else:
        try:
            from zoneinfo import ZoneInfo
            today = datetime.now(ZoneInfo("Europe/Prague")).date()
        except Exception:
            today = date.today()
    cutoff = today + timedelta(days=days_ahead)
    return get_events_in_range(
        start_date=today,
        end_date=cutoff,
        include_birthdays=include_birthdays,
        include_namedays=include_namedays,
        include_anniversaries=include_anniversaries,
        reference_date=today,
    )

def create_admin_code(plain_code, expires_minutes=15):
    from werkzeug.security import generate_password_hash
    conn = get_connection()
    c = _dict_cursor(conn)
    code_hash = generate_password_hash(plain_code, method="pbkdf2:sha256")
    expires = (datetime.utcnow() + timedelta(minutes=expires_minutes)).isoformat()
    created = now_iso()
    c.execute(
        "INSERT INTO admin_codes (code_hash, used, expires_at, created_at) "
        "VALUES (%s, 0, %s, %s) RETURNING id",
        (code_hash, expires, created),
    )
    code_id = c.fetchone()["id"]
    conn.commit()
    conn.close()
    return code_id


def verify_admin_code(plain_code):
    from werkzeug.security import check_password_hash
    conn = get_connection()
    c = _dict_cursor(conn)
    c.execute(
        "SELECT * FROM admin_codes "
        "WHERE used = 0 AND expires_at > %s "
        "ORDER BY created_at DESC LIMIT 1",
        (now_iso(),),
    )
    row = c.fetchone()
    if not row:
        conn.close()
        return False
    if not check_password_hash(row["code_hash"], plain_code):
        conn.close()
        return False
    c.execute("UPDATE admin_codes SET used = 1 WHERE id = %s", (row["id"],))
    conn.commit()
    conn.close()
    return True


def get_pending_approvals():
    conn = get_connection()
    c = _dict_cursor(conn)
    c.execute(
        "SELECT * FROM people WHERE status = 'pending_approval' ORDER BY created_at DESC"
    )
    rows = c.fetchall()
    conn.close()
    return rows


def now_iso():
    return datetime.utcnow().isoformat()