# donapt API

## 1. API overview

donapt uses two types of APIs:

- **donapt API (section 2):** communication between the web interface and the backend.
- **External APIs (section 3):** communication between the backend and external services.

## 2. donapt API

### 2.1. General characteristics

The browser uses the donapt API to manage sessions, select locations, process assessments and retrieve reports.

- Base path: `/api/v1`.
- Protocol: HTTPS.
- Request bodies: UTF-8 JSON (`application/json`), up to 65,536 bytes.
- Responses: JSON, empty body (204) or PDF.
- Unknown body fields, duplicate JSON keys, invalid types and non-finite numbers are rejected.
- Automatic FastAPI documentation (`/docs`, `/redoc`, `/openapi.json`) is disabled.

Routes and request schemas are defined in `backend/web/routes.py` and `backend/web/forms.py`. Common error responses are defined in `backend/app.py`.


### 2.2. Request and response headers

| Request header | Purpose |
| --- | --- |
| `Cookie: __Host-donapt` | Identifies the visitor. |
| `Origin` | Required for POST requests. When supplied, it must match the configured HTTPS origin. |
| `X-Tab-Id` | Identifies the browser tab. Required for session creation and access to session data. |
| `X-CSRF-Token` | Returned when the session opens. Required for POST requests to the matching active session. |
| `Idempotency-Key` | Prevents duplicate assessment submissions. Required for start and resubmit requests. |

Tab, session, evaluation, attempt, clarification, search and location reference IDs contain 32 lowercase hexadecimal characters. Idempotency keys contain 1–128 letters, digits, hyphens or underscores.

All backend responses include `Cache-Control: no-store` and `X-Request-Id`.

### 2.3. Endpoints

All paths below are relative to `/api/v1`, except the root path (`/`). Location search, confirmation and assessment endpoints require an active session. Session updates also require the matching session, except an outdated abandonment request. Examples use test data and identifiers.

#### 2.3.1. Application and session

| Method and path | Request | Successful response |
| --- | --- | --- |
| `GET /` | None | 200: application HTML. |
| `GET /` | `X-Donapt-Bootstrap: 1` | 204: issues or renews the browser cookie for 30 days. |
| `GET /availability` | Browser cookie | 204: daily usage and budget checks passed. Does not check processing capacity. |
| `POST /session` | Browser cookie and tab ID; no body or CSRF token | 201: new session; 200: existing session for the same tab. Returns `interaction_id` and `csrf_token` (strings). |
| `POST /session/heartbeat` | Query: optional `activity`; no body | 204: updates activity time in the applicable states. |
| `POST /session/abandon` | JSON: `interaction_id` | 204: closes the matching session, or does nothing if the ID no longer matches. |

The browser cookie is Secure, HttpOnly, SameSite=Lax, with path `/`. Static resources are served from `/static/` and `/assets/`.

For `/session/heartbeat`, a request indicating that the interface is still open:

- `activity=automatic` (default): updates activity for an open form or completed report.
- `activity=explicit`: also updates activity for cancelled, failed, unable-to-assess and paused assessments.

Neither value extends the time limit for an unanswered model clarification.

#### 2.3.2. Location

| Method and path | Request | Successful response |
| --- | --- | --- |
| `GET /countries` | None; no active session required | 200: `countries` array of objects with string fields `code` and `name`, ordered by name. |
| `GET /locations` | Query: `country` (two-letter country code), `q` (3–200 characters after trimming) | 200: `search_id` and `candidates` array. |
| `POST /locations/confirm` | JSON: `search_id`, `candidate_id` (positive integer) | 200: `location_ref` and `display` object containing the selected candidate. |

Example location search response (illustrative data):

```json
{
  "search_id": "22222222222222222222222222222222",
  "candidates": [
    {
      "id": 12345,
      "name": "Bilbao",
      "country_code": "ES",
      "country": "Spain",
      "admin1": "Basque Country",
      "admin2": "Bizkaia"
    }
  ]
}
```

`admin1` and `admin2` may be null. The candidates array may be empty. Confirmation must use a candidate from a retained search in the current session. The session keeps up to five searches with results. A confirmed location reference remains valid in that session even if its original search is removed.

#### 2.3.3. Assessment

