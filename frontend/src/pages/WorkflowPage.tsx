import { Fragment, useEffect, useMemo, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { workflow } from '../api'
import { ConfirmDialog, EmptyState, PageHeader, PageSection, StatCard, StatusBadge } from '../components/ui'
import { useAuthStore, useNotificationStore } from '../store'
import { formatDateTime } from '../utils/datetime.js'

const PAGE_SIZE = 20
const ACTIVE_RUN_STATUSES = new Set(['PENDING', 'RUNNING', 'WAITING_EXTERNAL', 'CANCELLING'])
const CANCELLABLE_RUN_STATUSES = new Set(['PENDING', 'RUNNING', 'WAITING_EXTERNAL'])
const TERMINAL_RUN_STATUSES = new Set(['SUCCEEDED', 'FAILED', 'PARTIAL', 'CANCELLED'])

const RUN_STATUS_LABELS: Record<string, string> = {
  PENDING: '等待调度',
  RUNNING: '执行中',
  WAITING_EXTERNAL: '等待外部',
  SUCCEEDED: '已完成',
  FAILED: '失败',
  PARTIAL: '部分完成',
  CANCELLING: '取消中',
  CANCELLED: '已取消',
}

const STEP_STATUS_LABELS: Record<string, string> = {
  PENDING: '等待调度',
  RUNNING: '执行中',
  WAITING_EXTERNAL: '等待结果',
  SUCCEEDED: '成功',
  FAILED: '失败',
  CANCELLED: '已取消',
}

const OUTBOX_STATUS_LABELS: Record<string, string> = {
  PENDING: '待投递',
  IN_FLIGHT: '投递中',
  DELIVERED: '已投递',
  FAILED: '投递失败',
}

const TRIGGER_TYPE_LABELS: Record<string, string> = {
  manual: '手动',
  auto: '自动',
  rerun: '补跑',
  api: 'API',
  tool: '工具',
}

const STEP_TYPE_LABELS: Record<string, string> = {
  tool_job: '工具作业',
  verify_archive: '归档验收',
  outbox: '通知外发',
}

interface WorkflowStepDefinition {
  step_key?: string
  step_type?: string
  tool?: string
  destination?: string
  event_type?: string
}

interface WorkflowDefinitionSchema {
  title?: string
  steps?: WorkflowStepDefinition[]
  [key: string]: unknown
}

interface WorkflowDefinition {
  id: string
  workflow_key: string
  version: number
  digest: string
  schema?: WorkflowDefinitionSchema
  enabled: boolean
  created_at?: string | null
  updated_at?: string | null
}

type WorkflowInput = { report_date?: string } & Record<string, unknown>

interface WorkflowStep {
  id?: string
  run_id?: string
  step_key?: string
  step_type?: string
  step_order?: number
  status: string
  attempt?: number
  max_attempts?: number
  input?: unknown
  output?: unknown
  external_kind?: string | null
  external_id?: string | null
  error?: string | null
  created_at?: string | null
  started_at?: string | null
  finished_at?: string | null
  updated_at?: string | null
  lease_owner?: string | null
  lease_expires_at?: string | null
  fencing_token?: number
}

interface WorkflowOutbox {
  id: string
  event_key: string
  run_id: string
  step_key: string
  destination: string
  event_type: string
  payload?: unknown
  status: string
  attempts?: number
  max_attempts?: number
  next_attempt_at?: string | null
  lease_owner?: string | null
  lease_expires_at?: string | null
  external_ref?: string | null
  last_error?: string | null
  created_at?: string | null
  updated_at?: string | null
  confirmed_at?: string | null
}

interface WorkflowRun {
  id: string
  workflow_key: string
  workflow_version: number
  definition_digest?: string
  idempotency_key?: string
  trigger_type?: string
  trigger_actor?: string | null
  rerun_of?: string | null
  reason?: string | null
  input?: WorkflowInput
  status: string
  current_step_key?: string | null
  cancel_requested?: boolean
  cancel_reason?: string | null
  error?: string | null
  result?: Record<string, unknown>
  created_at?: string | null
  started_at?: string | null
  finished_at?: string | null
  updated_at?: string | null
  steps?: WorkflowStep[]
  outbox?: WorkflowOutbox[]
}

interface StartRunResult {
  created?: boolean
  run?: WorkflowRun
}

interface StartFormState {
  report_date: string
  idempotency_key: string
  rerun_of: string
  reason: string
}

function unwrapData<T>(response: unknown): T {
  if (response && typeof response === 'object' && 'data' in response) {
    return (response as { data: T }).data
  }
  return response as T
}

function apiErrorMessage(error: unknown): string {
  if (error === 'backend_offline') return '后端服务不可用，请稍后重试'
  if (error === 'not_authenticated') return '登录状态已失效，请重新登录'
  let raw = ''
  if (typeof error === 'string') {
    raw = error
  } else if (error && typeof error === 'object') {
    const record = error as Record<string, unknown>
    if (typeof record.message === 'string') raw = record.message
    else if (typeof record.detail === 'string') raw = record.detail
  }
  if (!raw && error != null) raw = String(error)
  const match = raw.match(/(?:"message"|'message')\s*:\s*(?:"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)')/)
  if (match) {
    return (match[1] || match[2] || raw).replace(/\\(['"\\])/g, '$1')
  }
  return raw || '请求失败'
}

function todayInReportTimezone(): string {
  try {
    const parts = new Intl.DateTimeFormat('en-US', {
      timeZone: 'Asia/Shanghai',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
    }).formatToParts(new Date())
    const getPart = (type: string) => parts.find((part) => part.type === type)?.value || ''
    return getPart('year') + '-' + getPart('month') + '-' + getPart('day')
  } catch {
    return new Date().toISOString().slice(0, 10)
  }
}

function validateReportDate(value: string): string {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return '报告日期格式必须为 YYYY-MM-DD'
  const parts = value.split('-').map(Number)
  const year = parts[0]
  const month = parts[1]
  const day = parts[2]
  const date = new Date(Date.UTC(year, month - 1, day))
  if (date.getUTCFullYear() !== year || date.getUTCMonth() !== month - 1 || date.getUTCDate() !== day) {
    return '报告日期无效'
  }
  return ''
}

function statusText(labels: Record<string, string>, value?: string | null): string {
  if (!value) return '-'
  return labels[value] || value
}

function shortId(value?: string | null, size = 10): string {
  if (!value) return '-'
  return value.length > size ? value.slice(0, size) + '…' : value
}

function prettyJson(value: unknown): string {
  if (value == null) return '-'
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

function hasContent(value: unknown): boolean {
  if (value == null) return false
  if (Array.isArray(value)) return value.length > 0
  if (typeof value === 'string') return value.length > 0
  if (typeof value === 'object') return Object.keys(value as Record<string, unknown>).length > 0
  return true
}

function MetaItem({ label, children, wide = false }: { label: string; children: ReactNode; wide?: boolean }) {
  return (
    <div className={'wf-meta-item' + (wide ? ' wf-meta-item--wide' : '')}>
      <span className="wf-meta-label">{label}</span>
      <span className="wf-meta-value">{children}</span>
    </div>
  )
}

function OutboxTable({ items, showPayload = false, showRun = false }: { items: WorkflowOutbox[]; showPayload?: boolean; showRun?: boolean }) {
  if (!items.length) {
    return <EmptyState title="暂无通知记录" description="步骤验收通过后会写入通知 Outbox。" />
  }
  return (
    <div className="table-wrap">
      <table className="data-table">
        <thead>
          <tr>
            <th style={{ width: 96 }}>状态</th>
            <th style={{ minWidth: 170 }}>目的地 / 事件</th>
            {showRun && <th style={{ width: 110 }}>关联运行</th>}
            <th style={{ width: 76 }}>尝试</th>
            <th style={{ minWidth: 150 }}>时间</th>
            <th style={{ minWidth: 170 }}>错误 / 外部引用</th>
            <th style={{ minWidth: 150 }}>事件键</th>
            {showPayload && <th style={{ width: 80 }}>载荷</th>}
          </tr>
        </thead>
        <tbody>
          {items.map((item) => (
            <tr key={item.id}>
              <td>
                <StatusBadge value={item.status} label={statusText(OUTBOX_STATUS_LABELS, item.status)} />
              </td>
              <td>
                <div><code>{item.destination}</code></div>
                <div className="wf-muted">{item.event_type}</div>
              </td>
              {showRun && (
                <td>
                  <code className="wf-event-key" title={item.run_id}>{shortId(item.run_id, 10)}</code>
                </td>
              )}
              <td>{(item.attempts ?? 0)} / {(item.max_attempts ?? 0)}</td>
              <td>
                <div>创建 {formatDateTime(item.created_at)}</div>
                {item.confirmed_at ? (
                  <div className="wf-muted">确认 {formatDateTime(item.confirmed_at)}</div>
                ) : item.next_attempt_at ? (
                  <div className="wf-muted">下次 {formatDateTime(item.next_attempt_at)}</div>
                ) : null}
              </td>
              <td>
                {item.last_error ? <div className="wf-error-text">{item.last_error}</div> : null}
                {item.external_ref ? <div className="wf-muted">外部引用：{item.external_ref}</div> : null}
                {!item.last_error && !item.external_ref ? '-' : null}
              </td>
              <td>
                <code className="wf-event-key" title={item.event_key}>{item.event_key}</code>
              </td>
              {showPayload && (
                <td>
                  <details className="wf-json-details">
                    <summary>查看</summary>
                    <pre className="wf-json">{prettyJson(item.payload)}</pre>
                  </details>
                </td>
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

export default function WorkflowPage() {
  const user = useAuthStore((state) => state.user)
  const notify = useNotificationStore((state) => state.addMessage)
  const canWrite = Boolean(user && (user.is_admin || ['admin', 'operator', 'developer'].includes(user.role || '')))

  const [definitions, setDefinitions] = useState<WorkflowDefinition[]>([])
  const [defsLoading, setDefsLoading] = useState(true)
  const [defsError, setDefsError] = useState('')

  const [runs, setRuns] = useState<WorkflowRun[]>([])
  const [runsLoading, setRunsLoading] = useState(true)
  const [runsError, setRunsError] = useState('')
  const [statusFilter, setStatusFilter] = useState('')
  const [workflowFilter, setWorkflowFilter] = useState('')
  const [offset, setOffset] = useState(0)

  const [outbox, setOutbox] = useState<WorkflowOutbox[]>([])
  const [outboxLoading, setOutboxLoading] = useState(true)
  const [outboxError, setOutboxError] = useState('')

  const [reloadTick, setReloadTick] = useState(0)

  const [expandedRunId, setExpandedRunId] = useState<string | null>(null)
  const [detail, setDetail] = useState<WorkflowRun | null>(null)
  const [detailLoading, setDetailLoading] = useState(false)
  const [detailError, setDetailError] = useState('')

  const [startOpen, setStartOpen] = useState(false)
  const [startMode, setStartMode] = useState<'new' | 'rerun'>('new')
  const [startForm, setStartForm] = useState<StartFormState>({
    report_date: '',
    idempotency_key: '',
    rerun_of: '',
    reason: '',
  })
  const [startError, setStartError] = useState('')
  const [starting, setStarting] = useState(false)

  const [cancelTarget, setCancelTarget] = useState<WorkflowRun | null>(null)
  const [cancelReason, setCancelReason] = useState('')
  const [cancelError, setCancelError] = useState('')
  const [cancelling, setCancelling] = useState(false)

  const defsReqRef = useRef(0)
  const runsReqRef = useRef(0)
  const outboxReqRef = useRef(0)
  const detailReqRef = useRef(0)

  useEffect(() => {
    const seq = ++defsReqRef.current
    setDefsLoading(true)
    workflow.definitions()
      .then((response: unknown) => {
        if (seq !== defsReqRef.current) return
        const data = unwrapData<{ items?: WorkflowDefinition[] }>(response)
        setDefinitions(Array.isArray(data?.items) ? data.items : [])
        setDefsError('')
      })
      .catch((error: unknown) => {
        if (seq !== defsReqRef.current) return
        setDefsError(apiErrorMessage(error))
      })
      .finally(() => {
        if (seq === defsReqRef.current) setDefsLoading(false)
      })
  }, [reloadTick])

  useEffect(() => {
    const seq = ++outboxReqRef.current
    setOutboxLoading(true)
    workflow.outbox({ limit: 50 })
      .then((response: unknown) => {
        if (seq !== outboxReqRef.current) return
        const data = unwrapData<{ items?: WorkflowOutbox[] }>(response)
        setOutbox(Array.isArray(data?.items) ? data.items : [])
        setOutboxError('')
      })
      .catch((error: unknown) => {
        if (seq !== outboxReqRef.current) return
        setOutboxError(apiErrorMessage(error))
      })
      .finally(() => {
        if (seq === outboxReqRef.current) setOutboxLoading(false)
      })
  }, [reloadTick])

  useEffect(() => {
    const seq = ++runsReqRef.current
    setRunsLoading(true)
    const params: { status?: string; workflow_key?: string; limit: number; offset: number } = {
      limit: PAGE_SIZE,
      offset,
    }
    if (statusFilter) params.status = statusFilter
    if (workflowFilter) params.workflow_key = workflowFilter
    workflow.runs(params)
      .then((response: unknown) => {
        if (seq !== runsReqRef.current) return
        const data = unwrapData<{ items?: WorkflowRun[] }>(response)
        setRuns(Array.isArray(data?.items) ? data.items : [])
        setRunsError('')
      })
      .catch((error: unknown) => {
        if (seq !== runsReqRef.current) return
        setRunsError(apiErrorMessage(error))
      })
      .finally(() => {
        if (seq === runsReqRef.current) setRunsLoading(false)
      })
  }, [reloadTick, statusFilter, workflowFilter, offset])

  useEffect(() => {
    const seq = ++detailReqRef.current
    if (!expandedRunId) {
      setDetail(null)
      setDetailError('')
      setDetailLoading(false)
      return
    }
    setDetailLoading(true)
    workflow.run(expandedRunId)
      .then((response: unknown) => {
        if (seq !== detailReqRef.current) return
        const data = unwrapData<WorkflowRun>(response)
        setDetail(data)
        setDetailError('')
      })
      .catch((error: unknown) => {
        if (seq !== detailReqRef.current) return
        setDetailError(apiErrorMessage(error))
      })
      .finally(() => {
        if (seq === detailReqRef.current) setDetailLoading(false)
      })
  }, [expandedRunId, reloadTick])

  const hasActiveWork = useMemo(() => {
    const activeRun = runs.some((run) => ACTIVE_RUN_STATUSES.has(run.status))
    const activeOutbox = outbox.some((item) => item.status === 'PENDING' || item.status === 'IN_FLIGHT')
    return activeRun || activeOutbox
  }, [runs, outbox])

  useEffect(() => {
    if (!hasActiveWork) return
    const timer = window.setInterval(() => {
      if (!document.hidden) setReloadTick((value) => value + 1)
    }, 8000)
    return () => window.clearInterval(timer)
  }, [hasActiveWork])

  const activeRuns = useMemo(() => runs.filter((run) => ACTIVE_RUN_STATUSES.has(run.status)).length, [runs])
  const pendingOutbox = useMemo(
    () => outbox.filter((item) => item.status === 'PENDING' || item.status === 'IN_FLIGHT').length,
    [outbox],
  )
  const enabledDefinitions = useMemo(() => definitions.filter((item) => item.enabled).length, [definitions])
  const loadingAny = runsLoading || outboxLoading || defsLoading
  const hasNextPage = runs.length >= PAGE_SIZE

  const refresh = () => setReloadTick((value) => value + 1)

  const definitionLabel = (run: WorkflowRun) => {
    const def =
      definitions.find((item) => item.workflow_key === run.workflow_key && item.version === run.workflow_version) ||
      definitions.find((item) => item.workflow_key === run.workflow_key)
    return def?.schema?.title || run.workflow_key
  }

  const toggleRun = (runId: string) => {
    if (expandedRunId === runId) {
      setExpandedRunId(null)
      setDetail(null)
      setDetailError('')
      return
    }
    setDetail(null)
    setDetailError('')
    setExpandedRunId(runId)
  }

  const handleStatusFilter = (value: string) => {
    setStatusFilter(value)
    setOffset(0)
    setExpandedRunId(null)
    setDetail(null)
  }

  const handleWorkflowFilter = (value: string) => {
    setWorkflowFilter(value)
    setOffset(0)
    setExpandedRunId(null)
    setDetail(null)
  }

  const openStartDialog = () => {
    if (!canWrite) return
    setStartMode('new')
    setStartForm({
      report_date: todayInReportTimezone(),
      idempotency_key: '',
      rerun_of: '',
      reason: '',
    })
    setStartError('')
    setStartOpen(true)
  }

  const openRerunDialog = (run: WorkflowRun) => {
    if (!canWrite) return
    setStartMode('rerun')
    setStartForm({
      report_date: run.input?.report_date || todayInReportTimezone(),
      idempotency_key: '',
      rerun_of: run.id,
      reason: '',
    })
    setStartError('')
    setStartOpen(true)
  }

  const handleStart = async () => {
    if (starting) return
    const reportDate = startForm.report_date.trim()
    const dateError = validateReportDate(reportDate)
    if (dateError) {
      setStartError(dateError)
      return
    }
    if (startMode === 'rerun' && !startForm.reason.trim()) {
      setStartError('补跑必须填写原因')
      return
    }
    setStarting(true)
    setStartError('')
    try {
      const payload: { report_date: string; idempotency_key?: string; rerun_of?: string; reason?: string } = {
        report_date: reportDate,
      }
      if (startForm.idempotency_key.trim()) payload.idempotency_key = startForm.idempotency_key.trim()
      if (startForm.reason.trim()) payload.reason = startForm.reason.trim()
      if (startMode === 'rerun') payload.rerun_of = startForm.rerun_of
      const response: unknown = await workflow.startDailyVitals(payload)
      const data = unwrapData<StartRunResult>(response)
      setStartOpen(false)
      const created = data?.created !== false
      if (data?.run?.id) {
        setDetail(data.run)
        setDetailError('')
        setExpandedRunId(data.run.id)
      }
      notify(
        created ? (startMode === 'rerun' ? '补跑已创建' : '每日巡检已创建') : '幂等复用已有运行',
        created ? 'success' : 'info',
      )
      setStatusFilter('')
      setWorkflowFilter('')
      setOffset(0)
      setReloadTick((value) => value + 1)
    } catch (error) {
      setStartError(apiErrorMessage(error))
    } finally {
      setStarting(false)
    }
  }

  const openCancelDialog = (run: WorkflowRun) => {
    if (!canWrite) return
    setCancelTarget(run)
    setCancelReason('')
    setCancelError('')
  }

  const handleCancel = async () => {
    if (!cancelTarget || cancelling) return
    setCancelling(true)
    setCancelError('')
    try {
      const response: unknown = await workflow.cancelRun(cancelTarget.id, {
        reason: cancelReason.trim() || undefined,
      })
      const data = unwrapData<WorkflowRun>(response)
      setCancelTarget(null)
      const status = data?.status
      if (status === 'CANCELLED') {
        notify('运行已取消', 'success')
      } else if (status === 'CANCELLING') {
        notify('已提交取消请求，等待执行中的步骤到达真实终态', 'success')
      } else {
        notify('运行状态：' + statusText(RUN_STATUS_LABELS, status), 'info')
      }
      setReloadTick((value) => value + 1)
    } catch (error) {
      setCancelError(apiErrorMessage(error))
    } finally {
      setCancelling(false)
    }
  }

  return (
    <div className="page-shell wf-page">
      <PageHeader
        title="工作流"
        description="持久化自动化工作流：每日综合巡检（采集 → 归档验收 → 通知 Outbox）以及运行、补跑、取消与投递监控。"
        actions={
          <>
            <button type="button" className="btn btn-subtle" onClick={refresh} disabled={loadingAny}>
              {loadingAny ? '刷新中...' : '刷新'}
            </button>
            {canWrite ? (
              <button type="button" className="btn btn-primary" onClick={openStartDialog}>
                发起每日巡检
              </button>
            ) : null}
          </>
        }
      />

      <div className="wf-stat-grid">
        <StatCard label="已注册流程" value={definitions.length} hint={enabledDefinitions + ' 个启用'} />
        <StatCard label="当前页运行" value={runs.length} hint={statusFilter ? '筛选：' + statusText(RUN_STATUS_LABELS, statusFilter) : '全部状态'} />
        <StatCard label="进行中运行" value={activeRuns} hint="等待 / 执行 / 取消中" />
        <StatCard label="待投递通知" value={pendingOutbox} hint="基于最近 50 条 Outbox" />
      </div>

      <PageSection
        title="流程定义"
        subtitle="服务启动时自动注册内置工作流；运行由 workflow worker 推进，通知经 Outbox 交由外部消费者投递。"
      >
        {defsError ? <div className="alert alert-error">加载流程定义失败：{defsError}</div> : null}
        {defsLoading && definitions.length === 0 ? (
          <div className="wf-muted">正在加载流程定义...</div>
        ) : definitions.length === 0 ? (
          <EmptyState title="暂无流程定义" description="服务启动后会自动注册 daily-vitals v1，请稍后刷新。" />
        ) : (
          <div className="wf-def-grid">
            {definitions.map((def) => (
              <div className="wf-def-card" key={def.id}>
                <div className="wf-def-head">
                  <div>
                    <div className="wf-def-title">{def.schema?.title || def.workflow_key}</div>
                    <div className="wf-def-key">
                      <code>{def.workflow_key}</code> · v{def.version}
                    </div>
                  </div>
                  <StatusBadge value={def.enabled ? 'success' : 'disabled'} label={def.enabled ? '已启用' : '已停用'} />
                </div>
                <div className="wf-def-steps">
                  {(def.schema?.steps || []).map((step, index) => (
                    <div className="wf-def-step" key={def.id + '-' + (step.step_key || index)}>
                      <span className="wf-step-index">{index + 1}</span>
                      <span className="wf-def-step-key">{step.step_key || '-'}</span>
                      <span className="wf-def-step-type">{statusText(STEP_TYPE_LABELS, step.step_type)}</span>
                    </div>
                  ))}
                  {!def.schema?.steps || def.schema.steps.length === 0 ? <span className="wf-muted">未声明步骤</span> : null}
                </div>
                <div className="wf-def-foot">
                  <span className="wf-digest" title={def.digest}>摘要 {shortId(def.digest, 16)}</span>
                  {def.workflow_key === 'daily-vitals' && canWrite ? (
                    <button type="button" className="btn btn-subtle btn-sm" onClick={openStartDialog}>
                      发起运行
                    </button>
                  ) : null}
                </div>
              </div>
            ))}
          </div>
        )}
      </PageSection>

      <PageSection
        title="运行记录"
        subtitle="点击行查看步骤、归档结果与 Outbox 详情；取消只阻止未派发步骤和新的重试，不撤销已经开始的副作用。"
      >
        <div className="wf-toolbar">
          <label className="wf-filter">
            状态
            <select value={statusFilter} onChange={(event) => handleStatusFilter(event.target.value)}>
              <option value="">全部状态</option>
              {Object.entries(RUN_STATUS_LABELS).map(([value, label]) => (
                <option key={value} value={value}>{label}</option>
              ))}
            </select>
          </label>
          <label className="wf-filter">
            流程
            <select value={workflowFilter} onChange={(event) => handleWorkflowFilter(event.target.value)}>
              <option value="">全部流程</option>
              {definitions.map((def) => (
                <option key={def.workflow_key + '-' + def.version} value={def.workflow_key}>
                  {def.schema?.title || def.workflow_key}
                </option>
              ))}
            </select>
          </label>
          <div className="wf-toolbar-spacer" />
          <span className="wf-auto-hint">
            {hasActiveWork ? '有进行中的运行或通知，每 8 秒自动刷新' : '列表按创建时间倒序'}
          </span>
        </div>

        {runsError ? <div className="alert alert-error">加载运行记录失败：{runsError}</div> : null}

        <div className="table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th style={{ width: 104 }}>状态</th>
                <th style={{ minWidth: 220 }}>流程 / 报告日期</th>
                <th style={{ minWidth: 120 }}>触发</th>
                <th style={{ width: 130 }}>当前步骤</th>
                <th style={{ width: 150 }}>创建时间</th>
                <th style={{ width: 150 }}>完成时间</th>
                <th style={{ width: 86 }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {runsLoading && runs.length === 0 ? (
                <tr>
                  <td colSpan={7} className="wf-empty-cell">正在加载运行记录...</td>
                </tr>
              ) : runs.length === 0 ? (
                <tr>
                  <td colSpan={7} className="wf-empty-cell">暂无运行记录</td>
                </tr>
              ) : (
                runs.map((run) => (
                  <Fragment key={run.id}>
                    <tr
                      className={'wf-run-row' + (expandedRunId === run.id ? ' wf-run-row--open' : '')}
                      onClick={() => toggleRun(run.id)}
                    >
                      <td>
                        <StatusBadge value={run.status} label={statusText(RUN_STATUS_LABELS, run.status)} />
                      </td>
                      <td>
                        <div className="wf-run-title">{definitionLabel(run)}</div>
                        <div className="wf-muted">
                          {run.workflow_key} v{run.workflow_version} · 报告日期 {run.input?.report_date || '-'}
                        </div>
                      </td>
                      <td>
                        <div>{statusText(TRIGGER_TYPE_LABELS, run.trigger_type)}</div>
                        <div className="wf-muted">{run.trigger_actor || '-'}</div>
                      </td>
                      <td>
                        <code>{run.current_step_key || '-'}</code>
                        {run.cancel_requested ? <div className="wf-muted">已请求取消</div> : null}
                      </td>
                      <td>{formatDateTime(run.created_at)}</td>
                      <td>{formatDateTime(run.finished_at)}</td>
                      <td>
                        <button
                          type="button"
                          className="btn btn-subtle btn-sm"
                          onClick={(event) => {
                            event.stopPropagation()
                            toggleRun(run.id)
                          }}
                        >
                          {expandedRunId === run.id ? '收起' : '详情'}
                        </button>
                      </td>
                    </tr>
                    {expandedRunId === run.id ? (
                      <tr className="wf-detail-row">
                        <td colSpan={7}>
                          {detailError ? <div className="alert alert-error">加载运行详情失败：{detailError}</div> : null}
                          {detailLoading && !detail ? <div className="wf-muted">正在加载运行详情...</div> : null}
                          {detail && detail.id === run.id ? (
                            <div className="wf-detail">
                              <div className="wf-detail-head">
                                <div>
                                  <div className="wf-detail-title">运行详情</div>
                                  <code className="wf-detail-id">{detail.id}</code>
                                </div>
                                <div className="wf-detail-actions">
                                  {detailLoading ? <span className="wf-muted">刷新中...</span> : null}
                                  {canWrite && CANCELLABLE_RUN_STATUSES.has(detail.status) ? (
                                    <button type="button" className="btn btn-danger btn-sm" onClick={() => openCancelDialog(detail)}>
                                      取消运行
                                    </button>
                                  ) : null}
                                  {canWrite && TERMINAL_RUN_STATUSES.has(detail.status) ? (
                                    <button type="button" className="btn btn-subtle btn-sm" onClick={() => openRerunDialog(detail)}>
                                      补跑
                                    </button>
                                  ) : null}
                                </div>
                              </div>

                              {detail.cancel_reason ? (
                                <div className="wf-notice">取消原因：{detail.cancel_reason}</div>
                              ) : null}
                              {detail.error ? <div className="alert alert-error">错误：{detail.error}</div> : null}

                              <div className="wf-meta-grid">
                                <MetaItem label="流程">
                                  {detail.workflow_key} v{detail.workflow_version}
                                </MetaItem>
                                <MetaItem label="报告日期">{detail.input?.report_date || '-'}</MetaItem>
                                <MetaItem label="触发方式">
                                  {statusText(TRIGGER_TYPE_LABELS, detail.trigger_type)}
                                  {detail.trigger_actor ? ' · ' + detail.trigger_actor : ''}
                                </MetaItem>
                                <MetaItem label="当前步骤">
                                  <code>{detail.current_step_key || '-'}</code>
                                </MetaItem>
                                <MetaItem label="幂等键">
                                  <code>{detail.idempotency_key || '-'}</code>
                                </MetaItem>
                                <MetaItem label="创建时间">{formatDateTime(detail.created_at)}</MetaItem>
                                <MetaItem label="开始时间">{formatDateTime(detail.started_at)}</MetaItem>
                                <MetaItem label="结束时间">{formatDateTime(detail.finished_at)}</MetaItem>
                                {detail.rerun_of ? (
                                  <MetaItem label="补跑来源">
                                    <code title={detail.rerun_of}>{shortId(detail.rerun_of, 14)}</code>
                                  </MetaItem>
                                ) : null}
                                {detail.reason ? (
                                  <MetaItem label="原因 / 备注" wide>
                                    {detail.reason}
                                  </MetaItem>
                                ) : null}
                              </div>

                              <div className="wf-subsection">
                                <h4>步骤执行</h4>
                                {detail.steps && detail.steps.length > 0 ? (
                                  <div className="wf-step-grid">
                                    {[...detail.steps]
                                      .sort((left, right) => (left.step_order ?? 0) - (right.step_order ?? 0))
                                      .map((step, index) => (
                                        <div
                                          className={'wf-step-card wf-step-card--' + String(step.status || '').toLowerCase()}
                                          key={step.id || step.step_key || index}
                                        >
                                          <div className="wf-step-head">
                                            <div className="wf-step-title">
                                              <span className="wf-step-index">{index + 1}</span>
                                              {step.step_key || '-'}
                                            </div>
                                            <StatusBadge value={step.status} label={statusText(STEP_STATUS_LABELS, step.status)} />
                                          </div>
                                          <div className="wf-step-meta">
                                            类型：{statusText(STEP_TYPE_LABELS, step.step_type)}
                                          </div>
                                          <div className="wf-step-meta">
                                            尝试：{step.attempt ?? 0} / {step.max_attempts ?? 1}
                                          </div>
                                          {step.external_id ? (
                                            <div className="wf-step-meta">
                                              外部 ID：<code>{step.external_id}</code>
                                            </div>
                                          ) : null}
                                          {step.error ? <div className="wf-step-error">{step.error}</div> : null}
                                          <div className="wf-step-meta">开始：{formatDateTime(step.started_at)}</div>
                                          <div className="wf-step-meta">结束：{formatDateTime(step.finished_at)}</div>
                                          {hasContent(step.input) || hasContent(step.output) ? (
                                            <details className="wf-json-details">
                                              <summary>输入 / 输出</summary>
                                              {hasContent(step.input) ? (
                                                <>
                                                  <div className="wf-json-label">输入</div>
                                                  <pre className="wf-json">{prettyJson(step.input)}</pre>
                                                </>
                                              ) : null}
                                              {hasContent(step.output) ? (
                                                <>
                                                  <div className="wf-json-label">输出</div>
                                                  <pre className="wf-json">{prettyJson(step.output)}</pre>
                                                </>
                                              ) : null}
                                            </details>
                                          ) : null}
                                        </div>
                                      ))}
                                  </div>
                                ) : (
                                  <div className="wf-muted">暂无步骤记录</div>
                                )}
                              </div>

                              <div className="wf-subsection">
                                <h4>通知 Outbox</h4>
                                <OutboxTable items={detail.outbox || []} showPayload />
                              </div>

                              {hasContent(detail.result) ? (
                                <div className="wf-subsection">
                                  <h4>运行结果</h4>
                                  <pre className="wf-json">{prettyJson(detail.result)}</pre>
                                </div>
                              ) : null}
                            </div>
                          ) : null}
                        </td>
                      </tr>
                    ) : null}
                  </Fragment>
                ))
              )}
            </tbody>
          </table>
        </div>

        <div className="wf-pager">
          <span className="wf-muted">
            第 {Math.floor(offset / PAGE_SIZE) + 1} 页 · 本页 {runs.length} 条
          </span>
          <div className="wf-pager-actions">
            <button
              type="button"
              className="btn btn-subtle btn-sm"
              disabled={offset === 0 || runsLoading}
              onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
            >
              上一页
            </button>
            <button
              type="button"
              className="btn btn-subtle btn-sm"
              disabled={!hasNextPage || runsLoading}
              onClick={() => setOffset(offset + PAGE_SIZE)}
            >
              下一页
            </button>
          </div>
        </div>
      </PageSection>

      <PageSection
        title="通知 Outbox"
        subtitle="外部消费者（OpenClaw）通过 claim / ack / fail 消费投递；本页仅只读展示最近 50 条，不占用投递租约。"
      >
        {outboxError ? <div className="alert alert-error">加载通知 Outbox 失败：{outboxError}</div> : null}
        {outboxLoading && outbox.length === 0 ? (
          <div className="wf-muted">正在加载通知队列...</div>
        ) : (
          <OutboxTable items={outbox} showRun />
        )}
      </PageSection>

      <ConfirmDialog
        open={startOpen}
        title={startMode === 'rerun' ? '补跑每日巡检' : '发起每日巡检'}
        description={
          startMode === 'rerun'
            ? '补跑会创建新的运行并复用 daily-vitals 步骤，必须填写原因。'
            : '创建 daily-vitals 运行，按采集、归档验收、通知顺序执行。相同幂等键会复用已有运行。'
        }
        confirmLabel={starting ? '提交中...' : startMode === 'rerun' ? '确认补跑' : '发起运行'}
        cancelLabel="取消"
        onCancel={() => {
          if (!starting) setStartOpen(false)
        }}
        onConfirm={handleStart}
      >
        <div className="wf-form">
          {startMode === 'rerun' ? (
            <div className="wf-form-static">
              <span>补跑来源</span>
              <code>{startForm.rerun_of}</code>
            </div>
          ) : null}
          <label>
            报告日期 *
            <input
              type="date"
              value={startForm.report_date}
              onChange={(event) => setStartForm((previous) => ({ ...previous, report_date: event.target.value }))}
            />
          </label>
          <label>
            幂等键（可选）
            <input
              type="text"
              value={startForm.idempotency_key}
              maxLength={255}
              placeholder="留空自动生成"
              onChange={(event) => setStartForm((previous) => ({ ...previous, idempotency_key: event.target.value }))}
            />
          </label>
          {startMode === 'rerun' ? (
            <label>
              补跑原因 *
              <textarea
                rows={3}
                value={startForm.reason}
                maxLength={2000}
                placeholder="请填写补跑原因，例如：采集已完成但通知未投递"
                onChange={(event) => setStartForm((previous) => ({ ...previous, reason: event.target.value }))}
              />
            </label>
          ) : (
            <label>
              备注（可选）
              <input
                type="text"
                value={startForm.reason}
                maxLength={2000}
                placeholder="例如：手动补采今日巡检"
                onChange={(event) => setStartForm((previous) => ({ ...previous, reason: event.target.value }))}
              />
            </label>
          )}
          {startError ? <div className="alert alert-error">{startError}</div> : null}
        </div>
      </ConfirmDialog>

      <ConfirmDialog
        open={Boolean(cancelTarget)}
        title="取消工作流运行"
        description="取消只阻止尚未派发的步骤和新的重试；已经开始的采集或外部通知不会被撤销，运行会等待真实终态。"
        confirmLabel={cancelling ? '提交中...' : '确认取消'}
        cancelLabel="返回"
        danger
        onCancel={() => {
          if (!cancelling) setCancelTarget(null)
        }}
        onConfirm={handleCancel}
      >
        <div className="wf-form">
          {cancelTarget ? (
            <div className="wf-form-static">
              <span>运行</span>
              <code>{cancelTarget.id}</code>
            </div>
          ) : null}
          <label>
            取消原因（可选）
            <textarea
              rows={3}
              value={cancelReason}
              maxLength={2000}
              placeholder="例如：误触发或报告日期错误"
              onChange={(event) => setCancelReason(event.target.value)}
            />
          </label>
          {cancelError ? <div className="alert alert-error">{cancelError}</div> : null}
        </div>
      </ConfirmDialog>
    </div>
  )
}
