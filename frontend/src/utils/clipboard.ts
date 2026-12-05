/**
 * 剪贴板工具。
 *
 * 背景：本系统多数部署走 http://内网IP:端口 访问，此时是**非安全上下文**，
 * navigator.clipboard 为 undefined。原实现写作
 *   navigator.clipboard?.writeText(text)
 * 可选链把整句静默跳过 —— 按钮点了有动画、其实什么都没复制，用户以为
 * 已保存，实则令牌丢了。这里统一走「安全上下文用 Clipboard API，否则退回
 * textarea + execCommand」的双路径，并返回真实结果供调用方提示。
 */

export async function copyText(text: string): Promise<boolean> {
  const value = String(text ?? '')
  if (!value) return false

  if (typeof navigator !== 'undefined' && navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(value)
      return true
    } catch {
      // 权限被拒 / 文档未聚焦时继续走兜底路径
    }
  }

  if (typeof document === 'undefined') return false

  const textarea = document.createElement('textarea')
  textarea.value = value
  // 固定定位 + 透明，避免插入节点时页面跳动
  textarea.style.position = 'fixed'
  textarea.style.top = '0'
  textarea.style.left = '0'
  textarea.style.width = '1px'
  textarea.style.height = '1px'
  textarea.style.padding = '0'
  textarea.style.border = 'none'
  textarea.style.outline = 'none'
  textarea.style.boxShadow = 'none'
  textarea.style.background = 'transparent'
  textarea.style.opacity = '0'
  textarea.setAttribute('readonly', '')

  document.body.appendChild(textarea)
  const previousActive = document.activeElement as HTMLElement | null
  let ok = false
  try {
    textarea.focus()
    textarea.select()
    textarea.setSelectionRange(0, value.length)
    ok = document.execCommand('copy')
  } catch {
    ok = false
  } finally {
    document.body.removeChild(textarea)
    previousActive?.focus?.()
  }
  return ok
}

/** 下载文本为文件；剪贴板不可用时的可靠替代路径。 */
export function downloadText(filename: string, text: string) {
  const blob = new Blob([text], { type: 'text/plain;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  // 立刻 revoke 在部分浏览器会中断下载，延后释放
  window.setTimeout(() => URL.revokeObjectURL(url), 10000)
}
