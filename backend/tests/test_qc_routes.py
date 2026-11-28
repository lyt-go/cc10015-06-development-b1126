# -*- coding: utf-8 -*-
"""质控签发接口级测试：签发入口、失败请求回查、引用与可领取报告。"""
from __future__ import annotations

import pytest

from app.routers import qc_issuance as routes
from app.services import qc_issuance
from app.store import store


@pytest.fixture(autouse=True)
def reset_store():
    store.reset()
    qc_issuance.reset_locks()


def _qc_for(measurement_id: int) -> dict:
    source = store.find("hydro_measure", measurement_id)
    return store.append_with_id("data_qc", {
        "数据来源": f"水文测量-{source.get('测量站位')}",
        "质控标准": "CTD剖面标准质控",
        "异常值个数": str(source.get("异常值个数") or ""),
        "质控结论": source.get("检查结论") or "待评估",
        "修正措施": "",
        "质控人": "",
        "质控日期": "2026-11-25",
        "备注说明": "",
        "status": "待质控",
        "pending": True,
        "abnormal": False,
        "triggered_by": "hydro_measure",
        "source_entry_id": measurement_id,
        "source_measurement_id": measurement_id,
        "profile_key": qc_issuance.profile_key_of(source),
        "measurement_round": qc_issuance.measurement_round(source),
    })


def test_profile_issuance_endpoint():
    entry = _qc_for(4)
    result = routes.issue_profile(entry["id"], {"质控人": "质控员"})
    assert result.ok is True, result.message
    assert result.entry["profile_key"] == "S03#50m"
    assert result.entry["复算摘要"]


def test_failed_issuance_query_shows_missing_checks():
    source = store.find("hydro_measure", 4)
    source["异常值个数"] = ""
    entry = _qc_for(4)
    result = routes.issue_profile(entry["id"], {})
    assert result.ok is False

    requests = routes.list_requests(profile_key="S03#50m", status="待补办")
    assert requests["total"] == 1
    assert "异常值统计" in requests["items"][0]["missing_checks"]


def test_reports_and_reference_endpoints():
    # S03 签发后再补报复测
    s03_qc = _qc_for(4)
    issued = routes.issue_profile(s03_qc["id"], {})
    assert issued.ok is True
    routes.submit_retest(4, {"异常值个数": 1, "检查结论": "不通过"})

    # S04 单独签发
    s04_qc = _qc_for(5)
    assert routes.issue_profile(s04_qc["id"], {}).ok is True

    reports = routes.list_referenceable_reports()["items"]
    assert {row["profile_key"] for row in reports} == {"S03#50m", "S04#50m"}
    expected = {row["profile_key"]: row for row in reports}
    assert expected["S03#50m"]["异常值个数"] == 0
    assert expected["S03#50m"]["可引用轮次"] == 1
    assert expected["S03#50m"]["latest_round"] == 2
    assert expected["S04#50m"]["异常值个数"] == 0
    assert expected["S04#50m"]["measurement_id"] == 5

    ok = routes.request_reference({"profile_key": "S03#50m", "requested_by": "资料员"})
    assert ok.ok is True
    assert ok.entry["可引用轮次"] == 1

    blocked = routes.request_reference({"profile_key": "S03#50m", "measurement_id": 5})
    assert blocked.ok is False


def test_standard_adjustment_endpoint():
    old = _qc_for(4)
    old_issued = routes.issue_profile(old["id"], {})
    assert old_issued.ok is True

    retest = routes.submit_retest(4, {"异常值个数": 1, "检查结论": "不通过"})
    assert retest.ok is True

    adjusted = routes.create_criteria({"max_abnormal": 1, "changed_by": "质控组长"})
    assert adjusted.ok is True
    assert store.find("hydro_measure", retest.entry["id"])["检查结论"] == "通过"

    recomputed = routes.recompute_issuance(old_issued.entry["id"])
    assert recomputed["标准版本"] == 1
    assert recomputed["matches"] is True
    assert recomputed["current_standard_version"] == 2
