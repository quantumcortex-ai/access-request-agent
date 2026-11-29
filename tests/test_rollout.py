"""The rollout's stage step against a fake Azure: which slot it takes, when it stops, and what it changes."""

from typing import Any

import pytest

from access_agent.rollout import App, RolloutError, main, revision_name, stage

DOMAIN = "example.eastus2.azurecontainerapps.io"
IMAGE = "ghcr.io/owner/agent@sha256:" + "0" * 64
COMMIT = "1A2B3C4D5E6F"


class FakeAzure:
    """Just enough of `az containerapp` to follow the traffic, labels and revisions."""

    def __init__(self, traffic: list[dict[str, Any]], revisions: list[str]) -> None:
        self.traffic = traffic
        self.revisions = {r: {"active": True, "image": "old"} for r in revisions}
        self.latest = revisions[-1]
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> Any:
        self.calls.append(args)
        opt = {args[i]: args[i + 1] for i in range(len(args) - 1) if args[i].startswith("--")}
        match args[:3]:
            case ["containerapp", "show", *_]:
                ingress = {"fqdn": f"app.{DOMAIN}", "traffic": [dict(t) for t in self.traffic]}
                return {"properties": {"latestRevisionName": self.latest, "configuration": {"ingress": ingress}}}
            case ["account", "get-access-token", *_]:
                return "token"
            case ["containerapp", "ingress", "traffic"]:
                name, weight = opt["--revision-weight"].split("=")
                self.traffic = [{"revisionName": name, "weight": int(weight)}] + [
                    t for t in self.traffic if t.get("label") and not t.get("latestRevision")
                ]
            case ["containerapp", "revision", "list"]:
                return [{"name": r, "properties": {"active": v["active"]}} for r, v in self.revisions.items()]
            case ["containerapp", "update", *_]:
                name = f"app--{opt['--revision-suffix']}"
                self.revisions[name] = {"active": True, "image": opt["--image"]}
                self.latest = name
            case ["containerapp", "revision", "show"]:
                return {"properties": {"provisioningState": "Provisioned", "healthState": "Healthy"}}
            case ["containerapp", "revision", "label"]:
                self.traffic = [t for t in self.traffic if t.get("label") != opt["--label"]]
                self.traffic.append({"revisionName": opt["--revision"], "label": opt["--label"], "weight": 0})
            case ["containerapp", "revision", "deactivate"]:
                self.revisions[opt["--revision"]]["active"] = False
            case ["containerapp", "revision", "activate"]:
                self.revisions[opt["--revision"]]["active"] = True
            case _:
                raise AssertionError(f"unexpected az call: {args}")
        return None

    def holder(self, label: str) -> str | None:
        return next((t["revisionName"] for t in self.traffic if t.get("label") == label), None)

    def weight(self, revision: str) -> int:
        return sum(t["weight"] for t in self.traffic if t.get("revisionName") == revision)


class FakeSlots:
    """The slot addresses: /healthz names the revision behind the label, /api/pending its approvals."""

    def __init__(self, azure: FakeAzure, held: dict[str, int] | None = None, status: int = 200) -> None:
        self.azure, self.held, self.status = azure, held or {}, status
        self.tokens: list[str | None] = []

    def __call__(self, url: str, token: str | None) -> tuple[int, Any]:
        self.tokens.append(token)
        slot = url.split("---", 1)[1][0]
        revision = self.azure.holder(slot)
        if url.endswith("/healthz"):
            return 200, {"ok": True, "revision": revision}
        if self.status != 200:
            return self.status, None
        return 200, {"pending": self.held.get(revision, 0)}


def run(azure: FakeAzure, slots: FakeSlots, commit: str = COMMIT) -> dict[str, Any]:
    return stage(
        azure, slots, name="app", group="rg", image=IMAGE, commit=commit, audience="client", sleep=lambda _s: None
    )


def test_the_first_deploy_takes_slot_a_and_leaves_the_placeholder_live():
    azure = FakeAzure([{"latestRevision": True, "weight": 100}], ["app--0000001"])
    result = run(azure, FakeSlots(azure))
    assert result == {
        "slot": "a",
        "revision": "app--a-1a2b3c4",
        "slot_url": f"https://app---a.{DOMAIN}",
        "live": "app--0000001",
    }
    assert azure.weight("app--0000001") == 100 and azure.weight("app--a-1a2b3c4") == 0
    assert azure.holder("a") == "app--a-1a2b3c4"
    assert azure.revisions["app--a-1a2b3c4"]["image"] == IMAGE
    assert not any(t.get("latestRevision") for t in azure.traffic)


