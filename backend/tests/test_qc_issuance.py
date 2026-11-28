# -*- coding: utf-8 -*-
"""可复算质控签发单测试：按剖面检查结论签发、复测轮次、引用与版本回查。"""
from __future__ import annotations

import concurrent.futures

import pytest

from app.services import qc_issuance
from app.services.data_qc import DataQcService
from app.services.hydro_measure import HydroMeasureService
from app.store import store


@pytest.fixture(autouse=True)
def reset_store():
    store.reset()
    qc_issuance.reset_locks()


def _qc(entry_id: int = 1) -> dict:
    return store.find("data_qc", entry_id)


def _make_qc(measurement_id: int, profile_key: str | None = None) -> dict:
    source = store.find("hydro_measure", measurement_id)
    profile_key = profile_key or qc_issuance.profile_key_of(source)
    return store.append_with_id("data_qc", {
        "数据来源": f"水文测量-{source.get('测量站位')}",
        "质控标准": "CTD剖面标准质控",
        "异常值个数": str(source.get("异常值个数") or ""),
        "质控结论": source.get("检查结论") or "待评估",
        "修正措施": "",
        "质控人": "质控员",
        "质控日期": "2026-11-25",
        "备注说明": "",
        "status": "待质控",
        "pending": True,
        "abnormal": False,
        "triggered_by": "hydro_measure",
        "source_entry_id": measurement_id,
        "source_measurement_id": measurement_id,
        "profile_key": profile_key,
        "measurement_round": qc_issuance.measurement_round(source),
    })


# ============================================================
# 1. 签发单按剖面检查结论办理，且可复算
# ============================================================
def test_issue_creates_recomputable_issuance():
    entry = _make_qc(4)
    svc = DataQcService()
    issued, message = svc.run_action(entry["id"], "签发报告", {"质控人": "质控员A"})

    assert issued is not None, message
    assert issued["status"] == "已签发"
    assert issued["profile_key"] == "S03#50m"
    assert issued["measurement_id"] == 4
    assert issued["measurement_round"] == 1
    assert issued["异常值个数"] == 0
    assert issued["质控结论"] == "通过"
    assert issued["复算摘要"]
    assert entry["status"] == "已签发"
    assert entry["issuance_id"] == issued["id"]

    recalculated = qc_issuance.recompute(issued["id"])
    assert recalculated["recomputable"] is True
    assert recalculated["matches"] is True
    assert recalculated["recomputed_conclusion"] == "通过"


# ============================================================
# 2. 待处理异常值不得以质控通过签发
# ============================================================
def test_pending_abnormal_values_block_issuance():
    source = store.find("hydro_measure", 4)
    source["待处理异常值"] = 2
    entry = _make_qc(4)

    issued, message = DataQcService().run_action(entry["id"], "签发报告")

    assert issued is None
    assert "待处理异常值" in message
    assert entry["status"] == "待质控"
    failed = qc_issuance_request_for("S03#50m", "待补办")
    assert failed is not None


# ============================================================
# 3. 空结果不能视作零异常
# ============================================================
def test_empty_abnormal_result_is_not_zero():
    source = store.find("hydro_measure", 4)
    source["异常值个数"] = ""
    entry = _make_qc(4)

    issued, message = DataQcService().run_action(entry["id"], "签发报告")

    assert issued is None, "空异常值结果不应签发"
    assert "异常值统计" in message
    failed = qc_issuance_request_for("S03#50m", "待补办")
    assert failed is not None
    assert "异常值统计" in failed["missing_checks"]


# ============================================================
# 4. 两个站位同深度分别核验，S03 结论不复用 S04
# ============================================================
def test_same_depth_stations_are_independent():
    s03_qc = _make_qc(4)
    s04_qc = _make_qc(5)
    svc = DataQcService()

    issued, message = svc.run_action(s03_qc["id"], "签发报告")
    assert issued is not None, message
    assert issued["profile_key"] == "S03#50m"

    # S04 尚未单独签发，不应凭空得到 S03 的结论。
    assert qc_issuance.active_issuance_for("S04#50m") is None
    s04_issued, message = svc.run_action(s04_qc["id"], "签发报告")
    assert s04_issued is not None, message
    assert s04_issued["id"] != issued["id"]
    assert s04_issued["profile_key"] == "S04#50m"
    assert s04_issued["measurement_id"] == 5
    assert s04_qc["issuance_id"] == s04_issued["id"]


