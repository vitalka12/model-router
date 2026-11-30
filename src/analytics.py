"""Read-only period reports with exact integer kopecks and verifiable export."""

from __future__ import annotations

from datetime import date
import csv
from hashlib import sha256
import io

TOKEN_FIELDS = (
    "input_tokens", "output_tokens", "cache_read_tokens",
    "cache_write_tokens", "reasoning_tokens",
)
RECORD_KEYS = {"source", "model_id", "date", "cost_kopecks", *TOKEN_FIELDS}
MAX_RECORDS = 100000


class AnalyticsError(ValueError):
    pass


def _date(value, name):
    if not isinstance(value, str):
        raise AnalyticsError("invalid " + name)
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise AnalyticsError("invalid " + name) from error
    if parsed.isoformat() != value:
        raise AnalyticsError("invalid " + name)
    return value


def _record(value):
    if not isinstance(value, dict) or set(value) != RECORD_KEYS:
        raise AnalyticsError("invalid analytics record")
    for name in ("source", "model_id"):
        if not isinstance(value[name], str) or not value[name] or len(value[name]) > 128:
            raise AnalyticsError("invalid record identity")
    _date(value["date"], "record date")
    for name in ("cost_kopecks", *TOKEN_FIELDS):
        if type(value[name]) is not int or value[name] < 0:
            raise AnalyticsError("invalid measurement")
    return dict(value)


def summarize(records, *, start_date, end_date):
    start = _date(start_date, "start date")
    end = _date(end_date, "end date")
    if start > end:
        raise AnalyticsError("invalid period")
    if not isinstance(records, (tuple, list)) or len(records) > MAX_RECORDS:
        raise AnalyticsError("invalid records")
    groups = {}
    for value in records:
        record = _record(value)
        if not start <= record["date"] <= end:
            continue
        key = (record["source"], record["model_id"])
        group = groups.setdefault(key, {"records": 0, "cost_kopecks": 0,
                                        **{name: 0 for name in TOKEN_FIELDS}})
        group["records"] += 1
        group["cost_kopecks"] += record["cost_kopecks"]
        for name in TOKEN_FIELDS:
            group[name] += record[name]
    rows = [{"source": source, "model_id": model, **group}
            for (source, model), group in sorted(groups.items())]
    totals = {"records": sum(row["records"] for row in rows),
              "cost_kopecks": sum(row["cost_kopecks"] for row in rows),
              **{name: sum(row[name] for row in rows) for name in TOKEN_FIELDS}}
    return {"start_date": start, "end_date": end, "rows": rows, "totals": totals}


def export_csv(summary):
    if not isinstance(summary, dict) or not {"start_date", "end_date", "rows", "totals"} <= set(summary):
        raise AnalyticsError("invalid summary")
    if not isinstance(summary["rows"], list):
        raise AnalyticsError("invalid summary rows")
    header = ["source", "model_id", "records", "cost_kopecks", *TOKEN_FIELDS]
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    for row in summary["rows"]:
        if not isinstance(row, dict) or set(row) != set(header):
            raise AnalyticsError("invalid summary row")
        writer.writerow([row[name] for name in header])
    totals = summary["totals"]
    if not isinstance(totals, dict) or set(totals) != set(header) - {"source", "model_id"}:
        raise AnalyticsError("invalid summary totals")
    writer.writerow(["TOTAL", "", *[totals[name] for name in header[2:]]])
    data = buffer.getvalue().encode("utf-8")
    return {"csv": data, "sha256": sha256(data).hexdigest(), "rows": len(summary["rows"])}


def verify_export(data, digest):
    if not isinstance(data, bytes) or not isinstance(digest, str) or len(digest) != 64:
        raise AnalyticsError("invalid export")
    return sha256(data).hexdigest() == digest
