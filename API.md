# HappyBirthday API Documentation

Private HTTP JSON API for exporting approved staff data (birthdays, Czech name days, and work anniversaries) to external applications and calendars.

---

## Configuration & Authentication

The export API is **private and fail-closed**. To enable it, either:

1. **Generate an API key in the Admin Panel** (`/admin` → *API pro externí kalendář* → *Vygenerovat API klíč*), **or**
2. Set `CALENDAR_API_KEY` in your server's `.env` file (used as fallback if no key is generated in the admin panel):

```env
CALENDAR_API_KEY=your-strong-random-api-key
```

> If no key is configured in either place, the API refuses all requests with `503 Service Unavailable`.

### Passing the API Key

You can authenticate requests using any of the following methods (headers are recommended in production so keys do not appear in web server access logs):

1. **`X-API-Key` header (recommended)**
   ```http
   X-API-Key: your-strong-random-api-key
   ```
2. **`Authorization` Bearer header**
   ```http
   Authorization: Bearer your-strong-random-api-key
   ```
3. **Query parameter** (`api_key` or `token`)
   ```text
   GET /api/events?api_key=your-strong-random-api-key
   ```

---

## Endpoints

### 1. Export All Approved People

Returns every approved person in the database along with their birthday, name day, and work start date. Pending, unverified, and rejected records are excluded.

- **URL:** `/api/events` (alias: `/api/people`)
- **Method:** `GET`
- **Auth:** Required (`CALENDAR_API_KEY`)

#### Success Response (`200 OK`)

```json
{
  "count": 2,
  "people": [
    {
      "id": 10,
      "name": "Jan Novák",
      "email": "jan.novak@spsul.cz",
      "date_of_birth": "1991-12-15",
      "name_day": "24.06",
      "first_day_job": "2020-09-01",
      "about_info": "Učitel IT"
    },
    {
      "id": 11,
      "name": "Petra Dvořáková",
      "email": "petra.dvorakova@spsul.cz",
      "date_of_birth": "1988-02-29",
      "name_day": "17.08",
      "first_day_job": "2021-12-05",
      "about_info": ""
    }
  ]
}
```

#### Field Reference

| Field | Type | Format / Notes |
| --- | --- | --- |
| `count` | `integer` | Number of people returned in `people`. |
| `people[].id` | `integer` | Unique database ID of the person. |
| `people[].name` | `string` | Full name. |
| `people[].email` | `string` | School email address. |
| `people[].date_of_birth` | `string \| null` | ISO date `YYYY-MM-DD` (e.g. `1991-12-15`). |
| `people[].name_day` | `string \| null` | Czech format `DD.MM` (e.g. `24.06`). |
| `people[].first_day_job` | `string \| null` | Work start date at SPŠUL in `YYYY-MM-DD`. |
| `people[].about_info` | `string` | Optional bio text (empty string `""` if not provided). |

#### Error Responses

| Status | Meaning | Example Body |
| --- | --- | --- |
| `401 Unauthorized` | Missing or invalid API key. | `{"error": "Neplatný nebo chybějící API klíč."}` |
| `503 Service Unavailable` | `CALENDAR_API_KEY` is not configured on the server. | `{"error": "API není nakonfigurováno (chybí CALENDAR_API_KEY)."}` |

#### Usage Examples

**cURL:**
```bash
curl -sS -H "X-API-Key: your-strong-random-api-key" \
  https://hb.spsul.cz/api/events
```

**Python (`requests`):**
```python
import requests

resp = requests.get(
    "https://hb.spsul.cz/api/events",
    headers={"X-API-Key": "your-strong-random-api-key"},
    timeout=10,
)
resp.raise_for_status()
people = resp.json()["people"]
```

**JavaScript / Node.js (`fetch`):**
```javascript
const res = await fetch("https://hb.spsul.cz/api/events", {
  headers: {
    "X-API-Key": "your-strong-random-api-key",
  },
});
if (!res.ok) throw new Error(`HTTP ${res.status}`);
const { count, people } = await res.json();
```

---

### 2. Czech Name Day Lookup (Internal Form Helper)

Used by the registration form to auto-detect Czech name days from a person's name.

- **URL:** `/api/name-day?name=<name>`
- **Method:** `GET`
- **Auth:** None (public lookup against the Czech name-day calendar)

**Example:** `GET /api/name-day?name=Tomáš`
```json
{
  "found": true,
  "code": "07.03",
  "formatted": "7. března",
  "names": "Tomáš",
  "matches": [
    {
      "code": "07.03",
      "formatted": "7. března",
      "names": "Tomáš"
    }
  ]
}
```
