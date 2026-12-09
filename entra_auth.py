"""
Microsoft Entra ID (Azure AD) SSO and User Profile Extraction for SPŠUL.
Complies with SPŠUL Handbook standards (https://github.com/Jaqquca/spsul-handbook).
"""

import os
import re
import base64
import urllib.request
import urllib.parse
import json
import logging

logger = logging.getLogger("entra_auth")


def get_tenant_id() -> str:
    return (
        os.getenv("ENTRA_TENANT_ID")
        or os.getenv("AUTH_MICROSOFT_ENTRA_ID_TENANT_ID")
        or ""
    ).strip()


def get_client_id() -> str:
    return (
        os.getenv("ENTRA_CLIENT_ID")
        or os.getenv("AUTH_MICROSOFT_ENTRA_ID_ID")
        or ""
    ).strip()


def get_client_secret() -> str:
    return (
        os.getenv("ENTRA_CLIENT_SECRET")
        or os.getenv("AUTH_MICROSOFT_ENTRA_ID_SECRET")
        or ""
    ).strip()


def is_entra_configured() -> bool:
    tenant = get_tenant_id()
    client = get_client_id()
    if not tenant or not client:
        return False
    if "your-" in tenant or "your-" in client or "change-me" in client:
        return False
    return True


def build_authorization_url(redirect_uri: str, state: str = "entra_login") -> str:
    tenant = get_tenant_id() or "common"
    client_id = get_client_id()
    
    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "scope": "openid profile email User.Read",
        "state": state,
    }
    return f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize?{urllib.parse.urlencode(params)}"


_STUDENT_CLASS_REGEX = re.compile(r"^[1-4]\.?[a-z]{1,5}$", re.IGNORECASE)
_STUDENT_KEYWORDS = ("student", "studenti", "žák", "žáci", "zak", "zaci")


def is_student_account(groups: list, department: str = "", job_title: str = "") -> bool:
    """
    Detect whether an Entra ID user belongs to a student class/group
    (e.g. 2ITA, 3ITA, 2ITC, 1ITC, Studenti, Žáci) or has a student department/jobTitle.
    Also supports optional ENTRA_BLOCKED_GROUPS env var (comma-separated).
    """
    custom_raw = os.getenv("ENTRA_BLOCKED_GROUPS", "").strip()
    custom_patterns = [p.strip().lower() for p in custom_raw.split(",") if p.strip()]

    candidates = []
    for g in (groups or []):
        if g:
            candidates.append(str(g).strip())
    if department:
        candidates.append(str(department).strip())
    if job_title:
        candidates.append(str(job_title).strip())

    for val in candidates:
        low = val.lower()
        if _STUDENT_CLASS_REGEX.match(val):
            return True
        if any(kw in low for kw in _STUDENT_KEYWORDS):
            return True
        if any(pat == low or pat in low for pat in custom_patterns):
            return True
    return False


def _extract_id_token_groups(id_token: str) -> list:
    """Decode JWT id_token payload (without signature check, since received directly from Entra token endpoint)."""
    if not id_token or "." not in id_token:
        return []
    try:
        parts = id_token.split(".")
        if len(parts) < 2:
            return []
        payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")).decode("utf-8"))
        groups = payload.get("groups")
        if isinstance(groups, list):
            return [str(g).strip() for g in groups if g]
    except Exception:
        pass
    return []


def _fetch_member_of_groups(access_token: str) -> list:
    """Fetch group displayNames from Graph /me/memberOf (best-effort; skips gracefully on 403)."""
    groups = []
    url = "https://graph.microsoft.com/v1.0/me/memberOf?$select=id,displayName&$top=100"
    for _ in range(5):
        if not url:
            break
        req = urllib.request.Request(url)
        req.add_header("Authorization", f"Bearer {access_token}")
        req.add_header("Accept", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for entry in data.get("value") or []:
                name = entry.get("displayName")
                if name:
                    groups.append(str(name).strip())
            url = data.get("@odata.nextLink")
        except Exception as exc:
            logger.warning("Could not read /me/memberOf from Graph (check GroupMember.Read.All if needed): %s", exc)
            break
    return groups


def exchange_code_for_user_info(code: str, redirect_uri: str) -> dict:
    """
    Exchanges authorization code for tokens and calls Microsoft Graph /me.
    Returns extracted user profile (name, given_name, surname, email, birthday, hire_date, groups, is_student).
    """
    tenant = get_tenant_id() or "common"
    token_url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
    
    data = {
        "client_id": get_client_id(),
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "scope": "openid profile email User.Read",
    }
    
    secret = get_client_secret()
    if secret:
        data["client_secret"] = secret

    encoded_data = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(token_url, data=encoded_data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            token_res = json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        logger.error("Failed to exchange code for token: %s", exc)
        raise RuntimeError(f"Chyba při komunikaci s Microsoft Entra ID: {exc}")

    access_token = token_res.get("access_token")
    if not access_token:
        raise RuntimeError("Microsoft Entra ID nevrátil přístupový token.")

    # Call Microsoft Graph /me
    graph_url = "https://graph.microsoft.com/v1.0/me?$select=id,displayName,givenName,surname,mail,userPrincipalName,birthday,employeeHireDate,jobTitle,department"
    graph_req = urllib.request.Request(graph_url)
    graph_req.add_header("Authorization", f"Bearer {access_token}")
    graph_req.add_header("Accept", "application/json")

    try:
        with urllib.request.urlopen(graph_req, timeout=10) as response:
            user_data = json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        logger.error("Failed to fetch user data from Graph: %s", exc)
        raise RuntimeError(f"Chyba při čtení profilu z Microsoft Graph: {exc}")

    given_name = user_data.get("givenName") or ""
    surname = user_data.get("surname") or ""
    display_name = user_data.get("displayName") or f"{given_name} {surname}".strip()
    email = user_data.get("mail") or user_data.get("userPrincipalName") or ""
    birthday = user_data.get("birthday")  # e.g. "0000-03-19" or ISO date
    hire_date = user_data.get("employeeHireDate")
    job_title = user_data.get("jobTitle") or ""
    department = user_data.get("department") or ""

    groups = []
    groups.extend(_extract_id_token_groups(token_res.get("id_token", "")))
    groups.extend(_fetch_member_of_groups(access_token))
    student_flag = is_student_account(groups, department=department, job_title=job_title)

    def _normalize_entra_date(raw_val):
        if not raw_val:
            return None
        date_part = str(raw_val).split("T")[0].strip()
        parts = date_part.split("-")
        if len(parts) != 3:
            return None
        try:
            y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
            if y < 1920 or y > 2100:
                return None
            from datetime import date as _date
            _date(y, m, d)
            return f"{y:04d}-{m:02d}-{d:02d}"
        except ValueError:
            return None

    formatted_dob = _normalize_entra_date(birthday)
    formatted_hire = _normalize_entra_date(hire_date)

    return {
        "oid": user_data.get("id"),
        "name": display_name,
        "first_name": given_name,
        "last_name": surname,
        "email": email.lower(),
        "date_of_birth": formatted_dob,
        "first_day_job": formatted_hire,
        "groups": groups,
        "is_student": student_flag,
    }