| Method and path | Request body | Purpose |
| --- | --- | --- |
| `POST /evaluations` | Submission (section 2.4) | Start an assessment. |
| `GET /evaluations/{id}` | None | Read its current state. |
| `POST /evaluations/{id}/clarifications/{clarification_id}/answer` | `attempt_id`, `choice`, optional `model` | Answer the current model clarification. |
| `POST /evaluations/{id}/retry` | `attempt_id` | Retry a failed or paused assessment, or return the current state. |
| `POST /evaluations/{id}/resubmit` | Submission and `attempt_id` | Submit the reviewed form again. |
| `POST /evaluations/{id}/cancel` | `attempt_id` | Cancel the current attempt, or return the result if processing has finished. |

These endpoints return the assessment state (section 2.5). Start, clarification answer, retry and resubmit return HTTP 202 if processing is running, or HTTP 200 otherwise. Their `Location` response header contains the current assessment status path. Status and cancellation return HTTP 200.

Use the current `id` and `attempt_id` returned by the backend. New action requests targeting an outdated attempt are rejected. After a connection failure, repeat an uncertain start or resubmit with the same idempotency key and submission data.

For resubmit, unchanged failed or paused assessments continue from saved state. Changed inputs or a finished cancellation require a new assessment. Other unchanged results are returned without starting new work. Resubmit is rejected while cancellation is pending or when changed inputs conflict with active processing.

The model clarification answer accepts:

| `choice` | `model` |
| --- | --- |
| `detected` | Required; exact model name from the returned options. |
| `other` | Required; a new complete model name or version. |
| `unknown` | Omitted or null. |

Model names must be nonblank strings of up to 200 characters. Repeated equivalent model names and answers to a clarification that is no longer pending are rejected.

#### 2.3.4. Report

| Method and path | Successful response |
| --- | --- |
| `GET /evaluations/{id}/report` | 200: report JSON (section 2.6). |
| `GET /evaluations/{id}/report.pdf` | 200: PDF binary data. |

Both endpoints require a completed assessment in the active session. The PDF response includes `Content-Type: application/pdf` and a `Content-Disposition` attachment filename following the pattern `donapt_<manufacturer>_<model>_<YYYY-MM-DD>.pdf`. A PDF failure does not invalidate the report JSON.

### 2.4. Assessment submission

The start and resubmit endpoints accept the following fields:

| Field | Type and requirement |
| --- | --- |
| `form` | Required object containing the fields below. |
| `location_ref` | String or null; may be omitted. |
| `utc_offset_minutes` | Required integer, -840 to 840; local time minus UTC in minutes. |
| `attempt_id` | Required string only for resubmit. |

If supplied, the location reference must belong to the current session and match the submitted country and locality.

#### Form fields

All fields are required unless stated otherwise. The answer values are the strings `yes`, `no` and `unknown`.

| Field | Accepted values |
| --- | --- |
| `manufacturer`, `model` | Nonblank strings, up to 200 characters each. |
| `equipment_condition` | `new`, `used_functional`, `used_with_faults_or_nonfunctional`, `used_unknown_functionality`, `unknown`. |
| `country` | Two-letter country code from the country catalogue. |
| `locality` | Nonblank string, up to 200 characters. |
| `electricity_supply` | `reliable`, `occasional_outages`, `frequent_outages`, `none`, `unknown`. |
| `main_source` | `grid`, `generator`, `solar`, `combination`, `other`, `unknown`. |
| `voltage` | Optional positive finite number in volts; null or omitted if unknown. |
| `frequency` | Optional positive finite number in hertz; null or omitted if unknown. |
| `backup_power` | Yes/No/Unknown. |
| `indoor_temperature_control` | Yes/No/Unknown. |
| `indoor_humidity_control` | Yes/No/Unknown. |
| `clean_water` | Yes/No/Unknown. |
| `cleaning_disinfection` | Yes/No/Unknown. |
| `sterilization` | Yes/No/Unknown. |
| `technical_maintenance` | Yes/No/Unknown. |
| `trained_staff` | Yes/No/Unknown. |
| `equipment_notes`, `facility_notes` | Optional strings, up to 5,000 characters each; default to empty strings. |

If `electricity_supply` is `none`, omit `main_source`, `voltage`, `frequency` and `backup_power`. Otherwise, `main_source` and `backup_power` are required.

Example submission using fictitious equipment:

