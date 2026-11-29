"""The HTTP wrapper, driven by a scripted model: requests, the approval pause, slots, sign-in and the audit sink."""

from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from access_agent import Directory, seed
from access_agent.blob_audit import AppendBlobSink, ResourceExistsError
from access_agent.llm import Reply, ScriptedModel, tool_use
from access_agent.server import Place, Service, build_app, place_from, slot_of

LOCAL = Place(revision="local", slot=None, slot_url=None, in_azure=False)
AZURE = Place(
    revision="cap-agent--a-1a2b3c4",
    slot="a",
    slot_url="https://cap-agent---a.example.eastus2.azurecontainerapps.io",
    in_azure=True,
)
SIGNED_IN = {"X-MS-CLIENT-PRINCIPAL-NAME": "operator@example.com"}


def seeded() -> Directory:
    d = Directory()
    seed(d)
    return d


def pick(department: str, group: str) -> tuple[str, str]:
    """An active user in `department` with a manager, and the group's ID, from the seeded company."""
    d = seeded()
    row = d.conn.execute(
        "SELECT id, email FROM users WHERE department = ? AND status = 'active' AND manager_id IS NOT NULL ORDER BY id",
        (department,),
    ).fetchone()
    gid = d.conn.execute("SELECT id FROM groups WHERE name = ?", (group,)).fetchone()["id"]
    return row["email"], gid


def workflow_model(person: str, group: str) -> ScriptedModel:
    """Answers the workflow's one forced tool, the extract step."""

    def respond(call: dict[str, Any]) -> Reply:
        name = call["tool_choice"]["name"]
        return Reply(
            content=[tool_use(name, {"person": person, "group": group})],
            stop_reason="tool_use",
            input_tokens=100,
            output_tokens=20,
        )

    return ScriptedModel(respond)


class FakeBlob:
    def __init__(self, store: dict[str, list[bytes]], name: str) -> None:
        self.store, self.name = store, name

    def create_append_blob(self, **_conditions: Any) -> None:
        if self.name in self.store:
            raise ResourceExistsError(self.name)
        self.store[self.name] = []

    def append_block(self, data: bytes) -> None:
        self.store[self.name].append(data)


class FakeContainer:
    def __init__(self) -> None:
        self.blobs: dict[str, list[bytes]] = {}

    def get_blob_client(self, name: str) -> FakeBlob:
        return FakeBlob(self.blobs, name)


def client(tmp_path, place: Place = LOCAL, model: ScriptedModel | None = None, **kwargs: Any):
    email, _ = pick("Finance", "Finance-Payroll")
    model = model or workflow_model(email, "payroll")
    service = Service(tmp_path, place, lambda: model, **kwargs)
    return TestClient(build_app(service)), service


def payroll_request() -> str:
    email, _ = pick("Finance", "Finance-Payroll")
    return f"Please add {email} to payroll"


# Where it runs


def test_the_slot_comes_from_the_revision_name():
    assert slot_of("cap-agent-eus2--a-1a2b3c4") == "a"
    assert slot_of("cap-agent-eus2--b-9f8e7d6") == "b"
    assert slot_of("cap-agent-eus2--0000001") is None
    assert slot_of("local") is None


def test_the_slot_address_is_the_label_address():
    place = place_from(
        {
            "CONTAINER_APP_NAME": "cap-agent-eus2",
            "CONTAINER_APP_REVISION": "cap-agent-eus2--b-9f8e7d6",
            "CONTAINER_APP_ENV_DNS_SUFFIX": "thankfulsea-0ee6d748.eastus2.azurecontainerapps.io",
        }
    )
    assert place.slot_url == "https://cap-agent-eus2---b.thankfulsea-0ee6d748.eastus2.azurecontainerapps.io"
    assert place.in_azure


# Requests and the approval pause


def test_a_restricted_group_waits_for_the_owner_then_grants(tmp_path):
    http, service = client(tmp_path)
    assert http.get("/healthz").json() == {"ok": True, "revision": "local", "slot": None}

    paused = http.post("/api/requests", json={"request": payroll_request()}).json()
    assert paused["status"] == "waiting"
    assert "add_to_group" not in [a["tool"] for a in paused["audit"]]
    assert http.get("/api/pending").json()["pending"] == 1

    url = paused["approval_url"]
    run_id, key = url.split("/approvals/")[1].split("?k=")
    assert http.get(f"/approvals/{run_id}?k={key}").status_code == 200

    done = http.post(f"/api/approvals/{run_id}", json={"approved": True, "k": key}).json()
    assert done["status"] == "done" and done["outcome"] == "granted"
    tools = [a["tool"] for a in done["audit"]]
    assert tools.index("owner_answer") < tools.index("add_to_group")
    assert http.get("/api/pending").json()["pending"] == 0

    answer = service.directory.conn.execute(
        "SELECT actor, args, outcome FROM audit WHERE tool = 'owner_answer'"
    ).fetchone()
    assert answer["actor"] == "http:approval" and answer["outcome"] == "approved"
    assert '"answered_by": "local"' in answer["args"]


def test_an_owner_who_says_no_ends_it(tmp_path):
    http, _ = client(tmp_path)
    paused = http.post("/api/requests", json={"request": payroll_request()}).json()
    run_id, key = paused["approval_url"].split("/approvals/")[1].split("?k=")
    done = http.post(f"/api/approvals/{run_id}", json={"approved": False, "k": key}).json()
    assert done["outcome"] == "denied"


