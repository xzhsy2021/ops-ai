import { memo, type ReactNode, useMemo, useState } from 'react'
import { createPortal } from 'react-dom'
import { ConfirmDialog, CopyButton } from '../../components/ui'
import { formatTime } from '../../utils/datetime.js'
import { toastError } from '../../stores/toastStore'

type TokenInfo = {
  id?: string
  name?: string
  description?: string
  status?: string
  created_at?: string
  last_used_at?: string
  expires_at?: string
  revoked_at?: string
  scopes?: string[]
  allow_write?: boolean
  allow_prod?: boolean
  key_prefix?: string
  value?: string
  masked_value?: string
  owner?: string
}

type TokenPayload = {
  name: string
  description?: string
  scopes?: string[]
  allow_write?: boolean
  allow_prod?: boolean
  expires_in_days?: number
}

type TokenUpdatePayload = {
  name?: string
  description?: string
  scopes?: string[]
  allow_write?: boolean
  allow_prod?: boolean
  expires_in_days?: number
  revoke?: boolean
}

type PolicyPreviewResult = {
  tool?: string
  allowed?: boolean
  blocked_reason?: string
  risk?: string
  category?: string
  required_scopes?: string[]
}

type TokenTemplate = {
  key: string
  name: string
  description?: string
  notes?: string
  scopes: string[]
  allow_write: boolean
  allow_prod: boolean
  expires_in_days: number
}

const DEFAULT_SCOPES = ['ops:read', 'ops:write']
const READONLY_SCOPES = ['ops:read', 'audit:read', 'server:read']

// 后端不可用时的兜底模板。必须与 app/services/tool_token.py 的
// recommended_tool_token_templates() 保持同序同内容，否则模板 id 会对不上
// （tests/test_tool_token_templates_contract.py 也锁死了后端那份的顺序）。
const FALLBACK_TOKEN_TEMPLATES: TokenTemplate[] = [
  {
    key: 'readonly-ai',
    name: 'Readonly AI',
    description: '只读诊断、服务器清单、报告、审计与风险上下文。',
    notes: '用于仅做分析的 MCP 客户端；Path A 巡检执行会被拦。',
    scopes: ['ops:read', 'audit:read', 'server:read'],
    allow_write: false,
    allow_prod: false,
    expires_in_days: 90,
  },
  {
    key: 'inspection-ai',
    name: 'Inspection AI',
    description: '日常 MCP 巡检助手：Path A 执行工具 + 读证据工具。',
    notes: 'ops:read + ops:write + server:read + audit:read；Path A 执行仍需精确 confirm_text。',
    scopes: ['ops:read', 'ops:write', 'server:read', 'audit:read'],
    allow_write: true,
    allow_prod: false,
    expires_in_days: 90,
  },
  {
    key: 'operator-human',
    name: 'Operator Human',
    description: '人工操作用：计划、预检与排队的运维动作。',
    notes: '不含 deploy:execute；高风险动作走任务中心人工审批。',
    scopes: ['ops:read', 'ops:write', 'server:read', 'audit:read', 'deploy:plan', 'deploy:precheck'],
    allow_write: true,
    allow_prod: false,
    expires_in_days: 30,
  },
  {
    key: 'claw-mcp',
    name: 'Claw Element MCP',
    description: '通用 claw Element 房间接入令牌。',
    notes: '刻意收窄：不含 deploy:execute / package:write / package:cleanup / db:write / 通配符。安全闸门是一次性审批短码。',
    scopes: ['ops:read'],
    allow_write: false,
    allow_prod: false,
    expires_in_days: 30,
  },
  {
    key: 'qclaw-mcp',
    name: 'qclaw Element MCP',
    description: 'qclaw Element 房间接入令牌（历史 key，新接入请用 claw-mcp）。',
    notes: '同样刻意收窄，安全闸门是一次性审批短码。',
    scopes: ['ops:read'],
    allow_write: false,
    allow_prod: false,
    expires_in_days: 30,
  },
  {
    key: 'admin-breakglass',
    name: 'Admin Breakglass',
    description: '管理员紧急接入令牌。',
    notes: '全部权限，含生产环境，仅在紧急情况下使用，用完立即吊销。',
    scopes: ['*'],
    allow_write: true,
    allow_prod: true,
    expires_in_days: 7,
  },
]

