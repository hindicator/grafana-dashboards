#!/usr/bin/env python3
"""Generate the ClickHouse app-logs dashboard JSON."""
import json

DS = {"type": "grafana-clickhouse-datasource", "uid": "clickhouse"}
TABLE = "default.otel_logs_v2"

# Shared predicate. $__conditionalAll collapses to 1=1 when the variable is
# "All", so a wide-open dashboard costs no extra WHERE work.
#
# Why token search is a 3-way OR and not hasTokenCaseInsensitive:
# hasToken is CASE-SENSITIVE, and on a log dashboard that silently loses the
# rows you are hunting for — searching "error" missed the 316 lines spelling it
# "ERROR", while searching "ERROR" missed 2,093 spelling it "error".
# The obvious fix, hasTokenCaseInsensitive, is worse than it looks: measured
# with EXPLAIN indexes=1 it drops the tokenbf_v1 skip index ENTIRELY (no Skip
# step; 882/882 granules) and full-scans.
# ORing the three realistic spellings keeps the index (Skip present, 666/880
# granules) AND matches hasTokenCaseInsensitive's hit count exactly (26,952 on
# both) — because real logs only ever spell a word lower/UPPER/Title.
# lower()/upper()/initcap() of a literal are constant-folded before index
# analysis, which is what makes the index survive; verified, not assumed.
# What this does and does not cover — the distinction is in the LOG BODY, not
# the typed term. Whatever the user types is normalised to all three forms, so
# "error", "ERROR", "Error" and even "eRRoR" all return the same 2,134 rows
# (verified through /api/ds/query, not reasoned about). What is NOT matched is
# a body that spells it in mixed case, e.g. a line containing "eRRoR" — no
# realistic logger does this. substring mode is the escape hatch if one does,
# and the variable description says so.
FILTER = """$__timeFilter(TimestampTime)
    AND $__conditionalAll(ServiceName IN (${service:singlequote}), $service)
    AND $__conditionalAll(Namespace IN (${namespace:singlequote}), $namespace)
    AND $__conditionalAll(SeverityText IN (${level:singlequote}), $level)
    AND $__conditionalAll(Stream IN (${stream:singlequote}), $stream)
    AND ('$search' = ''
         OR ('$search_mode' = 'token'     AND (hasToken(Body, lower('$search'))
                                            OR hasToken(Body, upper('$search'))
                                            OR hasToken(Body, initcap('$search'))))
         OR ('$search_mode' = 'substring' AND Body ILIKE '%$search%'))"""


def target(sql, ref="A", fmt=1):
    return {
        "datasource": DS,
        "editorType": "sql",
        "format": fmt,
        "meta": {"builderOptions": {"database": "default", "table": "otel_logs_v2",
                                    "queryType": "table", "mode": "list",
                                    "fields": [], "limit": 0}},
        "pluginVersion": "4.20.0",
        "queryType": "sql",
        "rawSql": sql,
        "refId": ref,
    }


def panel(pid, title, ptype, sql, gp, opts=None, fc=None, desc=None, fmt=1):
    p = {
        "datasource": DS,
        "fieldConfig": fc or {"defaults": {}, "overrides": []},
        "gridPos": gp,
        "id": pid,
        "options": opts or {},
        "pluginVersion": "13.1.1",
        "targets": [target(sql, fmt=fmt)],
        "title": title,
        "type": ptype,
    }
    if desc:
        p["description"] = desc
    return p


LEVEL_COLORS = [
    ("ERROR", "red"), ("FATAL", "dark-red"), ("WARN", "orange"),
    ("INFO", "green"), ("DEBUG", "blue"), ("TRACE", "purple"),
]


def level_overrides():
    return [{"matcher": {"id": "byName", "options": name},
             "properties": [{"id": "color", "value": {"fixedColor": color, "mode": "fixed"}}]}
            for name, color in LEVEL_COLORS]


panels = []

