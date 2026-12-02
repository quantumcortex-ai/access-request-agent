"""The rollout against a fake Azure: which slot a stage takes, when it stops, and how traffic moves."""

import json
from typing import Any

import pytest

from access_agent.rollout import (
    App,
    RolloutError,
    canary,
    main,
    promote,
    revision_name,
    rollback,
    set_traffic,
    stage,
)

DOMAIN = "example.eastus2.azurecontainerapps.io"
IMAGE = "ghcr.io/owner/agent@sha256:" + "0" * 64
COMMIT = "1A2B3C4D5E6F"


class FakeAzure:
    """Just enough of `az containerapp` to follow the traffic, labels and revisions."""

    def __init__(
        self, traffic: list[dict[str, Any]], revisions: list[str], name: str = "app", external: bool = True
    ) -> None:
        self.name, self.external = name, external
        self.traffic = traffic
        self.revisions = {r: {"active": True, "image": "old"} for r in revisions}
        self.latest = revisions[-1]
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> Any:
        self.calls.append(args)
        opt = {args[i]: args[i + 1] for i in range(len(args) - 1) if args[i].startswith("--")}
        match args[:3]:
            case ["containerapp", "show", *_]:
                ingress = {
                    "fqdn": f"{self.name}.{DOMAIN}",
                    "external": self.external,
                    "traffic": [dict(t) for t in self.traffic],
                }
                return {
                    "id": f"/subscriptions/s/resourceGroups/rg/providers/Microsoft.App/containerApps/{self.name}",
                    "properties": {"latestRevisionName": self.latest, "configuration": {"ingress": ingress}},
                }
            case ["rest", "--method", "patch"]:
                assert opt["--url"].startswith("https://management.azure.com/subscriptions/s/")
                self.traffic = json.loads(opt["--body"])["properties"]["configuration"]["ingress"]["traffic"]
                assert sum(t["weight"] for t in self.traffic) == 100
            case ["account", "get-access-token", *_]:
                return "token"
            case ["containerapp", "revision", "list"]:
                return [{"name": r, "properties": {"active": v["active"]}} for r, v in self.revisions.items()]
            case ["containerapp", "update", *_]:
                name = f"{self.name}--{opt['--revision-suffix']}"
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
                if self.revisions[opt["--revision"]]["active"]:  # as Azure answers: RevisionAlreadyInRequestedState
                    raise RolloutError(f"Revision {opt['--revision']} is already active!")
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
        "peers": {},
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
    assert not any(c[:1] == ["rest"] for c in azure.calls)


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


# Canary, promote and roll back


def staged() -> FakeAzure:
    """The placeholder live, and a revision staged in slot a at 0%."""
    azure = FakeAzure([{"latestRevision": True, "weight": 100}], ["app--0000001"])
    run(azure, FakeSlots(azure))
    return azure


def test_a_canary_takes_its_share_and_the_live_revision_keeps_the_rest():
    azure = staged()
    result = canary(azure, name="app", group="rg", revision="app--a-1a2b3c4", percent=10)
    assert result == {"revision": "app--a-1a2b3c4", "percent": 10, "previous": "app--0000001"}
    assert azure.weight("app--a-1a2b3c4") == 10 and azure.weight("app--0000001") == 90
    assert azure.holder("a") == "app--a-1a2b3c4"  # the label stays on it


def test_promote_sends_everything_and_retires_the_slotless_placeholder():
    azure = staged()
    canary(azure, name="app", group="rg", revision="app--a-1a2b3c4")
    result = promote(azure, name="app", group="rg", revision="app--a-1a2b3c4")
    assert azure.weight("app--a-1a2b3c4") == 100 and azure.weight("app--0000001") == 0
    assert result["retired"] == ["app--0000001"]
    assert azure.revisions["app--0000001"]["active"] is False


def test_promote_keeps_the_old_slot_holder_up_for_its_approvals():
    traffic = [
        {"revisionName": "app--a-1111111", "label": "a", "weight": 90},
        {"revisionName": "app--b-2222222", "label": "b", "weight": 10},
    ]
    azure = FakeAzure(traffic, ["app--a-1111111", "app--b-2222222"])
    result = promote(azure, name="app", group="rg", revision="app--b-2222222")
    assert result["retired"] == [] and azure.revisions["app--a-1111111"]["active"] is True
    assert azure.holder("a") == "app--a-1111111" and azure.weight("app--a-1111111") == 0


