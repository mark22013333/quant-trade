import json
from datetime import datetime
from pathlib import Path

import pytest

from app.services.financial_outlook import (
    SOURCES,
    as_of_time,
    outlook,
    read_archive,
    sync,
)


def test_issuer_release_enters_only_after_its_own_release_date(tmp_path):
    before = outlook(as_of_time("2026-10-15T23:59:59+08:00"), tmp_path)
    after = outlook(as_of_time("2026-10-16"), tmp_path)
    assert before["quarterly"][-1]["period"] == "2026-Q2"
    assert after["quarterly"][-1]["period"] == "2026-Q3"
    assert after["quarterly"][-1]["metrics"]["gross_margin_pct"] == 66.4
    assert before["stock_outlook"] == after["stock_outlook"] == "資料不足"
    assert after["operating_outlook"] == "偏多"


def test_requires_sufficient_current_data(tmp_path):
    assert outlook(as_of_time("2024-01-01"), tmp_path)["operating_outlook"] == "資料不足"
    with pytest.raises(ValueError):
        as_of_time("2026-10-16T09:00:00")


def test_archive_uses_observation_not_report_date_and_keeps_revisions(tmp_path):
    monthly = {"公司代號": "2330", "資料年月": "11511", "出表日期": "1151201",
               "營業收入-當月營收": "123000", "營業收入-去年同月增減(%)": "12"}
    ytd = {"公司代號": "2330", "年度": "115", "季別": "3", "營業收入": "5000",
           "營業毛利（毛損）": "3000", "基本每股盈餘（元）": "19"}

    def fetch(url):
        return json.dumps([monthly if url == SOURCES["monthly"] else ytd]).encode()

    def capture(timestamp):
        return sync(tmp_path, fetch=fetch, clock=lambda: datetime.fromisoformat(timestamp))

    assert capture("2026-12-10T14:00:00+08:00") == {"monthly": "captured", "quarterly_ytd": "captured"}
    monthly["出表日期"] = "1151211"
    assert capture("2026-12-11T14:00:00+08:00")["monthly"] == "unchanged"
    monthly["營業收入-當月營收"] = "124000"
    assert capture("2026-12-12T14:00:00+08:00")["monthly"] == "captured"
    assert len(list(read_archive(tmp_path))) == 3
    assert outlook(as_of_time("2026-12-10"), tmp_path)["monthly"][-1]["period"] == "2026-10"
    old = outlook(as_of_time("2026-12-11"), tmp_path)
    new = outlook(as_of_time("2026-12-13"), tmp_path)
    assert old["monthly"][-1]["metrics"]["revenue_ntd_million"] == 123
    assert new["monthly"][-1]["metrics"]["revenue_ntd_million"] == 124
    assert new["quarterly_ytd"][-1]["metrics"]["gross_margin_ytd_pct"] == 60
    assert new["quarterly"][-1]["metrics"]["gross_margin_pct"] == 66.4


def test_rejects_error_html_and_bad_rows(tmp_path):
    outcomes = sync(tmp_path, fetch=lambda _: b"<html>not a data feed</html>")
    assert all(v.startswith("unavailable") for v in outcomes.values())
    assert not list(Path(tmp_path).glob("*.json"))


def test_control_panel_route():
    from fastapi.testclient import TestClient

    from web.control_panel_app import app

    client = TestClient(app)
    response = client.get("/api/research/financial-outlook/2330?as_of=2026-10-15")
    assert response.status_code == 200
    assert response.json()["data"]["quarterly"][-1]["period"] == "2026-Q2"
    assert client.get("/api/research/financial-outlook/2330?as_of=bad").status_code == 422
