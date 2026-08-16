-- Repair rows written to otel_logs_v2 during the split-deploy window.
--
-- WINDOW: 2026-08-14 10:00 UTC (otel-collector cutover, PR #489) until
-- 2026-08-16 09:46 UTC (Alloy stage.cri rollout, PR #490). During it the
-- collector wrote to v2 while Alloy still emitted raw CRI lines.
--
-- MEASURED at repair time: 943,088 damaged rows out of 3,536,839 total.
-- Ingestion verified clean from 09:46:00 onward (0 unparsed in 09:46 and
-- 09:47 minute buckets, vs 2,945 at 09:44).
--
-- WHAT IS ACTUALLY BROKEN in those rows -- less than it looks:
--   Body           still carries the CRI wrapper            -> FIX
--   SeverityText   defaulted to INFO (no level label)       -> FIX
--   SeverityNumber 9 to match                               -> FIX
--   Stream         EMPTY -- stage.cri never ran, so there is no `stream`
--                  label. It is re-derived from the CRI prefix BEFORE
--                  stripping, which is the only place it still exists.
--   ServiceName    CORRECT -- groupbyattrs read the `app` label, which Alloy
--                  has always set, so this survived the split untouched.
--   ResourceAttributes / Namespace / Pod / Container  CORRECT, same reason.
--   Timestamp      LEFT ALONE. The CRI prefix carries the true container
--                  timestamp, but measured drift against the stored value is
--                  avg 0.41s / p99 5s (max 354s on one backlogged pod).
--                  Not worth rewriting: it would move rows across partitions
--                  for no visible gain on a log dashboard.
--
-- NOT REPAIRABLE: P-line reassembly. Fragments were persisted as separate
-- rows during the window and cannot be rejoined with confidence. stage.cri
-- fixes this going forward (verified: a 37,910-byte openfga record now
-- arrives whole where it would previously have been three fragments).
--
-- THE TIME BOUND IS LOAD-BEARING. Every statement is bounded by
-- TimestampTime < '2026-08-16 09:46:00' so the repair operates on a FIXED,
-- CLOSED set. Relying on the Body predicate alone would let the repair chase
-- live ingestion if any stray unparsed row ever appeared again.

-- ---------------------------------------------------------------------------
-- Step 1 -- insert corrected copies.
--
-- The corrected rows have a stripped Body, so they do NOT match the predicate
-- in step 2. That is what makes insert-then-delete safe in this order.
--
-- Distinct alias names throughout: an alias matching a source column shadows
-- it across the whole SELECT, which is what silently emptied ServiceName on
-- the first backfill attempt. Do not "tidy" these names.
-- ---------------------------------------------------------------------------

INSERT INTO default.otel_logs_v2
    (Timestamp, TimestampTime, TraceId, SpanId, TraceFlags,
     SeverityText, SeverityNumber, ServiceName, Body,
     ResourceSchemaUrl, ResourceAttributes,
     ScopeSchemaUrl, ScopeName, ScopeVersion, ScopeAttributes, LogAttributes)
SELECT
    Timestamp, TimestampTime, TraceId, SpanId, TraceFlags,
    sev                                        AS out_severity_text,
    multiIf(sev = 'TRACE', 1, sev = 'DEBUG', 5, sev = 'INFO', 9,
            sev = 'WARN', 13, sev = 'ERROR', 17, sev = 'FATAL', 21, 0)
                                               AS out_severity_number,
    ServiceName                                AS out_service_name,
    msg                                        AS out_body,
    ResourceSchemaUrl,
    ResourceAttributes,
    ScopeSchemaUrl, ScopeName, ScopeVersion, ScopeAttributes,
    mapUpdate(LogAttributes, map('stream', stream)) AS out_log_attrs
FROM
(
    SELECT
        *,
        replaceRegexpOne(Body, '^\\S+ (stdout|stderr) [FP] ', '') AS msg,
        extract(Body, '^\\S+ (stdout|stderr) ')                   AS stream,
        if(isValidJSON(msg) AND JSONHas(msg, 'level'),
           JSONExtractRaw(msg, 'level'), '')                      AS jraw,
        upper(replaceAll(jraw, '"', ''))                          AS jstr,
        multiIf(jraw = '10', 'TRACE', jraw = '20', 'DEBUG', jraw = '30', 'INFO',
                jraw = '40', 'WARN',  jraw = '50', 'ERROR', jraw = '60', 'FATAL',
                '')                                               AS jnum,
        upper(extract(msg, '(?:^|\\s)level=([A-Za-z]+)'))         AS logfmt,
        transform(extract(msg, '^([IWEF])\\d{4} \\d{2}:\\d{2}:\\d{2}'),
                  ['I', 'W', 'E', 'F'],
                  ['INFO', 'WARN', 'ERROR', 'FATAL'], '')         AS klog,
        if(match(msg, '^\\s'), '',
           upper(extract(substring(msg, 1, 64),
                 '(?i)\\b(TRACE|DEBUG|INFO|WARN|WARNING|ERROR|FATAL|PANIC)\\b'))) AS word,
        multiIf(jnum != '', jnum,
                jstr != '' AND match(jstr, '^[A-Z]+$'), jstr,
                logfmt != '', logfmt,
                klog   != '', klog,
                word   != '', word,
                '')                                               AS raw_sev,
        multiIf(raw_sev = 'WARNING', 'WARN',
                raw_sev = 'PANIC',   'FATAL',
                raw_sev != '',       raw_sev,
                'INFO')                                           AS sev
    FROM default.otel_logs_v2
    WHERE match(Body, '^\\S+ (stdout|stderr) [FP] ')
      AND TimestampTime < toDateTime('2026-08-16 09:46:00')
);

-- ---------------------------------------------------------------------------
-- Step 2 -- delete the originals. RUN ONLY AFTER verifying step 1.
-- Only un-stripped rows match; the copies from step 1 do not.
-- ---------------------------------------------------------------------------

-- DELETE FROM default.otel_logs_v2
-- WHERE match(Body, '^\\S+ (stdout|stderr) [FP] ')
--   AND TimestampTime < toDateTime('2026-08-16 09:46:00');

-- ---------------------------------------------------------------------------
-- Verify (after step 2)
-- ---------------------------------------------------------------------------
--   SELECT countIf(match(Body, '^\\S+ (stdout|stderr) [FP] ')) AS still_unparsed,
--          countIf(Stream = '')       AS missing_stream,
--          countIf(SeverityText = '') AS missing_sev,
--          count()                    AS total
--   FROM default.otel_logs_v2;
--   -- expect still_unparsed = 0 and missing_sev = 0.
--
-- Expected severity mix for the repaired window, from a dry run of the ladder
-- against the damaged rows before any write:
--   INFO 94.04% | DEBUG 4.57% | ERROR 1.16% | WARN 0.24% | TRACE ~0%
-- and rung attribution: word 40.43% | logfmt 5.71% | json 4.23% | klog 2.87%
-- | defaulted 46.76%. The defaulted share is dominated by genuinely
-- levelless output (js-service-base dotenv banners, envoy access logs), not
-- by a ladder defect.