def test_rollback_during_a_canary_gives_the_share_back_in_one_call():
    azure = staged()
    canary(azure, name="app", group="rg", revision="app--a-1a2b3c4")
    before = len(azure.calls)
    result = rollback(azure, name="app", group="rg", revision="app--a-1a2b3c4")
    assert result == {"revision": "app--a-1a2b3c4", "restored": "app--0000001"}
    assert azure.weight("app--0000001") == 100 and azure.weight("app--a-1a2b3c4") == 0
    assert [c[0] for c in azure.calls[before:]] == ["containerapp", "rest"]  # read, then one write
    assert azure.holder("a") == "app--a-1a2b3c4"  # its approval links keep working


def test_rollback_after_a_promotion_returns_to_the_other_slot():
    traffic = [
        {"revisionName": "app--a-1111111", "label": "a", "weight": 0},
        {"revisionName": "app--b-2222222", "label": "b", "weight": 100},
    ]
    azure = FakeAzure(traffic, ["app--a-1111111", "app--b-2222222"])
    azure.revisions["app--a-1111111"]["active"] = False
    rollback(azure, name="app", group="rg", revision="app--b-2222222")
    assert azure.weight("app--a-1111111") == 100 and azure.revisions["app--a-1111111"]["active"] is True


def test_rollback_after_a_promotion_uses_the_warm_revision_without_activating_it():
    """Promote keeps the other slot active at 0% (ADR 0009); Azure refuses to activate it again (2026-11-30)."""
    traffic = [
        {"revisionName": "app--a-1111111", "label": "a", "weight": 0},
        {"revisionName": "app--b-2222222", "label": "b", "weight": 100},
    ]
    azure = FakeAzure(traffic, ["app--a-1111111", "app--b-2222222"])  # both active, as promote leaves them
    before = len(azure.calls)
    result = rollback(azure, name="app", group="rg", revision="app--b-2222222")
    assert result == {"revision": "app--b-2222222", "restored": "app--a-1111111"}
    assert azure.weight("app--a-1111111") == 100 and azure.weight("app--b-2222222") == 0
    assert not any(c[:3] == ["containerapp", "revision", "activate"] for c in azure.calls[before:])
    assert azure.holder("b") == "app--b-2222222"  # its approval links keep working


def test_a_traffic_write_waits_while_azure_is_still_provisioning_the_last_change():
    traffic = [
        {"revisionName": "app--a-1111111", "label": "a", "weight": 100},
        {"revisionName": "app--b-2222222", "label": "b", "weight": 0},
    ]
    azure = FakeAzure(traffic, ["app--a-1111111", "app--b-2222222"])
    busy = {"left": 2}

    def provisioning(args: list[str]) -> Any:
        if args[:3] == ["rest", "--method", "patch"] and busy["left"]:
            busy["left"] -= 1
            raise RolloutError(
                'az rest --method failed: Conflict({"error":{"code":"ContainerAppOperationInProgress"}})'
            )
        return azure(args)

    naps: list[float] = []
    app = App(
        name="app",
        group="rg",
        domain=DOMAIN,
        latest="app--b-2222222",
        traffic=traffic,
        id="/subscriptions/s/resourceGroups/rg/providers/Microsoft.App/containerApps/app",
    )
    set_traffic(provisioning, app, {"app--b-2222222": 100}, sleep=naps.append)
    assert naps == [5, 5] and azure.weight("app--b-2222222") == 100
    with pytest.raises(RolloutError, match="Conflict"):
        busy["left"] = 99
        set_traffic(provisioning, app, {"app--a-1111111": 100}, sleep=naps.append, tries=3)


def test_traffic_only_goes_to_a_revision_in_a_slot():
    azure = FakeAzure([{"latestRevision": True, "weight": 100}], ["app--x", "app--0000001"])
    with pytest.raises(RolloutError, match="holds no slot"):
        canary(azure, name="app", group="rg", revision="app--x")
    with pytest.raises(RolloutError, match="Nothing to roll back to"):
        rollback(azure, name="app", group="rg", revision="app--0000001")


def test_promote_retires_the_placeholder_even_when_the_read_back_is_stale():
    azure = staged()
    canary(azure, name="app", group="rg", revision="app--a-1a2b3c4")
    real = azure.__call__
    stale = {"traffic": None}

    def lagging(args: list[str]) -> Any:
        # Azure answered the first read after a write with the traffic from before it.
        if args[:1] == ["rest"]:
            stale["traffic"] = [dict(t) for t in azure.traffic]
            return real(args)
        if args[:2] == ["containerapp", "show"] and stale["traffic"] is not None:
            current, azure.traffic = azure.traffic, stale["traffic"]
            try:
                return real(args)
            finally:
                azure.traffic, stale["traffic"] = current, None
        return real(args)

    result = promote(lagging, name="app", group="rg", revision="app--a-1a2b3c4")
    assert result["retired"] == ["app--0000001"]


# Three apps in a slot (ADR 0013)

PEERS = ("tools", "approve")


