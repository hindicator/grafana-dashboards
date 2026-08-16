# Session handoff — App Logs on ClickHouse

**Last updated:** 2026-08-16 (session 2)
**Design rationale:** `docs/superpowers/specs/2026-08-13-clickhouse-app-logs-design.md`

---

## 0. DONE — the split-window repair is complete

The DELETE ran 2026-08-16 with user authorisation. **943,088 duplicate rows
removed.** Final state:

```
still_unparsed = 0    missing_sev = 0    total = 3,683,716
```

Pre-delete total was 4,625,781; 4,625,781 − 943,088 = 3,682,693, and the small
excess over that is live ingestion during the operation. The dashboard no
longer double-counts and **no panel needs re-checking for doubling**.

Verified beyond the row count, because a matching total does not prove the
right rows went:

- **Zero exact duplicates** on `(Timestamp, Body, Pod, Container)` inside the
  repair window. This mattered because the DELETE keys on the CRI wrapper and
  therefore *structurally cannot* catch a doubled INSERT — corrected copies
  have a stripped `Body`. Confirmed with a **positive control**: the same query
  grouped by `Pod` alone finds 219 groups / 948,011 excess, so it does detect
  repetition. A zero from a check that cannot fail would have proved nothing.
- **Two volume spikes investigated, both legitimate.** `2026-08-14 10:00` =
  59,935 against ~13K neighbours, and `2026-08-16 09:00` = 130,377 against
  18,000. Both are `riven-runner` at 81% (48,725/59,935 and 105,691/130,377) —
  CI burst traffic. The 08-16 spike is exactly when infra#490 merged and
  Pulumi ran. Not repair artifacts.

---

## 1. What shipped this session