```json
{
  "form": {
    "manufacturer": "Acme",
    "model": "X100",
    "equipment_condition": "new",
    "country": "ES",
    "locality": "Bilbao",
    "electricity_supply": "none",
    "indoor_temperature_control": "unknown",
    "indoor_humidity_control": "unknown",
    "clean_water": "yes",
    "cleaning_disinfection": "yes",
    "sterilization": "no",
    "technical_maintenance": "no",
    "trained_staff": "yes"
  },
  "location_ref": null,
  "utc_offset_minutes": 60
}
```

### 2.5. Assessment state

Successful assessment processing responses contain three string fields: `id` (evaluation ID), `attempt_id` (current attempt ID) and `state`. Additional fields depend on the state.

| State | Meaning | Additional fields |
| --- | --- | --- |
| `running` | Processing in progress. | `poll_after_ms` |
| `awaiting_clarification` | Waiting for model confirmation. | `clarification` |
| `completed` | Report ready. | `report_url` |
| `unable_to_assess` | No usable assessment from the available evidence. | — |
| `failed` | Technical failure. | — |
| `cancelled` | Cancellation requested or completed. | `cancellation_pending`; `poll_after_ms` while pending |
| `paused` | Processing stopped by usage or budget control. | `usage_error` |

| Additional field | Type and value |
| --- | --- |
| `poll_after_ms` | Integer; 2,000 milliseconds before the next status request. |
| `clarification` | Object with `id` (string) and `options` (array of objects containing a `model` string). |
| `cancellation_pending` | Boolean; true while the worker is still stopping. |
| `usage_error` | `assessment_limit` or `assessment_unavailable`. |
| `report_url` | String; relative path to the report JSON. |

Example HTTP 202 response:

```json
{
  "id": "44444444444444444444444444444444",
  "attempt_id": "33333333333333333333333333333333",
  "state": "running",
  "poll_after_ms": 2000
}
```

Poll the status endpoint while running or while cancellation is pending. An abandoned or expired assessment returns HTTP 404. Status polling updates activity only during running work or pending cancellation. Report requests update activity for completed assessments.

### 2.6. Report response

The report JSON contains the following fields:

| Field | Type and content |
| --- | --- |
| `manufacturer`, `model` | Strings; equipment identification. |
| `equipment_type` | String; equipment type or Not confirmed. |
| `reported_condition` | String; reported equipment condition. |
| `equipment_description` | String or null. |
| `location` | String; locality and country. |
| `outcome` | String; overall outcome. |
| `assessment_summary` | String; main conclusions. |
| `notice` | String; assessment notice. |
| `categories` | Array of objects with `name` (string) and `findings` (array). |
| `recommended_actions` | Array of strings. |
| `sources` | Array of objects with `title` and `url` (strings). |

Each finding contains four strings: `name`, `status`, `equipment_requirements` and `assessment`.

Report outcomes: `Incompatibilities identified`, `Further assessment required`, `No incompatibilities identified`.

Finding statuses: `Compatible`, `Incompatible`, `Potential risk`, `Not confirmed`.

Categories without findings are omitted. The assessment date appears in the PDF, not in the report JSON.

### 2.7. Error responses

HTTP errors use the following JSON structure. Assessment states such as `failed` and `paused` are not HTTP errors.

```json
{
  "error": {
    "code": "invalid_input",
    "request_id": "55555555555555555555555555555555",
    "field_errors": {
      "manufacturer": "required"
    }
  }
}
```

`field_errors` is optional. The request ID matches the `X-Request-Id` response header.

