import copy
from datetime import timedelta
from uuid import uuid4

import pytest

from tools import coordination_codex as managed
from tools.coordination_client import CoordinationError


class Core:
    base_url = "https://core.example.invalid"

    def __init__(self, thread, record, task, attempt):
        self.body = {"task_id": task, "project": "test", "assigned_agent_id": "managed", "assigned_session_id": thread,
                     "execution": {"handler": "record_read", "record_id": record}, "create_hash": "bound",
                     "status": "running", "version": 1, "attempt_id": attempt, "lease_expired": False,
                     "worker": {"agent_id": "managed", "session_id": thread}}
        self.events = []
        self.actions = 0

    def get(self, _):
        return copy.deepcopy(self.body)

    def history(self, _, **params):
        return {"events": copy.deepcopy(self.events)}

    def action(self, _, request):
        self.actions += 1
        self.body["version"] += 1
        self.events.append({"version": self.body["version"], "action": request["action"],
                            "actor": self.body["worker"], "attempt_id": self.body["attempt_id"],
                            "reconciliation": request.get("reconciliation")})
        if request["action"] == "submit":
            self.body.update(status="review", evidence=request["evidence"], result=request["detail"])
        raise CoordinationError("confirmed mutation; lost transport response")


@pytest.fixture
def enrolled(tmp_path):
    thread, record, task, attempt = (str(uuid4()) for _ in range(4))
    core = Core(thread, record, task, attempt)
    runner = managed.ManagedCodex(core, tmp_path.resolve(), tmp_path / "synthetic.exe", "managed", "test")
    directory = runner.registry / thread
    directory.mkdir()
    managed.write_json(directory / "state.json", {"project": "test", "agent": "managed", "thread": thread,
                       "record_id": record, "core": core.base_url, "task_id": task, "attempt": attempt, "schema": 1,
                       "stage": "accepted", "create_hash": "bound",
                       "expires_at": (managed.now() + timedelta(minutes=5)).isoformat()})
    return runner, core, managed.Job(directory)


@pytest.mark.parametrize("reason", ["paused", "expired", "lease_expired", "cancelled", "attempt", "assignment"])
def test_fences_stopped_or_foreign_task(enrolled, reason):
    runner, core, job = enrolled
    if reason == "paused":
        (job.path / "paused").touch()
    elif reason == "expired":
        job.update(expires_at=(managed.now() - timedelta(seconds=1)).isoformat())
    elif reason == "lease_expired":
        core.body["lease_expired"] = True
    elif reason == "cancelled":
        core.body["status"] = "cancelled"
    elif reason == "attempt":
        core.body["attempt_id"] = str(uuid4())
    else:
        core.body["assigned_session_id"] = str(uuid4())
    with pytest.raises(managed.Blocked):
        runner.guard(job)
    assert core.actions == 0


def test_reconciles_tool_and_submission_without_writing_again(enrolled, monkeypatch):
    runner, core, job = enrolled
    monkeypatch.setattr(managed.time, "sleep", lambda _: None)
    runner.effect(job, "Approved source", "digest", 1)
    runner.confirm(job)
    runner.confirm(job)
    assert job.data["receipt_version"] == 2 and core.actions == 1
    submission = {"action": "submit", "detail": "Verified source", "expected_version": 2,
                  "idempotency_key": "immutable-submission", "evidence": [{"uri": "file:///proof"}]}
    job.update(stage="submitting", submission=submission)
    assert runner.finish(job)["status"] == "review"
    assert runner.finish(job)["status"] == "review"
    assert core.actions == 2


def test_foreign_effect_cannot_be_submitted_or_replayed(enrolled):
    runner, core, job = enrolled
    runner.effect(job, "Approved", "digest", 1)
    core.body["version"] = 2
    core.events = [{"version": 2, "action": "heartbeat", "actor": core.body["worker"],
                    "attempt_id": core.body["attempt_id"], "reconciliation": "different-effect"}]
    with pytest.raises(managed.Blocked, match="without the exact tool receipt"):
        runner.confirm(job)
    assert core.actions == 0


@pytest.mark.parametrize("restart", [None, {"exit_confirmed": False, "old_pid": 123}])
def test_ambiguous_interruption_is_never_dispatched(enrolled, monkeypatch, restart):
    runner, _, job = enrolled
    job.update(stage="prepared", turn_id=str(uuid4()), restart=restart or {})
    monkeypatch.setattr(runner, "run", lambda _: pytest.fail("Ambiguous attempt was restarted"))
    assert runner.dispatch_accepted() == []