def test_a_wrong_key_an_answered_run_and_an_expired_one_are_refused(tmp_path):
    http, _ = client(tmp_path)
    paused = http.post("/api/requests", json={"request": payroll_request()}).json()
    run_id, key = paused["approval_url"].split("/approvals/")[1].split("?k=")
    assert http.post(f"/api/approvals/{run_id}", json={"approved": True, "k": "guess"}).status_code == 403
    assert http.post(f"/api/approvals/{run_id}", json={"approved": True, "k": key}).status_code == 200
    assert http.post(f"/api/approvals/{run_id}", json={"approved": True, "k": key}).status_code == 409
    assert http.post("/api/approvals/nope", json={"approved": True, "k": key}).status_code == 404

    late, _ = client(tmp_path / "late", approval_ttl=timedelta(seconds=-1))
    paused = late.post("/api/requests", json={"request": payroll_request()}).json()
    run_id, key = paused["approval_url"].split("/approvals/")[1].split("?k=")
    assert late.get("/api/pending").json()["pending"] == 0
    assert late.post(f"/api/approvals/{run_id}", json={"approved": True, "k": key}).status_code == 410


def test_a_paused_request_survives_a_restart(tmp_path):
    first, _ = client(tmp_path)
    paused = first.post("/api/requests", json={"request": payroll_request()}).json()
    run_id, key = paused["approval_url"].split("/approvals/")[1].split("?k=")

    # A new process on the same files, as after scale to zero.
    second, service = client(tmp_path)
    done = second.post(f"/api/approvals/{run_id}", json={"approved": True, "k": key}).json()
    assert done["outcome"] == "granted"
    email, group = pick("Finance", "Finance-Payroll")
    user = service.directory.conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()["id"]
    assert service.directory.is_member(user, group)


def test_each_revision_keeps_its_own_files(tmp_path):
    client(tmp_path, place=Place("app--a-1", "a", None, False))
    client(tmp_path, place=Place("app--b-2", "b", None, False))
    assert sorted(p.name for p in tmp_path.iterdir()) == ["app--a-1", "app--b-2"]


def test_a_request_too_long_is_refused(tmp_path):
    http, _ = client(tmp_path)
    assert http.post("/api/requests", json={"request": "x" * 2001}).status_code == 422
    assert http.post("/api/requests", json={"request": "hi", "arm": "other"}).status_code == 422


def test_the_pages_work_and_escape_what_they_show(tmp_path):
    http, _ = client(tmp_path)
    assert "<form" in http.get("/").text
    page = http.post("/requests", data={"request": payroll_request() + " <script>x</script>", "arm": "workflow"})
    assert page.status_code == 200 and "<script>x" not in page.text


# In Azure: sign-in and slots


def test_in_azure_every_page_but_healthz_needs_the_sign_in_headers(tmp_path):
    http, _ = client(tmp_path, place=AZURE)
    assert http.get("/healthz").status_code == 200
    assert http.get("/").status_code == 401
    assert http.post("/api/requests", json={"request": payroll_request()}).status_code == 401
    assert http.get("/api/pending").status_code == 401
    assert http.get("/api/pending", headers=SIGNED_IN).status_code == 200


def test_in_azure_the_approval_link_uses_the_slot_and_records_who_answered(tmp_path):
    http, service = client(tmp_path, place=AZURE)
    paused = http.post("/api/requests", json={"request": payroll_request()}, headers=SIGNED_IN).json()
    assert paused["approval_url"].startswith(AZURE.slot_url + "/approvals/")
    run_id, key = paused["approval_url"].split("/approvals/")[1].split("?k=")
    http.post(f"/api/approvals/{run_id}", json={"approved": True, "k": key}, headers=SIGNED_IN)
    row = service.runs.execute("SELECT submitted_by, answered_by FROM runs").fetchone()
    assert tuple(row) == ("operator@example.com", "operator@example.com")


# The audit sink


def test_every_audit_row_reaches_the_blob(tmp_path):
    container = FakeContainer()
    sink = AppendBlobSink("https://example/audit", prefix=AZURE.revision, container=container)
    http, service = client(tmp_path, audit_sink=sink)
    http.post("/api/requests", json={"request": payroll_request()})
    http.post("/api/requests", json={"request": payroll_request()})
    [name] = container.blobs  # one blob a day, created once and then only appended to
    assert name.startswith("cap-agent--a-1a2b3c4/") and name.endswith(".jsonl")
    rows = service.directory.conn.execute("SELECT count(*) FROM audit").fetchone()[0]
    assert len(container.blobs[name]) == rows > 0

    # A new process finds the day's blob there and appends to it.
    again = AppendBlobSink("https://example/audit", prefix=AZURE.revision, container=container)
    again({"id": 0})
    assert len(container.blobs[name]) == rows + 1


def test_a_failing_sink_fails_the_request(tmp_path):
    def broken(_row: dict[str, Any]) -> None:
        raise RuntimeError("storage unreachable")

    http, service = client(tmp_path, audit_sink=broken)
    with pytest.raises(RuntimeError, match="storage unreachable"):
        http.post("/api/requests", json={"request": payroll_request()})
    assert service.runs.execute("SELECT status FROM runs").fetchone()[0] == "error"


# State files on a share


def test_the_service_starts_when_sqlites_locks_dont_work(tmp_path):
    """Azure Files refuses SQLite's locks. A held lock stands in for that: with locking on, startup would fail."""
    import sqlite3

    revision_dir = tmp_path / "local"
    revision_dir.mkdir()
    blocker = sqlite3.connect(revision_dir / "directory.sqlite", isolation_level=None)
    blocker.execute("BEGIN EXCLUSIVE")
    try:
        locked = sqlite3.connect(revision_dir / "directory.sqlite", timeout=0.1)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            locked.execute("CREATE TABLE t (x)")  # what happened on the share
        http, _ = client(tmp_path)
        assert http.get("/healthz").status_code == 200
    finally:
        blocker.rollback()
