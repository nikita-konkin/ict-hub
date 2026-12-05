# HTTP API

A token-authenticated JSON API lets scripts and AI agents run converters, follow
jobs, see what is already computed, download results and check service health
over plain HTTP — no SSH access to the server. It lives under `/api/v1`, returns
JSON in `snake_case` and timestamps in ISO 8601 UTC.

Production runs at `http://10.0.0.130:8081`.

## Getting a token

1. Log in to the web UI.
2. Open **Account → API tokens** (the key icon at the bottom of the sidebar).
3. Enter a name and click **Create token**.
4. Copy the token **now** — it is shown only once. Only its SHA-256 hash is
   stored, so it can never be shown again.

Keep the token in an environment variable and never in a repository:

```bash
export ICT_HUB_TOKEN="ict_..."
```

Every request below authenticates with:

```bash
curl -H "Authorization: Bearer $ICT_HUB_TOKEN" ...
```

A token acts as the user who created it: it keeps that user's converter and page
permissions, and can be revoked from the same Account page. Revoked tokens and
tokens of deactivated users are rejected with `401`.

## Endpoints

### `GET /api/v1/health`

Service state: app version, Docker reachability, the number of running jobs,
whether the data indexer and the analysis backend respond, and disk usage of
every configured data root whose container path exists.

```bash
curl -H "Authorization: Bearer $ICT_HUB_TOKEN" http://10.0.0.130:8081/api/v1/health
```

```json
{
  "version": "dev",
  "docker": {"reachable": true, "error": null},
  "running_jobs": 3,
  "data_indexer": {"reachable": true, "error": null},
  "analysis_backend": {"reachable": true, "error": null},
  "disks": [
    {
      "name": "abstec_native",
      "container_path": "/mnt/abstec-native-out",
      "host_path": "/data/abstec-native-out",
      "total": 984222310400,
      "used": 512174161920,
      "free": 472048148480,
      "free_percent": 47.96,
      "low": false
    }
  ]
}
```

`low` is `true` when free space is under 10%.

### `GET /api/v1/converters`

The converters this user may run, with the parameters the API accepts. Each
parameter has the form key, type, default, whether it is required, the help text
and the options. Form fields that are not CLI flags (such as `root_subpath` and
`dataset_profile`) are included.

```bash
curl -H "Authorization: Bearer $ICT_HUB_TOKEN" http://10.0.0.130:8081/api/v1/converters
```

```json
{
  "converters": [
    {
      "name": "abstec-native",
      "label": "AbsTEC Native",
      "description": "...",
      "params": [
        {"key": "site", "type": "text", "default": "", "required": false, "help": "...", "options": null},
        {"key": "time_step_hours", "type": "text", "default": "0.5", "required": false, "help": "...", "options": null}
      ]
    }
  ]
}
```

### `POST /api/v1/jobs`

Start a job. `params` use the same keys as the web form.

```bash
curl -X POST \
  -H "Authorization: Bearer $ICT_HUB_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"converter": "abstec-native", "params": {"site": "yosh", "year": "2023", "days": "060-090", "time_step_hours": "0.5"}}' \
  http://10.0.0.130:8081/api/v1/jobs
```

Returns `201` with the job. Validation errors return `400` with the `FormError`
message; a converter the user may not run returns `403`; a Docker failure returns
`502` and includes the job id.

### `GET /api/v1/jobs`

List jobs with the same visibility as `/history` (admins see all, others only
their own). Filters: `converter`, `status`, `station` (matches the `site`
parameter, case-insensitive), `year`, plus `limit` (default 50, maximum 500) and
`offset`.

```bash
curl -H "Authorization: Bearer $ICT_HUB_TOKEN" \
  "http://10.0.0.130:8081/api/v1/jobs?converter=abstec-native&station=yosh&limit=20"
```

Returns `{"items": [...], "total": 42}`.

### `GET /api/v1/jobs/{id}`

