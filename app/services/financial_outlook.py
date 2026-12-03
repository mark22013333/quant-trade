"""Read-only 2330 research pilot. A capture date is never a filing date."""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import tempfile
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

TAIPEI = ZoneInfo("Asia/Taipei")
SYMBOL = "2330"
SOURCES = {
    "monthly": "https://openapi.twse.com.tw/v1/opendata/t187ap05_L",
    "quarterly_ytd": "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_ci",
}
DEFAULT_ARCHIVE = Path(__file__).resolve().parents[2] / "data/cache/financial_outlook"
SEED = Path(__file__).resolve().parents[1] / "data/fixtures/2330_issuer_releases.json"
MAX_BYTES = 8_000_000


def number(value):
    try:
        result = float(str(value).replace(",", ""))
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def normalize(kind, row):
    if row.get("公司代號") != SYMBOL:
        raise ValueError("wrong symbol")
    if kind == "monthly":
        raw = str(row.get("資料年月", ""))
        if not re.fullmatch(r"\d{5}", raw):
            raise ValueError("invalid revenue period")
        period = date(int(raw[:3]) + 1911, int(raw[3:]), 1).strftime("%Y-%m")
        revenue = number(row.get("營業收入-當月營收"))
        yoy = number(row.get("營業收入-去年同月增減(%)"))
        if revenue is None or revenue <= 0 or yoy is None:
            raise ValueError("incomplete monthly revenue")
        return period, {"revenue_ntd_million": revenue / 1000, "yoy_pct": yoy}
    q = str(row.get("季別", ""))
    year = str(row.get("年度", ""))
    if q not in {"1", "2", "3", "4"} or not re.fullmatch(r"\d{3}", year):
        raise ValueError("invalid statement period")
    revenue = number(row.get("營業收入"))
    gross = number(row.get("營業毛利（毛損）"))
    if revenue is None or revenue <= 0 or gross is None:
        raise ValueError("incomplete income statement")
    return f"{int(year) + 1911}-Q{q}", {
        "revenue_ytd_ntd_million": revenue / 1000,
        "gross_margin_ytd_pct": round(100 * gross / revenue, 2),
        "eps_ytd_ntd": number(row.get("基本每股盈餘（元）")),
    }


def download(url):
    # Fixed TWSE endpoint. Refuse a redirect outside the enumerated endpoints.
    with urlopen(Request(url, headers={"Accept": "application/json"}), timeout=12) as response:
        if response.geturl() != url:
            raise ValueError("unexpected data source redirect")
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("response exceeds size limit")
    return data