class FakeEnvironment:
    """Several apps in one environment: each `az` call goes to the app it names."""

    def __init__(self, apps: dict[str, FakeAzure]) -> None:
        self.apps = apps
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> Any:
        self.calls.append(args)
        if args[:2] == ["account", "get-access-token"]:
            return "token"
        if args[:1] == ["rest"]:
            url = args[args.index("--url") + 1]
            return self.apps[url.split("/containerApps/", 1)[1].split("?", 1)[0]](args)
        return self.apps[args[args.index("-n") + 1]](args)


class FakeSlotAddresses:
    """Slot addresses for all three apps. The tool server is internal: a runner reaches it only through the agent,
    whose /api/pending names the tool server revision in its slot, as the paired agent does."""

    def __init__(self, env: FakeEnvironment, held: dict[str, int] | None = None, paired: bool = True) -> None:
        self.env, self.held, self.paired = env, held or {}, paired
        self.urls: list[str] = []

    def __call__(self, url: str, token: str | None) -> tuple[int, Any]:
        self.urls.append(url)
        host = url.removeprefix("https://").split("/", 1)[0]
        app, slot = host.split("---", 1)[0], host.split("---", 1)[1][0]
        assert self.env.apps[app].external, f"the runner can't reach {app}: its ingress is internal"
        revision = self.env.apps[app].holder(slot)
        if url.endswith("/healthz"):
            return 200, {"ok": True, "revision": revision}
        report: dict[str, Any] = {"pending": self.held.get(revision, 0)}
        if self.paired:
            report["tool_server"] = {"revision": self.env.apps["tools"].holder(slot), "pending": 0}
        return 200, report


def three_apps(live_slot: str | None = None) -> FakeEnvironment:
    """The agent and its two peers. With `live_slot`, a release in each slot and the agent's traffic on that one;
    without, the placeholders Terraform made, on `latestRevision`."""
    apps = {}
    for name in ("app", *PEERS):
        external = name != "tools"
        if live_slot is None:
            apps[name] = FakeAzure([{"latestRevision": True, "weight": 100}], [f"{name}--0000001"], name, external)
            continue
        traffic = [
            {"revisionName": f"{name}--a-1111111", "label": "a", "weight": 100 if live_slot == "a" else 0},
            {"revisionName": f"{name}--b-2222222", "label": "b", "weight": 100 if live_slot == "b" else 0},
        ]
        if name != "app":  # a peer's own address follows its newest revision
            traffic = [{**t, "weight": 0} for t in traffic] + [{"latestRevision": True, "weight": 100}]
        apps[name] = FakeAzure(traffic, [f"{name}--a-1111111", f"{name}--b-2222222"], name, external)
    return FakeEnvironment(apps)


def stage_three(env: FakeEnvironment, slots: FakeSlotAddresses) -> dict[str, Any]:
    return stage(
        env,
        slots,
        name="app",
        group="rg",
        image=IMAGE,
        commit=COMMIT,
        audience="client",
        peers=PEERS,
        sleep=lambda _s: None,
    )


def test_the_first_split_deploy_stages_all_three_in_slot_a_at_no_traffic():
    env = three_apps()
    slots = FakeSlotAddresses(env)
    result = stage_three(env, slots)
    assert result["slot"] == "a" and result["revision"] == "app--a-1a2b3c4"
    assert result["peers"] == {"tools": "tools--a-1a2b3c4", "approve": "approve--a-1a2b3c4"}
    for name, app in env.apps.items():
        assert app.holder("a") == f"{name}--a-1a2b3c4"
        assert app.revisions[f"{name}--a-1a2b3c4"]["image"] == IMAGE
    # The agent's traffic stays on its live revision; the peers' placeholders hold nothing and are retired.
    assert env.apps["app"].weight("app--0000001") == 100 and env.apps["app"].weight("app--a-1a2b3c4") == 0
    assert not env.apps["tools"].revisions["tools--0000001"]["active"]
    assert not env.apps["approve"].revisions["approve--0000001"]["active"]
    # The peers went up before the agent, and the internal tool server was only checked through the agent.
    order = [c[c.index("-n") + 1] for c in env.calls if c[:2] == ["containerapp", "update"]]
    assert order == ["tools", "approve", "app"]
    assert f"https://app---a.{DOMAIN}/api/pending" in slots.urls


def test_a_slot_whose_agent_or_tool_server_holds_approvals_stops_before_any_app_changes():
    env = three_apps(live_slot="a")
    slots = FakeSlotAddresses(env, held={"app--b-2222222": 1})
    with pytest.raises(RolloutError, match="still holds 1 approval"):
        stage_three(env, slots)
    assert not any(c[:2] == ["containerapp", "update"] for c in env.calls)


