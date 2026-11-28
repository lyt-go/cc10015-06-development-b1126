/** 可复算质控签发单的纯前端领域类型与展示辅助。 */

export type QcIssuanceRequest = {
  id: number
  profile_key: string
  status: string
  reason: string
  missing_checks: string[]
  measurement_id: number | null
  measurement_round: number | null
}

export type ReferenceableReport = {
  profile_key: string
  issuance_id: number
  issuance_no: string
  measurement_id: number
  measurement_round: number
  measurement_version: number
  异常值个数: number
  质控结论: string
  质控标准: string
  标准版本: number
  latest_round: number | null
  is_latest_round: boolean
  可引用轮次: number
}

export function profileKey(station: string, depth: string): string {
  const depthText = String(depth ?? '').trim()
  return station && depthText ? `${station.trim()}#${depthText}` : ''
}

/** 失败签发请求要补办的检查项；空数组表示不缺少检查项，而是判定不通过。 */
export function missingChecksOf(request: QcIssuanceRequest): string {
  return request.missing_checks?.length ? request.missing_checks.join('、') : '无（判定未通过，需按原因处理）'
}

/** 可领取报告的一句话说明：异常数量和来源轮次。 */
export function reportSummary(report: ReferenceableReport): string {
  const stale = report.is_latest_round ? '当前轮' : `已有第 ${report.latest_round} 轮复测未签发`
  return `第 ${report.measurement_round} 轮 · 异常 ${report.异常值个数} 个 · ${stale}`
}