# ── Row 1: one query, four stats ────────────────────────────────────────────
panels.append(panel(
    1, "Overview", "stat",
    f"""SELECT
    count()                                          AS "Lines",
    countIf(SeverityText IN ('ERROR', 'FATAL'))      AS "Errors",
    round(100 * countIf(SeverityText IN ('ERROR', 'FATAL')) / greatest(count(), 1), 2) AS "Error %",
    uniqExact(ServiceName)                           AS "Services"
FROM {TABLE}
WHERE {FILTER}""",
    {"h": 4, "w": 24, "x": 0, "y": 0},
    opts={"colorMode": "value", "graphMode": "none", "justifyMode": "auto",
          "orientation": "horizontal", "reduceOptions": {"calcs": ["lastNotNull"],
                                                         "fields": "", "values": False},
          "textMode": "auto", "wideLayout": True},
    fc={"defaults": {"color": {"mode": "fixed", "fixedColor": "text"},
                     "mappings": [], "thresholds": {"mode": "absolute",
                                                    "steps": [{"color": "text"}]}},
        "overrides": [
            {"matcher": {"id": "byName", "options": "Errors"},
             "properties": [{"id": "color", "value": {"fixedColor": "red", "mode": "fixed"}}]},
            {"matcher": {"id": "byName", "options": "Error %"},
             "properties": [{"id": "unit", "value": "percent"},
                            {"id": "color", "value": {"fixedColor": "orange", "mode": "fixed"}}]},
        ]},
    desc="Single scan feeding four stats — four separate stat panels would mean four full scans of the same filtered range.",
))

# ── Row 2: volume by level + top services ───────────────────────────────────
panels.append(panel(
    2, "Log volume by level", "timeseries",
    f"""SELECT
    toStartOfInterval(TimestampTime, INTERVAL $__interval_s second) AS time,
    SeverityText                                                    AS metric,
    count()                                                         AS count
FROM {TABLE}
WHERE {FILTER}
GROUP BY time, metric
ORDER BY time""",
    {"h": 9, "w": 16, "x": 0, "y": 4},
    opts={"legend": {"calcs": ["sum"], "displayMode": "table", "placement": "right", "showLegend": True},
          "tooltip": {"mode": "multi", "sort": "desc"}},
    fc={"defaults": {"color": {"mode": "palette-classic"},
                     "custom": {"axisPlacement": "auto", "barAlignment": 0, "drawStyle": "bars",
                                "fillOpacity": 70, "gradientMode": "none", "lineWidth": 0,
                                "pointSize": 5, "scaleDistribution": {"type": "linear"},
                                "showPoints": "never", "stacking": {"group": "A", "mode": "normal"},
                                "thresholdsStyle": {"mode": "off"}},
                     "mappings": [], "min": 0,
                     "thresholds": {"mode": "absolute", "steps": [{"color": "green"}]}},
        "overrides": level_overrides()},
    fmt=0,
    desc="Long form with a `metric` column and format 0 — the idiom the ClickHouse plugin's own OTel dashboard uses, so the series split by level without a Grafana transformation.",
))

panels.append(panel(
    3, "Top services by volume", "barchart",
    f"""SELECT
    if(ServiceName = '', '(no app label)', ServiceName) AS "Service",
    count()                                            AS "Lines"
FROM {TABLE}
WHERE {FILTER}
GROUP BY ServiceName
ORDER BY "Lines" DESC
LIMIT 15""",
    {"h": 9, "w": 8, "x": 16, "y": 4},
    opts={"barWidth": 0.8, "orientation": "horizontal", "showValue": "auto",
          "xTickLabelRotation": 0, "xTickLabelSpacing": 0,
          "legend": {"showLegend": False, "displayMode": "list", "placement": "bottom", "calcs": []},
          "tooltip": {"mode": "single", "sort": "none"}},
    fc={"defaults": {"color": {"mode": "continuous-BlPu"}, "mappings": [],
                     "thresholds": {"mode": "absolute", "steps": [{"color": "green"}]}},
        "overrides": []},
))