const SCOPE_LABELS: Record<string, string> = {
  '*': '全部权限',
  'ops:read': 'ops:读',
  'ops:write': 'ops:写',
  'server:read': '服务器:读',
  'server:write': '服务器:写',
  'audit:read': '审计:读',
  'package:write': '包:写',
  'package:cleanup': '包:清理',
  'deploy:plan': '部署:计划',
  'deploy:precheck': '部署:预检',
  'deploy:execute': '部署:执行',
  'db:write': 'DB:写',
}

const DANGEROUS_SCOPES = new Set(['server:write', 'package:cleanup', 'deploy:execute', 'db:write', '*'])

function scopesToText(scopes: string[]): string {
  return (scopes || []).join('\n')
}

function textToScopes(text: string): string[] {
  return text
    .split(/[\n,\s]+/)
    .map((s) => s.trim())
    .filter(Boolean)
}

function formatScopeLabel(scope: string): string {
  return SCOPE_LABELS[scope] || scope
}

function hasDangerousScope(text: string): boolean {
  return textToScopes(text).some((s) => DANGEROUS_SCOPES.has(s))
}

function templateTitle(tpl: TokenTemplate): string {
  return [tpl.description, tpl.notes].filter(Boolean).join(' — ')
}

function errorText(error: unknown): string {
  if (typeof error === 'string') return error
  const value = (error as { message?: string })?.message
  return value ? String(value) : '操作失败，请稍后重试'
}

export function ToolTokenModal({
  label,
  onClose,
  children,
}: {
  label: string
  onClose: () => void
  children: ReactNode
}) {
  return createPortal(
    <div
      className="modal-backdrop tool-token-modal-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose()
      }}
    >
      <div className="card tool-token-modal-dialog" role="dialog" aria-modal="true" aria-label={label}>
        {children}
      </div>
    </div>,
    document.body,
  )
}