One job: id, converter, status, exit code, start and finish times, owner
username, params, input note, output path, latest progress percent, error
messages from `job_error` events, the last 50 log lines, and links to itself and
its log.

```bash
curl -H "Authorization: Bearer $ICT_HUB_TOKEN" http://10.0.0.130:8081/api/v1/jobs/123
```

Unknown or another user's job returns `404` for non-admins.

### `GET /api/v1/jobs/{id}/log`

The log as `text/plain`, newest lines last. `tail` defaults to 500 lines and is
capped at 20000.

```bash
curl -H "Authorization: Bearer $ICT_HUB_TOKEN" \
  "http://10.0.0.130:8081/api/v1/jobs/123/log?tail=200"
```

### `POST /api/v1/jobs/{id}/stop`

Stop a running job, with the same rules as the HTML stop.

```bash
curl -X POST -H "Authorization: Bearer $ICT_HUB_TOKEN" \
  http://10.0.0.130:8081/api/v1/jobs/123/stop
```

### `GET /api/v1/availability`

Per-day booleans of what is already computed for a station and year. `days` is an
optional inclusive range (`060-090`) or comma list; omitted, it covers the whole
year.

```bash
curl -H "Authorization: Bearer $ICT_HUB_TOKEN" \
  "http://10.0.0.130:8081/api/v1/availability?station=yosh&year=2023&days=060-090"
```

```json
{
  "station": "yosh",
  "year": "2023",
  "days": {
    "060": {"tecsuite_dat": true, "abstec_native": false, "abstec_legacy": true, "abstec_parquet": false}
  },
  "warnings": []
}
```

An unreachable source yields `null` for its field and a note in `warnings`.

## Downloading results

Results are downloaded through the existing analysis proxy, which also accepts
the token. Data endpoints accept `format=csv` and `format=xlsx`:

```bash
curl -H "Authorization: Bearer $ICT_HUB_TOKEN" \
  "http://10.0.0.130:8081/analysis/api/absoltec/raw/range?year=2023&doy_start=60&doy_end=90&station=yosh&format=xlsx" \
  -o tec_yosh_2023_060_090.xlsx
```

## Worked example: TEC for YOSH, March 2023, 30-minute step

Days `060`–`090` of 2023 for station `yosh`, computed at a 0.5-hour step and
downloaded as Excel.

```bash
TOKEN="$ICT_HUB_TOKEN"
BASE="http://10.0.0.130:8081"
AUTH="Authorization: Bearer $TOKEN"

# 1. Health and availability.
curl -H "$AUTH" "$BASE/api/v1/health"
curl -H "$AUTH" "$BASE/api/v1/availability?station=yosh&year=2023&days=060-090"

# 2. If any day shows "tecsuite_dat": false, run TEC-suite for the missing
#    RINEX days first (this example runs the whole March range).
curl -X POST -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"converter": "tec-suite", "params": {"root_subpath": "/2023_original", "days": "60-90"}}' \
  "$BASE/api/v1/jobs"

# 3. Reconstruct AbsolTEC with a 0.5-hour step.
curl -X POST -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"converter": "abstec-native", "params": {"site": "yosh", "year": "2023", "days": "060-090", "time_step_hours": "0.5"}}' \
  "$BASE/api/v1/jobs"

# 4. Poll the returned job id until status is "success" (or "failed").
curl -H "$AUTH" "$BASE/api/v1/jobs/123"

# 5. Convert the native output to Parquet for those days.
curl -X POST -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"converter": "dat-parquet-handler", "params": {"direction": "dat-to-parquet", "dataset_profile": "abstec-native", "day_from": "60", "day_to": "90"}}' \
  "$BASE/api/v1/jobs"

# 6. Download the result as Excel.
curl -H "$AUTH" \
  "$BASE/analysis/api/absoltec/raw/range?year=2023&doy_start=60&doy_end=90&station=yosh&format=xlsx" \
  -o tec_yosh_2023_060_090.xlsx
```
