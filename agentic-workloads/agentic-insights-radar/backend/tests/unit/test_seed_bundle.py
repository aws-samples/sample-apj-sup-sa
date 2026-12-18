# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

from __future__ import annotations

from typing import Any

import pytest

from insights_radar.core.clock import FixedClock
from insights_radar.core.errors import ValidationError
from insights_radar.modules.repository import ModuleRepository, address_key
from insights_radar.profile.repository import ProfileRepository
from insights_radar.seed.bundle import Seeder, parse_bundle

LONG = "You are the ${list_label} module of ${app_name}. " + "Track public rule changes. " * 12
BUNDLE: dict[str, Any] = {
    "version": 1,
    "description": "test",
    "profile": {
        "app_name": "Trade Radar",
        "lists": {"signals": {"label": "Regulatory changes", "item": "Regulatory change"}, "gaps": {"visible": False}},
    },
    "modules": [
        {
            "slug": "signal",
            "instructions": LONG,
            "prompt_mode": "replace",
            "interval_minutes": 120,
            "attribute_schema": [
                {
                    "key": "urgency",
                    "label": "Urgency",
                    "type": "enum",
                    "required": True,
                    "filter": True,
                    "values": [{"value": "act_now", "label": "Act now", "rank": 1}],
                }
            ],
            "input_types": ["fact", "event"],
        },
        {"slug": "gap", "enabled": False},
    ],
    "custom_modules": [
        {
            "slug": "watch",
            "name": "Watch",
            "insight_kind": "watch_item",
            "insight_label": "Watchlist",
            "grants": ["kg_read", "kg_write_output"],
        },
    ],
    "sources": [
        {
            "module": "scout",
            "name": "Federal Register",
            "type": "public_api",
            "address": "https://www.federalregister.gov/api/v1/documents.json",
            "instruction": "BIS and USTR only",
        },
    ],
}


@pytest.fixture
def parts(ops_table: Any, clock: FixedClock) -> tuple[Seeder, ModuleRepository, ProfileRepository]:
    modules = ModuleRepository(ops_table, clock)
    modules.seed_builtins()
    profile = ProfileRepository(ops_table, clock)
    return Seeder(ops_table, modules, profile), modules, profile


def test_a_bundle_sets_up_a_deployment(parts: tuple[Seeder, ModuleRepository, ProfileRepository]) -> None:
    seeder, modules, profile = parts
    result = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert result["profile"] == "applied" and result["errors"] == []
    # The built-in gap module is already off, as the bundle wants: nothing to write.
    assert result["modules"] == {"gap": "unchanged", "signal": "applied", "watch": "created"}
    assert result["sources_added"] == 1
    sig = modules.get("signal")
    assert sig.prompt_mode == "replace" and sig.interval_minutes == 120 and sig.attribute_schema.field("urgency")
    assert [t.value for t in sig.input_types] == ["fact", "event"]
    assert modules.get("gap").enabled is False
    assert modules.get("watch").insight_label == "Watchlist"
    assert profile.get().list_profile("signals").label == "Regulatory changes"  # type: ignore[union-attr]


