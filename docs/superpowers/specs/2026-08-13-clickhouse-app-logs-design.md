# App logs on ClickHouse — design

**Date:** 2026-08-13
**Status:** implemented
**Supersedes:** `app-logs/app_logs_dashboard.json` (Loki)

## Problem

The Loki app-logs dashboard needed a ClickHouse equivalent. Investigating the
ClickHouse side surfaced a larger problem: the log pipeline was silently
dropping almost all of its structure before the data ever reached ClickHouse.

`default.otel_logs` held 2.53M rows in the OTel-native schema. Four of its
columns were empty on **every single row**:

| Column | State before |
|---|---|
| `ServiceName` | `''` on all 2.53M rows — and it is the leading `ORDER BY` column |
| `SeverityText` / `SeverityNumber` | `''` / `0` on all rows |
| `ResourceAttributes` | empty map |
| `Body` | raw CRI wrapper: `2026-08-13T09:27:07.18Z stdout F <message>` |

### Root cause

Alloy's `loki.process` block ran `stage.json` directly against files from
`/var/log/pods`, which are CRI-formatted. Every line therefore looked like

```
2026-08-13T09:27:07.189989183Z stdout F {"level":"info",...}
```

That never starts with `{`, so the JSON stage failed on **every line** without
erroring. `level` was never extracted, `stage.labels` labelled nothing, and the
CRI wrapper travelled all the way into `Body`. A single missing `stage.cri`
accounted for all four empty columns.

Two consequences beyond the empty columns:

- **~1.3% of lines were truncated.** CRI splits lines at 16 KiB with a `P`
  (partial) flag; measured 4,322 `P` fragments in 3 hours that nothing ever
  reassembled. Stack traces and large JSON payloads arrived in pieces.
- **The sort key was inert.** `PRIMARY KEY (ServiceName, TimestampTime)` with a
  constant `''` leading column gave no selectivity at all.

## Decision

Fix all three layers rather than paper over them in dashboard SQL.

### 1. Alloy — collection (`infra/stacks/observability/alloy.ts`)

`stage.cri {}` inserted **before** `stage.json`. It strips the wrapper, uses the
container's own timestamp, extracts `stream` (stdout/stderr), and reassembles
partial lines.

A four-rung level ladder follows, each rung measured against 2h of real traffic:

| Rung | Format | Covers |
|---|---|---|
| 1 | JSON `level` (string or pino/bunyan numeric) | 3,057 lines |
| 2 | logfmt `level=` | 4,979 lines |
| 3 | klog `I0813 11:43:04…` | 1,009 lines |
| 4 | leading keyword in first 64 chars, non-continuation lines only | 195,694 lines |

**92% of lines get a real parse**; the remainder default to `INFO`.

Rung 4 excludes lines starting with whitespace. Without that guard, JS stack
frames such as `    at error (file:///…/parseAst.js:313` were classified
`ERROR` because "error" is a function name in the frame — a measured false
positive, not a hypothetical.

### 2. OTel Collector — normalisation (`otel-collector.ts`)

- `groupbyattrs` promotes `app`/`namespace`/`cluster`/`node` to **resource**
  level, which is the only level the ClickHouse exporter reads `service.name`
  and `ResourceAttributes` from.
- `transform/logs` maps pino numeric levels, uppercases, normalises
  `WARNING`→`WARN` and `PANIC`→`FATAL`, defaults to `INFO`, and sets
  `severity_number`.

**Rejected: `stderr` ⇒ `ERROR`.** It is the obvious heuristic and the data
disproves it. Over 2h: tailscale wrote 1,448 stderr lines with zero error
indicators, otel-collector 1,439, grafana 480, node-exporter 114 — all log
their INFO output to stderr, as Go's stdlib `log` does by default. The rule
injected ~3,500 phantom errors per 2h. `stderr` is preserved as its own
`Stream` dimension instead.

### 3. ClickHouse — `otel_logs_v2` (`clickhouse/otel-logs-v2-migration.sql`)