def sync(archive=DEFAULT_ARCHIVE, *, fetch=download, clock=None):
    """Preserve each successful company row with first-observed content version."""
    archive = Path(archive)
    archive.mkdir(parents=True, exist_ok=True)
    results = {}
    for kind, url in SOURCES.items():
        try:
            payload = json.loads(fetch(url))
            if not isinstance(payload, list):
                raise TypeError("expected rows")
            rows = [row for row in payload if isinstance(row, dict) and row.get("公司代號") == SYMBOL]
            if len(rows) != 1:
                raise ValueError("expected one 2330 row")
            row = rows[0]
            period, metrics = normalize(kind, row)
            # Ignore report generation dates in the version key; they change
            # without any change in the issuer's underlying numbers.
            values = {k: v for k, v in row.items() if k != "出表日期"}
            digest = sha256(json.dumps(values, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            # Give even a reversion to a previous value its own observation
            # after an intervening revision; do not duplicate unchanged polls.
            previous = [r for r in read_archive(archive) if r["kind"] == kind and r["period"] == period]
            if previous and max(previous, key=lambda r: r["available_at"])["sha256"] == digest:
                results[kind] = "unchanged"
                continue
            captured = (clock or (lambda: datetime.now(TAIPEI)))()
            if captured.tzinfo is None or captured.utcoffset() is None:
                raise ValueError("clock must be timezone-aware")
            available = captured.astimezone(TAIPEI).isoformat(timespec="microseconds")
            record = {"kind": kind, "period": period, "source_url": url,
                      "available_at": available, "availability_basis": "first_observed",
                      "sha256": digest, "metrics": metrics, "raw": row}
            fd, name = tempfile.mkstemp(prefix=".capture-", dir=archive)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(record, stream, ensure_ascii=False, allow_nan=False)
                target = archive / f"{kind}-{period}-{captured.timestamp():.6f}-{digest}.json"
                os.link(name, target)
            finally:
                Path(name).unlink(missing_ok=True)
            results[kind] = "captured"
        except (OSError, ValueError, TypeError) as exc:
            results[kind] = f"unavailable: {type(exc).__name__}"
    return results


def read_archive(archive):
    for path in sorted(Path(archive).glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            kind = record["kind"]
            period, metrics = normalize(kind, record["raw"])
            available = datetime.fromisoformat(record["available_at"])
            if (record["source_url"] != SOURCES[kind] or period != record["period"]
                    or available.utcoffset() is None or record["availability_basis"] != "first_observed"):
                continue
            yield {**record, "metrics": metrics}
        except (OSError, AttributeError, KeyError, TypeError, ValueError):
            continue


def as_of_time(value=None):
    if value is None:
        return datetime.now(TAIPEI)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return datetime.combine(date.fromisoformat(value), datetime.min.time(), TAIPEI)
    cut = datetime.fromisoformat(value)
    if cut.utcoffset() is None:
        raise ValueError("請附時區，例如 +08:00")
    return cut.astimezone(TAIPEI)


def issuer_records(seed=SEED):
    # Curated first-party disclosures, not snapshots claimed back in time.
    # Date-only releases enter at next midnight, hence at the next session.
    for r in json.loads(Path(seed).read_text(encoding="utf-8")):
        available = as_of_time((date.fromisoformat(r["released_on"]) + timedelta(days=1)).isoformat())
        yield {**r, "available_at": available.isoformat(), "availability_basis": "issuer_release_date_next_day"}


def outlook(cut, archive=DEFAULT_ARCHIVE, *, seed=SEED):
    clock = cut.astimezone(TAIPEI)
    latest = {}
    for record in [*issuer_records(seed), *read_archive(archive)]:
        when = datetime.fromisoformat(record["available_at"])
        if when > clock:
            continue
        key = record["kind"], record["period"]
        previous = latest.get(key)
        if previous and when <= datetime.fromisoformat(previous["available_at"]):
            continue
        latest[key] = record
    def group(kind, n):
        return sorted((r for (k, _), r in latest.items() if k == kind), key=lambda r: r["period"])[-n:]
    months, quarters = group("monthly", 24), group("quarterly", 8)
    recent = months[-3:]
    ordinals = [int(r["period"][:4]) * 12 + int(r["period"][-2:]) for r in recent]
    needed = []
    if (len(recent) != 3 or ordinals[-1] - ordinals[0] != 2 or
            clock.year * 12 + clock.month - ordinals[-1] > 2):
        needed.append("缺少近期連續三個月營收")
    if not quarters or (clock.date() - date.fromisoformat(quarters[-1]["released_on"])).days > 120:
        needed.append("缺少近期單季財報")
    grade, reasons, caveats = "資料不足", [], list(needed)
    if not needed:
        latest_q = quarters[-1]
        m = latest_q["metrics"]
        prior = latest.get(("quarterly", f"{int(latest_q['period'][:4])-1}{latest_q['period'][4:]}"))
        yy = m["gross_margin_pct"] - prior["metrics"]["gross_margin_pct"] if prior else None
        yoy = sum(r["metrics"]["yoy_pct"] for r in recent) / 3
        guidance = m.get("next_margin_range")
        if yy is None or not guidance:
            caveats.append("缺少去年同季毛利率或公司下季財測")
        else:
            reasons = [f"近三月營收年增率平均 {yoy:+.1f}%",
                       f"單季毛利率年增 {yy:+.1f} 個百分點",
                       f"公司下季毛利率財測 {guidance[0]:.1f}–{guidance[1]:.1f}%"]
            if yoy >= 5 and yy >= 0 and guidance[0] >= m["gross_margin_pct"] - 2:
                grade = "偏多"
            elif yoy <= -5 and yy <= 0 and guidance[1] <= m["gross_margin_pct"] + 2:
                grade = "偏空"
            else:
                grade = "中性"
            caveats.extend(["公司財測不是實際結果；新營收或財測公布後需重算",
                            "這是尚未回測的營運規則，不等於股價訊號"])
    def public(record):
        return {k: v for k, v in record.items() if k != "raw"}
    return {
        "symbol": SYMBOL, "as_of": clock.isoformat(), "horizon_sessions": 60,
        "model": "financial-outlook-2330-pilot-v1", "operating_outlook": grade,
        "stock_outlook": "資料不足", "stock_reason": "估值與基準相對報酬尚未驗證，不以財報推定股價方向",
        "reasons": reasons, "caveats": caveats,
        "monthly": [public(r) for r in months], "quarterly": [public(r) for r in quarters],
        "quarterly_ytd": [public(r) for r in group("quarterly_ytd", 1)],
    }


def main():
    parser = argparse.ArgumentParser(description="2330 official financial research pilot (no trading)")
    parser.add_argument("action", choices=["sync", "show"])
    parser.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    parser.add_argument("--as-of", help="Taipei date (start of day) or ISO timestamp with an offset")
    args = parser.parse_args()
    if args.action == "sync":
        result = sync(args.archive)
        print(json.dumps(result, ensure_ascii=False))
        return int(any(s.startswith("unavailable") for s in result.values()))
    print(json.dumps(outlook(as_of_time(args.as_of), args.archive), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