| HTTP | Error code | Meaning |
| --- | --- | --- |
| 400 | `malformed_json` | Invalid JSON request body. |
| 400 | `invalid_tab_id`, `invalid_idempotency_key` | Missing or invalid identifier or key. |
| 403 | `invalid_origin`, `invalid_browser_cookie`, `invalid_csrf` | Invalid origin, browser cookie or session token. |
| 404 | `not_found` | Resource not found, expired or not owned by the session/tab. |
| 405 | `method_not_allowed` | Unsupported HTTP method for the route. |
| 409 | `session_in_use` | Active session belongs to another tab. |
| 409 | `location_search_unavailable` | Location search is no longer available. |
| 409 | `location_reference_invalid` | Invalid location reference or form mismatch. |
| 409 | `idempotency_conflict` | Submission key reused with different data. |
| 409 | `evaluation_conflict` | Request conflicts with the current assessment. |
| 409 | `stale_attempt` | Attempt ID is outdated. |
| 409 | `clarification_not_pending` | Clarification can no longer be answered. |
| 409 | `assessment_stopping` | Cancellation is still pending. |
| 409 | `report_unavailable` | No completed report. |
| 413 | `payload_too_large` | Request body exceeds 65,536 bytes. |
| 415 | `unsupported_media_type` | JSON request body has the wrong content type. |
| 422 | `invalid_input` | Invalid body, query or path parameter. |
| 429 | `assessment_limit` | Daily assessment limit reached or insufficient monthly budget. |
| 503 | `assessment_unavailable` | Usage or budget database unavailable. |
| 503 | `processing_capacity` | All assessment processing slots occupied. |
| 503 | `location_unavailable` | Location search service unavailable. |
| 500 | `pdf_unavailable` | PDF generation failed. |
| 500 | `internal_error` | Unexpected backend error. |

Generic HTTP errors may also use `rate_limited` (429), `temporarily_unavailable` (503) or `http_error` (other HTTP errors).

Field error codes: `required`, `too_long`, `invalid_value`, `invalid_number`, `unknown_field`, `hidden_field`, `unexpected_field`, `repeated_model`.

## 3. External APIs

All external API requests are sent by the backend over HTTPS. External API credentials are not sent to the browser.

### 3.1. OpenAI

Base URL: `https://api.openai.com/v1`

Authentication: API key in the `Authorization: Bearer` header.

| Endpoint | Request | Response |
| --- | --- | --- |
| `POST /responses` | Model, instructions, input, reasoning effort, output token limit and response schema. Web legal review may also include the function for requesting additional pages and the retrieved page content. | Generated output, response status and token usage. |
| `POST /responses/input_tokens` | Input and relevant model configuration. | Input token count. |

Response storage and streaming are disabled.

### 3.2. Exa

Base URL: `https://api.exa.ai`

Authentication: API key in the `x-api-key` header.

| Endpoint | Request | Response |
| --- | --- | --- |
| `POST /search` | `query`, `type: lite`, `numResults: 10`. | Search results containing document or website URLs, and search cost information when available. |

### 3.3. Open-Meteo

Requests do not require API credentials in the current configuration.

| API | Endpoint | Purpose |
| --- | --- | --- |
| Geocoding | `GET https://geocoding-api.open-meteo.com/v1/search` | Obtain location suggestions. |
| Historical Weather | `GET https://archive-api.open-meteo.com/v1/archive` | Obtain historical outdoor climate data. |

#### 3.3.1. Geocoding

Request parameters:

| Parameter | Value |
| --- | --- |
| `name` | Locality entered by the user. |
| `countryCode` | Selected country code. |
| `count` | 20 |
| `language` | `en` |
| `format` | `json` |

The backend uses the returned location IDs, names, country information, administrative areas, coordinates and elevation.

#### 3.3.2. Historical Weather

Request parameters:

| Parameter | Value |
| --- | --- |
| `latitude`, `longitude` | Confirmed location coordinates. |
| `start_date`, `end_date` | Historical assessment period. |
| `hourly` | `temperature_2m,relative_humidity_2m` |
| `models` | `era5_land` |
| `timezone` | `GMT` |
| `temperature_unit` | `celsius` |
| `timeformat` | `iso8601` |

The response contains hourly timestamps, temperature values, relative humidity values and measurement units.

### 3.4. Firebase

The backend uses Firebase Authentication to obtain an ID token and Cloud Firestore to access usage records.

#### 3.4.1. Authentication

Endpoint: `POST https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword`

- Query parameter: Firebase API key (`key`).
- Request body: `email`, `password` and `returnSecureToken: true`.
- Response: `idToken` and `expiresIn` are used by the backend.

#### 3.4.2. Cloud Firestore

Base URL: `https://firestore.googleapis.com/v1/projects/{project_id}/databases/(default)`

Authentication: Firebase ID token in the `Authorization: Bearer` header.

| Endpoint | Request | Response |
| --- | --- | --- |
| `POST /documents:batchGet` | Document identifiers. | Existing or missing document records. |
| `POST /documents:commit` | Document updates and conditions that must pass before committing. | Commit result. |
| `POST /documents:runQuery` | Structured query for expired budget reservations. | Matching reservation records. |