def test_an_agent_that_isnt_paired_with_the_staged_tool_server_stops_before_traffic():
    env = three_apps(live_slot="a")
    with pytest.raises(RolloutError, match="isn't paired"):
        stage_three(env, FakeSlotAddresses(env, paired=False))
    assert env.apps["app"].weight("app--a-1111111") == 100
    assert env.apps["app"].weight("app--b-1a2b3c4") == 0


def test_a_staged_slot_keeps_the_live_slots_peers_up():
    env = three_apps(live_slot="a")
    stage_three(env, FakeSlotAddresses(env))
    for name, app in env.apps.items():
        assert app.revisions[f"{name}--a-1111111"]["active"], name  # the live release, untouched
        assert not app.revisions[f"{name}--b-2222222"]["active"], name  # the slot's old release, retired
        assert app.holder("b") == f"{name}--b-1a2b3c4"


def deploy(env: FakeEnvironment, gate_passes: bool) -> str:
    """What deploy.yml does after the build, through the CLI: stage, canary, the gate, then promote or roll back."""
    import access_agent.rollout as rollout

    slots = FakeSlotAddresses(env)
    common = ["--app", "app", "--group", "rg"]
    peers = [arg for peer in PEERS for arg in ("--peer", peer)]
    real_az, real_http = rollout.az_cli, rollout.http_get
    rollout.az_cli, rollout.http_get = env, slots
    real_sleep = rollout.time.sleep
    rollout.time.sleep = lambda _s: None
    try:
        args = ["stage", *common, "--image", IMAGE, "--commit", COMMIT, "--audience", "client", *peers]
        assert main(args) == 0
        rev = "app--b-1a2b3c4"
        assert main(["canary", *common, "--revision", rev, "--percent", "10"]) == 0
        assert env.apps["app"].weight(rev) == 10
        step = "promote" if gate_passes else "rollback"
        assert main([step, *common, "--revision", rev, *peers]) == 0
    finally:
        rollout.az_cli, rollout.http_get, rollout.time.sleep = real_az, real_http, real_sleep
    return rev


def test_a_planted_failing_gate_rolls_all_three_back():
    env = three_apps(live_slot="a")
    rev = deploy(env, gate_passes=False)
    agent = env.apps["app"]
    # The agent's traffic is back on slot a, in one write, and slot a's peers, which it reaches, are still up.
    assert agent.weight("app--a-1111111") == 100 and agent.weight(rev) == 0
    for name, app in env.apps.items():
        assert app.revisions[f"{name}--a-1111111"]["active"], name
        assert app.holder("a") == f"{name}--a-1111111"
        assert app.holder("b") == f"{name}--b-1a2b3c4"  # the failed release keeps its slot, at no traffic
    traffic_writes = [c for c in env.calls if c[:1] == ["rest"]]
    assert {c[c.index("--url") + 1].split("/containerApps/")[1].split("?")[0] for c in traffic_writes} == {"app"}


def test_a_passing_gate_promotes_all_three_with_one_traffic_write():
    env = three_apps(live_slot="a")
    rev = deploy(env, gate_passes=True)
    assert env.apps["app"].weight(rev) == 100
    promotes = [c for c in env.calls if c[:1] == ["rest"]]
    assert len(promotes) == 2  # the canary's share, then everything: both on the agent
    for name, app in env.apps.items():
        # Slot a stays up for a warm rollback; slot b serves.
        assert app.revisions[f"{name}--a-1111111"]["active"] and app.revisions[f"{name}--b-1a2b3c4"]["active"]


def test_a_rollback_after_a_promotion_turns_the_restored_slots_peers_back_on():
    env = three_apps(live_slot="b")
    env.apps["tools"].revisions["tools--a-1111111"]["active"] = False
    rollback(env, name="app", group="rg", revision="app--b-2222222", peers=PEERS)
    assert env.apps["app"].weight("app--a-1111111") == 100
    assert env.apps["tools"].revisions["tools--a-1111111"]["active"]


def test_the_workflow_passes_the_peers_to_stage_promote_and_rollback():
    from pathlib import Path

    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/deploy.yml").read_text()
    assert "TOOL_SERVER_APP" in workflow and "APPROVAL_APP" in workflow
    lines = [line.strip() for line in workflow.splitlines()]
    stage_call = lines[lines.index(next(x for x in lines if "rollout.py stage" in x)) + 1]
    assert stage_call.endswith('"${peers[@]}" > stage.json')
    moves = [x for x in lines if x.startswith(("rollout promote", "rollout rollback", "rollout canary"))]
    assert sorted(moves) == [
        "rollout canary --percent 10",  # one write on the agent, no peers
        'rollout promote "${peers[@]}"',
        'rollout rollback "${peers[@]}"',
        'rollout rollback "${peers[@]}"',
    ]