# ── Row 3: error leaderboard + noisiest pods ────────────────────────────────
panels.append(panel(
    4, "Services by error volume", "table",
    f"""SELECT
    if(ServiceName = '', '(no app label)', ServiceName) AS "Service",
    Namespace                                          AS "Namespace",
    countIf(SeverityText IN ('ERROR', 'FATAL'))        AS "Errors",
    countIf(SeverityText = 'WARN')                     AS "Warnings",
    count()                                            AS "Total"
FROM {TABLE}
WHERE {FILTER}
GROUP BY ServiceName, Namespace
HAVING "Errors" > 0 OR "Warnings" > 0
ORDER BY "Errors" DESC, "Warnings" DESC
LIMIT 20""",
    {"h": 9, "w": 12, "x": 0, "y": 13},
    opts={"cellHeight": "sm", "footer": {"countRows": False, "fields": "", "reducer": ["sum"], "show": False},
          "showHeader": True, "sortBy": [{"desc": True, "displayName": "Errors"}]},
    fc={"defaults": {"custom": {"align": "auto", "cellOptions": {"type": "auto"}, "inspect": False},
                     "mappings": [], "thresholds": {"mode": "absolute", "steps": [{"color": "text"}]}},
        "overrides": [
            {"matcher": {"id": "byName", "options": "Errors"},
             "properties": [{"id": "custom.cellOptions",
                             "value": {"type": "color-text"}},
                            {"id": "color", "value": {"fixedColor": "red", "mode": "fixed"}},
                            {"id": "custom.width", "value": 90}]},
            {"matcher": {"id": "byName", "options": "Warnings"},
             "properties": [{"id": "custom.cellOptions", "value": {"type": "color-text"}},
                            {"id": "color", "value": {"fixedColor": "orange", "mode": "fixed"}},
                            {"id": "custom.width", "value": 100}]},
        ]},
))

panels.append(panel(
    5, "Noisiest pods", "table",
    f"""SELECT
    Pod                                         AS "Pod",
    Namespace                                   AS "Namespace",
    Container                                   AS "Container",
    count()                                     AS "Lines",
    countIf(SeverityText IN ('ERROR', 'FATAL')) AS "Errors"
FROM {TABLE}
WHERE {FILTER}
GROUP BY Pod, Namespace, Container
ORDER BY "Lines" DESC
LIMIT 20""",
    {"h": 9, "w": 12, "x": 12, "y": 13},
    opts={"cellHeight": "sm", "footer": {"countRows": False, "fields": "", "reducer": ["sum"], "show": False},
          "showHeader": True, "sortBy": []},
    fc={"defaults": {"custom": {"align": "auto", "cellOptions": {"type": "auto"}, "inspect": False},
                     "mappings": [], "thresholds": {"mode": "absolute", "steps": [{"color": "text"}]}},
        "overrides": [
            {"matcher": {"id": "byName", "options": "Errors"},
             "properties": [{"id": "custom.cellOptions", "value": {"type": "color-text"}},
                            {"id": "color", "value": {"fixedColor": "red", "mode": "fixed"}},
                            {"id": "custom.width", "value": 90}]},
        ]},
))

# ── Row 4: the logs themselves ──────────────────────────────────────────────
panels.append(panel(
    6, "Logs", "logs",
    f"""SELECT
    Timestamp    AS timestamp,
    Body         AS body,
    SeverityText AS level,
    ServiceName,
    Namespace,
    Pod,
    Container,
    Stream,
    TraceId,
    SpanId
FROM {TABLE}
WHERE {FILTER}
ORDER BY Timestamp DESC
LIMIT 1000""",
    {"h": 15, "w": 24, "x": 0, "y": 22},
    opts={"dedupStrategy": "none", "enableInfiniteScrolling": False, "enableLogDetails": True,
          "prettifyLogMessage": False, "showCommonLabels": False, "showLabels": False,
          "showTime": True, "sortOrder": "Descending", "wrapLogMessage": True},
    fmt=2,
    desc=("The `timestamp` / `body` / `level` aliases are what make the ClickHouse plugin emit a log frame "
          "rather than a table — level colouring and the expandable detail view come from those names. "
          "Note ORDER BY Timestamp DESC is the one query here that cannot use the sort key (which leads "
          "with ServiceName), so keep the time range tight when searching broadly."),
))