# ============================================================
# 5. 签发与复测并发：一份签发结果必须同轮
# ============================================================
def test_issue_and_retest_concurrently_stay_same_round():
    qc_entry = _make_qc(4)
    service = DataQcService()
    hydro = HydroMeasureService()

    def do_issue():
        return service.run_action(qc_entry["id"], "签发报告", {"质控人": "质控员"})

    def do_retest():
        return hydro.run_action(4, "提交复测", {"异常值个数": 1, "检查结论": "不通过"})

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        issue_future = pool.submit(do_issue)
        retest_future = pool.submit(do_retest)
        issued, message = issue_future.result()
        retest, _ = retest_future.result()

    assert issued is not None, message
    assert retest is not None
    issuance = store.find("qc_issuance", issued["id"])
    # 签发单的测量轮次、测量 id 与剖面快照必须来自同一轮。
    assert issuance["measurement_round"] == 1
    assert issuance["measurement_id"] == 4
    assert issuance["复算输入"]["measurement_round"] == 1
    assert issuance["复算输入"]["measurement_id"] == 4
    assert qc_issuance.recompute(issuance["id"])["matches"] is True


# ============================================================
# 6. 复测后资料员知道哪一轮可引用
# ============================================================
def test_reference_returns_issued_round_not_latest_retest():
    qc_entry = _make_qc(4)
    issued, message = DataQcService().run_action(qc_entry["id"], "签发报告")
    assert issued is not None, message

    retest, _ = HydroMeasureService().run_action(
        4, "提交复测", {"异常值个数": 1, "检查结论": "不通过"})
    assert retest is not None

    result = qc_issuance.request_reference("S03#50m", requested_by="资料员")
    assert result["ok"] is True, result["message"]
    reference = result["reference"]
    assert reference["可引用轮次"] == 1
    assert reference["measurement_id"] == 4
    assert reference["是否最新轮次"] is False
    assert reference["异常值个数"] == 0

    # 若资料员误点最新复测（第 2 轮），必须阻止误引用。
    blocked = qc_issuance.request_reference(
        "S03#50m", measurement_id=retest["id"], requested_by="资料员")
    assert blocked["ok"] is False
    assert "不是实际签发" in blocked["message"]


# ============================================================
# 7. 退回重测把剖面转入待处理，并阻止资料员引用
# ============================================================
def test_retest_rejection_moves_profile_pending_and_blocks_reference():
    qc_entry = _make_qc(4)
    issued, message = DataQcService().run_action(qc_entry["id"], "签发报告")
    assert issued is not None, message

    rejected, message = DataQcService().run_action(qc_entry["id"], "退回重测")
    assert rejected is not None, message

    snapshot = qc_issuance.profile_snapshot("S03#50m")
    assert snapshot["profile_status"] == "待处理"
    assert qc_issuance.active_issuance_for("S03#50m") is None
    invalidated = store.find("qc_issuance", issued["id"])
    assert invalidated["status"] == "已失效"
    assert invalidated["referenceable"] is False

    blocked = qc_issuance.request_reference("S03#50m", requested_by="资料员")
    assert blocked["ok"] is False
    assert "待处理" in blocked["message"]
    assert qc_issuance.reference_reports("S03#50m") == []


# ============================================================
# 8. 失败签发请求可查到需要补办的检查项
# ============================================================
def test_failed_request_lists_missing_checks():
    source = store.find("hydro_measure", 4)
    source["检查项"] = {"温度剖面完整性": "通过", "盐度剖面完整性": "通过"}  # 缺异常值统计
    source["异常值个数"] = ""
    entry = _make_qc(4)

    issued, message = DataQcService().run_action(entry["id"], "签发报告")
    assert issued is None
    failed = qc_issuance_request_for("S03#50m", "待补办")
    assert failed is not None
    assert "异常值统计" in failed["missing_checks"]
    assert failed["measurement_id"] == 4


# ============================================================
# 9. 标准调整后重新判定复测，旧签发单按当时版本回查
# ============================================================
def test_standard_adjustment_rejudges_retest_and_keeps_old_issuance():
    qc_entry = _make_qc(4)
    issued, message = DataQcService().run_action(qc_entry["id"], "签发报告")
    assert issued is not None, message
    assert issued["标准版本"] == 1
    assert issued["异常值个数"] == 0

    retest, _ = HydroMeasureService().run_action(
        4, "提交复测", {"异常值个数": 1, "检查结论": "不通过"})
    assert retest["检查结论"] == "不通过"

    # 把标准放宽到允许 1 个异常，复测应被重新判定为通过。
    result = qc_issuance.adjust_criteria(max_abnormal=1)
    assert result["criteria"]["version"] == 2
    rejudged_ids = [row["id"] for row in result["rejudged"]]
    assert retest["id"] in rejudged_ids
    assert store.find("hydro_measure", retest["id"])["检查结论"] == "通过"
    assert store.find("hydro_measure", retest["id"])["判定标准版本"] == 2

    # 原签发单仍按 v1 标准、当时的异常数和测量版本回查。
    old = store.find("qc_issuance", issued["id"])
    assert old["标准版本"] == 1
    assert old["异常值个数"] == 0
    assert old["measurement_version"] == 1
    recalculated = qc_issuance.recompute(old["id"])
    assert recalculated["matches"] is True
    assert recalculated["current_standard_version"] == 2
    assert recalculated["标准版本"] == 1