The existing table was already ~95% of what good practice recommends (Delta+ZSTD
timestamps, LowCardinality strings, `PARTITION BY toDate`, `tokenbf_v1(32768,3,0)`
on the body). Only two things genuinely needed a new table:

- **`ORDER BY (ServiceName, SeverityText, TimestampTime, Timestamp)`** —
  ClickHouse cannot alter a sort key. A deliberate trade-off: it makes "errors
  for service X" a narrow range scan, and slightly widens plain "everything for
  service X over time". Accepted because a log dashboard filters on level
  constantly. Revisit only with query evidence.
- **MATERIALIZED `Namespace`/`Pod`/`Container`/`Node`/`Cluster`/`Stream`** —
  previously map lookups no index could help.

All 16 OTel columns are reproduced verbatim, because the exporter INSERTs a
fixed column set and any divergence fails every insert (the failure mode that
broke `agent_spans` in ADR-024). The additions are `MATERIALIZED`, which
ClickHouse excludes from the implicit insert list.

`create_schema: false` — we now own the table shape, so an accidental drop must
fail loudly rather than silently regenerate the old shape.

**The backfill heals history.** The same ladder is applied retroactively, so all
2.5M pre-existing rows became queryable rather than being written off. Result:
`missing_severity: 0`, `unstripped: 0`, `missing_service: 0.9%` — and that 0.9%
is genuinely pods with no `app.kubernetes.io/name` label (tailscale, kube-proxy,
migration jobs), not a backfill defect.

The one thing the backfill cannot reproduce is P-line reassembly: fragments were
already persisted as separate rows and cannot be rejoined with confidence.

### 4. Dashboard (`app-logs/app_logs_clickhouse.json`)

Six panels, six variables, plugin `grafana-clickhouse-datasource` 4.20.0,
datasource uid `clickhouse`.

Efficiency decisions, all measured:

- **One scan feeds four stats.** Four separate stat panels would be four full
  scans of the same range.
- **Panel `format` values follow the plugin's own bundled dashboards** rather
  than guesswork: `0` for timeseries (long form with a `metric` column), `1` for
  stat/table/barchart, `2` for the logs panel. The logs panel additionally
  depends on the `timestamp` / `body` / `level` column aliases, which are what
  make the plugin emit a log frame instead of a table.
- **`hasToken` is the default search mode.** It engages `idx_body`, reading
  36/402 granules (0.50s); `ILIKE '%…%'` and `hasTokenCaseInsensitive` engage no
  index at all (1.18s on the same data, same 5,230 results). Substring remains
  available as an explicit opt-in.
- `$__conditionalAll` collapses unused filters to `1=1`.

Known cost: the `Logs` panel's `ORDER BY Timestamp DESC` cannot use the sort key
(which leads with `ServiceName`), so it is bounded by `LIMIT 1000` and the time
range.

## Not carried over from the Loki dashboard

`dc` (`kubernetes_labels_datacenter`) and `deploymentName` have **no equivalent**
in this pipeline. `loggerName` maps to `ScopeName` only for services that emit
it. The old dashboard's leftover panels ("New panel" ×2, a `-- Grafana --`
timeseries) and its variables pointing at a dead `LOKI_DS_UID` were dropped.

## Verification

Every claim above was measured, not assumed:

- Alloy and collector configs validated in-cluster with `alloy validate` /
  `otelcol-contrib validate`, each with a **negative control** proving the
  validator rejects a bad config.
- All six panel queries plus both variable queries executed against ClickHouse
  in four variable modes (all / filtered / token search / substring search),
  with a negative control proving a bad column yields a non-zero exit.
- Skip-index engagement confirmed via `EXPLAIN indexes=1`.

## Follow-ups not done

- **Multiline/stack-trace joining.** Alloy's `stage.multiline` would group stack
  traces into one record. Deferred: it needs a per-format first-line regex and
  buffering, and gets riskier the more log formats it must cover.
- **Prod cluster.** Only `riven-dev` was touched.
