"""Workflow engine contract tests: durable daily-vitals chain, fencing,
outbox lease, cancel semantics and artifact verification."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.services import workflow_engine as wf


@pytest.fixture()
def wfdb(tmp_path):
    from app.db.models import Base

    engine = create_engine(
        f"sqlite:///{tmp_path / 'workflow.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    db = factory()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _make_artifacts(db, tmp_path, report_date="2026-12-30"):
    from app.db.models import ReportArtifact

    out = {}
    for fmt, body in (("md", "# daily\n"), ("html", "<html><body>ok</body></html>")):
        path = tmp_path / f"daily-{report_date}.{fmt}"
        path.write_text(body, encoding="utf-8")
        art = ReportArtifact(
            id=f"art-{fmt}-{report_date}",
            report_type="security_daily",
            title="daily",
            target_type="security_daily",
            target_id=report_date,
            status="ready",
            format=fmt,
            file_path=str(path),
            size_bytes=path.stat().st_size,
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            summary="s",
            metadata_json={},
            created_by="test",
        )
        db.add(art)
        out[fmt] = art.id
    db.commit()
    return out


def _make_collect_output(art_ids, report_date="2026-12-30"):
    return {
        "job_id": "ignored",
        "ok": True,
        "status": "success",
        "report_date": report_date,
        "ok_count": 3,
        "failed_count": 0,
        "high_count": 1,
        "medium_count": 2,
        "login_failures_total": 4,
        "banned_ips_total": 1,
        "server_count": 3,
        "archive": {"md": art_ids["md"], "html": art_ids["html"]},
    }


def _seed_running_run(db, report_date="2026-12-30"):
    run, created = wf.start_daily_vitals_run(
        db, report_date=report_date, trigger_type="manual", actor="tester"
    )
    assert created is True
    return run


def test_start_is_idempotent_and_rerun_requires_reason(wfdb):
    run1, c1 = wf.start_daily_vitals_run(wfdb, report_date="2026-12-30", trigger_type="auto")
    run2, c2 = wf.start_daily_vitals_run(wfdb, report_date="2026-12-30", trigger_type="auto")
    assert c1 is True and c2 is False and run1.id == run2.id
    assert run1.idempotency_key == "daily-vitals:v1:auto:2026-12-30"

    manual, cm = wf.start_daily_vitals_run(wfdb, report_date="2026-12-30", trigger_type="manual")
    assert cm is True and manual.id != run1.id

    with pytest.raises(wf.WorkflowError) as exc:
        wf.start_daily_vitals_run(wfdb, report_date="2026-12-30", rerun_of=run1.id)
    assert exc.value.code == "REASON_REQUIRED"

    rerun, cr = wf.start_daily_vitals_run(
        wfdb, report_date="2026-12-30", rerun_of=run1.id, reason="补跑"
    )
    assert cr is True and rerun.rerun_of == run1.id and rerun.trigger_type == "rerun"

    with pytest.raises(wf.WorkflowError) as exc:
        wf.start_daily_vitals_run(wfdb, report_date="2026-13-40", trigger_type="manual")
    assert exc.value.code == "INVALID_REPORT_DATE"


def test_invalid_report_date_rejected(wfdb):
    for bad in ("2026-2-3", "2026/12/30", "abc", "2026-02-30"):
        with pytest.raises(wf.WorkflowError) as exc:
            wf.start_daily_vitals_run(wfdb, report_date=bad, trigger_type="manual")
        assert exc.value.code == "INVALID_REPORT_DATE"


def test_step_claim_fencing_and_double_claim(wfdb):
    run = _seed_running_run(wfdb)
    step = wfdb.query(wf.WorkflowStepRun).filter_by(run_id=run.id, step_key="collect").one()
    now = wf._utcnow()
    assert wf._claim_step(wfdb, step, worker_id="w1", lease_seconds=60, now=now) is True
    wfdb.refresh(step)
    assert step.status == "RUNNING" and step.attempt == 1 and step.fencing_token == 1
    # A second worker cannot claim while lease is held.
    assert wf._claim_step(wfdb, step, worker_id="w2", lease_seconds=60, now=now) is False
    # Stale fencing token cannot update.
    assert wf._fenced_step_update(wfdb, step.id, 0, "w1", {"error": "x"}) is False
    wfdb.rollback()
    # After lease expiry another worker may take over and bumps the fence.
    later = now + timedelta(seconds=120)
    assert wf._claim_step(wfdb, step, worker_id="w2", lease_seconds=60, now=later) is True
    wfdb.refresh(step)
    assert step.lease_owner == "w2" and step.fencing_token == 2
    assert wf._fenced_step_update(wfdb, step.id, 1, "w1", {"error": "stale"}) is False
    wfdb.rollback()


def test_collect_dispatch_and_accept_verification(wfdb, tmp_path, monkeypatch):
    from app.services import job_service

    run = _seed_running_run(wfdb)
    step = wfdb.query(wf.WorkflowStepRun).filter_by(run_id=run.id, step_key="collect").one()
    now = wf._utcnow()
    assert wf._claim_step(wfdb, step, worker_id="w1", lease_seconds=60, now=now)

    started = []
    monkeypatch.setattr(job_service, "start_job_worker", lambda job_id: started.append(job_id))
    assert wf._process_collect_dispatch(wfdb, run, step, "w1", now) is True
    wfdb.refresh(step)
    run = wfdb.query(wf.WorkflowRun).filter_by(id=run.id).one()
    assert step.status == "WAITING_EXTERNAL" and step.external_kind == "operation_job"
    assert step.external_id == wf._deterministic_job_id(step)
    assert step.external_id.startswith("wf")
    assert run.status == "WAITING_EXTERNAL"
    assert started == [step.external_id]
    from app.db.models import OperationJob

    job = wfdb.query(OperationJob).filter_by(id=step.external_id).one()
    assert job.status == "queued" and job.source_tool == wf.DAILY_VITALS_TOOL

    # Re-claim the WAITING_EXTERNAL step before polling.
    step.status = "WAITING_EXTERNAL"
    step.lease_owner = "w1"
    step.fencing_token = 1
    step.lease_expires_at = wf._utcnow() + timedelta(seconds=60)
    wfdb.commit()
    arts = _make_artifacts(wfdb, tmp_path)
    job.status = "success"
    job.result_json = {"result": _make_collect_output(arts)}
    wfdb.commit()

    # Poll -> collect completes and accept becomes current.
    assert wf._poll_collect(wfdb, run, step, "w1", now) is True
    run = wfdb.query(wf.WorkflowRun).filter_by(id=run.id).one()
    assert run.current_step_key == "accept"
    accept = wfdb.query(wf.WorkflowStepRun).filter_by(run_id=run.id, step_key="accept").one()
    assert accept.status == "PENDING"

    # Claim accept and run verification.
    assert wf._claim_step(wfdb, accept, worker_id="w1", lease_seconds=60, now=now)
    assert wf._process_accept(wfdb, run, accept, "w1", now) is True
    wfdb.refresh(accept)
    run = wfdb.query(wf.WorkflowRun).filter_by(id=run.id).one()
    assert accept.status == "SUCCEEDED"
    assert accept.output_json["verified"] is True
    assert accept.output_json["md"] == arts["md"]
    assert run.current_step_key == "notify"


def test_accept_fails_on_tampered_artifact(wfdb, tmp_path):
    from app.db.models import OperationJob

    run = _seed_running_run(wfdb)
    collect = wfdb.query(wf.WorkflowStepRun).filter_by(run_id=run.id, step_key="collect").one()
    arts = _make_artifacts(wfdb, tmp_path)
    job = OperationJob(
        id="job-x",
        job_type="mcp_tool",
        title="collect",
        status="success",
        result_json={"result": _make_collect_output(arts)},
    )
    wfdb.add(job)
    collect.status = "WAITING_EXTERNAL"
    collect.external_kind = "operation_job"
    collect.external_id = "job-x"
    wfdb.commit()

    # Tamper the md file after the artifact was recorded.
    path = tmp_path / "daily-2026-12-30.md"
    path.write_text("# tampered longer content\n", encoding="utf-8")

    accept = wfdb.query(wf.WorkflowStepRun).filter_by(run_id=run.id, step_key="accept").one()
    accept.status = "RUNNING"
    accept.attempt = 1
    accept.fencing_token = 1
    accept.lease_owner = "w1"
    wfdb.commit()
    now = wf._utcnow()
    assert wf._process_accept(wfdb, run, accept, "w1", now) is True
    wfdb.refresh(accept)
    run = wfdb.query(wf.WorkflowRun).filter_by(id=run.id).one()
    assert accept.status == "FAILED"
    assert "ARCHIVE_SIZE_MISMATCH" in accept.error or "ARCHIVE_SHA256_MISMATCH" in accept.error
    assert run.status == "FAILED" and run.error


def test_accept_fails_on_wrong_date(wfdb, tmp_path):
    from app.db.models import OperationJob

    run = _seed_running_run(wfdb)
    collect = wfdb.query(wf.WorkflowStepRun).filter_by(run_id=run.id, step_key="collect").one()
    arts = _make_artifacts(wfdb, tmp_path, report_date="2026-12-29")
    job = OperationJob(
        id="job-y",
        job_type="mcp_tool",
        title="collect",
        status="success",
        result_json={"result": _make_collect_output(arts)},
    )
    wfdb.add(job)
    collect.status = "WAITING_EXTERNAL"
    collect.external_id = "job-y"
    wfdb.commit()
    accept = wfdb.query(wf.WorkflowStepRun).filter_by(run_id=run.id, step_key="accept").one()
    accept.status = "RUNNING"
    accept.attempt = 1
    accept.fencing_token = 1
    accept.lease_owner = "w1"
    wfdb.commit()
    assert wf._process_accept(wfdb, run, accept, "w1", wf._utcnow()) is True
    wfdb.refresh(accept)
    assert accept.status == "FAILED" and "ARCHIVE_DATE_MISMATCH" in accept.error


def test_notify_outbox_claim_ack_and_replay_guard(wfdb, tmp_path):
    from app.db.models import OperationJob

    run = _seed_running_run(wfdb)
    arts = _make_artifacts(wfdb, tmp_path)
    job = OperationJob(
        id="job-z",
        job_type="mcp_tool",
        title="collect",
        status="success",
        result_json={"result": _make_collect_output(arts)},
    )
    wfdb.add(job)
    wfdb.commit()
    collect = wfdb.query(wf.WorkflowStepRun).filter_by(run_id=run.id, step_key="collect").one()
    collect.status = "WAITING_EXTERNAL"
    collect.external_id = "job-z"
    collect.lease_owner = "w1"
    collect.fencing_token = 1
    collect.lease_expires_at = wf._utcnow() + timedelta(seconds=60)
    wfdb.commit()
    now = wf._utcnow()
    assert wf._poll_collect(wfdb, run, collect, "w1", now) is True
    run = wfdb.query(wf.WorkflowRun).filter_by(id=run.id).one()
    accept = wfdb.query(wf.WorkflowStepRun).filter_by(run_id=run.id, step_key="accept").one()
    assert wf._claim_step(wfdb, accept, worker_id="w1", lease_seconds=60, now=now)
    assert wf._process_accept(wfdb, run, accept, "w1", now) is True
    run = wfdb.query(wf.WorkflowRun).filter_by(id=run.id).one()
    notify = wfdb.query(wf.WorkflowStepRun).filter_by(run_id=run.id, step_key="notify").one()
    assert wf._claim_step(wfdb, notify, worker_id="w1", lease_seconds=60, now=now)
    assert wf._process_notify_dispatch(wfdb, run, notify, "w1", now) is True
    outbox = wfdb.query(wf.WorkflowOutbox).filter_by(run_id=run.id).one()
    assert outbox.status == "PENDING" and outbox.event_key == f"{run.id}:notify:1"

    # Claim returns raw token once; DB stores only sha256.
    claimed = wf.claim_outbox(wfdb, worker_id="bot", destination="openclaw_matrix", now=now)
    assert len(claimed) == 1
    item = claimed[0]
    token = item["lease_token"]
    assert item["id"] == outbox.id
    wfdb.refresh(outbox)
    assert outbox.status == "IN_FLIGHT"
    assert outbox.lease_token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert token not in str(outbox.lease_token_hash)
    # Second claim while leased yields nothing.
    assert wf.claim_outbox(wfdb, worker_id="bot2", destination="openclaw_matrix", now=now) == []

    # Wrong token rejected.
    with pytest.raises(wf.WorkflowError) as exc:
        wf.ack_outbox(wfdb, outbox.id, lease_token="wrong", now=now)
    assert exc.value.code == "OUTBOX_LEASE_INVALID"

    # Ack with correct token.
    done = wf.ack_outbox(wfdb, outbox.id, lease_token=token, external_ref="$evt:1", now=now)
    assert done["status"] == "DELIVERED" and done["external_ref"] == "$evt:1"
    assert "lease_token" not in done
    # Replay ack rejected.
    with pytest.raises(wf.WorkflowError) as exc:
        wf.ack_outbox(wfdb, outbox.id, lease_token=token, now=now)
    assert exc.value.code == "OUTBOX_ALREADY_DELIVERED"

    # Notify step finalizes run SUCCEEDED.
    assert wf._claim_step(wfdb, notify, worker_id="w1", lease_seconds=60, now=now + timedelta(seconds=1))
    wfdb.refresh(notify)
    run = wfdb.query(wf.WorkflowRun).filter_by(id=run.id).one()
    assert wf._poll_notify(wfdb, run, notify, "w1", now + timedelta(seconds=1)) is True
    run = wfdb.query(wf.WorkflowRun).filter_by(id=run.id).one()
    assert run.status == "SUCCEEDED"
    assert run.result_json["delivered"] is True


def test_outbox_expired_lease_and_fail_retry_backoff(wfdb):
    run = _seed_running_run(wfdb)
    now = wf._utcnow()
    ob = wf.WorkflowOutbox(
        id="ob-1",
        event_key="run:notify:1",
        run_id=run.id,
        step_key="notify",
        destination="openclaw_matrix",
        event_type="daily_vitals.report_ready",
        payload_json={},
        status="PENDING",
        attempts=0,
        max_attempts=2,
        next_attempt_at=now,
    )
    wfdb.add(ob)
    wfdb.commit()
    claimed = wf.claim_outbox(wfdb, worker_id="bot", now=now, lease_seconds=30)
    assert claimed and claimed[0]["lease_token"]
    token = claimed[0]["lease_token"]
    # Expired lease rejects ack.
    with pytest.raises(wf.WorkflowError) as exc:
        wf.ack_outbox(wfdb, "ob-1", lease_token=token, now=now + timedelta(seconds=60))
    assert exc.value.code == "OUTBOX_LEASE_EXPIRED"
    # Re-claim after expiry (attempt 2 of 2).
    reclaimed = wf.claim_outbox(wfdb, worker_id="bot2", now=now + timedelta(seconds=60))
    assert reclaimed and reclaimed[0]["attempts"] == 2
    token2 = reclaimed[0]["lease_token"]
    res = wf.fail_outbox(wfdb, "ob-1", lease_token=token2, error="net", retryable=True, now=now + timedelta(seconds=61))
    assert res["status"] == "FAILED" and res["attempts"] == 2  # attempts exhausted


def test_cancel_pending_claim_and_running_semantics(wfdb):
    run = _seed_running_run(wfdb)
    now = wf._utcnow()
    # Cancel before any dispatch: step becomes CANCELLED and run CANCELLED.
    c = wf.request_cancel(wfdb, run.id, actor="op", reason="stop")
    assert c.status == "CANCELLING"
    wf.run_workflow_tick(wfdb, worker_id="w1", now=now)
    run = wfdb.query(wf.WorkflowRun).filter_by(id=run.id).one()
    collect = wfdb.query(wf.WorkflowStepRun).filter_by(run_id=run.id, step_key="collect").one()
    assert run.status == "CANCELLED"
    assert collect.status == "CANCELLED"
    downstream = wfdb.query(wf.WorkflowStepRun).filter_by(run_id=run.id, step_key="notify").one()
    assert downstream.status == "CANCELLED"


def test_cancel_running_job_waits_for_real_terminal(wfdb):
    from app.db.models import OperationJob

    run = _seed_running_run(wfdb)
    now = wf._utcnow()
    collect = wfdb.query(wf.WorkflowStepRun).filter_by(run_id=run.id, step_key="collect").one()
    job = OperationJob(id="job-live", job_type="mcp_tool", title="live", status="running")
    wfdb.add(job)
    collect.status = "WAITING_EXTERNAL"
    collect.external_kind = "operation_job"
    collect.external_id = "job-live"
    wfdb.commit()
    wf.request_cancel(wfdb, run.id, actor="op", reason="stop")
    wf.run_workflow_tick(wfdb, worker_id="w1", now=now)
    run = wfdb.query(wf.WorkflowRun).filter_by(id=run.id).one()
    collect = wfdb.query(wf.WorkflowStepRun).filter_by(run_id=run.id, step_key="collect").one()
    # In-flight job is not revoked: run stays CANCELLING until job reaches a terminal state.
    assert run.status == "CANCELLING"
    assert collect.status == "WAITING_EXTERNAL"
    job.status = "success"
    job.result_json = {"result": {"ok": True, "status": "success", "report_date": "2026-12-30", "ok_count": 1, "failed_count": 0}}
    wfdb.commit()
    wf.run_workflow_tick(wfdb, worker_id="w1", now=now + timedelta(seconds=1))
    run = wfdb.query(wf.WorkflowRun).filter_by(id=run.id).one()
    assert run.status == "CANCELLED"
    acct = wfdb.query(wf.WorkflowStepRun).filter_by(run_id=run.id, step_key="accept").one()
    assert acct.status == "CANCELLED"  # downstream never ran


def test_full_tick_end_to_end(wfdb, tmp_path, monkeypatch):
    from app.db.models import OperationJob
    from app.services import job_service

    started = []
    monkeypatch.setattr(job_service, "start_job_worker", lambda job_id: started.append(job_id))
    run = _seed_running_run(wfdb)
    now = wf._utcnow()
    wf.run_workflow_tick(wfdb, worker_id="w1", now=now)
    run = wfdb.query(wf.WorkflowRun).filter_by(id=run.id).one()
    collect = wfdb.query(wf.WorkflowStepRun).filter_by(run_id=run.id, step_key="collect").one()
    assert run.status == "WAITING_EXTERNAL" and collect.status == "WAITING_EXTERNAL"
    assert len(started) == 1
    arts = _make_artifacts(wfdb, tmp_path)
    job = wfdb.query(OperationJob).filter_by(id=started[0]).one()
    job.status = "success"
    job.result_json = {"result": _make_collect_output(arts)}
    wfdb.commit()
    t = now + timedelta(seconds=1)
    wf.run_workflow_tick(wfdb, worker_id="w1", now=t)
    run = wfdb.query(wf.WorkflowRun).filter_by(id=run.id).one()
    assert run.current_step_key == "accept"
    t = t + timedelta(seconds=1)
    wf.run_workflow_tick(wfdb, worker_id="w1", now=t)
    run = wfdb.query(wf.WorkflowRun).filter_by(id=run.id).one()
    assert run.current_step_key == "notify"
    t = t + timedelta(seconds=1)
    wf.run_workflow_tick(wfdb, worker_id="w1", now=t)
    run = wfdb.query(wf.WorkflowRun).filter_by(id=run.id).one()
    assert run.status == "WAITING_EXTERNAL"
    ob = wfdb.query(wf.WorkflowOutbox).filter_by(run_id=run.id).one()
    claimed = wf.claim_outbox(wfdb, worker_id="bot", now=t)
    wf.ack_outbox(wfdb, ob.id, lease_token=claimed[0]["lease_token"], external_ref="evt", now=t)
    t = t + timedelta(seconds=1)
    wf.run_workflow_tick(wfdb, worker_id="w1", now=t)
    run = wfdb.query(wf.WorkflowRun).filter_by(id=run.id).one()
    assert run.status == "SUCCEEDED"
    assert run.started_at is not None and run.finished_at is not None