# ============================================================
# 10. 端到端：S03 原测量 0 异常与复测 1 异常并发，再单独签发 S04
# ============================================================
def test_scenario_s03_retest_and_s04_issuance_reports():
    s03_qc = _make_qc(4)
    s04_qc = _make_qc(5)
    service = DataQcService()
    hydro = HydroMeasureService()

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_issue = pool.submit(service.run_action, s03_qc["id"], "签发报告", {"质控人": "质控员"})
        f_retest = pool.submit(hydro.run_action, 4, "提交复测",
                               {"异常值个数": 1, "检查结论": "不通过"})
        s03_issued, s03_message = f_issue.result()
        retest, retest_message = f_retest.result()

    assert s03_issued is not None, s03_message
    assert retest is not None, retest_message

    s04_issued, s04_message = service.run_action(s04_qc["id"], "签发报告", {"质控人": "质控员"})
    assert s04_issued is not None, s04_message

    reports = qc_issuance.reference_reports()
    by_profile = {report["profile_key"]: report for report in reports}
    assert set(by_profile) == {"S03#50m", "S04#50m"}

    s03 = by_profile["S03#50m"]
    assert s03["异常值个数"] == 0          # 取已签发的原测量
    assert s03["measurement_round"] == 1
    assert s03["is_latest_round"] is False  # 已有第 2 轮复测（1 异常）未签发
    assert s03["latest_round"] == 2

    s04 = by_profile["S04#50m"]
    assert s04["异常值个数"] == 0
    assert s04["measurement_id"] == 5
    assert s04["is_latest_round"] is True

    # 复测的 1 个异常不会被写进任何已签发报告。
    assert all(report["异常值个数"] == 0 for report in reports)

    # S03 第 2 轮若单独签发，才应出现 1 异常、且不能通过与 v1 标准。
    blocked, blocked_message = service.run_action(
        s03_qc["id"], "签发报告", {"measurement_round": 2, "质控人": "质控员"})
    assert blocked is None
    assert "超过标准" in blocked_message


# ============================================================
# 11. 退回重测后必须补报复测才能重新签发
# ============================================================
def test_pending_profile_cannot_reissue_old_round():
    qc_entry = _make_qc(4)
    issued, message = DataQcService().run_action(qc_entry["id"], "签发报告")
    assert issued is not None, message

    rejected, message = DataQcService().run_action(qc_entry["id"], "退回重测")
    assert rejected is not None, message

    blocked, message = DataQcService().run_action(
        qc_entry["id"], "签发报告", {"measurement_id": 4})
    assert blocked is None
    assert "待处理" in message

    retest, retest_message = HydroMeasureService().run_action(
        4, "提交复测", {"异常值个数": 0, "检查结论": "通过"})
    assert retest is not None, retest_message
    retest_entry = _make_qc(retest["id"])
    reissued, reissued_message = DataQcService().run_action(retest_entry["id"], "签发报告")
    assert reissued is not None, reissued_message
    assert reissued["measurement_round"] == 2
    assert reissued["异常值个数"] == 0
    assert qc_issuance.profile_snapshot("S03#50m")["profile_status"] == "正常"
    allowed = qc_issuance.request_reference("S03#50m", requested_by="资料员")
    assert allowed["ok"] is True
    assert allowed["reference"]["可引用轮次"] == 2


def test_retest_generates_independent_qc_task():
    retest, message = HydroMeasureService().run_action(
        4, "提交复测", {"异常值个数": 1, "检查结论": "不通过"})
    assert retest is not None, message
    tasks = [
        row for row in store.rows("data_qc")
        if row.get("triggered_by") == "hydro_measure" and row.get("source_entry_id") == retest["id"]
    ]
    assert len(tasks) == 1
    assert tasks[0]["measurement_round"] == 2
    assert tasks[0]["profile_key"] == "S03#50m"


def qc_issuance_request_for(profile_key: str, status: str) -> dict | None:
    for row in store.rows("qc_issuance_request"):
        if row.get("profile_key") == profile_key and row.get("status") == status:
            return row
    return None
