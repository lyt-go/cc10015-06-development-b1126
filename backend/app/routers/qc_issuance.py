"""可复算质控签发单接口：按剖面签发、回查复算、复测、引用与可领取报告。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from app.schemas import ActionResult
from app.services import qc_issuance
from app.services import service_for
from app.store import store

router = APIRouter(prefix="/api", tags=["质控签发"])


def _require_hydro(entry_id: int) -> dict[str, Any]:
    entry = store.find("hydro_measure", entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"水文剖面 {entry_id} 不存在或已归档")
    return entry


@router.post("/data_qc/{entry_id}/profile-issuance", response_model=ActionResult)
def issue_profile(entry_id: int, payload: dict[str, Any] | None = None) -> ActionResult:
    """按剖析面检查结论办理签发：质控记录的签发入口。

    payload 可指定 measurement_id / measurement_round，未指定时使用质控记录
    绑定的那一轮测量。返回的 entry 为可复算签发单。
    """
    service = service_for("data_qc")
    entry = store.find("data_qc", entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"质控记录 {entry_id} 不存在或已归档")
    issued, message = service.run_action(entry_id, "签发报告", payload or {})
    return ActionResult(ok=issued is not None, message=message, entry=issued)


@router.get("/qc-issuance")
def list_issuances(
    profile_key: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    rows = store.rows("qc_issuance")
    if profile_key:
        rows = [row for row in rows if row.get("profile_key") == profile_key]
    if status:
        rows = [row for row in rows if row.get("status") == status]
    return {"items": rows, "total": len(rows)}


@router.get("/qc-issuance/requests")
def list_requests(
    profile_key: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """签发请求台账：失败的请求可查到需要补办的检查项。"""
    rows = store.rows("qc_issuance_request")
    if profile_key:
        rows = [row for row in rows if row.get("profile_key") == profile_key]
    if status:
        rows = [row for row in rows if row.get("status") == status]
    return {"items": rows, "total": len(rows)}


@router.get("/qc-issuance/reports")
def list_referenceable_reports(profile_key: str | None = None) -> dict[str, Any]:
    """资料员可领取的报告：带异常数量、来源轮次和是否最新轮次。"""
    reports = qc_issuance.reference_reports(profile_key)
    return {"items": reports, "total": len(reports)}


@router.get("/qc-issuance/profiles/{profile_key}")
def get_profile(profile_key: str) -> dict[str, Any]:
    snapshot = qc_issuance.profile_snapshot(profile_key)
    if snapshot is None:
        raise HTTPException(status_code=404, detail=f"剖面「{profile_key}」不存在")
    return snapshot


@router.get("/qc-issuance/{issuance_id}")
def get_issuance(issuance_id: int) -> dict[str, Any]:
    issuance = store.find("qc_issuance", issuance_id)
    if issuance is None:
        raise HTTPException(status_code=404, detail=f"签发单 {issuance_id} 不存在")
    return issuance


@router.get("/qc-issuance/{issuance_id}/recompute")
def recompute_issuance(issuance_id: int) -> dict[str, Any]:
    result = qc_issuance.recompute(issuance_id)
    if result is None:
        raise HTTPException(status_code=404, detail=f"签发单 {issuance_id} 不存在")
    return result


@router.post("/hydro_measure/{entry_id}/retest", response_model=ActionResult)
def submit_retest(entry_id: int, payload: dict[str, Any] | None = None) -> ActionResult:
    """测量组补报同一剖面的复测，返回新轮次测量。"""
    _require_hydro(entry_id)
    service = service_for("hydro_measure")
    created, message = service.run_action(entry_id, "提交复测", payload or {})
    return ActionResult(ok=created is not None, message=message, entry=created)


@router.post("/hydro_measure/reference-requests", response_model=ActionResult)
def request_reference(payload: dict[str, Any]) -> ActionResult:
    """资料员按剖面申请引用；只放行实际签发的那一轮。"""
    profile_key = qc_issuance.make_profile_key(
        payload.get("测量站位") or payload.get("station"),
        payload.get("测量深度") if payload.get("测量深度") is not None else payload.get("depth"),
    )
    if not profile_key:
        profile_key = str(payload.get("profile_key") or "")
    measurement_id, has_measurement = qc_issuance.parse_count(payload.get("measurement_id"))
    result = qc_issuance.request_reference(
        profile_key,
        measurement_id=measurement_id if has_measurement else None,
        requested_by=str(payload.get("requested_by") or payload.get("资料员") or ""),
    )
    return ActionResult(
        ok=bool(result.get("ok")),
        message=str(result.get("message", "")),
        entry=result.get("reference"),
    )


@router.get("/hydro_measure/reference-requests")
def list_reference_requests(profile_key: str | None = None) -> dict[str, Any]:
    rows = store.rows("hydro_reference")
    if profile_key:
        rows = [row for row in rows if row.get("profile_key") == profile_key]
    return {"items": rows, "total": len(rows)}


@router.post("/qc-criteria", response_model=ActionResult)
def create_criteria(payload: dict[str, Any] | None = None) -> ActionResult:
    """调整质控判定标准：生成新版本并重新判定尚未固化的复测。"""
    payload = payload or {}
    result = qc_issuance.adjust_criteria(
        name=str(payload.get("name") or "CTD剖面标准质控"),
        max_abnormal=int(payload.get("max_abnormal", 0)),
        required_checks=payload.get("required_checks"),
        changed_by=str(payload.get("changed_by") or ""),
    )
    criteria = result["criteria"]
    return ActionResult(
        ok=True,
        message=(
            f"质控标准「{criteria.get('name')}」已升级到 v{criteria.get('version')}，"
            f"重新判定 {len(result['rejudged'])} 条复测"
        ),
        entry={"criteria": criteria, "rejudged": result["rejudged"]},
    )