def test_reapplying_changes_nothing_and_admin_edits_win(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    seeder, modules, profile = parts
    bundle = parse_bundle(BUNDLE)
    seeder.apply(bundle)
    before = (modules.get("signal").version, profile.get().version)
    again = seeder.apply(bundle).to_public()
    # Unchanged since it was applied in full: nothing is written, so no version moves.
    assert again["profile"] == "unchanged" and again["modules"] == {} and again["sources_added"] == 0
    assert (modules.get("signal").version, profile.get().version) == before
    # An administrator edits the module and the profile; the next deploy keeps both.
    sig = modules.get("signal")
    modules.update("signal", {"interval_minutes": 60}, sig.version)
    p = profile.get()
    profile.put({"app_name": "Renamed"}, "user:a", expected_version=p.version)
    assert seeder.apply(bundle).to_public()["profile"] == "unchanged"
    changed = parse_bundle({**BUNDLE, "description": "a new release of the bundle"})
    kept = seeder.apply(changed).to_public()
    assert kept["sources_skipped"] == 1 and kept["errors"] == []
    assert kept["modules"]["signal"] == "kept (edited by an administrator)"
    assert kept["profile"] == "kept (edited by an administrator)"
    assert modules.get("signal").interval_minutes == 60 and profile.get().app_name == "Renamed"


def test_problems_while_applying_are_reported_not_raised(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    seeder, modules, _ = parts
    bad = {
        "version": 1,
        "modules": [
            {"slug": "nope"},
            {"slug": "trend", "prompt_mode": "replace", "instructions": "short"},
            {"slug": "content"},
        ],
        "custom_modules": [
            {"slug": "BAD SLUG", "name": "x", "insight_kind": "k_k"},
            {"slug": "signal", "name": "Signals", "insight_kind": "x_x", "interval_minutes": 90},
        ],
        "sources": [
            {"module": "signal", "name": "S", "type": "rss", "address": "https://e.example.com/feed"},
            {"module": "ghost", "name": "G", "type": "rss", "address": "https://g.example.com/feed"},
        ],
    }
    result = seeder.apply(parse_bundle(bad)).to_public()
    joined = "\n".join(result["errors"])
    assert "module nope does not exist" in joined
    assert "module trend:" in joined and "at least 200" in joined
    assert "custom module BAD SLUG" in joined
    assert "source 'S' for signal" in joined and "source 'G' for ghost" in joined
    assert result["modules"]["signal"] == "applied"  # an existing slug is overridden, not created
    assert modules.get("signal").interval_minutes == 90
    assert "content" not in result["modules"]  # nothing to change


@pytest.mark.parametrize(
    ("raw", "fragment"),
    [
        ([], "must be a JSON object"),
        ({"version": 2}, "version must be 1"),
        ({"version": 1, "colour": 1}, "unknown fields"),
        ({"version": 1, "profile": {"app_name": ""}}, "profile:"),
        ({"version": 1, "modules": "x"}, "modules must be a list"),
        ({"version": 1, "modules": [{}]}, "modules[0] needs a slug"),
        ({"version": 1, "modules": [{"slug": "signal", "grants": ["web_fetch"]}]}, "may not set: grants"),
        (
            {"version": 1, "modules": [{"slug": "signal", "attribute_schema": [{"key": "x"}]}]},
            "modules[0].attribute_schema",
        ),
        ({"version": 1, "modules": [{"slug": "signal", "input_types": ["nope"]}]}, "input_types"),
        ({"version": 1, "modules": [{"slug": "signal", "input_types": 5}]}, "input_types"),
        ({"version": 1, "custom_modules": [{"slug": "a"}]}, "needs name"),
        (
            {"version": 1, "custom_modules": [{"slug": "a", "name": "A", "insight_kind": "a_a", "grants": ["fly"]}]},
            "unknown grant",
        ),
        (
            {"version": 1, "sources": [{"module": "scout", "name": "n", "type": "ftp", "address": "x", "colour": 1}]},
            "type must be",
        ),
        (
            {"version": 1, "sources": [{"module": "scout", "name": "n", "type": "ftp", "address": "x", "colour": 1}]},
            "unknown fields",
        ),
        ({"version": 1, "sources": [{"name": "n"}]}, "needs module"),
    ],
)
def test_invalid_bundles_are_refused(raw: Any, fragment: str) -> None:
    with pytest.raises(ValidationError) as e:
        parse_bundle(raw)
    errors = e.value.details.get("errors", [e.value.message])
    assert any(fragment in err for err in errors), errors


def test_a_profile_less_bundle_leaves_the_profile_alone(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    seeder, _, profile = parts
    assert seeder.apply(parse_bundle({"version": 1})).to_public()["profile"] == "unchanged"
    assert profile.get().version == 0


def test_every_bundle_in_the_repository_is_valid() -> None:
    import json
    from pathlib import Path

    seeds = Path(__file__).resolve().parents[3] / "deployment" / "seeds"
    bundles = sorted(seeds.glob("*/bundle.json"))
    assert bundles, "deployment/seeds holds at least the example bundle"
    for path in bundles:
        parse_bundle(json.loads(path.read_text("utf-8")))


def test_a_bundle_added_later_keeps_modules_an_administrator_already_edited(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    seeder, modules, _ = parts
    sig = modules.get("signal")
    modules.update("signal", {"interval_minutes": 45}, sig.version)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["modules"]["signal"] == "kept (edited by an administrator)"
    assert modules.get("signal").interval_minutes == 45


def test_what_was_written_is_recorded_when_a_step_fails(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], monkeypatch: pytest.MonkeyPatch
) -> None:
    seeder, modules, profile = parts
    bundle = parse_bundle(BUNDLE)

    def broken(*a: object, **k: object) -> None:
        raise RuntimeError("table unavailable")

    monkeypatch.setattr(modules, "add_source", broken)
    with pytest.raises(RuntimeError):
        seeder.apply(bundle)
    monkeypatch.undo()
    # The profile the failed run wrote is already the bundle's: the retry leaves it and finishes the rest.
    retried = seeder.apply(parse_bundle({**BUNDLE, "description": "retry"})).to_public()
    assert retried["profile"] == "unchanged" and retried["sources_added"] == 1
    assert profile.get().version == 1


def test_a_profile_conflict_is_reported(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], monkeypatch: pytest.MonkeyPatch
) -> None:
    from insights_radar.core.errors import ConflictError

    seeder, _, profile = parts

    def conflict(*a: object, **k: object) -> None:
        raise ConflictError("the profile was changed by someone else")

    monkeypatch.setattr(profile, "put", conflict)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["errors"] == ["profile: the profile was changed by someone else"]
    # Reported, and not retried by every deploy (an unchanged retry would only bump versions); the next
    # release of the bundle applies it.
    monkeypatch.undo()
    assert seeder.apply(parse_bundle(BUNDLE)).to_public()["profile"] == "unchanged"
    assert seeder.apply(parse_bundle({**BUNDLE, "description": "v2"})).to_public()["profile"] == "applied"


@pytest.mark.parametrize(
    ("module", "message"),
    [
        ({"slug": "gap", "enabled": "false"}, "modules[0].enabled must be true or false"),
        ({"slug": "signal", "interval_minutes": "60"}, "modules[0].interval_minutes must be a whole number"),
        ({"slug": "signal", "daily_token_budget": True}, "modules[0].daily_token_budget must be a whole number"),
        ({"slug": "signal", "instructions": 5}, "modules[0].instructions must be text"),
    ],
)
def test_module_fields_must_have_their_json_type(module: dict[str, object], message: str) -> None:
    from insights_radar.core.errors import ValidationError

    with pytest.raises(ValidationError) as err:
        parse_bundle({"version": 1, "modules": [module]})
    assert message in err.value.details["errors"]


def test_a_deploy_migration_of_a_built_in_module_is_not_an_administrator_edit(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    """Versions also move when a release migrates a built-in module: the fields are compared instead."""
    seeder, modules, _ = parts
    seeder.apply(parse_bundle(BUNDLE))
    sig = modules.get("signal")
    modules.update("signal", {"description": "a release changed this"}, sig.version)  # not a bundle field
    before = modules.get("signal").version
    out = seeder.apply(parse_bundle({**BUNDLE, "description": "v2"})).to_public()
    # Still the bundle's, and already as it wants: neither "kept" nor rewritten.
    assert out["modules"]["signal"] == "unchanged" and modules.get("signal").version == before


def test_a_new_release_may_set_more_fields_and_deleted_sources_stay_deleted(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    seeder, modules, _ = parts
    seeder.apply(parse_bundle(BUNDLE))
    signal = next(m for m in BUNDLE["modules"] if m["slug"] == "signal")
    grown = {
        **BUNDLE,
        "modules": [{**signal, "interval_minutes": 777}] + [m for m in BUNDLE["modules"] if m["slug"] != "signal"],
    }
    out = seeder.apply(parse_bundle(grown)).to_public()
    assert out["modules"]["signal"] == "applied" and modules.get("signal").interval_minutes == 777
    # An administrator deletes the bundle's source; the next release does not bring it back.
    src = BUNDLE["sources"][0]
    sid = next(x.id for x in modules.list_sources(src["module"]) if x.address == src["address"])
    modules.delete_source(src["module"], sid)
    again = seeder.apply(parse_bundle({**grown, "description": "v3"})).to_public()
    assert again["sources_added"] == 0 and not any(
        x.address == src["address"] for x in modules.list_sources(src["module"])
    )


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ({"enabled": "false"}, "sources[0].enabled must be true or false"),
        ({"instruction": {"x": 1}}, "sources[0].instruction must be text"),
    ],
)
def test_source_fields_must_have_their_json_type(source: dict[str, object], message: str) -> None:
    from insights_radar.core.errors import ValidationError

    base = {"module": "scout", "name": "S", "type": "rss", "address": "https://e.example.com/feed"}
    with pytest.raises(ValidationError) as err:
        parse_bundle({"version": 1, "sources": [{**base, **source}]})
    assert message in err.value.details["errors"]


def test_a_custom_module_takes_new_fields_only_if_the_bundle_created_it(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    seeder, modules, _ = parts
    seeder.apply(parse_bundle(BUNDLE))
    watch = BUNDLE["custom_modules"][0]
    grown = {**BUNDLE, "custom_modules": [{**watch, "interval_minutes": 900}], "description": "v2"}
    # A field the bundle never wrote on a module it created is still the bundle's to set.
    assert seeder.apply(parse_bundle(grown)).to_public()["modules"]["watch"] == "applied"
    assert modules.get("watch").interval_minutes == 900


def test_a_new_field_does_not_overwrite_an_admin_edit_on_a_created_module(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    seeder, modules, _ = parts
    seeder.apply(parse_bundle(BUNDLE))
    w = modules.get("watch")
    modules.update("watch", {"interval_minutes": 60}, w.version)
    watch = BUNDLE["custom_modules"][0]
    grown = {**BUNDLE, "custom_modules": [{**watch, "interval_minutes": 900}], "description": "v2"}
    assert seeder.apply(parse_bundle(grown)).to_public()["modules"]["watch"] == "kept (edited by an administrator)"
    assert modules.get("watch").interval_minutes == 60


def test_a_source_an_administrator_already_added_is_left_alone(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    from insights_radar.modules.model import SourceType

    seeder, modules, _ = parts
    src = BUNDLE["sources"][0]
    modules.add_source(src["module"], "Mine", SourceType(src["type"]), src["address"], instruction="keep")
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["sources_added"] == 0 and out["sources_skipped"] == 1 and out["errors"] == []
    mine = [x for x in modules.list_sources(src["module"]) if x.address == src["address"]]
    assert [x.name for x in mine] == ["Mine"]


def test_a_full_module_is_reported_and_its_source_added_on_the_next_deploy(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 6615dcd7 #2: the 500-source 409 was taken for an administrator's own source and never retried.
    seeder, modules, _ = parts
    src = BUNDLE["sources"][0]
    monkeypatch.setattr("insights_radar.modules.repository.MAX_SOURCES", 0)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["sources_added"] == 0 and any("at most 0" in e for e in out["errors"])
    monkeypatch.undo()
    # Not recorded as an administrator's, and the bundle not marked applied: the next deploy of the very same
    # bundle adds it (code review 71cddecc #3), where a skip or a saved digest would hold for good.
    again = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert again["sources_added"] >= 1 and again["errors"] == []
    assert any(x.address == src["address"] for x in modules.list_sources(src["module"]))


def test_a_custom_module_an_administrator_made_first_is_theirs(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    from insights_radar.graph.registry import NodeType
    from insights_radar.modules.model import ModuleDefinition, ModuleTemplate, ToolGrant

    seeder, modules, _ = parts
    mine = ModuleDefinition(
        slug="watch",
        name="My watch",
        template=ModuleTemplate.CUSTOM,
        output_kind=NodeType.INSIGHT,
        grants=frozenset({ToolGrant.KG_READ, ToolGrant.KG_WRITE_OUTPUT}),
        insight_kind="watch_item",
        insight_label="Mine",
    )
    modules.create(mine, "user:a")
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["modules"]["watch"] == "kept (edited by an administrator)"
    assert modules.get("watch").insight_label == "Mine"


def test_a_new_release_that_keeps_the_profile_does_not_rewrite_it(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    seeder, _, profile = parts
    seeder.apply(parse_bundle(BUNDLE))
    before = profile.get().version
    out = seeder.apply(parse_bundle({**BUNDLE, "description": "a release that changes only modules"})).to_public()
    assert out["profile"] == "unchanged" and profile.get().version == before


def test_a_default_profile_bundle_still_replaces_a_stored_profile_that_fails_validation(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    seeder, _, profile = parts
    seeder.apply(parse_bundle(BUNDLE))  # the seed wrote version 1
    # The item it wrote no longer validates (a later release tightened a rule): it reads as the defaults,
    # under version 1, which is still the seed's own version.
    profile._t.update_item(
        Key={"pk": "PROFILE", "sk": "CURRENT"},
        UpdateExpression="SET doc = :d",
        ExpressionAttributeValues={":d": {"app_name": 7}},
    )
    assert profile.get(cached=False).stored_invalid and profile.get(cached=False).version == 1
    out = seeder.apply(parse_bundle({**BUNDLE, "profile": {}})).to_public()
    assert out["profile"] == "applied"
    stored = profile.get(cached=False)
    assert not stored.stored_invalid and stored.version == 2


def test_a_retired_source_is_turned_off_once_and_only_if_the_bundle_added_it(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    from insights_radar.modules.model import SourceType

    seeder, modules, _ = parts
    seeder.apply(parse_bundle(BUNDLE))
    fr = BUNDLE["sources"][0]["address"]
    mine = modules.add_source("scout", "Admin's own", SourceType.RSS, "https://admin.example.com/feed")
    retire = {
        **BUNDLE,
        "description": "v2",
        "retired_sources": [
            {"module": "scout", "address": fr},
            {"module": "scout", "address": mine.address},  # not the bundle's: left alone
            {"module": "nope", "address": "https://x.example.com/"},  # never added either
        ],
    }
    out = seeder.apply(parse_bundle(retire)).to_public()
    assert out["sources_retired"] == 1 and out["errors"] == []
    by_address = {s.address: s for s in modules.list_sources("scout")}
    assert not by_address[fr].enabled and by_address[mine.address].enabled
    # An administrator turns it back on: the next release does not turn it off again.
    modules.update_source("scout", by_address[fr].id, {"enabled": True})
    again = seeder.apply(parse_bundle({**retire, "description": "v3"})).to_public()
    assert again["sources_retired"] == 0 and {s.address: s for s in modules.list_sources("scout")}[fr].enabled


def test_a_retired_source_that_is_already_off_or_whose_module_is_gone_is_skipped(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    seeder, modules, _ = parts
    off = {"module": "scout", "name": "Off", "type": "rss", "address": "https://off.example.com/feed", "enabled": False}
    gone = {"module": "watch", "name": "W", "type": "rss", "address": "https://w.example.com/feed"}
    seeder.apply(parse_bundle({**BUNDLE, "sources": [*BUNDLE["sources"], off, gone]}))
    modules.delete("watch")
    retired = [{"module": s["module"], "address": s["address"]} for s in (off, gone)]
    out = seeder.apply(
        parse_bundle({**BUNDLE, "description": "v2", "custom_modules": [], "retired_sources": retired})
    ).to_public()
    assert out["sources_retired"] == 0 and out["errors"] == []


@pytest.mark.parametrize(
    "bad",
    [[{"module": "scout"}], [{"module": "scout", "address": 3}], [{"module": "scout", "address": "a", "x": 1}], "no"],
)
def test_retired_sources_are_validated(bad: Any) -> None:
    with pytest.raises(ValidationError):
        parse_bundle({**BUNDLE, "retired_sources": bad})


def test_an_admin_edit_the_bundle_now_agrees_with_does_not_hold_back_its_other_fields(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    seeder, modules, _ = parts
    seeder.apply(parse_bundle(BUNDLE))
    sig = modules.get("signal")
    modules.update("signal", {"interval_minutes": 60}, sig.version)  # by hand
    signal = {**BUNDLE["modules"][0], "interval_minutes": 60, "daily_token_budget": 900_000}
    out = seeder.apply(parse_bundle({**BUNDLE, "description": "v2", "modules": [signal, BUNDLE["modules"][1]]}))
    assert out.to_public()["modules"]["signal"] == "applied"
    assert modules.get("signal").daily_token_budget == 900_000 and modules.get("signal").interval_minutes == 60
    # A disagreement still keeps the administrator's module as it is.
    modules.update("signal", {"interval_minutes": 30}, modules.get("signal").version)
    signal = {**signal, "daily_token_budget": 800_000}
    out = seeder.apply(parse_bundle({**BUNDLE, "description": "v3", "modules": [signal, BUNDLE["modules"][1]]}))
    assert out.to_public()["modules"]["signal"] == "kept (edited by an administrator)"


def test_a_source_an_administrator_already_had_is_never_retired(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    from insights_radar.modules.model import SourceType

    seeder, modules, _ = parts
    mine = modules.add_source("scout", "Mine", SourceType.RSS, "https://agency.example.com/rss")
    listed = {"module": "scout", "name": "Agency", "type": "rss", "address": mine.address}
    first = seeder.apply(parse_bundle({**BUNDLE, "sources": [*BUNDLE["sources"], listed]})).to_public()
    assert first["sources_skipped"] == 1
    retire = {"module": "scout", "address": mine.address}
    out = seeder.apply(
        parse_bundle(
            {**BUNDLE, "description": "v2", "sources": [*BUNDLE["sources"], listed], "retired_sources": [retire]}
        )
    )
    assert out.to_public()["sources_retired"] == 0 and modules.get_source("scout", mine.id).enabled


def test_a_retirement_that_failed_is_tried_again(parts: tuple[Seeder, ModuleRepository, ProfileRepository]) -> None:
    from insights_radar.core.errors import ConflictError

    seeder, modules, _ = parts
    seeder.apply(parse_bundle(BUNDLE))
    retire = {
        **BUNDLE,
        "description": "v2",
        "retired_sources": [{"module": "scout", "address": BUNDLE["sources"][0]["address"]}],
    }
    real = modules.disable_source

    def busy(*_: Any, **__: Any) -> Any:
        raise ConflictError("busy")

    modules.disable_source = busy  # type: ignore[method-assign]
    failed = seeder.apply(parse_bundle(retire)).to_public()  # reported, and the rest of the seed goes on
    assert failed["sources_retired"] == 0 and "busy" in failed["errors"][0]
    modules.disable_source = real  # type: ignore[method-assign]
    assert seeder.apply(parse_bundle({**retire, "description": "v3"})).to_public()["sources_retired"] == 1


def test_a_source_stored_under_older_rules_can_still_be_retired(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any
) -> None:
    import pytest as _pytest

    from insights_radar.core.errors import NotFoundError

    seeder, modules, _ = parts
    seeder.apply(parse_bundle(BUNDLE))
    (src,) = modules.list_sources("scout")
    # A stored field the validator now refuses (as if a rule had tightened since it was saved).
    ops_table.update_item(
        Key={"pk": "MODULE#scout", "sk": f"SRC#{src.id}"},
        UpdateExpression="SET #n = :n",
        ExpressionAttributeNames={"#n": "name"},
        ExpressionAttributeValues={":n": "x" * 500},
    )
    retire = {**BUNDLE, "description": "v2", "retired_sources": [{"module": "scout", "address": src.address}]}
    assert seeder.apply(parse_bundle(retire)).to_public()["sources_retired"] == 1
    assert not modules.get_source("scout", src.id).enabled
    with _pytest.raises(NotFoundError):
        modules.disable_source("scout", "nope000000")


def test_disabling_a_source_raises_other_table_errors(clock: FixedClock) -> None:
    from botocore.exceptions import ClientError

    class Table:
        def update_item(self, **_: Any) -> None:
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "UpdateItem")

    with pytest.raises(ClientError):
        ModuleRepository(Table(), clock).disable_source("scout", "s1")


def test_kept_unknown_fields_do_not_make_the_seed_rewrite(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    """Code review r19: the comparison included kept unknown fields, so every changed bundle bumped the profile."""
    seeder, _, profile = parts
    seeder.apply(parse_bundle(BUNDLE))
    t = profile._t
    item = t.get_item(Key={"pk": "PROFILE", "sk": "CURRENT"})["Item"]
    t.put_item(Item={**item, "doc": {**item["doc"], "footer_md": "from a newer release"}})
    before = profile.get().version
    extra = {"module": "scout", "name": "Extra", "type": "rss", "address": "https://x.example.com/feed"}
    changed = parse_bundle({**BUNDLE, "sources": [*BUNDLE["sources"], extra]})
    assert seeder.apply(changed).to_public()["profile"] == "unchanged"
    assert profile.get().version == before


def test_a_throttled_profile_save_does_not_stop_the_rest_of_the_seed(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    """Code review r21: put() re-raises a failed read; the seed caught only ConflictError, so nothing else applied."""
    from unittest.mock import patch

    from botocore.exceptions import ClientError

    seeder, modules, profile = parts
    err = ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "GetItem")
    with patch.object(profile, "put", side_effect=err):
        result = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert result["errors"] == ["profile: ProvisionedThroughputExceededException"]
    assert modules.get("watch") is not None and result["sources_added"] >= 1


def test_a_dropped_connection_on_the_profile_save_does_not_stop_the_seed(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    from unittest.mock import patch

    from botocore.exceptions import ReadTimeoutError

    seeder, _, profile = parts
    with patch.object(profile, "put", side_effect=ReadTimeoutError(endpoint_url="https://ddb")):
        result = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert result["errors"] == ["profile: ReadTimeoutError"] and result["sources_added"] >= 1


def test_a_passing_profile_failure_leaves_the_bundle_to_be_tried_again(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    """Code review r23: the error was recorded but the digest stored, so the profile was never tried again."""
    from unittest.mock import patch

    from botocore.exceptions import ReadTimeoutError

    seeder, _, profile = parts
    with patch.object(profile, "put", side_effect=ReadTimeoutError(endpoint_url="https://ddb")):
        first = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert first["errors"] == ["profile: ReadTimeoutError"]
    assert first["retry"] is True  # reported, not only left unapplied (code review portleo14c L2)
    again = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert again["retry"] is False
    assert again["profile"] == "applied" and profile.get().app_name == BUNDLE["profile"]["app_name"]


def test_a_save_whose_reply_was_lost_still_counts_as_the_seeds(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    """Code review r23: the write landed but the seed recorded no version, so it read its own write as an admin's."""
    seeder, _, profile = parts
    profile.put(BUNDLE["profile"], "system:seed", None)  # landed; the seed never heard back
    changed = parse_bundle({**BUNDLE, "profile": {**BUNDLE["profile"], "tagline": "New tagline"}})
    assert seeder.apply(changed).to_public()["profile"] == "applied"
    assert profile.get().tagline == "New tagline"


def test_an_admin_profile_with_an_unreadable_version_is_kept(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    seeder, _, profile = parts
    item = {"pk": "PROFILE", "sk": "CURRENT", "doc": {"app_name": "Admin name"}, "version": "7", "updated_by": "user:a"}
    profile._t.put_item(Item=item)
    assert seeder.apply(parse_bundle(BUNDLE)).to_public()["profile"] == "kept (edited by an administrator)"
    assert profile.get().app_name == "Admin name"


def test_a_failed_ownership_read_is_retried_and_never_overwrites(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    """Code review r24: get() returned the defaults on a failed read, which looked like "never written"."""
    from unittest.mock import patch

    from botocore.exceptions import ClientError

    seeder, _, profile = parts
    item = {"pk": "PROFILE", "sk": "CURRENT", "doc": {"app_name": "Admin name"}, "version": "7", "updated_by": "user:a"}
    profile._t.put_item(Item=item)
    err = ClientError({"Error": {"Code": "ThrottlingException"}}, "GetItem")
    with patch.object(profile, "get_for_write", side_effect=err):
        first = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert first["errors"] == ["profile: ThrottlingException"] and profile.get().app_name == "Admin name"
    assert first["retry"] is True  # code review portleo14e NIT-3
    # Not marked applied, so the next deploy decides again, on a real read, and keeps the admin's profile.
    assert seeder.apply(parse_bundle(BUNDLE)).to_public()["profile"] == "kept (edited by an administrator)"


def test_a_permanent_profile_error_is_applied_once_its_cause_is_fixed(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    """Code review r27: a permanent save failure stored the digest, so after the fix the same release reported the
    profile "unchanged" and never applied it. Any failure now leaves the bundle to be tried again."""
    from unittest.mock import patch

    from botocore.exceptions import ClientError

    seeder, _, profile = parts
    err = ClientError({"Error": {"Code": "AccessDeniedException"}}, "PutItem")
    with patch.object(profile, "put", side_effect=err):
        first = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert first["errors"] == ["profile: AccessDeniedException"]
    assert first["retry"] is True  # a permanent cause is reported as retry too (code review portleo14d L2)
    fixed = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert fixed["profile"] == "applied" and fixed["retry"] is False  # the cause was fixed


def test_a_failure_of_the_read_inside_put_is_tried_again(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    """Code review r27: put() reads first; a permanent failure of that read marked a profile it never read applied."""
    from unittest.mock import patch

    from botocore.exceptions import ClientError

    seeder, _, profile = parts
    real = profile._t.get_item
    reads = {"n": 0}

    def profile_reads(**kwargs):  # type: ignore[no-untyped-def]
        if kwargs.get("Key") == {"pk": "PROFILE", "sk": "CURRENT"}:
            reads["n"] += 1
            if reads["n"] == 2:  # get_for_write() is the first, put()'s own read the second
                raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "GetItem")
        return real(**kwargs)

    with patch.object(profile._t, "get_item", side_effect=profile_reads):
        first = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert first["errors"] == ["profile: AccessDeniedException"]
    assert first["retry"] is True  # code review portleo14e NIT-3
    assert seeder.apply(parse_bundle(BUNDLE)).to_public()["profile"] == "applied"


def test_a_failed_read_and_a_codeless_5xx_are_tried_again(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
) -> None:
    """Code review r25: a permanent read error and a 5xx without a code were marked applied and never retried."""
    from unittest.mock import patch

    from botocore.exceptions import ClientError

    seeder, _, profile = parts
    denied = ClientError({"Error": {"Code": "AccessDeniedException"}}, "GetItem")
    with patch.object(profile, "get_for_write", side_effect=denied):
        assert seeder.apply(parse_bundle(BUNDLE)).to_public()["errors"] == ["profile: AccessDeniedException"]
    bare = ClientError({"Error": {}, "ResponseMetadata": {"HTTPStatusCode": 503}}, "PutItem")
    with patch.object(profile, "put", side_effect=bare):
        assert seeder.apply(parse_bundle(BUNDLE)).to_public()["errors"] == ["profile: error"]
    assert seeder.apply(parse_bundle(BUNDLE)).to_public()["profile"] == "applied"


def _aws_errors() -> dict[str, Exception]:
    from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError

    return {
        "ReadTimeoutError": ReadTimeoutError(endpoint_url="https://dynamodb"),
        "InternalServerError": ClientError(
            {"Error": {"Code": "InternalServerError"}, "ResponseMetadata": {"HTTPStatusCode": 500}}, "PutItem"
        ),
        "EndpointConnectionError": EndpointConnectionError(endpoint_url="https://dynamodb"),
    }


def test_a_refused_read_of_the_seed_state_skips_the_bundle_and_asks_for_a_retry(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A throttled seed-state read no longer fails the deploy, so its later steps run."""
    from botocore.exceptions import ClientError

    seeder, _, _ = parts

    def refused(**kwargs: Any) -> Any:
        raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException"}}, "GetItem")

    monkeypatch.setattr(seeder._t, "get_item", refused)
    result = seeder.apply(parse_bundle(BUNDLE))
    assert result.errors == ["reading the seed state: ProvisionedThroughputExceededException"]
    assert result.retry and not result.complete
    assert result.to_public()["retry"] is True


def test_an_unchanged_bundle_counts_as_complete(parts: tuple[Seeder, ModuleRepository, ProfileRepository]) -> None:
    seeder, _, _ = parts
    bundle = parse_bundle(BUNDLE)
    assert seeder.apply(bundle).complete
    again = seeder.apply(bundle)
    assert again.profile == "unchanged" and again.complete and not again.retry


@pytest.mark.parametrize(
    ("landed", "error", "readable", "applied"),
    [
        (True, "ReadTimeoutError", True, True),  # the put landed, its reply timed out
        (True, "InternalServerError", True, True),  # a 5xx after a put that landed
        (False, "EndpointConnectionError", True, False),  # never sent
        (True, "ReadTimeoutError", False, False),  # landed, but the read-back fails too: not claimed
    ],
)
def test_an_unanswered_save_of_the_seed_state_is_settled_by_reading_it_back(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
    monkeypatch: pytest.MonkeyPatch,
    landed: bool,
    error: str,
    readable: bool,
    applied: bool,
) -> None:
    """Neither the error's type nor its status says whether the put landed, so the stored
    digest decides; applied in full is claimed only when it is read back."""
    from botocore.exceptions import ReadTimeoutError

    seeder, _, _ = parts
    real_put, real_get = seeder._t.put_item, seeder._t.get_item
    errors = _aws_errors()
    saving = {"final": False}

    def put(**kwargs: Any) -> Any:
        final = kwargs["Item"].get("pk") == "SEED" and "digest" in kwargs["Item"]
        saving["final"] = saving["final"] or final
        if final and not landed:
            raise errors[error]
        out = real_put(**kwargs)
        if final:
            raise errors[error]
        return out

    def get(**kwargs: Any) -> Any:
        if not readable and saving["final"] and kwargs["Key"] == {"pk": "SEED", "sk": "STATE"}:
            raise ReadTimeoutError(endpoint_url="https://dynamodb")
        return real_get(**kwargs)

    monkeypatch.setattr(seeder._t, "put_item", put)
    monkeypatch.setattr(seeder._t, "get_item", get)
    result = seeder.apply(parse_bundle(BUNDLE))
    if applied:
        assert result.errors[-1] == f"saving the seed state (saved; the call reported {error})"
        assert result.complete and not result.retry
    else:
        assert result.errors[-1].startswith(f"saving the seed state: {error}")
        assert result.retry and not result.complete
    if not readable:
        assert "the read-back failed: ReadTimeoutError" in result.errors[-1]


def test_a_partly_applied_bundle_whose_save_fails_is_retried_without_a_read_back(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], monkeypatch: pytest.MonkeyPatch
) -> None:
    seeder, _, _ = parts
    errors = _aws_errors()
    real_put = seeder._t.put_item

    def broken(bundle: Any, state: Any, result: Any) -> None:
        raise RuntimeError("a step failed")

    saves: list[str] = []

    def put(**kwargs: Any) -> Any:
        if kwargs["Item"].get("pk") == "SEED" and "digest" in kwargs["Item"]:
            saves.append(kwargs["Item"]["digest"])
            raise errors["InternalServerError"]
        return real_put(**kwargs)

    monkeypatch.setattr(seeder._t, "put_item", put)
    monkeypatch.setattr(seeder, "_apply", broken)
    monkeypatch.setattr(seeder, "_stored_digest", lambda: pytest.fail("no read-back for a partly applied bundle"))
    with pytest.raises(RuntimeError, match="a step failed"):
        seeder.apply(parse_bundle(BUNDLE))
    # The state was still saved, without the digest, so the next Seed applies the bundle again.
    assert saves == [""]


@pytest.mark.parametrize(
    ("code", "status", "transient"),
    [
        ("ThrottlingException", 400, True),
        ("TransactionConflictException", 400, True),
        ("ExpiredTokenException", 400, True),  # credentials that ran out late in a long run
        ("RequestTimeout", 408, True),
        ("RequestTimeoutException", 400, True),
        ("LimitExceededException", 400, True),
        ("ServiceUnavailable", 503, True),
        ("", 500, True),  # a 5xx with no listed code
        ("AccessDeniedException", 400, False),
        ("ValidationException", 400, False),
    ],
)
def test_seed_state_errors_are_sorted_into_retry_or_fail(code: str, status: int, transient: bool) -> None:
    from botocore.exceptions import ClientError

    from insights_radar.seed.bundle import _transient

    err = ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "PutItem")
    assert _transient(err) is transient


@pytest.mark.parametrize(
    "response",
    [
        {"Error": {"Code": "AccessDeniedException"}, "ResponseMetadata": {"HTTPStatusCode": 400}},
        {"Error": {"Code": "ValidationException"}, "ResponseMetadata": {"HTTPStatusCode": 400}},
    ],
)
def test_a_permanent_seed_state_error_fails_the_deploy(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], monkeypatch: pytest.MonkeyPatch, response: Any
) -> None:
    """Code review 9b23a61d: AccessDenied or a state item past 400 KB was swallowed as a retry the deploy never
    showed, and the next Seed read the bundle's own writes as an administrator's edits. Both now fail the deploy."""
    from botocore.exceptions import ClientError

    seeder, _, _ = parts
    real_put = seeder._t.put_item
    err = ClientError(response, "PutItem")

    def put(**kwargs: Any) -> Any:
        if kwargs["Item"].get("pk") == "SEED":
            raise err
        return real_put(**kwargs)

    monkeypatch.setattr(seeder._t, "put_item", put)
    with pytest.raises(ClientError) as raised:
        seeder.apply(parse_bundle(BUNDLE))
    assert raised.value is err

    def read(**kwargs: Any) -> Any:
        raise ClientError(response, "GetItem")

    monkeypatch.setattr(seeder._t, "get_item", read)
    with pytest.raises(ClientError):
        seeder.apply(parse_bundle(BUNDLE))


def test_a_permanent_save_error_after_a_failed_step_names_both(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Code review 532d3e40: the save's AccessDenied replaced the step failure, so the operator fixed the grant and
    only then met the step that broke. The save error now carries the step failure as its cause."""
    from botocore.exceptions import ClientError

    seeder, _, _ = parts
    real_put = seeder._t.put_item
    denied = ClientError(
        {"Error": {"Code": "AccessDeniedException"}, "ResponseMetadata": {"HTTPStatusCode": 400}}, "PutItem"
    )
    step = RuntimeError("a step failed")

    def put(**kwargs: Any) -> Any:
        if kwargs["Item"].get("pk") == "SEED":
            raise denied
        return real_put(**kwargs)

    def broken(bundle: Any, state: Any, result: Any) -> None:
        raise step

    monkeypatch.setattr(seeder._t, "put_item", put)
    monkeypatch.setattr(seeder, "_apply", broken)
    with pytest.raises(ClientError) as raised:
        seeder.apply(parse_bundle(BUNDLE))
    assert raised.value is denied and raised.value.__cause__ is step
    assert any("after a failed step: RuntimeError: a step failed" in n for n in getattr(raised.value, "__notes__", []))
    # Lambda reports only the outermost error, so the step failure is in the log with its traceback.
    logged = [r for r in caplog.records if r.exc_info and r.exc_info[1] is step]
    assert logged and logged[0].levelname == "ERROR"


def test_a_step_failure_survives_a_throttled_save(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Code review 7ada2148: a throttled save after a failed step must not swallow the step failure."""
    from botocore.exceptions import ClientError

    seeder, _, _ = parts
    real_put = seeder._t.put_item
    step = RuntimeError("a step failed")

    saves: list[int] = []

    def put(**kwargs: Any) -> Any:
        if kwargs["Item"].get("pk") == "SEED":
            saves.append(1)
            raise ClientError(
                {"Error": {"Code": "ThrottlingException"}, "ResponseMetadata": {"HTTPStatusCode": 400}}, "PutItem"
            )
        return real_put(**kwargs)

    def broken(bundle: Any, state: Any, result: Any) -> None:
        raise step

    monkeypatch.setattr(seeder._t, "put_item", put)
    monkeypatch.setattr(seeder, "_apply", broken)
    with pytest.raises(RuntimeError) as raised:
        seeder.apply(parse_bundle(BUNDLE))
    assert raised.value is step
    assert saves == [1]  # the save was tried
    assert not getattr(step, "__notes__", None)  # a transient save adds nothing to the step failure
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


@pytest.mark.parametrize("signal", [KeyboardInterrupt, SystemExit])
def test_an_interrupt_stays_an_interrupt_when_the_save_is_refused(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    signal: type[BaseException],
) -> None:
    """Code review 8d71fb11: a refused save after a KeyboardInterrupt or exit turned it into a ClientError."""
    from botocore.exceptions import ClientError

    seeder, _, _ = parts
    real_put = seeder._t.put_item
    denied = ClientError(
        {"Error": {"Code": "AccessDeniedException"}, "ResponseMetadata": {"HTTPStatusCode": 400}}, "PutItem"
    )

    def put(**kwargs: Any) -> Any:
        if kwargs["Item"].get("pk") == "SEED":
            raise denied
        return real_put(**kwargs)

    def interrupted(bundle: Any, state: Any, result: Any) -> None:
        raise signal

    monkeypatch.setattr(seeder._t, "put_item", put)
    monkeypatch.setattr(seeder, "_apply", interrupted)
    with pytest.raises(signal) as raised:
        seeder.apply(parse_bundle(BUNDLE))
    assert raised.value.__cause__ is None and raised.value.__context__ is denied
    # The refused save is only on record in the log, since the interrupt is what gets raised.
    assert any(r.levelname == "ERROR" and "while stopping" in r.getMessage() for r in caplog.records)


def test_a_messageless_step_failure_is_named_without_a_trailing_colon(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Code review ec0de420: the note for a step failure with no message names its type only."""
    from botocore.exceptions import ClientError

    seeder, _, _ = parts
    real_put = seeder._t.put_item
    denied = ClientError(
        {"Error": {"Code": "AccessDeniedException"}, "ResponseMetadata": {"HTTPStatusCode": 400}}, "PutItem"
    )

    def put(**kwargs: Any) -> Any:
        if kwargs["Item"].get("pk") == "SEED":
            raise denied
        return real_put(**kwargs)

    def broken(bundle: Any, state: Any, result: Any) -> None:
        raise RuntimeError()

    monkeypatch.setattr(seeder._t, "put_item", put)
    monkeypatch.setattr(seeder, "_apply", broken)
    with pytest.raises(ClientError) as raised:
        seeder.apply(parse_bundle(BUNDLE))
    notes = getattr(raised.value, "__notes__", [])
    assert any(n.endswith("after a failed step: RuntimeError") for n in notes), notes


def test_a_transaction_conflict_on_the_seed_state_save_is_retried(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], monkeypatch: pytest.MonkeyPatch
) -> None:
    """DynamoDB returns TransactionConflictException on a write to an item in a running transaction: the save of
    the seed state is settled like a throttle, not failed (code review 8d71fb11: GetItem never returns it)."""
    from botocore.exceptions import ClientError

    seeder, _, _ = parts
    real_put = seeder._t.put_item

    def put(**kwargs: Any) -> Any:
        nonlocal saved
        if kwargs["Item"].get("pk") == "SEED":
            saved = True
            raise ClientError(
                {"Error": {"Code": "TransactionConflictException"}, "ResponseMetadata": {"HTTPStatusCode": 400}},
                "PutItem",
            )
        return real_put(**kwargs)

    real_get = seeder._t.get_item
    saved = False
    read_backs: list[dict[str, Any]] = []

    def get(**kwargs: Any) -> Any:
        if saved and kwargs.get("Key", {}).get("pk") == "SEED":
            read_backs.append(kwargs)
        return real_get(**kwargs)

    monkeypatch.setattr(seeder._t, "put_item", put)
    monkeypatch.setattr(seeder._t, "get_item", get)
    result = seeder.apply(parse_bundle(BUNDLE))  # the save conflicts and nothing landed, so the read-back misses
    assert len(read_backs) == 1, "the bundle was applied in full, so the stored digest is read back once"
    assert result.retry and not result.complete
    assert result.errors[-1] == "saving the seed state: TransactionConflictException"


@pytest.mark.parametrize(
    "code", ["ExpiredToken", "Throttling", "RequestThrottled", "TooManyRequestsException", "SlowDown"]
)
def test_s3_names_for_a_passing_cause_are_retried(code: str) -> None:
    """S3 answers the bundle read with its own codes, some with a 400 status."""
    from botocore.exceptions import ClientError

    from insights_radar.seed.bundle import _transient

    assert _transient(ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": 400}}, "GetObject"))


@pytest.mark.parametrize("step", [KeyboardInterrupt, RuntimeError])
def test_a_bug_in_the_state_save_does_not_hide_the_step_failure(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
    monkeypatch: pytest.MonkeyPatch,
    step: type[BaseException],
) -> None:
    """A TypeError while saving is lasting, and the interrupt or step error is kept."""
    seeder, _, _ = parts

    def stopped(*_a: Any, **_k: Any) -> None:
        raise step("stopped")

    def broken(*_a: Any, **_k: Any) -> None:
        raise TypeError("not serialisable")

    monkeypatch.setattr(seeder, "_apply", stopped)
    monkeypatch.setattr(seeder, "_save_state", broken)
    with pytest.raises((step, TypeError)) as raised:
        seeder.apply(parse_bundle(BUNDLE))
    if step is KeyboardInterrupt:
        assert isinstance(raised.value, KeyboardInterrupt)
    else:
        assert isinstance(raised.value, TypeError) and isinstance(raised.value.__cause__, RuntimeError)
        assert hasattr(raised.value, "seed_result")


def _proposed(modules: ModuleRepository, address: str = "") -> Any:
    from insights_radar.modules.model import SourceType

    src = BUNDLE["sources"][0]
    return modules.propose_source(
        src["module"], "u-reader", "A reader's feed", SourceType(src["type"]), address or src["address"]
    )


def _seeder(parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any) -> tuple[Seeder, list[Any]]:
    _, modules, profile = parts
    rejected: list[Any] = []
    return Seeder(ops_table, modules, profile, on_reject=rejected.append), rejected


def test_the_seed_takes_over_a_readers_waiting_proposal_at_a_bundle_address(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any
) -> None:
    # Ported from Leo (b275bc3f M1 and after): a reader's proposal at the address kept the bundle's source out.
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    prop = _proposed(modules, "https://WWW.FederalRegister.gov/api/v1/documents.json")  # matched as add_source does
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["proposals_rejected"] == 1 and out["sources_added"] == 1 and out["errors"] == []
    rows = modules.list_sources("scout", consistent=True)
    mine = [s for s in rows if s.name == "Federal Register"]
    assert len(mine) == 1 and not mine[0].pending and mine[0].instruction == "BIS and USTR only"
    assert all(s.id != prop.id for s in rows)
    assert rejected == [
        {
            "module": "scout",
            "id": prop.id,
            "name": "A reader's feed",
            "type": "public_api",
            "proposed_by": "u-reader",
            "address": rejected[0]["address"],
            "scheme": "https",
            "port": None,
            "was": "waiting",
        }
    ]
    # In audit form, as the API's reject records it: the host, and a hash in place of the path.
    assert rejected[0]["address"].startswith("https://www.federalregister.gov (sha256:")
    assert "documents.json" not in rejected[0]["address"]


def test_an_approved_proposal_at_a_bundle_address_stays_the_managers(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any
) -> None:
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    prop = _proposed(modules)
    modules.decide_proposal("scout", prop.id, approve=True)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["proposals_rejected"] == 0 and out["sources_added"] == 0 and out["sources_skipped"] == 1
    assert rejected == [] and modules.get_source("scout", prop.id).name == "A reader's feed"


def test_a_full_module_keeps_the_readers_proposal_and_adds_the_source_later(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    prop = _proposed(modules)
    monkeypatch.setattr("insights_radar.modules.repository.MAX_SOURCES", 0)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["proposals_rejected"] == 0 and out["retry"] and len(out["errors"]) == 1  # refused before any match
    assert modules.get_source("scout", prop.id).pending and rejected == []
    monkeypatch.undo()
    again = seeder.apply(parse_bundle(BUNDLE)).to_public()  # the same bundle: not marked applied before
    assert again["proposals_rejected"] == 1 and again["sources_added"] == 1


def test_a_proposal_approved_while_the_seed_ran_stays_the_managers(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from insights_radar.core.errors import ConflictError

    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    prop = _proposed(modules)
    real, real_delete = modules.decide_proposal, modules.delete_unreviewed

    def manager_first(slug: str, sid: str) -> Any:
        real(slug, sid, approve=True)  # a manager's approval lands first
        with pytest.raises(ConflictError):  # the real condition refuses an approved one (code review 5db4bbe1 LOW-2)
            real_delete(slug, sid)
        raise ConflictError("a manager has reviewed this source", {"code": "source_reviewed"})

    monkeypatch.setattr(modules, "delete_unreviewed", manager_first)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["proposals_rejected"] == 0 and out["sources_added"] == 0 and rejected == []
    assert not modules.get_source("scout", prop.id).pending


def test_a_proposal_rejected_by_a_manager_while_the_seed_ran_is_theirs_to_record(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    _proposed(modules)
    real, real_delete = modules.decide_proposal, modules.delete_unreviewed

    def manager_first(slug: str, sid: str) -> Any:
        real(slug, sid, approve=False)
        return real_delete(slug, sid)  # the real delete finds it gone (NotFoundError)

    monkeypatch.setattr(modules, "delete_unreviewed", manager_first)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["proposals_rejected"] == 0 and out["sources_added"] == 1 and rejected == []


def test_the_takeover_leaves_the_proposal_when_the_module_has_no_room_for_the_bundles(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The address matched, but no room is left for the bundle's source once the proposal goes: it stays.
    import types

    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    prop = _proposed(modules)
    monkeypatch.setattr("insights_radar.seed.bundle.module_repository", types.SimpleNamespace(MAX_SOURCES=0))
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["retry"] and any("module is full" in e for e in out["errors"]) and rejected == []
    assert modules.get_source("scout", prop.id).pending


def test_an_auto_approved_proposal_no_manager_reviewed_is_taken_over_too(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any
) -> None:
    # Security review 980617f9 L1: with auto-approval on, a reader's proposal went live and claimed the address.
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    modules.set_auto_approve("scout", True)
    prop = _proposed(modules)
    assert prop.auto_approved and not prop.pending
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["proposals_rejected"] == 1 and out["sources_added"] == 1
    (row,) = [
        s for s in modules.list_sources("scout", consistent=True) if address_key(s.address) == address_key(prop.address)
    ]
    assert row.id != prop.id and row.instruction == "BIS and USTR only" and not row.auto_approved
    assert rejected[0]["was"] == "auto_approved"
    assert modules.proposals_state("scout") == {"auto_approve": True, "paused": False}
    live = ops_table.get_item(Key={"pk": "MODULE#scout", "sk": "PROPOSALS"})["Item"]["live"]
    assert live == 0  # its share given back by the delete


def test_an_auto_approved_proposal_a_manager_gave_an_instruction_stays_theirs(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any
) -> None:
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    modules.set_auto_approve("scout", True)
    prop = _proposed(modules)
    modules.update_source("scout", prop.id, {"instruction": "Only the BIS rules"})
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["proposals_rejected"] == 0 and out["sources_skipped"] == 1 and rejected == []
    assert modules.get_source("scout", prop.id).instruction == "Only the BIS rules"


def test_a_bundle_source_that_cannot_be_stored_leaves_the_readers_proposal(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any
) -> None:
    # Code review 980617f9 #1: the seed rejected the proposal, then the add failed validation: both were lost.
    from insights_radar.modules.model import SOURCE_INSTRUCTION_MAX

    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    prop = _proposed(modules)
    bad = {**BUNDLE, "sources": [{**BUNDLE["sources"][0], "instruction": "x" * (SOURCE_INSTRUCTION_MAX + 1)}]}
    out = seeder.apply(parse_bundle(bad)).to_public()
    assert out["proposals_rejected"] == 0 and len(out["errors"]) == 1 and rejected == []
    assert modules.get_source("scout", prop.id).pending


def test_a_full_module_that_already_has_the_address_is_not_retried(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 980617f9 #4: a module at its cap made every deploy apply the bundle again.
    from insights_radar.modules.model import SourceType

    seeder, modules, _ = parts
    src = BUNDLE["sources"][0]
    modules.add_source(src["module"], "Mine", SourceType(src["type"]), src["address"])
    monkeypatch.setattr("insights_radar.modules.repository.MAX_SOURCES", 1)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["retry"] is False and out["errors"] == [] and out["sources_skipped"] == 1
    assert seeder.apply(parse_bundle(BUNDLE)).to_public()["profile"] == "unchanged"  # marked applied


def test_a_proposal_put_back_while_the_seed_added_its_source_is_retried(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 980617f9 #5: a reader re-proposing in that window made the address the reader's for good.
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    _proposed(modules)
    real = modules.delete_unreviewed

    def put_back(slug: str, sid: str) -> Any:
        out = real(slug, sid)
        _proposed(modules)  # the reader again, before the seed's add
        return out

    monkeypatch.setattr(modules, "delete_unreviewed", put_back)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["retry"] is True and any("came back" in e for e in out["errors"]) and len(rejected) == 1
    monkeypatch.undo()
    again = seeder.apply(parse_bundle(BUNDLE)).to_public()  # not an administrator's: taken over this time
    assert again["proposals_rejected"] == 1 and again["sources_added"] == 1


def _auto_approved(parts: tuple[Seeder, ModuleRepository, ProfileRepository]) -> Any:
    _, modules, _ = parts
    modules.set_auto_approve("scout", True)
    prop = _proposed(modules)
    assert prop.auto_approved and not prop.pending
    return prop


@pytest.mark.parametrize("edit", [{"enabled": False}, {"name": "Kept by the desk"}], ids=["switched-off", "renamed"])
def test_an_auto_approved_source_a_manager_edited_in_any_way_stays_theirs(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, edit: dict[str, Any]
) -> None:
    # Code review 97e84332 M-1: only an instruction counted as a review, so a manager's switch-off was undone.
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    prop = _auto_approved(parts)
    modules.update_source("scout", prop.id, edit)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["proposals_rejected"] == 0 and out["sources_skipped"] == 1 and rejected == []
    kept = modules.get_source("scout", prop.id)
    assert all(getattr(kept, k) == v for k, v in edit.items())


def test_a_managers_save_racing_the_seeds_takeover_wins(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 97e84332 M-2: the delete had no condition, so an instruction saved after the seed's read was lost.
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    prop = _auto_approved(parts)
    real = modules.delete_unreviewed

    def reviewed_first(slug: str, sid: str) -> Any:
        modules.update_source(slug, sid, {"instruction": "Only the BIS rules"})  # the manager, after the list
        return real(slug, sid)

    monkeypatch.setattr(modules, "delete_unreviewed", reviewed_first)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["proposals_rejected"] == 0 and out["sources_skipped"] == 1 and rejected == []
    assert modules.get_source("scout", prop.id).instruction == "Only the BIS rules"
    assert out["retry"] is False


def test_a_delete_that_beat_the_seed_is_not_counted_as_the_seeds(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 97e84332 L-1: the seed audited a removal a manager made.
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    _auto_approved(parts)
    real = modules.delete_unreviewed

    def deleted_first(slug: str, sid: str) -> Any:
        modules.delete_source(slug, sid)  # the manager, after the list
        return real(slug, sid)

    monkeypatch.setattr(modules, "delete_unreviewed", deleted_first)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["proposals_rejected"] == 0 and rejected == [] and out["sources_added"] == 1


def test_a_reader_reproposing_after_a_managers_decision_is_retried(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 97e84332 L-2: a manager rejected it first, the reader proposed again, and the seed kept the new
    # proposal as an administrator's source for good.
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    prop = _proposed(modules)
    real, real_delete = modules.decide_proposal, modules.delete_unreviewed

    def manager_first(slug: str, sid: str) -> Any:
        real(slug, sid, False)  # the manager's Reject, after the seed's list
        _proposed(modules)  # and the reader again
        return real_delete(slug, sid)  # the listed one is gone (NotFoundError)

    monkeypatch.setattr(modules, "delete_unreviewed", manager_first)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["retry"] is True and any("came back while the seed took it over" in e for e in out["errors"])
    assert rejected == [] and all(s.id != prop.id for s in modules.list_sources("scout", consistent=True))
    monkeypatch.undo()
    again = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert again["proposals_rejected"] == 1 and again["sources_added"] == 1


def test_an_administrators_source_added_while_the_seed_took_one_over_is_theirs(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 97e84332 N-2: any source in that window was reported as a reader's and retried.
    from insights_radar.modules.model import SourceType

    _, modules, _ = parts
    seeder, _rejected = _seeder(parts, ops_table)
    _proposed(modules)
    real = modules.delete_unreviewed
    src = BUNDLE["sources"][0]

    def admin_meanwhile(slug: str, sid: str) -> Any:
        out = real(slug, sid)
        modules.add_source(slug, "The desk's", SourceType(src["type"]), src["address"])
        return out

    monkeypatch.setattr(modules, "delete_unreviewed", admin_meanwhile)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["retry"] is False and out["errors"] == [] and out["sources_skipped"] == 1


@pytest.mark.parametrize("auto", [False, True], ids=["waiting", "auto_approved"])
def test_a_reader_cannot_bring_back_a_bundle_source_a_manager_deleted(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, auto: bool
) -> None:
    # Security review 01946b9c M-1: re-checking an administrator's address let a reader's new proposal undo the
    # manager's delete on the next changed bundle. The proposal is handled like any other (code review 936dfb51
    # LOW-4, 5db4bbe1 NIT-3): live at once under auto-approval, otherwise waiting.
    from insights_radar.modules.model import SourceType

    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    src = BUNDLE["sources"][0]
    mine = modules.add_source(src["module"], "The desk's", SourceType(src["type"]), src["address"])
    assert seeder.apply(parse_bundle(BUNDLE)).to_public()["sources_skipped"] == 1
    modules.delete_source(src["module"], mine.id)  # the manager drops it
    modules.set_auto_approve(src["module"], auto)
    prop = _proposed(modules)  # and a reader proposes the address
    assert modules.get_source(src["module"], prop.id).pending is not auto
    out = seeder.apply(parse_bundle({**BUNDLE, "description": "a later bundle"})).to_public()
    assert out["sources_skipped"] == 1 and out["sources_added"] == 0 and out["proposals_rejected"] == 0
    assert rejected == [] and [s.id for s in modules.list_sources(src["module"], consistent=True)] == [prop.id]


def test_an_address_that_empties_while_the_seed_adds_is_retried(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Security review 01946b9c L-2: a re-proposal a manager rejected inside the add window left the address
    # recorded as an administrator's, so the bundle's source was never added.
    from insights_radar.core.errors import ConflictError

    _, modules, _ = parts
    seeder, _rejected = _seeder(parts, ops_table)
    _proposed(modules)
    real_add = modules.add_source
    calls = {"n": 0}

    def gone_again(*args: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:  # the add after the takeover: a re-proposal came and went
            raise ConflictError("duplicate", {"code": "duplicate_source"})
        return real_add(*args, **kw)

    monkeypatch.setattr(modules, "add_source", gone_again)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["retry"] is True and any("went away while the seed" in e for e in out["errors"])  # 936dfb51 NIT-1
    monkeypatch.undo()
    again = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert again["sources_added"] == 1


def test_an_administrators_source_kept_as_existing_stays_skipped_on_a_later_bundle(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any
) -> None:
    from insights_radar.modules.model import SourceType

    seeder, modules, _ = parts
    src = BUNDLE["sources"][0]
    mine = modules.add_source(src["module"], "The desk's", SourceType(src["type"]), src["address"])
    assert seeder.apply(parse_bundle(BUNDLE)).to_public()["sources_skipped"] == 1
    out = seeder.apply(parse_bundle({**BUNDLE, "description": "a later bundle"})).to_public()
    assert out["sources_skipped"] == 1 and out["sources_added"] == 0
    assert modules.get_source("scout", mine.id).name == "The desk's"


def test_a_full_module_takes_over_an_auto_approved_source_at_the_bundle_address(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 97e84332 L-4: the reader's own place is freed by its delete, so a full module still takes it over.
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    _auto_approved(parts)
    live = sum(1 for s in modules.list_sources("scout", consistent=True) if not s.pending)
    monkeypatch.setattr("insights_radar.modules.repository.MAX_SOURCES", live)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["proposals_rejected"] == 1 and out["sources_added"] == 1 and out["retry"] is False
    assert len(rejected) == 1


def test_a_rename_racing_the_seeds_takeover_keeps_the_source(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 01946b9c LOW-4: only the `reviewed` marker in the delete's condition catches a rename after the
    # seed's list (an instruction is caught by the instruction clause as well).
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    prop = _auto_approved(parts)
    real = modules.delete_unreviewed

    def renamed_first(slug: str, sid: str) -> Any:
        modules.update_source(slug, sid, {"name": "Kept by the desk"})
        return real(slug, sid)

    monkeypatch.setattr(modules, "delete_unreviewed", renamed_first)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["proposals_rejected"] == 0 and out["sources_skipped"] == 1 and rejected == []
    assert modules.get_source("scout", prop.id).name == "Kept by the desk"


def test_an_auto_approved_reproposal_after_a_managers_delete_is_retried(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 01946b9c LOW-4: the delete_unreviewed -> NotFound -> another reader's row path.
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    _auto_approved(parts)
    real = modules.delete_unreviewed

    def manager_first(slug: str, sid: str) -> Any:
        modules.delete_source(slug, sid)  # the manager's delete, after the seed's list
        _proposed(modules)  # and the reader again, auto-approved
        return real(slug, sid)

    monkeypatch.setattr(modules, "delete_unreviewed", manager_first)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["retry"] is True and rejected == [] and out["proposals_rejected"] == 0
    monkeypatch.undo()
    again = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert again["proposals_rejected"] == 1 and again["sources_added"] == 1


def test_a_reviewed_source_is_left_without_trying_the_delete(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 01946b9c LOW-2: the list now shows the marker, so a reviewed row costs no delete attempt.
    _, modules, _ = parts
    seeder, _rejected = _seeder(parts, ops_table)
    prop = _auto_approved(parts)
    modules.update_source("scout", prop.id, {"name": "Kept by the desk"})
    assert modules.get_source("scout", prop.id).reviewed is True

    def never(*_: Any) -> Any:
        raise AssertionError("not tried")

    monkeypatch.setattr(modules, "delete_unreviewed", never)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["sources_skipped"] == 1 and out["retry"] is False


def test_a_duplicate_whose_source_is_gone_by_the_takeover_is_retried(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 01946b9c LOW-1: nothing at the address any more was recorded as an administrator's for good.
    from insights_radar.core.errors import ConflictError

    seeder, modules, _ = parts
    real_add = modules.add_source
    calls = {"n": 0}

    def duplicate_once(*args: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConflictError("duplicate", {"code": "duplicate_source"})  # a source there, deleted at once
        return real_add(*args, **kw)

    monkeypatch.setattr(modules, "add_source", duplicate_once)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["retry"] is True and any("went away" in e for e in out["errors"]) and out["sources_skipped"] == 0
    monkeypatch.undo()
    assert seeder.apply(parse_bundle(BUNDLE)).to_public()["sources_added"] == 1


@pytest.mark.parametrize("during", [False, True], ids=["edited_before_the_seed", "edited_during_the_seed"])
def test_a_waiting_proposal_a_manager_edited_stays_until_decided(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository],
    ops_table: Any,
    monkeypatch: pytest.MonkeyPatch,
    during: bool,
) -> None:
    # Security review 936dfb51 LOW-2: the seed's reject deleted a waiting proposal a manager had just edited.
    # Code review 5db4bbe1 LOW-1: the address was then recorded as an administrator's for good, so after the
    # manager's Reject the bundle never added its source.
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    prop = _proposed(modules)
    real = modules.delete_unreviewed
    module = BUNDLE["sources"][0]["module"]

    def edited_first(slug: str, sid: str) -> Any:
        modules.update_source(slug, sid, {"name": "Kept by the desk"})  # the manager, after the seed's list
        return real(slug, sid)

    def never(slug: str, sid: str) -> Any:
        raise AssertionError("a reviewed proposal is not deleted")

    if not during:
        modules.update_source(module, prop.id, {"name": "Kept by the desk"})
    monkeypatch.setattr(modules, "delete_unreviewed", edited_first if during else never)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["proposals_rejected"] == 0 and out["sources_skipped"] == 0 and rejected == []
    assert out["retry"] is True and any("a manager is reviewing" in e for e in out["errors"])
    kept = modules.get_source(module, prop.id)
    assert kept.pending and kept.name == "Kept by the desk"
    monkeypatch.undo()
    modules.decide_proposal(module, prop.id, False)  # the manager rejects it
    again = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert again["sources_added"] == 1 and again["proposals_rejected"] == 0 and again["retry"] is False


def test_a_proposal_a_manager_edited_then_approved_is_theirs(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any
) -> None:
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    prop = _proposed(modules)
    module = BUNDLE["sources"][0]["module"]
    modules.update_source(module, prop.id, {"name": "Kept by the desk"})
    assert seeder.apply(parse_bundle(BUNDLE)).to_public()["retry"] is True
    modules.decide_proposal(module, prop.id, True)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["sources_skipped"] == 1 and out["retry"] is False and rejected == []


def test_the_seed_audits_the_waiting_proposal_as_it_was_deleted(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any
) -> None:
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    prop = _proposed(modules)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["proposals_rejected"] == 1 and rejected[0]["id"] == prop.id and rejected[0]["was"] == "waiting"
    assert ops_table.get_item(Key={"pk": "MODULE#scout", "sk": "PROPOSALS"})["Item"]["waiting"] == 0


def test_a_delete_that_fails_on_an_unchanged_readers_source_is_retried(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Code review 936dfb51 LOW-1: a conditional delete failing with nothing visible changed recorded the reader's
    # source as an administrator's for good.
    from insights_radar.core.errors import ConflictError

    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    prop = _auto_approved(parts)

    def refuse(slug: str, sid: str) -> Any:
        raise ConflictError("a manager has reviewed this source", {"code": "source_reviewed"})

    monkeypatch.setattr(modules, "delete_unreviewed", refuse)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["retry"] is True and out["sources_skipped"] == 0 and rejected == []
    assert any("could not be taken over" in e for e in out["errors"])
    assert modules.get_source("scout", prop.id).auto_approved
    monkeypatch.undo()
    again = seeder.apply(parse_bundle(BUNDLE)).to_public()  # the digest was not saved: the next deploy takes it over
    assert again["proposals_rejected"] == 1 and again["retry"] is False


# Code review 8a6e0d40 LOW-1: the add branch's edited-waiting arm.


def test_a_proposal_put_back_and_edited_while_the_seed_added_waits_for_the_decision(
    parts: tuple[Seeder, ModuleRepository, ProfileRepository], ops_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, modules, _ = parts
    seeder, rejected = _seeder(parts, ops_table)
    _proposed(modules)
    real = modules.delete_unreviewed
    back: list[Any] = []

    def put_back(slug: str, sid: str) -> Any:
        out = real(slug, sid)
        back.append(_proposed(modules))  # the reader again, before the seed's add
        modules.update_source(slug, back[0].id, {"name": "Kept by the desk"})  # and a manager edits it
        return out

    monkeypatch.setattr(modules, "delete_unreviewed", put_back)
    out = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert out["retry"] is True and any("came back" in e for e in out["errors"]) and len(rejected) == 1
    assert out["sources_skipped"] == 0
    monkeypatch.undo()
    module = BUNDLE["sources"][0]["module"]
    modules.decide_proposal(module, back[0].id, False)
    again = seeder.apply(parse_bundle(BUNDLE)).to_public()
    assert again["sources_added"] == 1 and again["retry"] is False