export const ToolTokenPanel = memo(function ToolTokenPanel({
  tokens,
  loading,
  canDelete = false,
  isAdmin = false,
  tokenTemplates,
  onGenerate,
  onUpdate,
  onRotate,
  onRevoke,
  onDelete,
  onBatchDelete,
  onPreviewPolicy,
}: {
  tokens: TokenInfo[]
  loading?: boolean
  canDelete?: boolean
  isAdmin?: boolean
  tokenTemplates?: TokenTemplate[]
  onGenerate: (data: TokenPayload) => Promise<void>
  onUpdate: (tokenId: string, data: TokenUpdatePayload) => Promise<void>
  onRotate?: (tokenId: string) => Promise<void>
  onRevoke: (tokenId: string) => void
  onDelete: (tokenId: string) => void
  onBatchDelete?: (tokenIds: string[]) => void
  onPreviewPolicy: (data: Record<string, any>) => Promise<PolicyPreviewResult>
}) {
  const templates = tokenTemplates?.length ? tokenTemplates : FALLBACK_TOKEN_TEMPLATES
  // 非管理员拿不到写权限：只保留不含写/生产标记的模板，避免「套模板 → 建令牌 → 403」
  const usableTemplates = useMemo(
    () => (isAdmin ? templates : templates.filter((tpl) => !tpl.allow_write && !tpl.allow_prod)),
    [templates, isAdmin],
  )
  const initialScopes = isAdmin ? DEFAULT_SCOPES : READONLY_SCOPES
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [scopesText, setScopesText] = useState(scopesToText(initialScopes))
  const [allowWrite, setAllowWrite] = useState(false)
  const [allowProd, setAllowProd] = useState(false)
  const [expiresDays, setExpiresDays] = useState(90)
  const [generating, setGenerating] = useState(false)
  const [createError, setCreateError] = useState('')
  const [revoking, setRevoking] = useState<string | null>(null)
  const [deleting, setDeleting] = useState<string | null>(null)
  const [rotating, setRotating] = useState<string | null>(null)
  const [selectedIds, setSelectedIds] = useState<string[]>([])
  const [editing, setEditing] = useState<TokenInfo | null>(null)
  const [saving, setSaving] = useState(false)
  const [editError, setEditError] = useState('')
  const [editName, setEditName] = useState('')
  const [editDescription, setEditDescription] = useState('')
  const [editScopesText, setEditScopesText] = useState('')
  const [editAllowWrite, setEditAllowWrite] = useState(false)
  const [editAllowProd, setEditAllowProd] = useState(false)
  // 空字符串 = 不修改有效期。原实现硬编码 90 并总是提交，改个名字就把
  // 令牌的到期时间悄悄往后推了 90 天（后端 tools.py 收到就重置 expires_at）。
  const [editExpiresDays, setEditExpiresDays] = useState<number | ''>('')
  const [previewing, setPreviewing] = useState(false)
  const [policyPreview, setPolicyPreview] = useState<PolicyPreviewResult | null>(null)
  const [showCreateModal, setShowCreateModal] = useState(false)
  const [confirmState, setConfirmState] = useState<{
    title: string
    description: string
    confirmLabel: string
    danger?: boolean
    action: () => void | Promise<void>
  } | null>(null)
  const activeCount = useMemo(() => tokens.filter((x) => x.status === 'active').length, [tokens])

  const applyTemplate = (tpl: TokenTemplate) => {
    setScopesText(scopesToText(tpl.scopes))
    setAllowWrite(isAdmin ? tpl.allow_write : false)
    setAllowProd(isAdmin ? tpl.allow_prod : false)
    if (typeof tpl.expires_in_days === 'number') setExpiresDays(tpl.expires_in_days)
  }

  const applyEditTemplate = (tpl: TokenTemplate) => {
    setEditScopesText(scopesToText(tpl.scopes))
    setEditAllowWrite(isAdmin ? tpl.allow_write : false)
    setEditAllowProd(isAdmin ? tpl.allow_prod : false)
  }

  const openEdit = (token: TokenInfo) => {
    setEditing(token)
    setEditError('')
    setEditName(token.name || '')
    setEditDescription(token.description || '')
    setEditScopesText(scopesToText(token.scopes || initialScopes))
    setEditAllowWrite(Boolean(token.allow_write))
    setEditAllowProd(Boolean(token.allow_prod))
    setEditExpiresDays('')
  }

  const openCreate = () => {
    // 重置新建表单为默认值
    setName('')
    setDescription('')
    setScopesText(scopesToText(initialScopes))
    setAllowWrite(false)
    setAllowProd(false)
    setExpiresDays(90)
    setPolicyPreview(null)
    setCreateError('')
    setShowCreateModal(true)
  }

  const handleGenerate = async () => {
    if (!name.trim()) {
      setCreateError('请输入 Token 名称')
      return
    }
    setGenerating(true)
    setCreateError('')
    try {
      await onGenerate({
        name: name.trim(),
        description: description.trim() || undefined,
        scopes: textToScopes(scopesText),
        allow_write: isAdmin ? allowWrite : false,
        allow_prod: isAdmin ? allowProd : false,
        expires_in_days: expiresDays,
      })
      setName('')
      setDescription('')
      setShowCreateModal(false)
    } catch (error) {
      // 原实现没有 catch：POST /tools/tokens 被 403/422 拒绝时弹窗不关、
      // 按钮回弹、界面上零提示，用户只会反复点「生成 Token」。
      setCreateError(errorText(error))
    } finally {
      setGenerating(false)
    }
  }

  const handleUpdate = async () => {
    if (!editing?.id || !editName.trim()) {
      setEditError('请输入 Token 名称')
      return
    }
    setSaving(true)
    setEditError('')
    try {
      const payload: TokenUpdatePayload = {
        name: editName.trim(),
        description: editDescription.trim(),
        scopes: textToScopes(editScopesText),
        allow_write: isAdmin ? editAllowWrite : false,
        allow_prod: isAdmin ? editAllowProd : false,
      }
      // 只有用户显式填写「延长有效天数」时才提交，避免静默续期
      if (editExpiresDays !== '' && Number.isFinite(Number(editExpiresDays))) {
        payload.expires_in_days = Number(editExpiresDays)
      }
      await onUpdate(editing.id, payload)
      setEditing(null)
    } catch (error) {
      setEditError(errorText(error))
    } finally {
      setSaving(false)
    }
  }

  const handleRevoke = async (tokenId: string) => {
    setRevoking(tokenId)
    try {
      await onRevoke(tokenId)
    } catch (error) {
      toastError('吊销失败', errorText(error))
    } finally {
      setRevoking(null)
    }
  }

  const handleDelete = async (tokenId: string) => {
    setDeleting(tokenId)
    try {
      await onDelete(tokenId)
    } catch (error) {
      toastError('删除失败', errorText(error))
    } finally {
      setDeleting(null)
    }
  }

  const handleRotate = async (tokenId: string) => {
    if (!onRotate) return
    setRotating(tokenId)
    try {
      await onRotate(tokenId)
    } catch (error) {
      toastError('轮换失败', errorText(error))
    } finally {
      setRotating(null)
    }
  }

  const toggleSelected = (id: string, checked: boolean) => {
    setSelectedIds((prev) => checked ? Array.from(new Set([...prev, id])) : prev.filter((x) => x !== id))
  }

  const toggleAllVisible = (checked: boolean) => {
    const visibleIds = tokens.map((t) => t.id || t.name || '').filter(Boolean)
    setSelectedIds((prev) => checked ? Array.from(new Set([...prev, ...visibleIds])) : prev.filter((id) => !visibleIds.includes(id)))
  }

  const handleBatchDelete = () => {
    if (!selectedIds.length || !onBatchDelete) return
    setConfirmState({
      title: '批量删除 Token',
      description: `确认永久删除选中的 ${selectedIds.length} 个 Token？此操作不可撤销，删除后使用这些令牌的客户端会立即失效。`,
      confirmLabel: '永久删除',
      danger: true,
      action: async () => {
        await onBatchDelete(selectedIds)
        setSelectedIds([])
      },
    })
  }

  const previewCurrentPolicy = async () => {
    setPreviewing(true)
    try {
      const result = await onPreviewPolicy({
        tool: 'ops.inspection.run_server',
        arguments: { server_id: 'preview' },
        scopes: textToScopes(scopesText),
        allow_write: allowWrite,
        allow_prod: allowProd,
      })
      setPolicyPreview(result)
    } catch (error) {
      toastError('权限预览失败', errorText(error))
    } finally {
      setPreviewing(false)
    }
  }

  return (
    <div className="card" style={{ display: 'grid', gap: 14 }}>
      <div className="card-header">
        <div>
          <h2>Tool Token</h2>
          <span>{tokens.length} 个令牌，{activeCount} 个可用</span>
        </div>
        <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
          {canDelete && selectedIds.length > 0 && (
            <button className="btn btn-subtle btn-danger" onClick={handleBatchDelete}>
              批量删除（{selectedIds.length}）
            </button>
          )}
          <button className="btn btn-primary" onClick={openCreate}>+ 新建 Token</button>
        </div>
      </div>

      <div className="table-scroll">
        <table className="data-table data-table--compact">
          <thead>
            <tr>
              {canDelete && (
                <th style={{ width: 36 }}>
                  <input
                    type="checkbox"
                    aria-label="全选"
                    checked={tokens.length > 0 && selectedIds.length === tokens.filter((t) => t.id || t.name).length}
                    onChange={(e) => toggleAllVisible(e.target.checked)}
                  />
                </th>
              )}
              <th>名称</th>
              <th>状态</th>
              <th>权限</th>
              <th>创建时间</th>
              <th>最近使用</th>
              <th>过期时间</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody>
            {loading && tokens.length === 0 && <tr><td colSpan={canDelete ? 8 : 7} style={{ textAlign: 'center', color: 'var(--text-muted)' }}>加载中...</td></tr>}
            {!loading && tokens.length === 0 && <tr><td colSpan={canDelete ? 8 : 7} style={{ textAlign: 'center', color: 'var(--text-muted)' }}>暂无 Token，点击右上角「新建 Token」创建</td></tr>}
            {tokens.map((token) => (
              <tr key={token.id || token.name}>
                {canDelete && (
                  <td>
                    <input
                      type="checkbox"
                      aria-label={`选择 ${token.name || token.id}`}
                      checked={selectedIds.includes(token.id || token.name || '')}
                      onChange={(e) => toggleSelected(token.id || token.name || '', e.target.checked)}
                    />
                  </td>
                )}
                <td>
                  <strong>{token.name || '-'}</strong>
                  {token.description && <small style={{ display: 'block', color: 'var(--text-muted)' }}>{token.description}</small>}
                  {token.value && (
                    <div style={{ marginTop: 4, display: 'flex', alignItems: 'center', gap: 6 }}>
                      <code style={{ fontSize: 12, wordBreak: 'break-all' }}>{token.value}</code>
                      <CopyButton text={token.value} />
                    </div>
                  )}
                  {token.masked_value && !token.value && (
                    <div style={{ marginTop: 4, display: 'flex', alignItems: 'center', gap: 6 }}>
                      <code style={{ fontSize: 12 }}>{token.masked_value}</code>
                      <span style={{ fontSize: 11, color: 'var(--text-muted)' }} title="明文只在创建/轮换时出现一次，之后无法再次查看">
                        仅前缀，不可用于鉴权
                      </span>
                    </div>
                  )}
                  {isAdmin && token.owner && (
                    <small style={{ display: 'block', color: 'var(--text-muted)', marginTop: 2 }}>所有者：{token.owner}</small>
                  )}
                </td>
                <td>
                  <span className={`tag ${token.status === 'active' ? 'tag-success' : token.status === 'expired' ? 'tag-warning' : 'tag-danger'}`}>{token.status || '-'}</span>
                </td>
                <td>
                  <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginBottom: 4 }}>
                    {token.allow_write && <span className="tag tag-warning">允许写</span>}
                    {token.allow_prod && <span className="tag tag-danger">生产操作</span>}
                    {(token.scopes || []).slice(0, 6).map((s) => <span className="scope-chip" key={s} title={s}>{formatScopeLabel(s)}</span>)}
                    {(token.scopes || []).length > 6 && <span style={{ color: 'var(--text-muted)' }}>+{(token.scopes || []).length - 6}</span>}
                  </div>
                </td>
                <td>{formatTime(token.created_at)}</td>
                <td>{token.last_used_at ? formatTime(token.last_used_at) : <span style={{ color: 'var(--text-muted)' }}>从未使用</span>}</td>
                <td>{formatTime(token.expires_at)}</td>
                <td>
                  <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                    <button className="btn btn-subtle" onClick={() => openEdit(token)}>编辑</button>
                    {onRotate && (
                      <button
                        className="btn btn-subtle"
                        disabled={rotating === token.id}
                        title="立即生成一个新密钥替换当前的，旧密钥立刻失效"
                        onClick={() => {
                          setConfirmState({
                            title: '轮换 Token',
                            description: `轮换后「${token.name || token.id}」的旧密钥立即失效，所有使用该令牌的客户端必须换成新密钥。新密钥只会显示一次。`,
                            confirmLabel: '立即轮换',
                            danger: true,
                            action: async () => {
                              await handleRotate(token.id || '')
                            },
                          })
                        }}
                      >
                        {rotating === token.id ? '轮换中...' : '轮换'}
                      </button>
                    )}
                    {token.status === 'active' && (
                      <button className="btn btn-subtle" disabled={revoking === token.id} onClick={() => handleRevoke(token.id || token.name || '')}>
                        {revoking === token.id ? '吊销中...' : '吊销'}
                      </button>
                    )}
                    {canDelete && (
                      <button
                        className="btn btn-subtle btn-danger"
                        disabled={deleting === token.id}
                        onClick={() => handleDelete(token.id || token.name || '')}
                        title="永久删除该 Token 记录，此操作不可撤销。"
                      >
                        {deleting === token.id ? '删除中...' : '删除'}
                      </button>
                    )}
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {/* 新建 Token 弹窗 */}
      {showCreateModal && (
        <ToolTokenModal label="新建 Tool Token" onClose={() => setShowCreateModal(false)}>
            <div className="card-header">
              <div>
                <h2>新建 Tool Token</h2>
                <span>创建后 Token 字符串仅展示一次，请妥善保存。</span>
              </div>
              <button className="btn btn-subtle" onClick={() => setShowCreateModal(false)}>关闭</button>
            </div>

            {!isAdmin && (
              <div className="alert alert-warning">
                当前账号不是管理员：只能创建只读令牌（不含 <code>ops:write</code> 与生产权限）。
              </div>
            )}

            <div className="alert alert-info">
              <strong>推荐模板：</strong>
              <span style={{ marginLeft: 8 }}>
                日常巡检优先使用 Inspection AI。执行类工具仍需精确 <code>confirm_text</code>；只读令牌不能创建巡检任务。
              </span>
            </div>

            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
              {usableTemplates.map((tpl) => (
                <button key={tpl.key} className="btn btn-subtle" type="button" title={templateTitle(tpl)} onClick={() => applyTemplate(tpl)}>
                  使用 {tpl.name}
                </button>
              ))}
            </div>

            <div className="form-grid form-grid--compact">
              <div className="field-item">
                <label>Token 名称</label>
                <input value={name} onChange={(e) => setName(e.target.value)} placeholder="输入令牌名称..." />
              </div>
              <div className="field-item">
                <label>用途说明</label>
                <input value={description} onChange={(e) => setDescription(e.target.value)} placeholder="可选，说明令牌用途..." />
              </div>
              <div className="field-item">
                <label>有效天数</label>
                <input type="number" min={0} max={3650} value={expiresDays} onChange={(e) => setExpiresDays(Number(e.target.value || 0))} />
                <small style={{ color: 'var(--text-muted)' }}>0 = 永不过期（不建议）</small>
              </div>
            </div>

            <div className="field-item">
              <label>权限范围</label>
              <textarea rows={5} value={scopesText} onChange={(e) => setScopesText(e.target.value)} placeholder={"ops:read\nops:write\nserver:read"} />
              <div className="scope-chip-row">
                {textToScopes(scopesText).map((scope) => <span className="scope-chip" key={scope} title={scope}>{formatScopeLabel(scope)}</span>)}
              </div>
              {hasDangerousScope(scopesText) && (
                <div style={{ color: 'var(--text-warning)', fontSize: 13, marginTop: 4 }}>
                  检测到高危权限，创建或修改该令牌需要管理员权限。
                </div>
              )}
            </div>

            {isAdmin && (
              <div style={{ display: 'flex', gap: 16, alignItems: 'center', flexWrap: 'wrap' }}>
                <label style={{ display: 'inline-flex', gap: 6, alignItems: 'center' }}>
                  <input type="checkbox" checked={allowWrite} onChange={(e) => setAllowWrite(e.target.checked)} />
                  允许写操作工具
                </label>
                <label style={{ display: 'inline-flex', gap: 6, alignItems: 'center' }}>
                  <input type="checkbox" checked={allowProd} onChange={(e) => setAllowProd(e.target.checked)} />
                  允许生产操作
                </label>
              </div>
            )}

            <div className="field-item">
              <label>绑定房间/会话（已迁移至系统设置）</label>
              <div style={{ color: 'var(--text-muted)', fontSize: 13 }}>
                房间绑定已统一到「系统设置 → 授权房间/会话」，Token 不再单独配置房间。
              </div>
            </div>

            <div className="alert alert-info">
              <strong>权限预览</strong>
              <span style={{ marginLeft: 8 }}>检查当前草稿是否可调用 <code>ops.inspection.run_server</code>。</span>
              <button className="btn btn-subtle" style={{ marginLeft: 8 }} type="button" disabled={previewing} onClick={previewCurrentPolicy}>
                {previewing ? '检查中...' : '预览'}
              </button>
              {policyPreview && (
                <div style={{ marginTop: 8 }}>
                  <span className={`tag ${policyPreview.allowed ? 'tag-success' : 'tag-warning'}`}>{policyPreview.allowed ? '允许' : '拦截'}</span>
                  <span style={{ marginLeft: 8, color: 'var(--text-muted)' }}>{policyPreview.blocked_reason || `${policyPreview.risk || '-'} / ${policyPreview.category || '-'}`}</span>
                </div>
              )}
            </div>

            {createError && (
              <div className="alert alert-error" role="alert">
                <strong>创建失败：</strong>
                <span style={{ marginLeft: 6 }}>{createError}</span>
              </div>
            )}

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
              <button className="btn btn-subtle" onClick={() => setShowCreateModal(false)}>取消</button>
              <button className="btn btn-primary" disabled={!name.trim() || generating} onClick={handleGenerate}>
                {generating ? '生成中...' : '生成 Token'}
              </button>
            </div>
        </ToolTokenModal>
      )}

      {/* 编辑 Token 弹窗 */}
      {editing && (
        <ToolTokenModal label="编辑 Tool Token" onClose={() => setEditing(null)}>
            <div className="card-header">
              <div>
                <h2>编辑 Tool Token</h2>
                <span>权限变更会在下一次 MCP/API 调用生效，Token 字符串本身不会变化。</span>
              </div>
              <button className="btn btn-subtle" onClick={() => setEditing(null)}>关闭</button>
            </div>
            <div className="form-grid form-grid--compact">
              <div className="field-item">
                <label>Token 名称</label>
                <input value={editName} onChange={(e) => setEditName(e.target.value)} />
              </div>
              <div className="field-item">
                <label>用途说明</label>
                <input value={editDescription} onChange={(e) => setEditDescription(e.target.value)} placeholder="可选，说明令牌用途..." />
              </div>
              <div className="field-item">
                <label>延长有效天数</label>
                <input
                  type="number"
                  min={0}
                  max={3650}
                  value={editExpiresDays}
                  placeholder="留空 = 不修改"
                  onChange={(e) => setEditExpiresDays(e.target.value === '' ? '' : Number(e.target.value))}
                />
                <small style={{ color: 'var(--text-muted)' }}>
                  当前到期：{formatTime(editing.expires_at) || '永不过期'}；留空则保持不变，填 0 表示取消过期时间。
                </small>
              </div>
            </div>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
              {usableTemplates.map((tpl) => (
                <button key={tpl.key} className="btn btn-subtle" type="button" title={templateTitle(tpl)} onClick={() => applyEditTemplate(tpl)}>
                  应用 {tpl.name}
                </button>
              ))}
            </div>
            <div className="field-item">
              <label>权限范围</label>
              <textarea rows={9} value={editScopesText} onChange={(e) => setEditScopesText(e.target.value)} />
              <div className="scope-chip-row">
                {textToScopes(editScopesText).map((scope) => <span className="scope-chip" key={scope} title={scope}>{formatScopeLabel(scope)}</span>)}
              </div>
              {hasDangerousScope(editScopesText) && (
                <div style={{ color: 'var(--text-warning)', fontSize: 13, marginTop: 4 }}>
                  检测到高危权限，创建或修改该令牌需要管理员权限。
                </div>
              )}
            </div>
            {isAdmin && (
              <div style={{ display: 'flex', gap: 16, alignItems: 'center', flexWrap: 'wrap' }}>
                <label style={{ display: 'inline-flex', gap: 6, alignItems: 'center' }}>
                  <input type="checkbox" checked={editAllowWrite} onChange={(e) => setEditAllowWrite(e.target.checked)} />
                  允许写操作工具
                </label>
                <label style={{ display: 'inline-flex', gap: 6, alignItems: 'center' }}>
                  <input type="checkbox" checked={editAllowProd} onChange={(e) => setEditAllowProd(e.target.checked)} />
                  允许生产操作
                </label>
              </div>
            )}
            <div className="field-item">
              <label>绑定房间/会话（已迁移至系统设置）</label>
              <div style={{ color: 'var(--text-muted)', fontSize: 13 }}>
                房间绑定已统一到「系统设置 → 授权房间/会话」，Token 不再单独配置房间。
              </div>
            </div>
            <div className="alert alert-warning">
              巡检执行需要 <code>ops:write</code> 与写操作开关；启用服务器读取管控时，服务器只读工具需要 <code>server:read</code>。
            </div>

            {editError && (
              <div className="alert alert-error" role="alert">
                <strong>保存失败：</strong>
                <span style={{ marginLeft: 6 }}>{editError}</span>
              </div>
            )}

            <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
              <button className="btn btn-subtle" onClick={() => setEditing(null)}>取消</button>
              <button className="btn btn-primary" disabled={!editName.trim() || saving} onClick={handleUpdate}>{saving ? '保存中...' : '保存变更'}</button>
            </div>
        </ToolTokenModal>
      )}

      <ConfirmDialog
        open={Boolean(confirmState)}
        title={confirmState?.title || ''}
        description={confirmState?.description}
        confirmLabel={confirmState?.confirmLabel || '确认'}
        danger={confirmState?.danger}
        onCancel={() => setConfirmState(null)}
        onConfirm={() => {
          const action = confirmState?.action
          setConfirmState(null)
          if (action) void action()
        }}
      />
    </div>
  )
})
