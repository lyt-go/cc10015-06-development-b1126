<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="String(row.id)" :data-testid="`row-${row.id}`" :data-status="String(row.status)">
          <td v-for="column in meta.fields" :key="column">{{ row[column] ?? '—' }}</td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <button v-for="action in meta.actions" :key="action" class="link" type="button"
              :data-testid="`action-${row.id}-${action}`" @click="runAction(action, row)">{{ action }}</button>
            <button v-if="meta.key === 'data_qc'" class="link" type="button"
              :data-testid="`issue-${row.id}`" @click="issueReport(row)">按剖面签发</button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">暂无{{ meta.name }}数据，可先登记{{ meta.entity }}</td>
        </tr>
      </tbody>
    </table>

    <section v-if="meta.key === 'data_qc'" class="reference-panel">
      <h3>资料员可领取的可复算报告</h3>
      <p v-if="!reports.length" class="empty-state">暂无可领取报告；待处理剖面需补报复测后才能签发。</p>
      <table v-else class="data-table">
        <thead>
          <tr><th>剖面</th><th>来源轮次</th><th>异常数量</th><th>质控标准</th><th>可领取说明</th></tr>
        </thead>
        <tbody>
          <tr v-for="report in reports" :key="report.issuance_id" :data-testid="`report-${report.profile_key}`">
            <td>{{ report.profile_key }}</td>
            <td>第 {{ report.measurement_round }} 轮 / 版本 v{{ report.measurement_version }}</td>
            <td>{{ report.异常值个数 }}</td>
            <td>{{ report.质控标准 }} v{{ report.标准版本 }}</td>
            <td>{{ reportSummary(report) }}</td>
          </tr>
        </tbody>
      </table>
      <div v-if="pendingRequests.length" class="failed-requests">
        <h4>待补办检查项</h4>
        <ul>
          <li v-for="request in pendingRequests" :key="request.id">
            {{ request.profile_key || '未知剖面' }}：{{ missingChecksOf(request) }}
            <span class="request-reason">（{{ request.reason }}）</span>
          </li>
        </ul>
      </div>
    </section>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="createValues[field]" :data-testid="`create-${field}`" required />
        </label>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="errorMessage" class="error-text">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  createEntry,
  downloadEntries,
  fetchIssuanceRequests,
  fetchReferenceableReports,
  issueProfileReport,
  listEntries,
  moduleMeta,
  runAction as applyAction,
} from '@/api/backend-service'
import { missingChecksOf, reportSummary } from '@/domain/qc_issuance'
import type { QcIssuanceRequest, ReferenceableReport } from '@/domain/qc_issuance'
import type { EntryRow } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})
const reports = ref<ReferenceableReport[]>([])
const issuanceRequests = ref<QcIssuanceRequest[]>([])
const pendingRequests = computed(() => issuanceRequests.value.filter((item) => item.status === '待补办'))

const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((r) => r.status === meta.statuses[1]).length },
  { label: meta.metrics[2], value: rows.value.filter((r) => r.status === meta.statuses[meta.statuses.length - 1]).length },
])

const statusSummary = computed(() =>
  meta.statuses.map((s) => ({ status: s, count: rows.value.filter((r) => String(r.status) === s).length })),
)

function resetFilters() { filters.value = {}; void reload() }

async function exportRows() {
  errorMessage.value = ''
  try { await downloadEntries(meta.key, filters.value) }
  catch (e) { errorMessage.value = e instanceof Error ? e.message : '导出失败' }
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((f) => [f, '']))
  errorMessage.value = ''; showCreate.value = true
}

async function submitCreate() {
  creating.value = true; errorMessage.value = ''
  try {
    const r = await createEntry(meta.key, createValues.value)
    if (!r.ok) throw new Error(r.message)
    showCreate.value = false; await reload()
  } catch (e) { errorMessage.value = e instanceof Error ? e.message : '登记失败' }
  finally { creating.value = false }
}

async function runAction(action: string, row: EntryRow) {
  errorMessage.value = ''
  try {
    const r = await applyAction(meta.key, Number(row.id), action)
    if (!r.ok) throw new Error(r.message)
    await reload()
  } catch (e) { errorMessage.value = e instanceof Error ? e.message : '操作失败' }
}

async function issueReport(row: EntryRow) {
  errorMessage.value = ''
  try {
    const r = await issueProfileReport(Number(row.id), { 质控人: String(row.质控人 ?? '') })
    if (!r.ok) throw new Error(r.message)
    await reload()
  } catch (e) { errorMessage.value = e instanceof Error ? e.message : '签发失败' }
}

async function loadReferenceData() {
  if (meta.key !== 'data_qc') return
  try {
    const [nextReports, nextRequests] = await Promise.all([
      fetchReferenceableReports(),
      fetchIssuanceRequests(),
    ])
    reports.value = nextReports
    issuanceRequests.value = nextRequests
  } catch (e) { errorMessage.value = e instanceof Error ? e.message : '可领取报告读取失败' }
}

async function reload() {
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    rows.value = payload.items; total.value = payload.total
    await loadReferenceData()
  } catch (e) { errorMessage.value = e instanceof Error ? e.message : '业务列表读取失败' }
}

onMounted(reload)
</script>

<style scoped>
.modal-backdrop { position:fixed; inset:0; background:rgba(0,0,0,.35); display:flex; align-items:center; justify-content:center; z-index:100; }
.modal { background:#fff; border-radius:8px; padding:24px; width:480px; max-height:80vh; overflow-y:auto; }
.create-field { display:flex; flex-direction:column; gap:4px; margin-bottom:12px; }
.create-field span { font-size:13px; color:var(--text-secondary,#4a5568); }
.create-field input { padding:6px 8px; border:1px solid var(--border-color,#e2e8f0); border-radius:4px; font-size:13px; }
.reference-panel { margin-top:24px; }
.reference-panel h3 { font-size:15px; margin-bottom:8px; }
.failed-requests { margin-top:12px; padding:12px; background:#fff8f0; border:1px solid #f0c48a; border-radius:6px; }
.failed-requests h4 { font-size:13px; margin:0 0 6px; }
.failed-requests ul { margin:0; padding-left:18px; font-size:13px; }
.request-reason { color:var(--text-secondary,#718096); }
</style>