#!/usr/bin/env python3
"""Expand Grafana/ClickHouse-plugin macros the way the plugin does, so each
panel query can be executed for real against ClickHouse."""
import json
import re
import sys

FROM_TS = "toDateTime('2026-08-13 09:00:00')"
TO_TS = "toDateTime('2026-08-13 11:30:00')"


def strip_conditional_all(sql, all_selected=True):
    """$__conditionalAll(<cond>, $var) -> 1=1 when var is All, else <cond>.

    Hand-written paren matching because <cond> itself contains parens, e.g.
    `ServiceName IN (${service:singlequote})`, which a regex would mis-split.
    """
    out, i, tag = [], 0, "$__conditionalAll("
    while True:
        j = sql.find(tag, i)
        if j == -1:
            out.append(sql[i:])
            return "".join(out)
        out.append(sql[i:j])
        depth, k = 1, j + len(tag)
        while depth:
            if sql[k] == "(":
                depth += 1
            elif sql[k] == ")":
                depth -= 1
            k += 1
        inner = sql[j + len(tag):k - 1]
        cond = inner.rsplit(",", 1)[0].strip()
        out.append("1=1" if all_selected else cond)
        i = k


def expand(sql, all_selected=True, service_vals="'riven-runner','openfga'",
           level_vals="'ERROR','WARN'", ns_vals="'dev-center'",
           stream_vals="'stdout'", search="", search_mode="token"):
    sql = strip_conditional_all(sql, all_selected)
    sql = re.sub(r"\$__timeFilter\(([^)]+)\)",
                 rf"\1 >= {FROM_TS} AND \1 <= {TO_TS}", sql)
    sql = re.sub(r"\$__timeInterval\(([^)]+)\)",
                 r"toStartOfInterval(\1, INTERVAL 60 second)", sql)
    sql = sql.replace("$__interval_s", "60")
    sql = sql.replace("$__fromTime", FROM_TS).replace("$__toTime", TO_TS)
    sql = sql.replace("${service:singlequote}", service_vals)
    sql = sql.replace("${namespace:singlequote}", ns_vals)
    sql = sql.replace("${level:singlequote}", level_vals)
    sql = sql.replace("${stream:singlequote}", stream_vals)
    sql = sql.replace("'$search_mode'", f"'{search_mode}'")
    sql = sql.replace("'%$search%'", f"'%{search}%'")
    sql = sql.replace("'$search'", f"'{search}'")
    return sql


if __name__ == "__main__":
    d = json.load(open(sys.argv[1]))
    mode = sys.argv[2] if len(sys.argv) > 2 else "all"
    all_sel = mode == "all"
    items = []
    for p in d["panels"]:
        for t in p.get("targets", []):
            items.append((f"panel:{p['id']}:{p['title']}", t["rawSql"]))
    for v in d["templating"]["list"]:
        if v["type"] == "query":
            items.append((f"var:{v['name']}", v["query"]))
    for name, sql in items:
        print(f"-- ===== {name} =====")
        print(expand(sql, all_selected=all_sel,
                     search="heartbeat" if mode == "search" else "",
                     search_mode="substring" if mode == "substring" else "token") + ";")
