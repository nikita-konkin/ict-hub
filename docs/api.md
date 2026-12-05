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
tokens of deactivated users are rejected with `401`. While an account must change
its password, its tokens get `403` until the new password is set in the web UI.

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

Per-day booleans of what is already computed for a station and year. `station`
is the marker code of at least 4 characters (`yosh`), and it also matches folders
that extend it, such as `yosh0600`. `days` is an optional inclusive range
(`060-090`) or comma list; omitted, it covers the whole year.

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

### `GET /api/v1/analysis/{path}`

Results from the analysis backend, the same data the Analysis page shows. The
path and query go to the backend unchanged, so every endpoint listed on that
page works here. Data endpoints accept `format=csv` and `format=xlsx`. The token
needs the Analysis page permission, otherwise the answer is `403`, and it is not
passed on to the backend.

```bash
curl -H "Authorization: Bearer $ICT_HUB_TOKEN" \
  "http://10.0.0.130:8081/api/v1/analysis/absoltec/raw/range?year=2023&doy_start=60&doy_end=90&station=yosh&format=xlsx" \
  -o tec_yosh_2023_060_090.xlsx
```

The browser proxy at `/analysis/api/...` still serves the web UI, but it accepts
only a logged-in session, not a token.

## Worked example: TEC for YOSH, March 2023, 30-minute step

Days `060`–`090` of 2023 for station `yosh`, computed at a 0.5-hour step and
downloaded as Excel. Each step waits for the previous job, because it reads that
job's output. The script needs `curl` and `jq`.

```bash
BASE="http://10.0.0.130:8081"
AUTH="Authorization: Bearer $ICT_HUB_TOKEN"

start_job() {
  curl -s -X POST -H "$AUTH" -H "Content-Type: application/json" -d "$1" "$BASE/api/v1/jobs" | jq -r .id
}

wait_job() {
  while :; do
    job=$(curl -s -H "$AUTH" "$BASE/api/v1/jobs/$1")
    status=$(echo "$job" | jq -r .status)
    [ "$status" = "running" ] || break
    sleep 60
  done
  echo "job $1: $status"
  [ "$status" = "success" ] || { echo "$job" | jq .errors; return 1; }
}

# 1. Health and what is already computed.
curl -s -H "$AUTH" "$BASE/api/v1/health" | jq .
curl -s -H "$AUTH" "$BASE/api/v1/availability?station=yosh&year=2023&days=060-090" | jq .

# 2. TEC-suite for the RINEX days of March (skip if every day has "tecsuite_dat": true).
wait_job "$(start_job '{"converter": "tec-suite", "params": {"root_subpath": "/2023_original", "days": "60-90"}}')"

# 3. AbsolTEC reconstruction with a 0.5-hour step.
wait_job "$(start_job '{"converter": "abstec-native", "params": {"site": "yosh", "year": "2023", "days": "060-090", "time_step_hours": "0.5"}}')"

# 4. The 2023 native output of those days to Parquet, which the download reads.
wait_job "$(start_job '{"converter": "dat-parquet-handler", "params": {"direction": "dat-to-parquet", "dataset_profile": "abstec-native", "root_subpath": "/2023", "day_from": "60", "day_to": "90"}}')"

# 5. The result as Excel (format=csv gives CSV).
curl -H "$AUTH" \
  "$BASE/api/v1/analysis/absoltec/raw/range?year=2023&doy_start=60&doy_end=90&station=yosh&format=xlsx" \
  -o tec_yosh_2023_060_090.xlsx
```
