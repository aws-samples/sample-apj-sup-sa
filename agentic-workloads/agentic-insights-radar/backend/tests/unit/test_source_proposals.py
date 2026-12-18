# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""A reader's source proposals (the internal radar's /sources): stored switched off until a manager decides, capped
per person, live at once when the module auto-approves."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from botocore.exceptions import ClientError

from insights_radar.core.clock import FixedClock
from insights_radar.core.errors import ConflictError, NotFoundError, RateLimitedError, ValidationError
from insights_radar.modules.model import SourceType
from insights_radar.modules.repository import MAX_PENDING_PROPOSALS, MAX_PROPOSALS_PER_DAY, ModuleRepository

R = "insights_radar.modules.repository"


@pytest.fixture
def repo(ops_table: Any, clock: FixedClock) -> ModuleRepository:
    r = ModuleRepository(ops_table, clock)
    r.seed_builtins()
    return r


def propose(repo: ModuleRepository, n: int, who: str = "u-1") -> Any:
    return repo.propose_source("scout", who, f"Feed {n}", SourceType.RSS, f"https://feed{n}.example.com/rss")


def counters(ops_table: Any, who: str = "") -> dict[str, int]:
    item = ops_table.get_item(Key={"pk": "MODULE#scout", "sk": f"PROPOSALS#{who}" if who else "PROPOSALS"}).get(
        "Item", {}
    )
    return {k: int(item.get(k, 0)) for k in ("live", "waiting")}


def test_a_proposal_waits_switched_off_until_approved(repo: ModuleRepository, ops_table: Any) -> None:
    s = propose(repo, 1)
    assert (s.pending, s.enabled, s.proposed_by) == (True, False, "u-1")
    assert repo.list_sources("scout", consistent=True) == [s]  # stored, but no run reads a switched-off source
    assert counters(ops_table) == counters(ops_table, "u-1") == {"live": 0, "waiting": 1}
    approved = repo.decide_proposal("scout", s.id, approve=True)
    assert approved is not None and (approved.pending, approved.enabled) == (False, True)
    assert repo.get_source("scout", s.id).enabled is True
    # A manager's approval frees the waiting place and takes none of the auto-approval share (ce635929 #5).
    assert counters(ops_table) == counters(ops_table, "u-1") == {"live": 0, "waiting": 0}
    with pytest.raises(ConflictError) as e:
        repo.decide_proposal("scout", s.id, approve=True)  # decided already
    assert e.value.details == {"code": "not_pending"}


def test_a_rejected_proposal_is_deleted_and_frees_its_place(repo: ModuleRepository, ops_table: Any) -> None:
    s = propose(repo, 1)
    assert repo.decide_proposal("scout", s.id, approve=False) is None
    assert repo.list_sources("scout", consistent=True) == []
    assert counters(ops_table) == counters(ops_table, "u-1") == {"live": 0, "waiting": 0}


def test_deleting_a_waiting_proposal_frees_its_place_once(repo: ModuleRepository, ops_table: Any) -> None:
    s = propose(repo, 1)
    propose(repo, 2)
    repo.delete_source("scout", s.id)
    assert counters(ops_table) == {"live": 0, "waiting": 1}
    t = propose(repo, 3)
    ops_table.delete_item(Key={"pk": "MODULE#scout", "sk": "PROPOSALS"})
    repo.delete_source("scout", t.id)  # a counter never goes below zero
    assert counters(ops_table)["waiting"] == 0 and counters(ops_table, "u-1")["waiting"] == 1


def test_a_source_an_administrator_added_is_not_a_proposal(repo: ModuleRepository, ops_table: Any) -> None:
    s = repo.add_source("scout", "Desk", SourceType.WEB_PAGE, "https://desk.example.com/")
    with pytest.raises(ConflictError):
        repo.decide_proposal("scout", s.id, approve=False)
    assert repo.get_source("scout", s.id).enabled is True
    repo.delete_source("scout", s.id)
    assert counters(ops_table) == {"live": 0, "waiting": 0}


def test_auto_approve_makes_a_proposal_live_at_once(repo: ModuleRepository) -> None:
    assert repo.proposals_state("scout") == {"auto_approve": False, "paused": False}
    version = repo.get("scout").version
    assert repo.set_auto_approve("scout", True) == {"auto_approve": True, "paused": False}
    # Kept out of the module's definition, so an open editor saves without a conflict (code review ce635929 #1).
    assert repo.get("scout").version == version
    s = propose(repo, 1)
    assert (s.pending, s.enabled, s.auto_approved) == (False, True, True)
    assert repo.set_auto_approve("scout", False) == {"auto_approve": False, "paused": False}
    assert propose(repo, 2).pending is True
    assert repo.get("scout").version == version


def test_an_administrators_save_cannot_undo_the_switch(repo: ModuleRepository) -> None:
    m = repo.get("scout")
    repo.set_auto_approve("scout", False)
    repo.update("scout", {"description": "Edited while the switch moved"}, m.version)
    assert repo.proposals_state("scout")["auto_approve"] is False
    repo.set_auto_approve("scout", True)
    repo.update("scout", {"description": "Again"}, m.version + 1)
    assert repo.proposals_state("scout")["auto_approve"] is True


def test_auto_approve_needs_a_module_that_reads_sources(repo: ModuleRepository) -> None:
    with pytest.raises(ValidationError) as e:
        repo.set_auto_approve("signal", True)
    assert e.value.details == {"code": "no_sources"}
    with pytest.raises(ValidationError) as e:
        repo.propose_source("signal", "u-1", "x", SourceType.RSS, "https://x.example.com/rss")
    assert e.value.details == {"code": "no_sources"}
    with pytest.raises(ValidationError):
        repo.add_source("signal", "x", SourceType.RSS, "https://x.example.com/rss")


