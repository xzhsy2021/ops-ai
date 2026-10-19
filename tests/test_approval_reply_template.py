"""prepare_plan / prepare_service_control 返回固定格式回执 reply_template 的契约测试。

背景：zeroclaw agent 自由发挥组装 PENDING_APPROVAL 房间消息导致格式错乱
（截断、漏字段、乱排序）。责任分配：OPS 是格式唯一事实源——结构化字段
供程序化消费，reply_template 供 Agent 原样转发（msgtype=m.text 可直接用）。
"""
import pytest

from app.services.tool_adapters.approval_tools import _approval_reply_template


class _Step:
    def __init__(self, action_type):
        self.action_type = action_type


def test_reply_template_contains_required_fields():
    """固定中文 Markdown：全部要素 + 末尾可复制审批行。"""
    tpl = _approval_reply_template(
        kind="plan",
        status="PENDING_APPROVAL",
        object_id="d62c065a674043d4b47b9a155c317a81",
        short_code="批准拉取附件+上传+发布 crypto-trader@test 2A65AB7E",
        system_name="crypto-trader",
        service_name="crypto-trader-web",
        environment="test",
        targets=["203.0.113.10"],
        expires_at="2026-08-27T10:56:49+00:00",
        steps=[_Step("MATRIX_PULL"), _Step("FILE_UPLOAD"), _Step("RELEASE")],
        approvers=["@approver:example.com"],
        package_size_bytes=1686218,
        package_sha256="f94140bbd39cfd9fde5b3162c0dbe3d9ac7d2c00f97d2a71b154c397544e3728",
    )
    # 用户点名的要素逐一在场
    assert "OPS 审批执行计划已创建" in tpl
    assert "当前状态：`PENDING_APPROVAL`" in tpl
    assert "计划 ID：`d62c065a674043d4b47b9a155c317a81`" in tpl
    assert "确认短语：`批准拉取附件+上传+发布 crypto-trader@test 2A65AB7E`" in tpl
    # 2026-10-19：审批人渲染为 matrix.to 链接（Element 按提及处理，纯文本 @id 不推送）
    assert "指定审批人：[Approver（@approver:example.com）](https://matrix.to/#/@approver:example.com)" in tpl
    assert "服务：`crypto-trader-web`" in tpl
    assert "环境：`test`" in tpl
    assert "目标：`203.0.113.10`" in tpl
    assert "步骤：拉取附件 → 上传制品 → 发布" in tpl
    assert "包大小：`1,686,218 bytes`" in tpl
    assert "SHA256：`f94140bb" in tpl
    assert "有效期至：" in tpl and "北京时间" in tpl
    # 单独的可复制审批行
    assert "请指定审批人回复：" in tpl
    assert tpl.endswith("```text\n批准 批准拉取附件+上传+发布 crypto-trader@test 2A65AB7E\n```")


def test_reply_template_graceful_omission():
    """可选字段缺省时行自动省略，不产生空占位。"""
    tpl = _approval_reply_template(
        kind="action",
        status="PENDING_APPROVAL",
        object_id="abc123",
        short_code="批准服务控制 crypto@test A0FAB137",
        system_name="crypto",
        service_name="",
        environment="test",
        targets=[],
        expires_at=None,
        steps=None,
        approvers=None,
    )
    assert "审批工单已创建" in tpl
    assert "服务：" not in tpl
    assert "目标：" not in tpl
    assert "指定审批人：" not in tpl
    assert "包大小" not in tpl and "SHA256" not in tpl
    assert "有效期至：`-`" in tpl
    assert tpl.endswith("```text\n批准 批准服务控制 crypto@test A0FAB137\n```")


def test_reply_template_expiry_beijing_time():
    """有效期显示北京时间。"""
    tpl = _approval_reply_template(
        kind="plan", status="PENDING_APPROVAL", object_id="x",
        short_code="批准发布 a@t 12345678",
        system_name="a", service_name="", environment="t",
        targets=[], expires_at="2026-08-27T10:56:49+00:00",
    )
    assert "2026-08-27 18:56:49（北京时间）" in tpl

# ──────────────────────────────────────────────────────────────
# 回执唯一 + 目标兜底（2026-09-28：房间又出现「全部返回」）
# ──────────────────────────────────────────────────────────────


