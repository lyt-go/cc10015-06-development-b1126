"""可复算质控签发单：按水文剖面的检查结论办理签发、回查与引用。

设计要点
--------
* 剖面身份 = 测量站位 + 测量深度。同深度不同站位是两条独立剖面，
  S03 的质控结论不会复用到 S04。
* 轮次：同一剖面的每次复测递增 ``测量轮次`` / ``测量版本``；签发单只记录
  一个轮次的测量 id、版本、检查结论与异常数，保证“剖面和检查结论同轮”。
* 可复算：签发时把判定输入（标准版本、异常数、检查项、测量版本）固化，
  复算只使用固化快照，不读取当前标准；标准调整后旧签发单仍可原样回查。
* 空结果 != 0 异常：异常值个数缺失/为空时按“检查项缺失”拒绝签发，并
  在失败请求里留下需要补办的检查项。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from typing import Any

from app.store import store

PROFILE_TABLE = "hydro_measure"
ISSUANCE_TABLE = "qc_issuance"
REQUEST_TABLE = "qc_issuance_request"
REFERENCE_TABLE = "hydro_reference"
CRITERIA_TABLE = "qc_criteria"

PASS = "通过"
FAIL = "不通过"
PENDING = "待评估"

ISSUED = "已签发"
ISSUE_FAILED = "待补办"
INVALIDATED = "已失效"
PROFILE_PENDING = "待处理"
PROFILE_NORMAL = "正常"

REQUEST_ISSUED = "已签发"
REQUEST_BLOCKED = "已阻止"
REQUEST_AVAILABLE = "可引用"

# 剖面级别的串行锁：签发、复测、引用、退回重测都必须在同一把锁内完成，
# 否则“拟签发时刚好补报复测”会出现剖面与结论跨轮混用。
_profile_locks: dict[str, threading.Lock] = {}
_profile_locks_guard = threading.Lock()


def _profile_lock(profile_key: str) -> threading.Lock:
    with _profile_locks_guard:
        lock = _profile_locks.get(profile_key)
        if lock is None:
            lock = threading.Lock()
            _profile_locks[profile_key] = lock
        return lock


def reset_locks() -> None:
    with _profile_locks_guard:
        _profile_locks.clear()


# ---------------------------------------------------------------- 基础工具

def normalize_depth(value: Any) -> str:
    """把 10 / 10m / 10米 / 10.0 统一成 10m，保证同深度可比较。"""
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    match = re.match(r"^([+-]?\d+(?:\.\d+)?)\s*([a-zA-Z米]*)", text)
    if not match:
        return text
    number = float(match.group(1))
    unit = (match.group(2) or "").lower()
    if unit in ("", "m", "米", "meter", "meters"):
        unit = "m"
    if number.is_integer():
        number_text = str(int(number))
    else:
        number_text = str(number)
    return f"{number_text}{unit}"


def station_of(entry: dict[str, Any]) -> str:
    return str(entry.get("测量站位") or "").strip()


def depth_of(entry: dict[str, Any]) -> str:
    for field in ("测量深度", "深度", "采样深度"):
        text = normalize_depth(entry.get(field))
        if text:
            return text
    return ""


def profile_key_of(entry: dict[str, Any]) -> str:
    station = station_of(entry)
    depth = depth_of(entry)
    if not station or not depth:
        return ""
    return make_profile_key(station, depth)


def make_profile_key(station: Any, depth: Any) -> str:
    station_text = str(station or "").strip()
    depth_text = normalize_depth(depth)
    if not station_text or not depth_text:
        return ""
    return f"{station_text}#{depth_text}"


def parse_count(value: Any) -> tuple[int | None, bool]:
    """解析异常值个数，返回 (数值, 是否显式给出)。

    空字符串、None、无法解析都视为“未给出”，不能当作 0。
    """
    if value is None:
        return None, False
    if isinstance(value, bool):
        return int(value), True
    if isinstance(value, int):
        return value, True
    if isinstance(value, float):
        return int(value), value.is_integer()
    text = str(value).strip()
    if text == "":
        return None, False
    try:
        number = float(text)
    except ValueError:
        return None, False
    if number != int(number):
        return None, False
    return int(number), True


def parse_pending(value: Any) -> int:
    number, present = parse_count(value)
    if present and number is not None and number > 0:
        return number
    return 0


def normalize_check_state(value: Any) -> str:
    text = str(value or "").strip()
    if text in (PASS, "已通过", "合格", "ok", "OK", "true", "True"):
        return PASS
    if text in (FAIL, "未通过", "不合格", "false", "False"):
        return FAIL
    return text or "缺失"


def normalize_checks(raw: Any) -> dict[str, str]:
    """把检查项统一成 {检查项: 通过/不通过/缺失}。"""
    checks: dict[str, str] = {}
    if raw is None:
        return checks
    if isinstance(raw, dict):
        for name, state in raw.items():
            checks[str(name).strip()] = normalize_check_state(state)
        return checks
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, dict):
                name = item.get("检查项") or item.get("name") or item.get("项目")
                state = item.get("结论") or item.get("结果") or item.get("state") or item.get("passed")
                if name:
                    checks[str(name).strip()] = normalize_check_state(state)
            elif item:
                checks[str(item).strip()] = PASS
        return checks
    text = str(raw).strip()
    if text:
        checks[text] = PASS
    return checks


def _int_value(value: Any, default: int = 1) -> int:
    number, present = parse_count(value)
    return number if present and number is not None else default


def measurement_round(entry: dict[str, Any]) -> int:
    return _int_value(entry.get("测量轮次"), 1)


def measurement_version(entry: dict[str, Any]) -> int:
    return _int_value(entry.get("测量版本"), measurement_round(entry))


def _canonical(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def _today() -> str:
    from datetime import date

    return date.today().isoformat()


def recompute_digest(payload: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 标准台账

def list_criteria(name: str | None = None) -> list[dict[str, Any]]:
    rows = store.rows(CRITERIA_TABLE)
    if name:
        rows = [row for row in rows if row.get("name") == name]
    return sorted(rows, key=lambda row: (int(row.get("version", 0)), int(row.get("id", 0))))


def active_criteria(name: str | None = None) -> dict[str, Any] | None:
    rows = [row for row in store.rows(CRITERIA_TABLE) if row.get("effective")]
    if name:
        rows = [row for row in rows if row.get("name") == name]
    if not rows:
        return None
    return max(rows, key=lambda row: int(row.get("version", 0)))


def criteria_by_version(name: str, version: Any) -> dict[str, Any] | None:
    for row in store.rows(CRITERIA_TABLE):
        if row.get("name") == name and int(row.get("version", 0)) == _int_value(version, 0):
            return row
    return None


def adjust_criteria(
    *,
    name: str = "CTD剖面标准质控",
    max_abnormal: int = 0,
    required_checks: list[str] | None = None,
    changed_by: str = "",
) -> dict[str, Any]:
    """新增一个标准版本并重新判定尚未签发的复测。

    已签发单保存的是旧版本快照，不会被新标准改写。
    """
    versions = list_criteria(name)
    next_version = max((int(row.get("version", 0)) for row in versions), default=0) + 1
    checks = required_checks or ["温度剖面完整性", "盐度剖面完整性", "异常值统计"]
    for row in versions:
        row["effective"] = False
    criteria = store.append_with_id(CRITERIA_TABLE, {
        "name": name,
        "version": next_version,
        "max_abnormal": int(max_abnormal),
        "required_checks": list(checks),
        "effective": True,
        "changed_by": changed_by,
    })
    rejudged = rejudge_retests(criteria)
    return {"criteria": criteria, "rejudged": rejudged}


def _conclusion_from_count(abnormal_count: int | None, criteria: dict[str, Any]) -> str:
    if abnormal_count is None:
        return PENDING
    return PASS if abnormal_count <= int(criteria.get("max_abnormal", 0)) else FAIL


def rejudge_retests(criteria: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """标准调整后重新判定复测轮次。

    只重判尚未被签发单固化的测量；旧签发单的检查结论保持原样。
    """
    criteria = criteria or active_criteria()
    if criteria is None:
        return []
    issued_measurement_ids = {
        int(row.get("measurement_id"))
        for row in store.rows(ISSUANCE_TABLE)
        if row.get("status") == ISSUED and row.get("measurement_id") is not None
    }
    rejudged: list[dict[str, Any]] = []
    for entry in store.rows(PROFILE_TABLE):
        if not profile_key_of(entry):
            continue
        if measurement_round(entry) <= 1:
            continue
        if int(entry.get("id", 0)) in issued_measurement_ids:
            continue
        if entry.get("status") in ("待测量",):
            # 尚未测量的复测不进入质控判定。
            continue
        abnormal_count = parse_count(entry.get("异常值个数"))[0]
        conclusion = _conclusion_from_count(abnormal_count, criteria)
        entry["检查结论"] = conclusion
        entry["判定标准版本"] = int(criteria.get("version", 0))
        entry["需要重新判定"] = False
        entry["重新判定时间"] = _today()
        # 同步尚未签发的质控任务，避免任务上仍是旧结论。
        for task in store.rows("data_qc"):
            if (
                task.get("triggered_by") == "hydro_measure"
                and task.get("source_entry_id") == entry.get("id")
                and task.get("status") not in (ISSUED, "需重测")
            ):
                task["质控结论"] = conclusion
                task["质控标准"] = criteria.get("name")
                task["标准版本"] = int(criteria.get("version", 0))
        rejudged.append(dict(entry))
    return rejudged


# ---------------------------------------------------------------- 轮次与剖面

def measurements_for(profile_key: str) -> list[dict[str, Any]]:
    if not profile_key:
        return []
    rows = [
        row for row in store.rows(PROFILE_TABLE)
        if profile_key_of(row) == profile_key
    ]
    return sorted(rows, key=lambda row: (measurement_round(row), int(row.get("id", 0))))


def latest_measurement(profile_key: str) -> dict[str, Any] | None:
    rows = measurements_for(profile_key)
    return rows[-1] if rows else None


def resolve_measurement(
    profile_key: str,
    *,
    measurement_id: int | None = None,
    round_no: int | None = None,
) -> tuple[dict[str, Any] | None, str]:
    rows = measurements_for(profile_key)
    if not rows:
        return None, f"剖面「{profile_key}」没有测量记录"
    if measurement_id is not None:
        for row in rows:
            if int(row.get("id", 0)) == int(measurement_id):
                return row, ""
        return None, f"测量 {measurement_id} 不属于剖面「{profile_key}」"
    if round_no is not None:
        for row in rows:
            if measurement_round(row) == int(round_no):
                return row, ""
        return None, f"剖面「{profile_key}」没有第 {round_no} 轮测量"
    return rows[-1], ""


def profile_snapshot(profile_key: str) -> dict[str, Any] | None:
    rows = measurements_for(profile_key)
    if not rows:
        return None
    latest = rows[-1]
    issuance = active_issuance_for(profile_key)
    return {
        "profile_key": profile_key,
        "测量站位": station_of(latest),
        "测量深度": depth_of(latest),
        "profile_status": latest.get("profile_status", PROFILE_NORMAL),
        "latest_round": measurement_round(latest),
        "latest_measurement_id": latest.get("id"),
        "measurement_count": len(rows),
        "rounds": [
            {
                "measurement_id": row.get("id"),
                "round": measurement_round(row),
                "version": measurement_version(row),
                "status": row.get("status"),
                "异常值个数": parse_count(row.get("异常值个数"))[0],
                "检查结论": row.get("检查结论", PENDING),
                "待处理异常值": parse_pending(row.get("待处理异常值")),
                "is_latest": row is latest,
                "issued": _is_measurement_issued(int(row.get("id", 0))),
            }
            for row in rows
        ],
        "referenceable_issuance_id": issuance.get("id") if issuance else None,
        "referenceable_round": issuance.get("measurement_round") if issuance else None,
        "referenceable_measurement_id": issuance.get("measurement_id") if issuance else None,
    }


def _is_measurement_issued(measurement_id: int) -> bool:
    return any(
        int(row.get("measurement_id", 0)) == measurement_id and row.get("status") == ISSUED
        for row in store.rows(ISSUANCE_TABLE)
    )


def active_issuance_for(profile_key: str) -> dict[str, Any] | None:
    rows = [
        row for row in store.rows(ISSUANCE_TABLE)
        if row.get("profile_key") == profile_key and row.get("status") == ISSUED
    ]
    if not rows:
        return None
    return max(rows, key=lambda row: (int(row.get("measurement_round", 0)), int(row.get("id", 0))))


# ---------------------------------------------------------------- 签发

def _record_request(
    *,
    profile_key: str,
    station: str,
    depth: str,
    measurement: dict[str, Any] | None,
    status: str,
    reason: str,
    missing_checks: list[str],
    issuance: dict[str, Any] | None = None,
    requested_by: str = "",
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    record = store.append_with_id(REQUEST_TABLE, {
        "profile_key": profile_key,
        "测量站位": station,
        "测量深度": depth,
        "measurement_id": measurement.get("id") if measurement else None,
        "measurement_round": measurement_round(measurement) if measurement else None,
        "measurement_version": measurement_version(measurement) if measurement else None,
        "status": status,
        "reason": reason,
        "missing_checks": list(missing_checks),
        "issuance_id": issuance.get("id") if issuance else None,
        "requested_by": requested_by,
        "detail": detail or {},
    })
    return record


def issue_for_profile(
    profile_key: str,
    *,
    measurement_id: int | None = None,
    round_no: int | None = None,
    values: dict[str, Any] | None = None,
    qc_entry: dict[str, Any] | None = None,
    inspector: str = "",
) -> dict[str, Any]:
    """按剖面检查结论办理签发。

    返回 ``{ok, issuance, request, message, missing_checks}``；失败也会落一条
    ``待补办`` 请求，供后续查询需要补办的检查项。
    """
    values = values or {}
    station = str(values.get("测量站位") or "")
    depth = normalize_depth(values.get("测量深度"))
    if not profile_key:
        profile_key = make_profile_key(station, depth)
    # 只给了测量 id 时，先按 id 找到测量再推导剖面键。
    if not profile_key and measurement_id is not None:
        source = store.find(PROFILE_TABLE, int(measurement_id))
        if source is not None:
            profile_key = profile_key_of(source)
    # 仅给轮次不给剖面时不做猜测：同一轮次在多个剖面都存在，猜错会把
    # S03 的结论签到 S04 上，宁可拒绝。
    if not profile_key:
        return {
            "ok": False,
            "issuance": None,
            "request": None,
            "message": "缺少测量站位或测量深度，无法按剖面签发",
            "missing_checks": ["测量站位", "测量深度"],
        }

    with _profile_lock(profile_key):
        measurement, error = resolve_measurement(
            profile_key, measurement_id=measurement_id, round_no=round_no)
        if measurement is None:
            request = _record_request(
                profile_key=profile_key, station=station, depth=depth, measurement=None,
                status=ISSUE_FAILED, reason=error,
                missing_checks=["剖面测量记录"], requested_by=inspector,
            )
            return {"ok": False, "issuance": None, "request": request,
                    "message": error, "missing_checks": ["剖面测量记录"]}

        station = station_of(measurement)
        depth = depth_of(measurement)
        # 已退回重测的旧测量不得再次以质控通过签发；必须走复测轮次。
        if measurement.get("profile_status") == PROFILE_PENDING and (
            str(measurement.get("检查结论") or "") != PASS
            or str(measurement.get("status")) == "数据异常"
        ):
            request = _record_request(
                profile_key=profile_key, station=station, depth=depth, measurement=measurement,
                status=ISSUE_FAILED, reason="剖面已退回重测并转入待处理，需先补报复测",
                missing_checks=["复测剖面", "重新质控"], requested_by=inspector,
            )
            return {"ok": False, "issuance": None, "request": request,
                    "message": "剖面已退回重测并转入待处理，需先补报复测",
                    "missing_checks": ["复测剖面", "重新质控"]}
        criteria = active_criteria()
        if criteria is None:
            request = _record_request(
                profile_key=profile_key, station=station, depth=depth, measurement=measurement,
                status=ISSUE_FAILED, reason="没有可用的质控判定标准",
                missing_checks=["质控标准"], requested_by=inspector,
            )
            return {"ok": False, "issuance": None, "request": request,
                    "message": "没有可用的质控判定标准", "missing_checks": ["质控标准"]}

        # 判定输入优先取本次提交的检查结论/异常数，其次取该轮测量上的值。
        supplied_checks = normalize_checks(values.get("检查项") or values.get("checks"))
        stored_checks = normalize_checks(measurement.get("检查项") or measurement.get("checks"))
        checks = {**stored_checks, **supplied_checks}
        conclusion = str(
            values.get("检查结论")
            or values.get("质控结论")
            or measurement.get("检查结论")
            or ""
        ).strip()
        abnormal_count, count_present = parse_count(
            values.get("异常值个数") if "异常值个数" in values else measurement.get("异常值个数"))
        pending_abnormal = parse_pending(
            values.get("待处理异常值") if "待处理异常值" in values else measurement.get("待处理异常值"))

        missing_checks: list[str] = []
        reasons: list[str] = []

        required_checks = list(criteria.get("required_checks") or [])
        for check in required_checks:
            state = checks.get(check)
            if state is None:
                missing_checks.append(check)
            elif state != PASS:
                reasons.append(f"检查项「{check}」未通过（{state}）")
        if conclusion in ("", PENDING):
            missing_checks.append("检查结论")
        elif conclusion != PASS:
            reasons.append(f"剖面检查结论为「{conclusion}」，不允许以质控通过签发")
        if not count_present or abnormal_count is None:
            # 空结果不是零异常，必须补做异常值统计。
            missing_checks.append("异常值统计")
        elif abnormal_count > int(criteria.get("max_abnormal", 0)):
            reasons.append(
                f"异常值个数 {abnormal_count} 超过标准「{criteria.get('name')}」v{criteria.get('version')} "
                f"允许的 {criteria.get('max_abnormal')}")
        if pending_abnormal > 0:
            reasons.append(f"仍有 {pending_abnormal} 个待处理异常值，不能签发质控通过")

        detail = {
            "criteria": criteria.get("name"),
            "criteria_version": criteria.get("version"),
            "abnormal_count": abnormal_count,
            "checks": checks,
        }
        if missing_checks or reasons:
            reason = "；".join(reasons) if reasons else "需要补办检查项：" + "、".join(missing_checks)
            request = _record_request(
                profile_key=profile_key, station=station, depth=depth,
                measurement=measurement, status=ISSUE_FAILED, reason=reason,
                missing_checks=missing_checks, requested_by=inspector, detail=detail,
            )
            if measurement.get("status") != "数据异常":
                measurement["签发状态"] = "签发失败"
            return {"ok": False, "issuance": None, "request": request,
                    "message": reason, "missing_checks": missing_checks}

        # 同一轮只允许一张有效签发单：重复办理时返回已有单，保持幂等。
        existing = active_issuance_for(profile_key)
        if existing and int(existing.get("measurement_id", 0)) == int(measurement.get("id", 0)):
            return {
                "ok": True,
                "issuance": existing,
                "request": _record_request(
                    profile_key=profile_key, station=station, depth=depth,
                    measurement=measurement, status=REQUEST_ISSUED,
                    reason="该轮已签发，返回已有签发单", missing_checks=[],
                    issuance=existing, requested_by=inspector),
                "message": f"剖面「{profile_key}」第 {measurement_round(measurement)} 轮已签发",
                "missing_checks": [],
            }

        latest_row = latest_measurement(profile_key)
        latest_round = measurement_round(latest_row) if latest_row else measurement_round(measurement)

        # 固化判定快照；此后标准调整、复测补报都不改写这张单。
        snapshot = {
            "profile_key": profile_key,
            "measurement_id": measurement.get("id"),
            "measurement_round": measurement_round(measurement),
            "measurement_version": measurement_version(measurement),
            "criteria_name": criteria.get("name"),
            "criteria_version": int(criteria.get("version", 0)),
            "max_abnormal": int(criteria.get("max_abnormal", 0)),
            "required_checks": required_checks,
            "abnormal_count": abnormal_count,
            "checks": checks,
            "pending_abnormal": pending_abnormal,
            "conclusion": conclusion,
        }
        digest = recompute_digest(snapshot)
        issuance = store.append_with_id(ISSUANCE_TABLE, {
            "issuance_no": "",
            "profile_key": profile_key,
            "测量站位": station,
            "测量深度": depth,
            "measurement_id": measurement.get("id"),
            "measurement_round": snapshot["measurement_round"],
            "measurement_version": snapshot["measurement_version"],
            "质控标准": criteria.get("name"),
            "标准版本": snapshot["criteria_version"],
            "异常值个数": abnormal_count,
            "检查项": checks,
            "质控结论": conclusion,
            "qc_conclusion": conclusion,
            "检查结论": conclusion,
            "待处理异常值": pending_abnormal,
            "status": ISSUED,
            "referenceable": True,
            "is_latest_round": snapshot["measurement_round"] >= latest_round,
            "latest_round": latest_round,
            "可复算": True,
            "复算摘要": digest,
            "复算输入": snapshot,
            "质控人": inspector or str(values.get("质控人") or ""),
            "qc_entry_id": qc_entry.get("id") if qc_entry else values.get("qc_entry_id"),
            "source_qc_id": qc_entry.get("id") if qc_entry else values.get("qc_entry_id"),
            "invalidated_reason": "",
        })
        issuance["issuance_no"] = f"QC-ISS-{int(issuance['id']):04d}"

        measurement["签发状态"] = ISSUED
        measurement["签发单ID"] = issuance.get("id")
        measurement["质控结论"] = conclusion
        # 复测轮次签发后，剖面从“待处理”恢复正常，资料员可重新引用最新签发轮。
        for row in measurements_for(profile_key):
            row["profile_status"] = PROFILE_NORMAL

        # 同一剖面签发更新轮次后，旧轮次不再是资料员可引用的当前版本，
        # 但仍保留原始快照供回查与复算。
        for prior in store.rows(ISSUANCE_TABLE):
            if (
                prior.get("id") != issuance.get("id")
                and prior.get("profile_key") == profile_key
                and prior.get("status") == ISSUED
            ):
                prior["status"] = "已替代"
                prior["referenceable"] = False
                prior["superseded_by"] = issuance.get("id")
                prior["invalidated_reason"] = "已签发更新的复测轮次"

        if qc_entry is not None:
            qc_entry["status"] = ISSUED
            qc_entry["pending"] = False
            qc_entry["abnormal"] = False
            qc_entry["质控结论"] = conclusion
            qc_entry["异常值个数"] = str(abnormal_count)
            qc_entry["质控人"] = inspector or str(values.get("质控人") or "")
            qc_entry["issuance_id"] = issuance.get("id")
            qc_entry["measurement_id"] = measurement.get("id")
            qc_entry["measurement_round"] = snapshot["measurement_round"]
            qc_entry["标准版本"] = snapshot["criteria_version"]
            qc_entry["referenceable"] = True

        request = _record_request(
            profile_key=profile_key, station=station, depth=depth, measurement=measurement,
            status=REQUEST_ISSUED, reason="签发成功", missing_checks=[],
            issuance=issuance, requested_by=inspector, detail=detail,
        )
        return {
            "ok": True,
            "issuance": issuance,
            "request": request,
            "message": f"已按第 {snapshot['measurement_round']} 轮测量签发质控报告（异常值 {abnormal_count} 个）",
            "missing_checks": [],
        }


# ---------------------------------------------------------------- 复测

def submit_retest(entry_id: int, values: dict[str, Any] | None = None) -> dict[str, Any]:
    """为同一剖面补报一轮复测，轮次和测量版本递增。"""
    values = values or {}
    base = store.find(PROFILE_TABLE, entry_id)
    if base is None:
        return {"ok": False, "entry": None, "message": f"水文剖面 {entry_id} 不存在或已归档"}
    profile_key = profile_key_of(base)
    if not profile_key:
        return {"ok": False, "entry": None,
                "message": "缺少测量站位或测量深度，无法确定复测所属剖面"}

    with _profile_lock(profile_key):
        base = store.find(PROFILE_TABLE, entry_id)
        rows = measurements_for(profile_key)
        next_round = max((measurement_round(row) for row in rows), default=0) + 1
        next_version = max((measurement_version(row) for row in rows), default=0) + 1
        abnormal_value = values.get("异常值个数") if "异常值个数" in values else None
        abnormal_count, count_present = parse_count(abnormal_value)
        supplied_checks = normalize_checks(values.get("检查项") or values.get("checks"))
        inherited_checks = normalize_checks(base.get("检查项") or base.get("checks"))
        checks = {**inherited_checks, **supplied_checks}
        conclusion = str(values.get("检查结论") or "").strip()
        if not conclusion:
            criteria = active_criteria()
            conclusion = PENDING if not count_present else _conclusion_from_count(abnormal_count, criteria or {"max_abnormal": 0})

        retest = {key: value for key, value in base.items() if key not in ("id",)}
        retest.update({
            "测量轮次": next_round,
            "测量版本": next_version,
            "原始测量ID": base.get("原始测量ID") or base.get("id"),
            "复测自": entry_id,
            "profile_key": profile_key,
            "status": "已测量",
            "pending": True,
            "abnormal": False,
            "检查结论": conclusion,
            "检查项": checks,
            "异常值个数": abnormal_count if count_present else "",
            "待处理异常值": values.get("待处理异常值", 0),
            "profile_status": base.get("profile_status", PROFILE_NORMAL),
            "测量时间": values.get("测量时间") or base.get("测量时间", ""),
            "备注说明": values.get("备注说明") or f"由测量 {entry_id} 补报复测",
        })
        retest.pop("签发状态", None)
        retest.pop("签发单ID", None)
        retest.pop("质控结论", None)
        created = store.append_with_id(PROFILE_TABLE, retest)

        base["有复测"] = True
        base["profession_latest_round"] = next_round
        base["latest_round"] = next_round

        # 已签发旧轮次仍然有效，但要标出“已有更新轮次未签发”，
        # 资料员据此知道当前可引用的仍是已签发那一轮。
        issuance = active_issuance_for(profile_key)
        if issuance is not None:
            issuance["latest_round"] = next_round
            issuance["is_latest_round"] = int(issuance.get("measurement_round", 0)) >= next_round
            issuance["newer_round_measurement_id"] = created.get("id")
        # 复测轮次同样生成质控任务，质控员按新轮次独立判定与签发。
        _ensure_qc_task(created)
        return {
            "ok": True,
            "entry": created,
            "message": (
                f"已为剖面「{profile_key}」补报第 {next_round} 轮复测"
                f"（测量版本 v{next_version}，异常值 {abnormal_count if count_present else '未统计'}）"
            ),
            "profile_key": profile_key,
            "round": next_round,
            "version": next_version,
        }


# ---------------------------------------------------------------- 引用

def request_reference(
    profile_key: str,
    *,
    measurement_id: int | None = None,
    requested_by: str = "",
) -> dict[str, Any]:
    """资料员按剖面申请引用：只返回实际签发过的那一轮测量。"""
    with _profile_lock(profile_key):
        rows = measurements_for(profile_key)
        if not rows:
            return {"ok": False, "reference": None,
                    "message": f"剖面「{profile_key}」没有测量记录"}
        latest = rows[-1]
        if latest.get("profile_status") == PROFILE_PENDING or any(
            row.get("profile_status") == PROFILE_PENDING for row in rows
        ):
            reference = store.append_with_id(REFERENCE_TABLE, {
                "profile_key": profile_key,
                "测量站位": station_of(latest),
                "测量深度": depth_of(latest),
                "requested_by": requested_by,
                "measurement_id": measurement_id,
                "status": REQUEST_BLOCKED,
                "reason": "剖面已退回重测并转入待处理，禁止引用",
                "issuance_id": None,
                "可引用轮次": None,
                "异常值个数": None,
            })
            return {"ok": False, "reference": reference,
                    "message": "剖面处于待处理状态（已退回重测），不能引用"}

        issuance = active_issuance_for(profile_key)
        if issuance is None:
            reference = store.append_with_id(REFERENCE_TABLE, {
                "profile_key": profile_key,
                "测量站位": station_of(latest),
                "测量深度": depth_of(latest),
                "requested_by": requested_by,
                "measurement_id": measurement_id,
                "status": REQUEST_BLOCKED,
                "reason": "剖面没有有效的可复算签发单",
                "issuance_id": None,
                "可引用轮次": None,
                "异常值个数": None,
            })
            return {"ok": False, "reference": reference,
                    "message": "剖面尚无有效签发单，资料员不能引用"}

        if measurement_id is not None and int(measurement_id) != int(issuance.get("measurement_id", 0)):
            reference = store.append_with_id(REFERENCE_TABLE, {
                "profile_key": profile_key,
                "测量站位": station_of(latest),
                "测量深度": depth_of(latest),
                "requested_by": requested_by,
                "measurement_id": measurement_id,
                "status": REQUEST_BLOCKED,
                "reason": (
                    f"申请的测量 {measurement_id} 不是实际签发的第 "
                    f"{issuance.get('measurement_round')} 轮（测量 {issuance.get('measurement_id')}）"
                ),
                "issuance_id": issuance.get("id"),
                "可引用轮次": issuance.get("measurement_round"),
                "异常值个数": issuance.get("异常值个数"),
            })
            return {"ok": False, "reference": reference,
                    "message": "申请的测量不是实际签发的那一轮，已阻止误引用"}

        source = store.find(PROFILE_TABLE, int(issuance.get("measurement_id", 0)))
        latest_round = measurement_round(latest)
        reference = store.append_with_id(REFERENCE_TABLE, {
            "profile_key": profile_key,
            "测量站位": issuance.get("测量站位"),
            "测量深度": issuance.get("测量深度"),
            "requested_by": requested_by,
            "measurement_id": issuance.get("measurement_id"),
            "issuance_id": issuance.get("id"),
            "issuance_no": issuance.get("issuance_no"),
            "status": REQUEST_AVAILABLE,
            "可引用轮次": issuance.get("measurement_round"),
            "可引用测量版本": issuance.get("measurement_version"),
            "异常值个数": issuance.get("异常值个数"),
            "质控结论": issuance.get("质控结论"),
            "标准版本": issuance.get("标准版本"),
            "最新轮次": latest_round,
            "是否最新轮次": int(issuance.get("measurement_round", 0)) == latest_round,
            "来源测量": dict(source) if source else None,
            "reason": "" if int(issuance.get("measurement_round", 0)) == latest_round
            else f"当前可引用第 {issuance.get('measurement_round')} 轮，剖面已有更新的第 {latest_round} 轮复测尚未签发",
        })
        return {"ok": True, "reference": reference,
                "message": f"可引用第 {issuance.get('measurement_round')} 轮签发的剖面报告"}


def reference_reports(profile_key: str | None = None) -> list[dict[str, Any]]:
    """资料员可领取的报告清单：每份都带异常数量与来源轮次。"""
    reports: list[dict[str, Any]] = []
    seen: set[str] = set()
    for issuance in sorted(store.rows(ISSUANCE_TABLE), key=lambda row: int(row.get("id", 0))):
        if issuance.get("status") != ISSUED or not issuance.get("referenceable"):
            continue
        key = str(issuance.get("profile_key"))
        if profile_key and key != profile_key:
            continue
        if key in seen:
            continue
        latest = latest_measurement(key)
        if latest is not None and latest.get("profile_status") == PROFILE_PENDING:
            continue
        seen.add(key)
        reports.append({
            "profile_key": key,
            "测量站位": issuance.get("测量站位"),
            "测量深度": issuance.get("测量深度"),
            "issuance_id": issuance.get("id"),
            "issuance_no": issuance.get("issuance_no"),
            "measurement_id": issuance.get("measurement_id"),
            "measurement_round": issuance.get("measurement_round"),
            "measurement_version": issuance.get("measurement_version"),
            "异常值个数": issuance.get("异常值个数"),
            "质控结论": issuance.get("质控结论"),
            "质控标准": issuance.get("质控标准"),
            "标准版本": issuance.get("标准版本"),
            "source_measurement_id": issuance.get("measurement_id"),
            "latest_round": measurement_round(latest) if latest else None,
            "is_latest_round": bool(
                latest is not None
                and measurement_round(latest) == int(issuance.get("measurement_round", 0))),
            "可引用轮次": issuance.get("measurement_round"),
        })
    return reports


# ---------------------------------------------------------------- 回查/复算

def recompute(issuance_id: int) -> dict[str, Any] | None:
    issuance = store.find(ISSUANCE_TABLE, issuance_id)
    if issuance is None:
        return None
    snapshot = dict(issuance.get("复算输入") or {})
    if not snapshot:
        return {
            "issuance_id": issuance_id,
            "recomputable": False,
            "matches": False,
            "reason": "签发单缺少固化判定输入，无法复算",
        }
    abnormal_count = snapshot.get("abnormal_count")
    pending = int(snapshot.get("pending_abnormal") or 0)
    max_abnormal = int(snapshot.get("max_abnormal", 0))
    checks = normalize_checks(snapshot.get("checks"))
    required = list(snapshot.get("required_checks") or [])
    all_checks_pass = all(checks.get(name) == PASS for name in required)
    recomputed = (
        PASS
        if abnormal_count is not None and int(abnormal_count) <= max_abnormal
        and pending == 0 and all_checks_pass
        else FAIL
    )
    digest = recompute_digest(snapshot)
    stored_digest = issuance.get("复算摘要")
    stored_conclusion = issuance.get("质控结论")
    return {
        "issuance_id": issuance_id,
        "issuance_no": issuance.get("issuance_no"),
        "profile_key": issuance.get("profile_key"),
        "measurement_id": snapshot.get("measurement_id"),
        "measurement_round": snapshot.get("measurement_round"),
        "measurement_version": snapshot.get("measurement_version"),
        "质控标准": snapshot.get("criteria_name"),
        "标准版本": snapshot.get("criteria_version"),
        "异常值个数": abnormal_count,
        "检查项": checks,
        "recomputable": True,
        "recomputed_conclusion": recomputed,
        "stored_conclusion": stored_conclusion,
        "matches": recomputed == stored_conclusion and digest == stored_digest,
        "digest": digest,
        "digest_matches": digest == stored_digest,
        "current_standard_version": (
            int(active_criteria().get("version", 0)) if active_criteria() else None),
    }


# ---------------------------------------------------------------- 退回重测

def invalidate_for_retest(profile_key: str, reason: str = "质控退回重测") -> list[dict[str, Any]]:
    """把剖面转入待处理：旧签发单失效、引用全部阻止。"""
    invalidated: list[dict[str, Any]] = []
    with _profile_lock(profile_key):
        for issuance in store.rows(ISSUANCE_TABLE):
            if issuance.get("profile_key") != profile_key or issuance.get("status") != ISSUED:
                continue
            issuance["status"] = INVALIDATED
            issuance["referenceable"] = False
            issuance["invalidated_reason"] = reason
            invalidated.append(issuance)
        for row in measurements_for(profile_key):
            row["profile_status"] = PROFILE_PENDING
            row["pending"] = True
            if row.get("status") == "已上传":
                row["status"] = "数据异常"
            row["abnormal"] = True
        for reference in store.rows(REFERENCE_TABLE):
            if reference.get("profile_key") == profile_key:
                reference["status"] = REQUEST_BLOCKED
                reference["reason"] = reason
    return invalidated


def mark_uploaded(measurement: dict[str, Any]) -> None:
    """上传剖面时为测量补齐轮次/版本/剖面键，便于签发与复测定位。"""
    profile_key = profile_key_of(measurement)
    if not profile_key:
        return
    measurement["profile_key"] = profile_key
    measurement.setdefault("测量轮次", 1)
    measurement.setdefault("测量版本", measurement_round(measurement))
    measurement.setdefault("检查结论", PENDING)
    measurement.setdefault("检查项", {})
    measurement.setdefault("异常值个数", "")
    measurement.setdefault("待处理异常值", 0)
    measurement.setdefault("原始测量ID", measurement.get("id"))


def _ensure_qc_task(measurement: dict[str, Any]) -> None:
    """为尚未有质控任务的测量生成待质控记录（复测轮次独立成单）。"""
    measurement_id = measurement.get("id")
    profile_key = profile_key_of(measurement)
    if measurement_id is None or not profile_key:
        return
    for row in store.rows("data_qc"):
        if row.get("triggered_by") == "hydro_measure" and row.get("source_entry_id") == measurement_id:
            return
    criteria = active_criteria()
    store.append_with_id("data_qc", {
        "数据来源": f"水文测量-{station_of(measurement)}",
        "质控标准": criteria.get("name") if criteria else "CTD剖面标准质控",
        "标准版本": criteria.get("version") if criteria else None,
        "异常值个数": str(measurement.get("异常值个数") or ""),
        "质控结论": measurement.get("检查结论") or PENDING,
        "修正措施": "",
        "质控人": "",
        "质控日期": measurement.get("测量时间", ""),
        "备注说明": f"由水文剖面{measurement_id}复测自动触发",
        "status": "待质控",
        "pending": True,
        "abnormal": False,
        "triggered_by": "hydro_measure",
        "source_entry_id": measurement_id,
        "source_measurement_id": measurement_id,
        "profile_key": profile_key,
        "measurement_round": measurement_round(measurement),
        "measurement_version": measurement_version(measurement),
    })