| Item | State |
|---|---|
| Alloy `ServiceName` fix | **PR open** — [infra#491](https://github.com/riven-ai/infra/pull/491) |
| Token-search case bug | **Fixed** — [grafana-dashboards#1](https://github.com/hindicator/grafana-dashboards/pull/1) |
| Dashboard in Grafana | **Imported**, uid `app-logs-clickhouse`, version 2 |
| ConfigMap provisioning | **Committed, PR held** — infra `feat/grafana-app-logs-dashboard` |
| Old Loki dashboard | Trashed → `~/.Trash/app_logs_dashboard-loki-20260816.json` |
| Split-window repair | **Complete** — 943,088 dupes deleted, 0 residual |

### The search bug — worth knowing about

`hasToken` is **case-sensitive**. Searching `error` missed the 316 lines
spelling it `ERROR`; searching `ERROR` missed the 2,093 spelling it `error`.
Nothing signalled the omission — it just returned fewer rows.

`hasTokenCaseInsensitive` looks like the fix and is worse: `EXPLAIN indexes=1`
shows it **drops the `tokenbf_v1` skip index entirely** (no `Skip` step,
882/882 granules) and full-scans.

The shipped fix ORs the three realistic spellings — keeps the index (`Skip`
present, 666/880 granules) and matches `hasTokenCaseInsensitive`'s hit count
**exactly** (26,952 both), because real loggers only spell a word lower/UPPER/
Title. `lower()`/`upper()`/`initcap()` over a literal constant-fold *before*
index analysis, which is what lets the index survive.

Verified end-to-end through `/api/ds/query`: `error`, `ERROR`, `Error`, `eRRoR`
all return an identical 2,134 rows.

---

## 2. The one thing still unverified — visual rendering

Frame shape **is** verified through Grafana's `/api/ds/query` (not raw
ClickHouse), so the datasource layer is exercised as the panels use it:

- Logs panel emits `preferredVisualisationType: "logs"` with `timestamp`/
  `body`/`level` correctly typed. `format: 2` works.
- Timeseries returns `timeseries-wide` with one series per level
  (DEBUG/ERROR/INFO/TRACE/WARN). The long-form `SeverityText AS metric` works.
- Filter dimensions decomposed individually: window 271,672 → service 9,924 →
  namespace/level 4,174 → stream 4,174. Each predicate does what it claims.

Additionally verified after the §0 delete:

- **Grafana's stored model is byte-identical to source.** Fetched back via
  `GET /api/dashboards/uid/app-logs-clickhouse` and diffed panel-by-panel:
  `type`, `rawSql`, `format`, `fieldConfig` and `options` all match, and all 6
  variables survived. Import did not mangle anything, so whatever renders will
  render from exactly the config in `gen_dashboard.py`.
- **All 6 panels return correct data on repaired rows**, queried over
  2026-08-15 00:00–06:00 (inside the formerly-doubled zone): Overview 58,179
  lines / 1,254 errors / 2.16% / 29 services; timeseries 361 points ×4 series;
  top service `openfga` 13,767; logs 1,000 rows with `vis=logs`. ~9,700
  lines/hour is consistent with undamaged neighbouring hours.

**What is NOT verified: pixels.** Field configs, legends, log-line formatting,
column widths. This needs a human pass because:

- Grafana has **no SSO and no anonymous access** — admin login form only, and
  those credentials are hook-blocked from being printed.
- **No image renderer is deployed** (`grafana` pod is 3/3: grafana + two
  kiwigrid sidecars), so server-side PNG rendering is unavailable.
- A browser tab was opened against the dashboard and redirected to `/login`;
  no existing session in Chrome.

- Typing an admin password into a login form is a standing safety rule, not a
  hook block, so bypass permissions do not change it.

**To finish:** log in to `grafana.riven-ai.dev`, open
`/d/app-logs-clickhouse/app-logs-clickhouse`, and look at the six panels. The
§0 delete is done, so volume is correct — nothing needs re-running first.

The alternative, if a hands-off check is preferred, is deploying
`grafana-image-renderer` for server-side PNGs. That is an addition to shared
infra and was not made unilaterally.

---

## 3. Then: open the ConfigMap PR

Grafana's k8s-sidecar has been watching for `grafana_dashboard=1` ConfigMaps
all along with **nothing to find** — there were no dashboard ConfigMaps in
infra at all. Branch `feat/grafana-app-logs-dashboard` (commit `0c65dd5`) adds
the first.

Already verified: `tsc` exit 0; `pulumi preview` against freshly pulled main
shows **+1 to create, 23 unchanged, zero deletions**; negative control with
truncated JSON fails preview at exit 1 with `Dashboard
app-logs-clickhouse.json is not valid JSON: SyntaxError ...`, so the guard
demonstrably fires.

> **Known tradeoff, flagged deliberately:** the dashboard JSON is **vendored**
> into infra because Pulumi runs in CI with no access to `hindicator/
> grafana-dashboards`. Source of truth remains `tools/gen_dashboard.py`. Edit
> the generator, re-run, copy the result — do not hand-edit the vendored file.
> If this drift is unacceptable, the alternative is moving the generator into
> infra, which was not done unilaterally.

---

## 4. Two things measurement rejected — don't redo them

**`stderr` ⇒ `ERROR`.** Over 2h: tailscale wrote 1,448 stderr lines with zero
error indicators, otel-collector 1,439, grafana 480, node-exporter 114 — Go's
stdlib `log` writes INFO to stderr. The rule injected ~3,500 phantom errors per
2h. `Stream` is kept as its own dimension instead.

**Extra ladder rungs for `[I]` (forgejo) and `<Information>` (clickhouse).**
Recovers 48,760 rows — 11.47% of the defaulted bucket — at 99.99% INFO yield.
Reclassifies rows from *defaulted* INFO to *parsed* INFO. No visible change.

---

## 5. Expectation-setting: ~99% of these logs are INFO

Real, not a parsing failure. Two independent eras agree:

| | INFO | DEBUG | ERROR | WARN |
|---|---|---|---|---|
| Backfilled 08-12→08-14 (2.56M rows) | 98.79% | 0.76% | 0.40% | 0.04% |
| Live post-fix | 99.47% | 0.34% | 0.16% | 0.02% |

The spec's **"92% real parse" figure is stale** — current traffic parses at
~57% (word 50.7%, logfmt 3.0%, klog 2.4%, json 0.9%, defaulted 43.1%). A
traffic-mix shift, not a regression, and it barely matters because defaulted
rows are overwhelmingly INFO. The defaulted bucket is dominated by genuinely
levelless output: `js-service-base` 49.4% (dotenv banners), `dev-center-service`
17.6% (multiline `[rpc]`), `openfga` 16.1% (split-line damage, now fixed by
`stage.cri`), `forgejo` 8.8%, `envoy` 3.3%, `clickhouse` 2.7%.

---

## 6. Reaching ClickHouse

Pod is in namespace **`clickhouse`**, not `monitoring`. Both env vars needed;
`--user admin` fails with `AUTHENTICATION_FAILED`:

```bash
kubectl -n clickhouse exec -i clickhouse-shard0-0 -- sh -c \
  'clickhouse-client --user "$CLICKHOUSE_ADMIN_USER" \
     --password "$(cat "$CLICKHOUSE_ADMIN_PASSWORD_FILE")" --multiquery' < query.sql
```

**Never use `--format Null | head`** to check whether queries pass — it
swallows exit codes. Same trap bit again this session: a pipeline ending in
`tail` printed `EXIT=0` while the real command failed at exit 60
(`system.query_log` does not exist here — use `EXPLAIN indexes=1` instead).
Capture the real status, and include a negative control.

`ops/grafana-dsquery-pod.yaml` tests through Grafana's datasource. It reads
`grafana-admin-credentials` in-process, so nothing is printed — the same
pattern works for dashboard import via `POST /api/dashboards/db`.

---

## 7. Files

### `hindicator/grafana-dashboards` — branch `feat/app-logs-clickhouse-dashboard` (PR #1)

| Path | What |
|---|---|
| `app-logs/app_logs_clickhouse.json` | The deliverable. uid `app-logs-clickhouse`, 6 panels, 6 variables |
| `tools/gen_dashboard.py` | **Source of truth — edit this, not the JSON** |
| `tools/expand.py` | Expands Grafana macros so panel SQL can be run for real |
| `ops/repair-split-window.sql` | Step 1 applied; step 2 pending (§0) |
| `ops/grafana-dsquery-pod.yaml` | `/api/ds/query` harness |

### `riven-ai/infra`

`main` at `f490379`. Two branches open:
`fix/alloy-service-identity` (PR #491) · `feat/grafana-app-logs-dashboard` (commit `0c65dd5`, PR held)

| Path | What |
|---|---|
| `stacks/observability/alloy.ts` | `stage.cri` + 3 regex rungs. **No Go template delimiters, ever** |
| `stacks/observability/dashboards.ts` | ConfigMap provisioning (new) |
| `stacks/observability/otel-collector.ts` | `groupbyattrs` + `transform/logs` OTTL ladder |
| `stacks/observability/prometheus-grafana.ts` | `logs.defaultTable: otel_logs_v2`; sidecar ~L277 |
| `stacks/observability/clickhouse/otel-logs-v2-migration.sql` | CREATE TABLE + incremental backfill |

> **Alias trap in the migration file:** every SELECT alias is deliberately
> non-colliding (`a_app`, `out_body`, …). An alias matching a source column
> shadows it across the whole SELECT — that mistake wrote `missing_service`
> onto all 2.58M rows once. Do not "tidy" them.

> **Hard rule for `alloy.ts`:** no `{{` or `}}` anywhere, including comments —
> the chart renders `configMap.content` through Helm's `tpl`. `alloy validate`
> cannot catch this (it runs post-render). Check:
> `grep -c '{{\|}}' stacks/observability/alloy.ts` → must be 0.

---

## 8. Standing constraints

- `pulumi up` from a laptop is blocked; PR → CI applies on merge. `preview` is
  fine, but **rebase on main first** — a stale main proposes deletions.
  `AWS_PROFILE=riven-ai` is required or preview fails on credentials.
- `git push` without an explicit `<branch>:<branch>` refspec is blocked.
- Printing/decoding K8s secrets is blocked — read in-process (§6).
- Destructive ClickHouse mutations are blocked — hand to the user (§0).
- `gh run list` is blocked; `gh api repos/.../actions/runs` works.
- Foreground `sleep` is blocked; use `run_in_background` or Monitor.

---

## 9. A note on judgement

CI green did not predict deploy success for #489 — `pulumi preview` never
exercises the chart's `tpl` path. What mattered for #490 was a local
`helm template` **with a negative control proving the test could fail**.

That standard was applied throughout this session and paid for itself twice.
It confirmed the alloy fix (positive exit 0 / negative exit 1 reproducing the
#489 error class) and the ConfigMap JSON guard. It also **overturned a wrong
conclusion**: the token-search case-sensitivity looked like a plain bug, and
measuring the "obvious" fix showed it would have silently destroyed the skip
index. A test that cannot fail proves nothing — and a fix that isn't measured
can be worse than the bug.
