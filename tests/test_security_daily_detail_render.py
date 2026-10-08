"""每日安全巡检日报：服务器巡检结果「逐项明细」渲染契约。

背景：报告此前只有「巡检到的服务器」汇总表（每台一行计数），
风险 / 封禁 / 登录失败无法定位到具体服务器与具体巡检项。

本契约锁定：
- HTML 与 Markdown 都输出「服务器巡检结果明细」（需关注速览 + 逐台逐项 巡检项/结果/明细）；
- 明细正文 HTML 转义、超长截断；
- 归档载荷从 security_daily_reports 回读结构化 items（采集结果 dict 保持精简，不膨胀工具返回体）。
"""
from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


def _session(tmp_path):
    from app.db.models import Base

    engine = create_engine(
        f"sqlite:///{tmp_path / 'detail.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    return engine, sessionmaker(bind=engine, autocommit=False, autoflush=False)


def _items():
    return [
        {"kind": "login_records", "title": "今日登录记录（成功 2 次）", "count": 2,
         "events": [{"user": "root", "time": "2026-10-08 08:00", "host": "1.2.3.4",
                     "term": "ssh", "exe": "sshd"},
                    {"user": "deploy", "time": "2026-10-08 09:10", "host": "5.6.7.8",
                     "term": "ssh", "exe": "sshd"}],
         "detail": "root 2026-10-08 08:00 1.2.3.4 ssh sshd"},
        {"kind": "login_failures", "title": "今日登录失败次数", "count": 3, "detail": "3"},
        {"kind": "account_changes", "title": "今日账户变更（1 项）", "count": 1,
         "entities": ["+ opsuser"], "detail": "+ opsuser"},
        {"kind": "fail2ban_bans", "title": "fail2ban 封禁 IP（1 个）", "count": 1,
         "ips": ["203.0.113.9"], "detail": "203.0.113.9"},
        {"kind": "system_load", "title": "系统负载",
         "load_avg": {"min1": 0.23, "min5": 0.05, "min15": 0.02},
         "uptime": {"duration": "21 days", "users": 0},
         "detail": "load average: 0.23, 0.05, 0.02"},
    ]


def _payload(servers=None):
    return {
        "report_date": "2026-10-08",
        "summary": {"report_date": "2026-10-08", "server_count": 2, "ok_count": 2,
                    "failed_count": 0, "high_count": 0, "medium_count": 1,
                    "login_failures_total": 3, "banned_ips_total": 1},
        "servers": servers if servers is not None else [
            {"server": "web01", "ok": True, "status": "ok", "max_risk": "MEDIUM",
             "reasons": ["登录失败次数 3 ≥ 阈值 3"], "items_count": 5,
             "summary": {"login_failures": 3, "banned_ips": 1, "account_changes": 1,
                         "load_avg": {"min1": 0.23}, "reasons": ["登录失败次数 3 ≥ 阈值 3"]},
             "items": _items()},
            {"server": "web02", "ok": True, "status": "ok", "max_risk": "LOW", "reasons": [],
             "items_count": 1, "summary": {"login_failures": 0, "banned_ips": 0, "load_avg": None},
             "items": [{"kind": "login_failures", "title": "今日登录失败次数", "count": 0,
                        "detail": "0"}]},
        ],
        "metadata": {"source": "security_daily"},
    }


def test_html_renders_per_server_item_detail():
    """HTML 报告必须逐台列出 巡检项 / 结果 / 明细，而不是只有计数汇总。"""
    from app.services.report_center import _security_daily_html

    html = _security_daily_html("每日安全巡检日报 2026-10-08", _payload())

    assert "🔍 服务器巡检结果明细" in html
    assert "<th>巡检项</th><th>结果</th><th>明细</th>" in html
    assert '<a href="#srv-0">web01</a>' in html      # 汇总表可跳转到明细
    assert 'id="srv-0"' in html and 'id="srv-1"' in html

    for label in ("今日登录记录（成功 2 次）", "今日登录失败次数", "今日账户变更（1 项）",
                  "fail2ban 封禁 IP（1 个）", "系统负载"):
        assert label in html
    assert "成功 2 次" in html
    assert "3 次" in html                       # 登录失败结果
    assert "203.0.113.9" in html                # 封禁 IP 明细
    assert "1m 0.23 / 5m 0.05 / 15m 0.02" in html
    assert "root 2026-10-08 08:00 1.2.3.4 ssh sshd" in html   # 登录事件明细
    assert "⚠️ 需关注" in html
    assert "登录失败次数 3 ≥ 阈值 3" in html      # 风险原因随明细一起展示


def test_html_focus_block_lists_only_attention_servers():
    from app.services.report_center import _security_daily_html

    clean = [{"server": "clean01", "ok": True, "status": "ok", "max_risk": "LOW", "reasons": [],
              "items_count": 1, "summary": {"login_failures": 0, "banned_ips": 0, "load_avg": None},
              "items": [{"kind": "login_failures", "count": 0, "detail": "0"}]}]
    html = _security_daily_html("t", _payload(servers=clean))
    assert "无：全部服务器风险为 LOW" in html
    assert '<a href="#srv-0">clean01</a>' in html


def test_html_escapes_and_truncates_detail():
    from app.services.report_center import _security_daily_html

    long_text = "A" * 5000
    servers = [{
        "server": "<b>evil</b>", "ok": True, "status": "ok", "max_risk": "LOW",
        "reasons": [], "items_count": 1,
        "summary": {"login_failures": 0, "banned_ips": 0, "load_avg": None},
        "items": [{"kind": "login_failures", "title": "<script>alert(1)</script>",
                   "count": 0, "detail": f"<script>alert(1)</script>{long_text}"}],
    }]
    html = _security_daily_html("t", _payload(servers=servers))

    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "&lt;b&gt;evil&lt;/b&gt;" in html
    assert "…（已截断）" in html
    assert "A" * 700 not in html


def test_markdown_renders_detail_section():
    from app.services.report_center import _security_daily_markdown

    md = _security_daily_markdown("每日安全巡检日报 2026-10-08", _payload())

    assert "## 服务器巡检结果明细" in md
    assert "### 需关注" in md
    assert "### web01（ok / 风险 MEDIUM / 巡检项 5 / 登录失败 3 / 封禁IP 1 / 负载 0.23）" in md
    assert "| 巡检项 | 结果 | 明细 |" in md
    assert "fail2ban 封禁 IP（1 个）" in md
    assert "203.0.113.9" in md
    assert "root 2026-10-08 08:00 1.2.3.4 ssh sshd<br>" in md   # 多行明细折成 <br>
    assert "- 风险原因：登录失败次数 3 ≥ 阈值 3" in md


def test_aggregate_and_archive_injects_items_from_db(tmp_path, monkeypatch):
    """归档载荷从日报表回读 items；采集结果 dict 本身不带 items（工具返回体不膨胀）。"""
    from app.db.models import SecurityDailyReport
    from app.services.security_daily import aggregate_and_archive

    engine, Session = _session(tmp_path)
    db = Session()
    captured = {}

    def _fake_generate(db_arg, payload, *, report_type, target_id="", fmt="json",
                       title="", created_by=""):
        captured[fmt] = payload
        return {"report": {"id": f"rep-{fmt}"}}

    monkeypatch.setattr("app.services.report_center.generate_report_from_payload", _fake_generate)
    try:
        db.add(SecurityDailyReport(
            server_name="web01", report_date="2026-10-08", status="ok", max_risk="MEDIUM",
            items=_items(), summary={"login_failures": 3, "banned_ips": 1},
        ))
        db.commit()

        results = [{"server": "web01", "ok": True, "status": "ok", "max_risk": "MEDIUM",
                    "reasons": ["登录失败次数 3 ≥ 阈值 3"], "items_count": 5,
                    "summary": {"login_failures": 3, "banned_ips": 1}}]
        out = aggregate_and_archive(db, results, report_date="2026-10-08")

        assert out["summary"]["medium_count"] == 1
        assert out["archive"] == {"md": "rep-md", "html": "rep-html"}
        for fmt in ("md", "html"):
            entry = captured[fmt]["servers"][0]
            kinds = [i["kind"] for i in entry["items"]]
            assert kinds == [i["kind"] for i in _items()]
            assert entry["items_count"] == 5
        # 传入的采集结果 dict 未被原地改写（工具返回值保持精简）
        assert "items" not in results[0]
        # 渲染出来的 HTML 含明细
        assert "今日登录失败次数" in _security_daily_html_of(captured["html"])
    finally:
        db.close()
        engine.dispose()


def _security_daily_html_of(payload):
    from app.services.report_center import _security_daily_html

    return _security_daily_html("每日安全巡检日报 2026-10-08", payload)
