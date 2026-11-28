"""数据质控领域服务：管理质控流程，接受水文测量模块触发的质控任务。

签发不再只是改状态：按剖面检查结论生成可复算签发单，绑定具体测量轮次与
标准版本；退回重测时把整条剖面转入待处理并失效旧签发单。
"""
from __future__ import annotations

from typing import Any

from app.services import qc_issuance
from app.services.base import BaseModuleService
from app.store import store


class DataQcService(BaseModuleService):
    MODULE = "data_qc"
    ENTITY = "质控记录"
    OPERATION_TERM = "开始质控"
    LIST_FIELDS = ["数据来源", "质控标准", "异常值个数", "质控结论", "修正措施", "质控人", "质控日期", "备注说明"]
    REQUIRED_FIELDS = ["数据来源", "质控标准", "异常值个数"]
    STATUS_ORDER = ["待质控", "质控中", "已签发", "需重测"]
    ACTION_RULES = {"开始质控": "质控中", "签发报告": "已签发", "退回重测": "需重测"}
    NEGATIVE_ACTIONS = ["退回重测"]

    def run_action(
        self,
        entry_id: int,
        action: str,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        values = values or {}
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        # 幂等检查：签发按“轮次”幂等，重复提交同一轮返回已有签发单。
        idempotent_key = f"{self.MODULE}:{entry_id}:{action}"
        if store.is_idempotent(idempotent_key) and action != "签发报告":
            return None, f"动作「{action}」已执行，请勿重复操作"

        if action == "签发报告":
            profile_key, measurement_id, round_no = self._resolve_target(entry, values)
            result = qc_issuance.issue_for_profile(
                profile_key,
                measurement_id=measurement_id,
                round_no=round_no,
                values={**values, "qc_entry_id": entry.get("id")},
                qc_entry=entry,
            )
            if not result.get("ok"):
                return None, result.get("message", "签发失败")
            store.mark_idempotent(f"{idempotent_key}:{result.get('profile_key')}:{result.get('issuance', {}).get('measurement_round')}")
            return result.get("issuance"), result.get("message", "")

        old_status = entry.get("status")
        entry["status"] = target
        entry["pending"] = target in ("待质控", "质控中")
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        for field in ("异常值个数", "质控结论", "检查项", "检查结论"):
            if field in values:
                entry[field] = values[field]

        store.mark_idempotent(idempotent_key)

        # 退回重测时联动源数据模块：整条剖面转待处理，旧签发单失效。
        if action == "退回重测":
            self._handle_retest(entry, values)

        return entry, f"{self.ENTITY}已{action}"

    def _resolve_target(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[str, int | None, int | None]:
        """确定质控记录对应的剖面与测量轮次。"""
        measurement_id, has_measurement = qc_issuance.parse_count(values.get("measurement_id"))
        round_no, has_round = qc_issuance.parse_count(values.get("measurement_round"))
        profile_key = str(entry.get("profile_key") or "")
        if not profile_key:
            source_id = entry.get("source_measurement_id") or entry.get("source_entry_id")
            source = store.find("hydro_measure", int(source_id)) if source_id else None
            if source is not None:
                profile_key = qc_issuance.profile_key_of(source)
            else:
                profile_key = qc_issuance.make_profile_key(
                    values.get("测量站位"), values.get("测量深度"))
        if has_measurement:
            return profile_key, measurement_id, None
        if has_round:
            return profile_key, None, round_no
        # 未指定轮次时，优先用质控记录自身绑定的测量，避免默认取到最新复测。
        source_id = entry.get("source_measurement_id") or entry.get("source_entry_id")
        if source_id is not None:
            return profile_key, int(source_id), None
        return profile_key, None, None

    def _handle_retest(self, entry: dict[str, Any], values: dict[str, Any]) -> None:
        profile_key = str(entry.get("profile_key") or "")
        if not profile_key:
            source_id = entry.get("source_entry_id")
            source = store.find("hydro_measure", int(source_id)) if source_id else None
            if source is not None:
                profile_key = qc_issuance.profile_key_of(source)
        for field in ("检查项", "检查结论"):
            if field in values:
                entry[field] = values[field]
        entry["待补办检查项"] = values.get("需要补办的检查项") or ["重新测量", "重新质控"]
        if not profile_key:
            return
        entry["profile_key"] = profile_key
        qc_issuance.invalidate_for_retest(
            profile_key, reason=values.get("reason") or "质控退回重测")
        source_id = entry.get("source_entry_id")
        if source_id:
            hydro_entry = store.find("hydro_measure", int(source_id))
            if hydro_entry is not None:
                hydro_entry["qc_result"] = "需重测"
                hydro_entry["需要补办检查项"] = entry["待补办检查项"]
