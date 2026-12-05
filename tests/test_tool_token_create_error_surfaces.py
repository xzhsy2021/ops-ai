from __future__ import annotations


def test_token_panel_surfaces_create_and_edit_errors_inline():
    """新建/编辑失败必须在弹窗内显示原因，而不是静默无反应。

    回归背景：原实现 handleGenerate / handleUpdate 只有 try/finally 没有
    catch，POST /tools/tokens 被 403 拒绝时弹窗不关、零提示。
    """
    panel = open("frontend/src/pages/tools/ToolTokenPanel.tsx", encoding="utf-8").read()

    assert "createError" in panel
    assert "editError" in panel
    # 两个写操作都必须捕获异常
    assert panel.count("catch (error)") >= 2
    assert "setCreateError(errorText(error))" in panel
    assert "setEditError(errorText(error))" in panel
    assert "alert alert-error" in panel


def test_token_panel_defaults_are_safe_for_non_admin():
    """非管理员默认只读 scope，并隐藏写/生产开关，避免默认表单必然 403。"""
    panel = open("frontend/src/pages/tools/ToolTokenPanel.tsx", encoding="utf-8").read()

    assert "const READONLY_SCOPES" in panel
    assert "const initialScopes = isAdmin ? DEFAULT_SCOPES : READONLY_SCOPES" in panel
    assert "isAdmin = false" in panel
    # 非管理员过滤掉带写/生产标记的模板
    assert "isAdmin ? templates : templates.filter" in panel
    assert "!tpl.allow_write && !tpl.allow_prod" in panel
    # 写/生产开关只在管理员视图渲染
    assert "{isAdmin && (" in panel


def test_token_edit_does_not_silently_extend_expiry():
    """编辑时留空有效期即不提交，避免改个名字就把 expires_at 往后推 90 天。"""
    panel = open("frontend/src/pages/tools/ToolTokenPanel.tsx", encoding="utf-8").read()

    assert "setEditExpiresDays('')" in panel
    assert "payload.expires_in_days = Number(editExpiresDays)" in panel
    assert "const [editExpiresDays, setEditExpiresDays] = useState<number | ''>('')" in panel
    # 旧实现把 90 硬编码进 openEdit，必须已消失
    assert "setEditExpiresDays(90)" not in panel


def test_credential_modal_and_clipboard_fallback_are_wired():
    """明文唯一展示位必须是显式弹窗，且复制在非 HTTPS 下有兜底。"""
    page = open("frontend/src/pages/ToolAccessPage.tsx", encoding="utf-8").read()
    clipboard = open("frontend/src/utils/clipboard.ts", encoding="utf-8").read()

    assert "新 Token 凭据" in page
    assert "只会显示这一次" in page
    assert "我已保存，关闭" in page
    assert "downloadText" in page
    assert "persistCredential" in page
    # 旧的静默可选链复制必须已被替换掉（页面里不再直接调 Clipboard API）
    assert "navigator.clipboard" not in page

    assert "export async function copyText" in clipboard
    assert "document.execCommand('copy')" in clipboard
    assert "window.isSecureContext" in clipboard
    assert "export function downloadText" in clipboard


def test_rotate_route_is_exposed_end_to_end():
    api_py = open("app/api/tools.py", encoding="utf-8").read()
    service = open("app/services/tool_token.py", encoding="utf-8").read()
    api_ts = open("frontend/src/api.ts", encoding="utf-8").read()
    panel = open("frontend/src/pages/tools/ToolTokenPanel.tsx", encoding="utf-8").read()
    page = open("frontend/src/pages/ToolAccessPage.tsx", encoding="utf-8").read()

    assert '@tools_router.post("/tokens/{token_id}/rotate")' in api_py
    assert "rotate_existing_token(db, token)" in api_py
    assert '"tool.token.rotate"' in api_py
    assert "def rotate_existing_token(" in service
    assert "record.token_hash = hash_token(raw)" in service
    assert "rotateToken:" in api_ts
    assert "onRotate" in panel
    assert "capabilityTools.rotateToken(tokenId)" in page