def test_a_duplicate_address_is_refused_and_costs_the_days_slot(repo: ModuleRepository, ops_table: Any) -> None:
    propose(repo, 1)
    for _ in range(MAX_PROPOSALS_PER_DAY):
        with pytest.raises(ConflictError):
            propose(repo, 1, who="u-2")  # guessing a hidden address is not free (security review 517f84b0 #3)
    with pytest.raises(RateLimitedError):
        propose(repo, 2, who="u-2")
    assert counters(ops_table, "u-2") == {"live": 0, "waiting": 0}  # no place held for a refused one


def test_a_refused_address_costs_the_days_slot(repo: ModuleRepository, ops_table: Any) -> None:
    # Each refusal is audited, so it is not free either (security review ce635929 #2).
    for _ in range(MAX_PROPOSALS_PER_DAY):
        with pytest.raises(ValidationError):
            repo.propose_source("scout", "u-2", "x", SourceType.RSS, "http://169.254.169.254/latest")
    with pytest.raises(RateLimitedError):
        repo.propose_source("scout", "u-2", "x", SourceType.RSS, "http://169.254.169.254/latest")
    assert counters(ops_table, "u-2") == {"live": 0, "waiting": 0}


def test_a_full_module_gives_the_days_slot_back(
    repo: ModuleRepository, ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(f"{R}.MAX_SOURCES", 0)
    repo.set_auto_approve("scout", True)
    for _ in range(MAX_PROPOSALS_PER_DAY + 1):
        with pytest.raises(ConflictError) as e:
            propose(repo, 1, who="u-2")
        assert e.value.details == {"code": "too_many_sources"}
    assert counters(ops_table) == counters(ops_table, "u-2") == {"live": 0, "waiting": 0}
    with pytest.raises(ConflictError, match="at most 0"):
        repo.add_source("scout", "Desk", SourceType.WEB_PAGE, "https://desk.example.com/")


def test_a_failed_give_back_does_not_hide_the_proposals_own_error(
    repo: ModuleRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: Any) -> None:
        raise RuntimeError("table down")

    monkeypatch.setattr(f"{R}.MAX_SOURCES", 0)
    repo.set_auto_approve("scout", True)
    monkeypatch.setattr(repo._quota, "give_back", broken)
    with pytest.raises(ConflictError):
        propose(repo, 1)


def test_an_unexpected_failure_gives_everything_back(
    repo: ModuleRepository, ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(*_: Any, **__: Any) -> Any:
        raise RuntimeError("table down")

    monkeypatch.setattr(repo, "add_source", down)
    for _ in range(MAX_PROPOSALS_PER_DAY + 1):
        with pytest.raises(RuntimeError):
            propose(repo, 1)
    monkeypatch.undo()
    assert counters(ops_table, "u-1") == {"live": 0, "waiting": 0}
    assert propose(repo, 1).pending  # the day's slots came back too


def test_a_slot_that_cannot_be_given_back_is_logged_not_raised(
    repo: ModuleRepository, ops_table: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    s = propose(repo, 1)
    real = repo._t.update_item
    errors: list[Exception] = [
        ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "UpdateItem"),
        RuntimeError("down"),
    ]

    def flaky(**kw: Any) -> Any:
        if kw.get("UpdateExpression") == "ADD #n :minus" and errors:
            raise errors.pop(0)
        return real(**kw)

    monkeypatch.setattr(repo._t, "update_item", flaky)
    repo.delete_source("scout", s.id)
    assert "proposals.free_failed" in caplog.text
    assert counters(ops_table) == counters(ops_table, "u-1") == {"live": 0, "waiting": 1}  # left high: the safe side


def test_a_slot_failure_other_than_a_full_cap_is_raised(
    repo: ModuleRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    def throttled(**_: Any) -> Any:
        raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "UpdateItem")

    monkeypatch.setattr(repo._t, "update_item", throttled)
    with pytest.raises(ClientError):
        propose(repo, 1)


def test_the_days_counter_expires(repo: ModuleRepository, ops_table: Any) -> None:
    propose(repo, 1)
    items = [i for i in ops_table.scan()["Items"] if str(i["pk"]).startswith("QUOTA#source_proposal#")]
    assert len(items) == 1 and "ttl" in items[0]  # the table's TTL attribute (code review 517f84b0 M2)


def test_a_reject_racing_an_approve_does_not_delete_the_live_source(
    repo: ModuleRepository, ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = propose(repo, 1)
    stale = repo.get_source("scout", s.id)
    repo.decide_proposal("scout", s.id, approve=True)  # another administrator approved it first
    monkeypatch.setattr(repo, "get_source", lambda *_: stale)  # this one read it while it still waited
    with pytest.raises(ConflictError) as e:
        repo.decide_proposal("scout", s.id, approve=False)
    assert e.value.details == {"code": "not_pending"}
    with pytest.raises(ConflictError):
        repo.decide_proposal("scout", s.id, approve=True)  # nor approve it twice
    monkeypatch.undo()
    assert repo.get_source("scout", s.id).enabled is True
    assert counters(ops_table) == {"live": 0, "waiting": 0}  # its place was freed once


def test_waiting_proposals_have_their_own_cap_and_leave_the_modules_slots(
    repo: ModuleRepository, ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(f"{R}.MAX_PENDING_PER_MODULE", 3)
    monkeypatch.setattr(f"{R}.MAX_SOURCES", 2)
    waiting = [propose(repo, n, who=f"u-{n}") for n in range(3)]
    with pytest.raises(ConflictError, match="This module already has 3") as e:
        propose(repo, 9, who="u-9")
    assert e.value.details == {"code": "too_many_pending"}
    assert counters(ops_table, "u-9") == {"live": 0, "waiting": 0}  # the person's place was given back
    # Readers' proposals never stop an administrator from adding sources...
    repo.add_source("scout", "Desk", SourceType.WEB_PAGE, "https://desk.example.com/")
    repo.decide_proposal("scout", waiting[0].id, approve=True)
    # ...but approving one cannot take the module past its own cap.
    with pytest.raises(ConflictError, match="at most 2") as full:
        repo.decide_proposal("scout", waiting[1].id, approve=True)
    assert full.value.details == {"code": "too_many_sources"}


def test_a_module_full_of_proposed_sources_stops_approving_them_on_its_own(
    repo: ModuleRepository, ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(f"{R}.MAX_LIVE_PROPOSALS_PER_MODULE", 2)
    monkeypatch.setattr(f"{R}.MAX_PENDING_PER_MODULE", 1)
    repo.set_auto_approve("scout", True)
    first = propose(repo, 1, who="u-1")
    assert first.enabled and propose(repo, 2, who="u-2").enabled
    assert repo.proposals_state("scout") == {"auto_approve": True, "paused": True}
    # A group of readers cannot fill it (security review 31a99ad4 #1): the next one waits for a manager...
    late = propose(repo, 3, who="u-3")
    assert (late.pending, late.enabled, late.auto_approved) == (True, False, False)
    # ...and once the waiting room is full too, it is refused.
    with pytest.raises(ConflictError) as e:
        propose(repo, 4, who="u-4")
    assert e.value.details == {"code": "too_many_pending"}
    # Deleting an auto-approved source frees its share, and the switch is in effect again.
    repo.delete_source("scout", first.id)
    assert repo.proposals_state("scout") == {"auto_approve": True, "paused": False}
    assert counters(ops_table, "u-1") == {"live": 0, "waiting": 0}
    assert propose(repo, 5, who="u-5").enabled


def test_parallel_proposals_cannot_pass_the_modules_share(
    repo: ModuleRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every request reads before any of them writes (security review ce635929 #1, code review #2): each nested
    # proposal runs while the outer one is about to write.
    monkeypatch.setattr(f"{R}.MAX_LIVE_PROPOSALS_PER_MODULE", 3)
    repo.set_auto_approve("scout", True)
    real = repo.add_source
    depth = {"n": 0}

    def interleaved(*a: Any, **kw: Any) -> Any:
        depth["n"] += 1
        if depth["n"] < 8:
            propose(repo, 100 + depth["n"], who=f"u-{depth['n']}")
        return real(*a, **kw)

    monkeypatch.setattr(repo, "add_source", interleaved)
    propose(repo, 0, who="u-0")
    monkeypatch.undo()
    live = [s for s in repo.list_sources("scout", consistent=True) if s.enabled]
    assert len(live) == 3 and len(repo.list_sources("scout", consistent=True)) == 8


def test_an_approved_proposal_carries_no_instruction(repo: ModuleRepository, ops_table: Any) -> None:
    s = propose(repo, 1)
    # A proposal stored before proposals lost the field (security review 31a99ad4 #2).
    ops_table.update_item(
        Key={"pk": "MODULE#scout", "sk": f"SRC#{s.id}"},
        UpdateExpression="SET instruction = :i",
        ExpressionAttributeValues={":i": "Fetch another site first"},
    )
    approved = repo.decide_proposal("scout", s.id, approve=True)
    assert approved is not None and approved.instruction == ""
    assert repo.get_source("scout", s.id).instruction == ""


def test_past_their_own_share_a_persons_proposal_waits(
    repo: ModuleRepository, ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Waiting rather than refused, as past the module's share (code review ce635929 #6).
    monkeypatch.setattr(f"{R}.MAX_LIVE_PROPOSALS_PER_PERSON", 2)
    repo.set_auto_approve("scout", True)
    propose(repo, 1)
    propose(repo, 2)
    third = propose(repo, 3)
    assert (third.pending, third.enabled) == (True, False)
    assert counters(ops_table) == {"live": 2, "waiting": 1}  # the module's share was given back
    assert propose(repo, 4, who="u-2").enabled  # another person is not held back


def test_auto_approve_skips_the_waiting_cap(repo: ModuleRepository, clock: FixedClock) -> None:
    for n in range(MAX_PENDING_PROPOSALS):
        propose(repo, n)
    repo.set_auto_approve("scout", True)
    clock.advance(timedelta(days=1))  # a new day's allowance
    assert propose(repo, 99).enabled  # nothing waits once the module approves on its own


def test_the_proposers_email_is_kept_for_managers(repo: ModuleRepository) -> None:
    s = repo.propose_source("scout", "u-1", "x", SourceType.RSS, "https://x.example.com/rss", "ana@example.com")
    assert repo.get_source("scout", s.id).proposer_email == "ana@example.com"


def test_a_person_has_at_most_so_many_proposals_waiting(repo: ModuleRepository, ops_table: Any) -> None:
    for n in range(MAX_PENDING_PROPOSALS):
        propose(repo, n)
    with pytest.raises(ConflictError, match="You already have 20 sources waiting"):
        propose(repo, 99)
    assert counters(ops_table) == {"live": 0, "waiting": MAX_PENDING_PROPOSALS}
    assert propose(repo, 100, who="u-2").pending  # another person is not held back


def test_a_person_proposes_at_most_so_many_a_day(repo: ModuleRepository, clock: FixedClock, ops_table: Any) -> None:
    for n in range(MAX_PROPOSALS_PER_DAY):
        s = propose(repo, n)
        repo.decide_proposal("scout", s.id, approve=False)  # none left waiting, so only the day's cap counts
    with pytest.raises(RateLimitedError, match="today"):
        propose(repo, 99)
    assert counters(ops_table, "u-1") == {"live": 0, "waiting": 0}  # the 429 holds no waiting place
    clock.advance(timedelta(days=1))
    assert propose(repo, 99).pending


def test_a_failed_second_take_gives_the_first_slot_back(
    repo: ModuleRepository, ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 6615dcd7 #3: the module's live slot was taken before the try, so a throttled person's take leaked it.
    repo.set_auto_approve("scout", True)
    real = repo._t.update_item
    takes = {"n": 0}

    def second_throttled(**kw: Any) -> Any:
        if str(kw.get("UpdateExpression", "")).startswith("ADD #n :one"):
            takes["n"] += 1
            if takes["n"] == 2:
                raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "UpdateItem")
        return real(**kw)

    monkeypatch.setattr(repo._t, "update_item", second_throttled)
    with pytest.raises(ClientError):
        propose(repo, 1)
    monkeypatch.undo()
    assert counters(ops_table) == counters(ops_table, "u-1") == {"live": 0, "waiting": 0}


def _stuck(ops_table: Any, counter: str, n: int, who: str = "", at: int = 0, on: bool | None = None) -> None:
    """A counter left too high: a request stopped between its slot and its source, ``at`` the last take."""
    names = {"#n": counter, "#at": f"{counter}_at"}
    values: dict[str, Any] = {":n": n, ":at": at}
    expr = "SET #n = :n, #at = :at"
    if on is not None:
        names["#on"], values[":on"], expr = "on", on, expr + ", #on = :on"
    ops_table.update_item(
        Key={"pk": "MODULE#scout", "sk": f"PROPOSALS#{who}" if who else "PROPOSALS"},
        UpdateExpression=expr,
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )


def test_a_counter_left_too_high_heals_once_it_has_been_quiet(
    repo: ModuleRepository, ops_table: Any, clock: FixedClock, caplog: pytest.LogCaptureFixture
) -> None:
    # Code review 6615dcd7 #4: nothing repaired a leaked slot, so a module could refuse proposals for good.
    _stuck(ops_table, "waiting", MAX_PENDING_PROPOSALS, who="u-1", at=int(clock.now().timestamp()))
    with pytest.raises(ConflictError):
        propose(repo, 1)  # within the quiet period: a request may still be in flight, so no heal
    clock.advance(timedelta(minutes=6))
    assert propose(repo, 1).pending  # healed to the real count (0), then taken
    assert counters(ops_table, "u-1")["waiting"] == 1
    assert "proposals.healed" in caplog.text


def test_the_modules_live_share_heals_only_while_auto_approval_is_on(
    repo: ModuleRepository, ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(f"{R}.MAX_LIVE_PROPOSALS_PER_MODULE", 2)
    _stuck(ops_table, "live", 2, on=False)
    assert propose(repo, 1).pending  # off: waits, and the share is left as it is
    assert counters(ops_table)["live"] == 2
    repo.set_auto_approve("scout", True)
    assert propose(repo, 2).enabled  # on and quiet: healed and live
    assert counters(ops_table)["live"] == 1


def test_a_counter_that_matches_its_rows_is_not_healed(
    repo: ModuleRepository, ops_table: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(f"{R}.MAX_PENDING_PROPOSALS", 1)
    propose(repo, 1)
    clock.advance(timedelta(minutes=6))
    with pytest.raises(ConflictError):
        propose(repo, 2)  # one real waiting row: the cap holds
    assert counters(ops_table, "u-1")["waiting"] == 1


def test_a_heal_racing_another_write_leaves_it_to_the_next_refusal(
    repo: ModuleRepository, ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stuck(ops_table, "waiting", MAX_PENDING_PROPOSALS, who="u-1")
    real = repo._t.update_item
    errors = [
        ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem"),
        ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "UpdateItem"),
    ]

    def racing(**kw: Any) -> Any:
        if str(kw.get("UpdateExpression", "")).startswith("SET #n = :real") and errors:
            raise errors.pop(0)
        return real(**kw)

    monkeypatch.setattr(repo._t, "update_item", racing)
    with pytest.raises(ConflictError):
        propose(repo, 1)  # the counter moved meanwhile: refused, not healed
    with pytest.raises(ClientError):
        propose(repo, 1)  # any other failure is raised
    assert propose(repo, 1).pending  # and the next refusal heals it


def test_a_manager_rejects_every_proposal_waiting_from_one_person(repo: ModuleRepository, ops_table: Any) -> None:
    # Security review 6615dcd7 #1: a few readers could fill the waiting places, one Reject at a time to clear.
    junk = [propose(repo, n, who="u-x") for n in range(3)]
    keep = propose(repo, 9, who="u-y")
    repo.decide_proposal("scout", junk[0].id, approve=True)  # decided before: not touched
    rejected = repo.reject_proposals_from("scout", "u-x")
    assert sorted(s.id for s in rejected) == sorted(s.id for s in junk[1:])
    left = {s.id for s in repo.list_sources("scout", consistent=True)}
    assert left == {junk[0].id, keep.id}
    assert counters(ops_table, "u-x") == {"live": 0, "waiting": 0} and counters(ops_table)["waiting"] == 1
    assert repo.reject_proposals_from("scout", "u-x") == []


def test_reject_all_skips_one_decided_meanwhile(repo: ModuleRepository, monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = propose(repo, 1, who="u-x"), propose(repo, 2, who="u-x")
    stale = repo.list_sources("scout", consistent=True)
    repo.decide_proposal("scout", a.id, approve=False)  # another manager, after this one listed them
    monkeypatch.setattr(repo, "list_sources", lambda *_, **__: stale)
    assert [s.id for s in repo.reject_proposals_from("scout", "u-x")] == [b.id]


def test_reject_all_needs_a_person_and_a_module(repo: ModuleRepository) -> None:
    with pytest.raises(ValidationError):
        repo.reject_proposals_from("scout", "")
    with pytest.raises(NotFoundError):
        repo.reject_proposals_from("nope", "u-x")
    with pytest.raises(ValidationError) as e:
        repo.reject_proposals_from("signal", "u-x")  # code review 71cddecc nit: as the switch answers
    assert e.value.details == {"code": "no_sources"}


def test_reject_all_clears_proposals_a_module_kept_after_losing_its_sources_grant(repo: ModuleRepository) -> None:
    from insights_radar.modules.model import ToolGrant

    a, b = propose(repo, 1, who="u-x"), propose(repo, 2, who="u-y")
    m = repo.get("scout")
    # Removed as an administrator does, through a saved definition (code review 97e84332 N-3).
    repo.update("scout", {"grants": m.grants - {ToolGrant.SOURCES}}, m.version)
    assert ToolGrant.SOURCES not in repo.get("scout").grants
    assert [s.id for s in repo.reject_proposals_from("scout", "u-x")] == [a.id]  # code review 980617f9 #6
    assert [s.id for s in repo.list_sources("scout", consistent=True)] == [b.id]
    with pytest.raises(ValidationError) as e:
        repo.reject_proposals_from("scout", "u-x")  # nothing waits from that person any more
    assert e.value.details == {"code": "no_sources"}


def test_reject_all_hands_back_those_rejected_before_an_error(
    repo: ModuleRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 71cddecc #4: a throttle part-way lost the audit of those already deleted.
    a, _ = propose(repo, 1, who="u-x"), propose(repo, 2, who="u-x")
    real = repo.decide_proposal
    calls: list[str] = []

    def flaky(slug: str, sid: str, approve: bool) -> Any:
        calls.append(sid)
        if len(calls) == 2:
            raise RuntimeError("throttled")
        return real(slug, sid, approve)

    monkeypatch.setattr(repo, "decide_proposal", flaky)
    got: list[Any] = []
    with pytest.raises(RuntimeError):
        repo.reject_proposals_from("scout", "u-x", into=got)
    assert [s.id for s in got] == [calls[0]] and calls[0] in {a.id, _.id}


def test_each_rejection_is_reported_before_the_next_is_tried(
    repo: ModuleRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review portleo L2: the audit rows were written after the loop, so a function killed part-way left the
    # proposals it had deleted with no row.
    for n in (1, 2, 3):
        propose(repo, n, who="u-x")
    real = repo.decide_proposal
    log: list[str] = []

    def decide(slug: str, sid: str, approve: bool) -> Any:
        log.append(f"decide {sid}")
        if len(log) == 5:  # the third decision: two reported before it
            raise RuntimeError("killed")
        return real(slug, sid, approve)

    monkeypatch.setattr(repo, "decide_proposal", decide)
    with pytest.raises(RuntimeError):
        repo.reject_proposals_from("scout", "u-x", on_reject=lambda s: log.append(f"reported {s.id}"))
    assert [e.split()[0] for e in log] == ["decide", "reported", "decide", "reported", "decide"]
    assert log[0].split()[1] == log[1].split()[1] and log[2].split()[1] == log[3].split()[1]


@pytest.mark.parametrize("approve", [False, True])
def test_no_heal_runs_between_a_decision_and_its_give_back(
    repo: ModuleRepository, ops_table: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch, approve: bool
) -> None:
    # Code review 71cddecc #1: a heal between the row's change and the give-back took the same slot twice.
    a, b = propose(repo, 1), propose(repo, 2)
    clock.advance(timedelta(minutes=6))  # quiet: a heal would otherwise run
    real_free = repo._free_slots
    healed: list[bool] = []

    def heal_first(slug: str, src: Any) -> None:
        healed.append(repo._heal_slot(slug, "u-1", "waiting"))
        real_free(slug, src)

    monkeypatch.setattr(repo, "_free_slots", heal_first)
    repo.decide_proposal("scout", a.id, approve=approve)
    repo.delete_source("scout", b.id)
    assert healed == [False, False]
    assert counters(ops_table, "u-1")["waiting"] == 0 and counters(ops_table)["waiting"] == 0


def test_no_heal_runs_between_deleting_an_auto_approved_source_and_its_give_back(
    repo: ModuleRepository, ops_table: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 4612197d L2: the same race as a decision, on the live counter of a source added without approval.
    repo.set_auto_approve("scout", True)
    live = propose(repo, 1)
    assert live.pending is False and counters(ops_table, "u-1")["live"] == 1
    clock.advance(timedelta(minutes=6))
    real_free = repo._free_slots
    healed: list[bool] = []

    def heal_first(slug: str, src: Any) -> None:
        healed.append(repo._heal_slot(slug, "u-1", "live"))
        healed.append(repo._heal_slot(slug, "", "live"))
        real_free(slug, src)

    monkeypatch.setattr(repo, "_free_slots", heal_first)
    repo.delete_source("scout", live.id)
    assert healed == [False, False]
    assert counters(ops_table, "u-1")["live"] == 0 and counters(ops_table)["live"] == 0


def test_a_correct_counter_at_its_cap_is_counted_once_per_quiet_period(
    repo: ModuleRepository, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 71cddecc #2, security review 71cddecc L1: each refusal at a correct cap read the whole module.
    monkeypatch.setattr(f"{R}.MAX_PENDING_PROPOSALS", 1)
    propose(repo, 1)
    clock.advance(timedelta(minutes=6))
    real_list = repo.list_sources
    reads: list[int] = []
    monkeypatch.setattr(repo, "list_sources", lambda *a, **k: reads.append(1) or real_list(*a, **k))

    def refused(n: int) -> int:
        before = len(reads)
        with pytest.raises(ConflictError):
            propose(repo, n)
        return len(reads) - before

    first, second = refused(2), refused(3)
    assert second == first - 1  # the count is not repeated
    clock.advance(timedelta(minutes=6))
    assert refused(4) == first  # counted again once the period is over


def test_a_paused_notice_from_a_share_left_too_high_clears_once_quiet(
    repo: ModuleRepository, ops_table: Any, clock: FixedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 71cddecc #6: Paused stayed until a reader's proposal was refused and healed the share.
    monkeypatch.setattr(f"{R}.MAX_LIVE_PROPOSALS_PER_MODULE", 2)
    repo.set_auto_approve("scout", True)
    _stuck(ops_table, "live", 2, at=int(clock.now().timestamp()), on=True)
    assert repo.proposals_state("scout")["paused"]  # changed too recently to be counted
    clock.advance(timedelta(minutes=6))
    assert repo.proposals_state("scout") == {"auto_approve": True, "paused": False}
    assert counters(ops_table)["live"] == 0


def test_a_throttled_watch_checkpoint_delete_does_not_undo_a_rejection(
    repo: ModuleRepository, ops_table: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Code review 980617f9 #2: the row was gone, but the error lost Reject all's and the seed's audit of it.
    a, b = propose(repo, 1, who="u-x"), propose(repo, 2, who="u-x")
    real = repo._t.delete_item

    def watch_throttled(**kw: Any) -> Any:
        if str(kw["Key"]["pk"]).startswith("WATCH#"):
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "DeleteItem")
        return real(**kw)

    monkeypatch.setattr(repo._t, "delete_item", watch_throttled)
    got: list[Any] = []
    repo.reject_proposals_from("scout", "u-x", into=got)
    assert sorted(s.id for s in got) == sorted([a.id, b.id])
    c = propose(repo, 3, who="u-x")
    repo.delete_source("scout", c.id)  # the same for a delete
    assert repo.list_sources("scout", consistent=True) == []
    assert "sources.watch_not_dropped" in caplog.text


def test_a_managers_edit_marks_an_auto_approved_source_reviewed(repo: ModuleRepository, ops_table: Any) -> None:
    # Code review 97e84332 M-1: the seed may take over only a source no manager has touched.
    def stored(sid: str) -> dict[str, Any]:
        return ops_table.get_item(Key={"pk": "MODULE#scout", "sk": f"SRC#{sid}"})["Item"]

    repo.set_auto_approve("scout", True)
    s = propose(repo, 1)
    assert "reviewed" not in stored(s.id)
    repo.update_cursor("scout", s.id, "c-1")  # a run moving its read position is no review
    assert "reviewed" not in stored(s.id)
    repo.update_source("scout", s.id, {"name": "Renamed"})
    assert stored(s.id)["reviewed"] is True
    mine = repo.add_source("scout", "Desk", SourceType.WEB_PAGE, "https://desk.example.com/")
    repo.update_source("scout", mine.id, {"name": "Desk 2"})
    assert "reviewed" not in stored(mine.id)  # only a reader's source carries it
    repo.set_auto_approve("scout", False)
    w = propose(repo, 2)
    repo.update_source("scout", w.id, {"name": "Renamed while waiting"})
    assert stored(w.id)["reviewed"] is True  # a waiting one too (security review 936dfb51 LOW-2)
    assert repo.get_source("scout", w.id).reviewed is True


def test_reviewed_is_never_shown_or_stored_by_add(repo: ModuleRepository, ops_table: Any) -> None:
    # Code review 936dfb51 LOW-2/NIT-3: add_source stores to_public(), so reviewed must stay out of it; and a
    # reviewed=false written by anything else still counts as untouched for the seed's delete.
    repo.set_auto_approve("scout", True)
    s = propose(repo, 1)
    assert "reviewed" not in s.to_public()
    assert "reviewed" not in repo.get_source("scout", s.id).to_public()
    ops_table.update_item(
        Key={"pk": "MODULE#scout", "sk": f"SRC#{s.id}"},
        UpdateExpression="SET reviewed = :f",
        ExpressionAttributeValues={":f": False},
    )
    assert repo.delete_unreviewed("scout", s.id).id == s.id


def test_delete_unreviewed_deletes_only_an_untouched_auto_approved_source(
    repo: ModuleRepository, ops_table: Any
) -> None:
    # Code review 97e84332 M-2 and L-1: the condition sits in the delete, and a source already gone is not found.
    repo.set_auto_approve("scout", True)
    a, b, c = propose(repo, 1), propose(repo, 2), propose(repo, 3)
    assert counters(ops_table)["live"] == 3
    assert repo.delete_unreviewed("scout", a.id).id == a.id
    assert counters(ops_table)["live"] == 2  # its share given back
    repo.update_source("scout", b.id, {"instruction": "Only tariffs"})
    with pytest.raises(ConflictError) as e:
        repo.delete_unreviewed("scout", b.id)
    assert e.value.details == {"code": "source_reviewed"}
    repo.update_source("scout", c.id, {"enabled": False})
    with pytest.raises(ConflictError):
        repo.delete_unreviewed("scout", c.id)
    repo.set_auto_approve("scout", False)
    waiting, edited = propose(repo, 4), propose(repo, 5)
    assert counters(ops_table)["waiting"] == 2
    gone = repo.delete_unreviewed("scout", waiting.id)  # a waiting one no manager touched (936dfb51 LOW-2)
    assert gone.pending and counters(ops_table)["waiting"] == 1  # its waiting place given back
    repo.update_source("scout", edited.id, {"name": "Kept by the desk"})
    with pytest.raises(ConflictError):
        repo.delete_unreviewed("scout", edited.id)  # a manager edited it while it waited
    approved = propose(repo, 6)
    repo.decide_proposal("scout", approved.id, True)
    with pytest.raises(ConflictError):
        repo.delete_unreviewed("scout", approved.id)  # approved by a manager (code review 5db4bbe1 LOW-2)
    desk = repo.add_source("scout", "Desk", SourceType.WEB_PAGE, "https://desk.example.com/")
    with pytest.raises(ConflictError):
        repo.delete_unreviewed("scout", desk.id)
    # Even a row that reads auto-approved is an administrator's without a proposer (Leo a48e2c10 N2).
    for proposer in ({"proposed_by": ""}, {}):
        ops_table.update_item(
            Key={"pk": "MODULE#scout", "sk": f"SRC#{desk.id}"},
            UpdateExpression="SET auto_approved = :t" + (", proposed_by = :e" if proposer else " REMOVE proposed_by"),
            ExpressionAttributeValues={":t": True, **({":e": ""} if proposer else {})},
        )
        with pytest.raises(ConflictError):
            repo.delete_unreviewed("scout", desk.id)
    with pytest.raises(NotFoundError):
        repo.delete_unreviewed("scout", a.id)
    assert {s.id for s in repo.list_sources("scout", consistent=True)} == {b.id, c.id, edited.id, approved.id, desk.id}


def test_delete_unreviewed_finds_a_source_deleted_between_its_read_and_its_delete(
    repo: ModuleRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.set_auto_approve("scout", True)
    s = propose(repo, 1)
    real = repo._t.delete_item

    def gone_first(**kw: Any) -> Any:
        real(Key=kw["Key"])  # someone else's delete lands first
        return real(**kw)

    monkeypatch.setattr(repo._t, "delete_item", gone_first)
    with pytest.raises(NotFoundError):
        repo.delete_unreviewed("scout", s.id)


def test_delete_unreviewed_passes_on_a_throttle(repo: ModuleRepository, monkeypatch: pytest.MonkeyPatch) -> None:
    from botocore.exceptions import ClientError

    repo.set_auto_approve("scout", True)
    s = propose(repo, 1)

    def throttled(**_: Any) -> Any:
        raise ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow"}}, "DeleteItem"
        )

    monkeypatch.setattr(repo._t, "delete_item", throttled)
    with pytest.raises(ClientError):
        repo.delete_unreviewed("scout", s.id)


# Coverage gaps from the full suite on 97e84332 (repository.py 814, 1094, 1114, 1266->1269): a store error other
# than a lost condition is raised, never turned into a conflict, and a delete racing another frees nothing twice.


def _throttle(op: str) -> ClientError:
    return ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, op)


@pytest.mark.parametrize("approve", [True, False], ids=["approve", "reject"])
def test_a_decision_the_store_refuses_for_another_reason_is_raised(
    repo: ModuleRepository, ops_table: Any, monkeypatch: pytest.MonkeyPatch, approve: bool
) -> None:
    s = propose(repo, 1)
    real_update, real_delete = repo._t.update_item, repo._t.delete_item

    def update(**kw: Any) -> Any:
        if kw.get("ConditionExpression") == "pending = :t":
            raise _throttle("UpdateItem")
        return real_update(**kw)

    def delete(**kw: Any) -> Any:
        if kw.get("ConditionExpression") == "pending = :t":
            raise _throttle("DeleteItem")
        return real_delete(**kw)

    monkeypatch.setattr(repo._t, "update_item", update)
    monkeypatch.setattr(repo._t, "delete_item", delete)
    with pytest.raises(ClientError):
        repo.decide_proposal("scout", s.id, approve=approve)
    monkeypatch.undo()
    assert repo.get_source("scout", s.id).pending  # still waiting, and its slot still held
    assert counters(ops_table) == {"live": 0, "waiting": 1}


def test_a_hold_the_store_refuses_for_another_reason_is_raised(
    repo: ModuleRepository, ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = propose(repo, 1)
    real = repo._t.update_item

    def update(**kw: Any) -> Any:
        if kw.get("UpdateExpression") == "SET #at = :now":
            raise _throttle("UpdateItem")
        return real(**kw)

    monkeypatch.setattr(repo._t, "update_item", update)
    with pytest.raises(ClientError):
        repo.decide_proposal("scout", s.id, approve=False)
    monkeypatch.undo()
    assert repo.get_source("scout", s.id).pending  # nothing changed before the hold


def test_a_delete_that_finds_the_source_already_gone_frees_nothing(
    repo: ModuleRepository, ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = propose(repo, 1)
    real = repo._t.delete_item

    def racing(**kw: Any) -> Any:
        real(Key=kw["Key"])  # another delete got there first
        return real(**kw)

    monkeypatch.setattr(repo._t, "delete_item", racing)
    repo.delete_source("scout", s.id)
    monkeypatch.undo()
    assert counters(ops_table) == {"live": 0, "waiting": 1}  # the racing delete (not modelled here) frees it once


@pytest.mark.parametrize("code", ["ProvisionedThroughputExceededException", "ConditionalCheckFailedException"])
def test_a_counted_check_the_store_cannot_save_is_logged_and_the_cap_still_holds(
    repo: ModuleRepository,
    ops_table: Any,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: str,
) -> None:
    # Coverage gap repository.py 753-755: a failed stamp of a matching count is only logged, and a counter row
    # gone meanwhile (the condition) not even that.
    monkeypatch.setattr(f"{R}.MAX_PENDING_PROPOSALS", 1)
    propose(repo, 1)
    clock.advance(timedelta(minutes=6))
    real = repo._t.update_item

    def update(**kw: Any) -> Any:
        if kw.get("UpdateExpression") == "SET #c = :now":
            raise ClientError({"Error": {"Code": code}}, "UpdateItem")
        return real(**kw)

    monkeypatch.setattr(repo._t, "update_item", update)
    with pytest.raises(ConflictError):
        propose(repo, 2)  # one real waiting row: the cap holds
    assert ("proposals.check_not_saved" in caplog.text) is (code != "ConditionalCheckFailedException")


def test_a_decided_proposals_row_falls_back_when_its_details_cannot_be_built(monkeypatch: pytest.MonkeyPatch) -> None:
    # Code review portleo4 N1: the guarded helper was covered only by integration tests.
    from types import SimpleNamespace

    from insights_radar.api import routes

    s = SimpleNamespace(id="s1", name="Feed", type="rss", address="https://a.example/f", proposed_by="u-1")
    row = routes._decided_proposal_audit(s, bulk=True)
    assert row["name"] == "Feed" and row["proposed_by"] == "u-1" and row["bulk"] is True and "error" not in row

    def broken(*_args: Any) -> dict[str, Any]:
        raise TypeError("legacy row")

    monkeypatch.setattr(routes, "_proposal_audit", broken)
    assert routes._decided_proposal_audit(s) == {"id": "s1", "proposed_by": "u-1", "error": "details"}
    assert routes._decided_proposal_audit(s, bulk=True)["bulk"] is True


def _throttle_when(
    repo: ModuleRepository, monkeypatch: pytest.MonkeyPatch, op: str, match: Any, code: str = "ThrottlingException"
) -> list[dict[str, Any]]:
    """Refuse the table's ``op`` calls whose keyword arguments ``match`` accepts with ``code``; the rest run. The
    refused calls are handed back, so a test can show the path it means was taken (code review portleo12 NIT-3)."""
    real = getattr(repo._t, op)
    hits: list[dict[str, Any]] = []

    def throttled(**kw: Any) -> Any:
        if match(kw):
            hits.append(kw)
            raise ClientError({"Error": {"Code": code}}, op)
        return real(**kw)

    monkeypatch.setattr(repo._t, op, throttled)
    return hits


@pytest.mark.parametrize(
    ("code", "logged"), [("ThrottlingException", True), ("ConditionalCheckFailedException", False)]
)
def test_a_count_check_that_cannot_be_saved_is_logged_and_the_cap_still_holds(
    repo: ModuleRepository,
    ops_table: Any,
    clock: FixedClock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: str,
    logged: bool,
) -> None:
    # A count that found nothing to fix is noted so the next refusal does not read the module again; a throttle on
    # that note is only logged, a counter deleted meanwhile is not, and the refusal stands either way.
    monkeypatch.setattr(f"{R}.MAX_PENDING_PROPOSALS", 1)
    propose(repo, 1)
    clock.advance(timedelta(minutes=6))
    hits = _throttle_when(
        repo, monkeypatch, "update_item", lambda kw: kw.get("UpdateExpression") == "SET #c = :now", code
    )
    with pytest.raises(ConflictError):
        propose(repo, 2)
    assert len(hits) == 1  # the note was tried in both cases, so an unlogged one is a deleted counter, not a skip
    assert ("proposals.check_not_saved" in caplog.text) is logged
    assert counters(ops_table, "u-1")["waiting"] == 1


@pytest.mark.parametrize("approve", [False, True])
def test_a_throttled_heal_hold_stops_the_decision_before_it_changes_anything(
    repo: ModuleRepository, monkeypatch: pytest.MonkeyPatch, approve: bool
) -> None:
    # The hold that keeps a heal from undoing a decision's give-back is written first; when it fails for any
    # reason but a missing counter, the decision is not made.
    waiting = propose(repo, 1)
    _throttle_when(repo, monkeypatch, "update_item", lambda kw: kw.get("UpdateExpression") == "SET #at = :now")
    with pytest.raises(ClientError) as err:
        repo.decide_proposal("scout", waiting.id, approve=approve)
    assert err.value.response["Error"]["Code"] == "ThrottlingException"
    assert repo.get_source("scout", waiting.id).pending


@pytest.mark.parametrize("approve", [False, True])
def test_a_throttled_decision_is_raised_and_leaves_the_proposal_waiting(
    repo: ModuleRepository, monkeypatch: pytest.MonkeyPatch, approve: bool
) -> None:
    # Only a failed "still waiting" condition is a conflict; a throttle on the reject's delete or the approval's
    # update reaches the caller as it is.
    waiting = propose(repo, 1)
    sk = f"SRC#{waiting.id}"
    op = "update_item" if approve else "delete_item"
    _throttle_when(repo, monkeypatch, op, lambda kw: kw.get("Key", {}).get("sk") == sk)
    with pytest.raises(ClientError) as err:
        repo.decide_proposal("scout", waiting.id, approve=approve)
    assert err.value.response["Error"]["Code"] == "ThrottlingException"
    assert repo.get_source("scout", waiting.id).pending