def test_with_a_live_takes_b_and_retires_the_old_b():
    traffic = [
        {"revisionName": "app--a-1111111", "label": "a", "weight": 100},
        {"revisionName": "app--b-2222222", "label": "b", "weight": 0},
    ]
    azure = FakeAzure(traffic, ["app--b-2222222", "app--a-1111111"])
    slots = FakeSlots(azure)
    result = run(azure, slots)
    assert result["slot"] == "b" and result["live"] == "app--a-1111111"
    assert azure.holder("b") == "app--b-1a2b3c4" and azure.holder("a") == "app--a-1111111"
    assert azure.revisions["app--b-2222222"]["active"] is False
    assert azure.revisions["app--a-1111111"]["active"] is True
    assert "token" in slots.tokens  # the pending check signed in
    # Traffic was already pinned, so it wasn't set again.
    assert not any(c[:3] == ["containerapp", "ingress", "traffic"] for c in azure.calls)


def test_with_b_live_takes_a():
    traffic = [
        {"revisionName": "app--a-1111111", "label": "a", "weight": 0},
        {"revisionName": "app--b-2222222", "label": "b", "weight": 100},
    ]
    azure = FakeAzure(traffic, ["app--a-1111111", "app--b-2222222"])
    assert run(azure, FakeSlots(azure))["slot"] == "a"


def test_a_slot_holding_approvals_stops_the_deploy_and_changes_nothing():
    traffic = [
        {"revisionName": "app--a-1111111", "label": "a", "weight": 100},
        {"revisionName": "app--b-2222222", "label": "b", "weight": 0},
    ]
    azure = FakeAzure(traffic, ["app--b-2222222", "app--a-1111111"])
    with pytest.raises(RolloutError, match="still holds 2 approval"):
        run(azure, FakeSlots(azure, held={"app--b-2222222": 2}))
    assert [c[:2] for c in azure.calls] == [["containerapp", "show"], ["account", "get-access-token"]]


@pytest.mark.parametrize("status", [401, 404, 500, 0])
def test_an_unclear_pending_answer_stops_the_deploy(status):
    traffic = [
        {"revisionName": "app--a-1111111", "label": "a", "weight": 100},
        {"revisionName": "app--b-2222222", "label": "b", "weight": 0},
    ]
    azure = FakeAzure(traffic, ["app--b-2222222", "app--a-1111111"])
    with pytest.raises(RolloutError, match="unknown whether"):
        run(azure, FakeSlots(azure, status=status))


def test_a_rerun_of_the_same_commit_reuses_its_revision():
    azure = FakeAzure([{"latestRevision": True, "weight": 100}], ["app--0000001"])
    run(azure, FakeSlots(azure))
    creates = sum(c[:2] == ["containerapp", "update"] for c in azure.calls)
    azure.traffic = [t for t in azure.traffic if t.get("label") != "a"]  # as if the label step never ran
    run(azure, FakeSlots(azure))
    assert sum(c[:2] == ["containerapp", "update"] for c in azure.calls) == creates == 1


def test_a_revision_that_fails_to_start_stops_before_the_label_moves():
    azure = FakeAzure([{"latestRevision": True, "weight": 100}], ["app--0000001"])

    def failing(args: list[str]) -> Any:
        if args[:3] == ["containerapp", "revision", "show"]:
            return {"properties": {"provisioningState": "Provisioned", "runningState": "Failed"}}
        return azure(args)

    with pytest.raises(RolloutError, match="failed to start"):
        stage(
            failing,
            FakeSlots(azure),
            name="app",
            group="rg",
            image=IMAGE,
            commit=COMMIT,
            audience="c",
            sleep=lambda _s: None,
        )
    assert azure.holder("a") is None


def test_names_and_the_live_revision():
    assert revision_name("cap-agent-eus2", "b", "ABCDEF0123") == "cap-agent-eus2--b-abcdef0"
    app = App("app", "rg", DOMAIN, latest="app--new", traffic=[{"latestRevision": True, "weight": 100}])
    assert app.live() == "app--new" and app.live_slot() is None and app.free_slot() == "a"


def test_the_image_must_be_a_digest(capsys):
    with pytest.raises(SystemExit):
        main(
            ["stage", "--app", "a", "--group", "g", "--image", "ghcr.io/o/r:latest", "--commit", "c", "--audience", "x"]
        )
    assert "digest" in capsys.readouterr().err


def test_a_revision_an_earlier_stage_left_behind_is_retired():
    # The placeholder is live; a stage of an earlier commit created a revision that never got healthy or a label.
    azure = FakeAzure([{"revisionName": "app--0000001", "weight": 100}], ["app--0000001", "app--a-dead000"])
    result = run(azure, FakeSlots(azure))
    assert result["revision"] == "app--a-1a2b3c4"
    assert azure.revisions["app--a-dead000"]["active"] is False
    assert azure.revisions["app--0000001"]["active"] is True  # live
    assert azure.revisions["app--a-1a2b3c4"]["active"] is True