def test_reply_template_targets_fallback_to_step_parameters():
    """SERVICE_CONTROL 计划的目标写在**步骤参数**里，回执的「目标」行必须兜底渲染。

    实测（计划 c3ec57e7…）：plan.targets 为空、目标在 action_parameters.targets，
    回执缺「目标」行 → Agent 自组第二条消息复述目标机，房间里表现为「全部返回」。
    """
    tpl = _approval_reply_template(
        kind="plan",
        status="PENDING_APPROVAL",
        object_id="c3ec57e7c29940a4b6f6e7474fffc161",
        short_code="批准服务控制 crypto-trader@test 80F726FE",
        system_name="crypto-trader",
        service_name="transaction",
        environment="test",
        targets=[],
        expires_at="2026-09-28T06:18:25.248844",
        steps=[{
            "action_type": "SERVICE_CONTROL",
            "parameters": {
                "action_parameters": {
                    "control_action": "update",
                    "system_name": "crypto-trader",
                    "service_name": "transaction",
                    "targets": ["47.84.58.154-量化测试", "43.106.8.111-量化测试 - 2"],
                    "env": {"TRANSACTION_TRACE": "false"},
                }
            },
        }],
    )
    assert "- 目标：`47.84.58.154-量化测试, 43.106.8.111-量化测试 - 2`" in tpl
    assert "- 步骤：服务控制" in tpl


def test_action_execution_reply_template_converges_process_detail():
    """单动作执行回执（ops.approval.execute）：只报结果态，逐目标流水不进房间消息。"""
    from types import SimpleNamespace

    from app.services.tool_adapters.approval_tools import _action_reply_template

    approval = SimpleNamespace(
        id="ade587f89971476eababd63256832226",
        action_type="SERVICE_CONTROL",
        status="SUCCEEDED",
        system_name="crypto-trader",
        service_name="transaction",
        environment="test",
        approved_by="matrix:default:@jack.han:hubtel.xyz",
        temporary_grant_id=None,
        failure_reason=None,
        execution_result={
            "action": "SERVICE_CONTROL",
            "control_action": "update",
            "targets": ["47.84.58.154-量化测试"],
            "results": [{"server": "47.84.58.154-量化测试", "ok": True, "exit_code": 0,
                         "stdout": "STDOUT-SHOULD-NOT-APPEAR-IN-ROOM", "stderr": ""}],
            "success_count": 2,
            "fail_count": 0,
            "message": "服务控制完成: 2/2 成功",
        },
    )
    text = _action_reply_template(approval)
    assert "执行成功完成" in text
    assert "工单 `ade587f8...` SUCCEEDED" in text
    assert "- 服务控制 ✅ `SUCCEEDED`：服务控制完成: 2/2 成功" in text
    assert "Jack han" in text
    assert "审计 ID ade587f89971476eababd63256832226" in text
    assert "对象：`crypto-trader/transaction（test）`" in text
    assert "过程细节已收敛" in text
    # 过程/逐目标明细不进回执
    assert "STDOUT-SHOULD-NOT-APPEAR-IN-ROOM" not in text
    assert "47.84.58.154-量化测试" not in text


def test_action_execution_reply_template_failure_names_reason():
    """失败工单必须点名失败原因（多目标失败时文案已含机器与报错首行）。"""
    from types import SimpleNamespace

    from app.services.tool_adapters.approval_tools import _action_reply_template

    approval = SimpleNamespace(
        id="23375adf270e4d379cc384679a9600ac",
        action_type="SERVICE_CONTROL",
        status="FAILED",
        system_name="crypto-trader",
        service_name="system",
        environment="test",
        approved_by="matrix:default:@jack.han:hubtel.xyz",
        temporary_grant_id="grant-1",
        failure_reason="服务控制未全部成功: 1/2 成功, 1 失败；失败目标 43.106.8.111-量化测试 - 2(exit=1)",
        execution_result=None,
    )
    text = _action_reply_template(approval)
    assert "执行已结束" in text
    assert "- 服务控制 ❌ `FAILED`：服务控制未全部成功" in text
    assert "失败原因：`服务控制未全部成功" in text
    assert "临时自审批授权" in text