# ── Variables ───────────────────────────────────────────────────────────────
def query_var(name, label, sql, desc):
    return {
        "allValue": None, "current": {"text": "All", "value": "$__all"},
        "datasource": DS, "definition": sql, "description": desc,
        "includeAll": True, "label": label, "multi": True, "name": name,
        "options": [], "query": sql, "refresh": 2, "regex": "", "sort": 1, "type": "query",
    }


def custom_var(name, label, values, desc, multi=True, current=None):
    cur = current or ("All" if multi else values[0])
    return {
        "current": {"text": cur, "value": "$__all" if (multi and cur == "All") else cur},
        "includeAll": multi, "label": label, "multi": multi, "name": name,
        "description": desc,
        "options": [{"selected": v == cur, "text": v, "value": v} for v in values],
        "query": ",".join(values), "type": "custom",
    }


templating = [
    query_var("service", "Service",
              "SELECT DISTINCT ServiceName FROM default.otel_logs_v2 "
              "WHERE TimestampTime >= $__fromTime AND TimestampTime <= $__toTime "
              "AND ServiceName != '' ORDER BY ServiceName",
              "Populated from ServiceName, which only exists because the collector now derives it from the k8s app label."),
    query_var("namespace", "Namespace",
              "SELECT DISTINCT Namespace FROM default.otel_logs_v2 "
              "WHERE TimestampTime >= $__fromTime AND TimestampTime <= $__toTime "
              "AND Namespace != '' ORDER BY Namespace",
              "Kubernetes namespace (materialized column, not a map lookup)."),
    custom_var("level", "Level", ["FATAL", "ERROR", "WARN", "INFO", "DEBUG", "TRACE"],
               "Hard-coded rather than queried: the set is fixed by the OTel spec, so a DISTINCT scan every dashboard load would buy nothing."),
    custom_var("stream", "Stream", ["stdout", "stderr"],
               "stdout/stderr kept as its own dimension. Deliberately NOT folded into Level — many services (tailscale, otel-collector, grafana) log all their INFO output to stderr."),
    {
        "current": {"text": "", "value": ""}, "label": "Search",
        "description": "Free-text search over the message body.",
        "name": "search", "options": [{"selected": True, "text": "", "value": ""}],
        "query": "", "type": "textbox",
    },
    custom_var("search_mode", "Search mode", ["token", "substring"],
               "token matches WHOLE WORDS and uses the tokenbf_v1 skip index, so it stays fast. Your term is matched "
               "case-insensitively — 'error', 'ERROR' and 'Error' all return the same rows. Whole-word is the real "
               "constraint: 'error' does NOT match 'errors'. "
               "substring is ILIKE '%...%' — matches anywhere and in any case, but no index can help it (1.18s on the same data). "
               "Use substring when token comes back suspiciously empty.",
               multi=False, current="token"),
]

dashboard = {
    "annotations": {"list": [{
        "builtIn": 1, "datasource": {"type": "grafana", "uid": "-- Grafana --"},
        "enable": True, "hide": True, "iconColor": "rgba(0, 211, 255, 1)",
        "name": "Annotations & Alerts", "type": "dashboard"}]},
    "description": "Cluster-wide application logs from ClickHouse (default.otel_logs_v2).",
    "editable": True,
    "fiscalYearStartMonth": 0,
    "graphTooltip": 1,
    "links": [],
    "panels": panels,
    "preload": False,
    "refresh": "",
    "schemaVersion": 41,
    "tags": ["logs", "clickhouse", "observability"],
    "templating": {"list": templating},
    "time": {"from": "now-1h", "to": "now"},
    "timepicker": {},
    "timezone": "browser",
    "title": "App Logs (ClickHouse)",
    "uid": "app-logs-clickhouse",
    "version": 1,
    "weekStart": "",
}

out = "/Users/galhindi/Desktop/grafana-dashboards/app-logs/app_logs_clickhouse.json"
with open(out, "w") as f:
    json.dump(dashboard, f, indent=2)
    f.write("\n")
print(f"wrote {out}: {len(panels)} panels, {len(templating)} variables")
