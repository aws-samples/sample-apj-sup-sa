# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""The audit row's details stay readable when JSON escapes a reader's non-ASCII text six-fold."""

import json

import pytest

from insights_radar.audit.log import DETAILS_MAX, _details_json, _level


def test_two_long_non_ascii_strings_are_clipped_harder_not_dropped() -> None:
    # Code review 7709facb L1: after the 200-character clip, two such strings still came to about 2,400 characters
    # and the row kept only the marker, losing the proposer with them.
    details = {"name": "\u00e9" * 200, "address": "https://" + "\u00e9" * 300, "proposed_by": "u-viewer", "bulk": True}
    body = _details_json(details)
    out = json.loads(body)
    assert len(body) <= DETAILS_MAX and "truncated" not in out
    assert out["proposed_by"] == "u-viewer" and out["bulk"] is True
    assert out["name"] == "\u00e9" * 60 and out["address"] == ("https://" + "\u00e9" * 300)[:60]


def test_a_row_the_first_clip_fits_keeps_200_characters() -> None:
    details = {"name": "\u00e9" * 120, "address": "\u00e9" * 300}
    out = json.loads(_details_json(details))
    assert out["name"] == "\u00e9" * 120 and out["address"] == "\u00e9" * 200


def test_many_long_values_keep_their_keys_and_only_a_structure_too_big_gives_the_marker() -> None:
    # Code review 43e7fee6 L2: the last pass fits by construction, so 30 kept keys now keep a prefix each.
    body = _details_json({f"k{i}": "\u00e9" * 300 for i in range(60)})
    out = json.loads(body)
    assert len(body) <= DETAILS_MAX and "truncated" not in out and len(out) == 30
    assert all(v and set(v) == {"\u00e9"} for v in out.values())
    many = {f"k{i:02d}" + "x" * 60: "v" for i in range(60)}  # the keys alone pass the cap
    marker = json.loads(_details_json(many))
    assert marker["truncated"] is True and len(marker["keys"]) == 20


def test_a_clipped_address_keeps_its_hash() -> None:
    # Code review 43e7fee6 L1: the clip cut the sha256 tail, the only part that ties the row to the address.
    from insights_radar.core.urls import UrlGuard

    # Labels of at most 63 characters in IDNA, as DNS allows; the site and the label left of it are kept whole
    # (security review portleo2 LOW-1, portleo3 LOW-2), so the form is still long.
    address = UrlGuard.audit_form("https://" + ".".join(["\u00e9" * 20] * 8) + ".com/f")
    assert len(address) > 60 and address.endswith(")") and address.startswith("https://\u2026.")
    # Enough long names to reach the last pass, where the address itself is cut (code review portleo L3).
    details = {"address": address, "proposed_by": "u" * 40, **{f"n{i:02d}": "\u00e9" * 200 for i in range(30)}}
    body = _details_json(details)
    out = json.loads(body)
    assert len(body) <= DETAILS_MAX and "truncated" not in out and out["proposed_by"] == "u" * 40
    assert out["address"] != address and out["address"].endswith(address[-22:])
    assert out["address"].startswith("https://\u2026." + "\u00e9" * 6)  # the head is cut, never dropped


def test_a_long_non_ascii_host_keeps_part_of_its_host_when_the_last_pass_clips_it() -> None:
    # Code review portleo L1: the tail was reserved twice, so the head got level - 22 and lost the whole host.
    from insights_radar.core.urls import UrlGuard

    address = UrlGuard.audit_form("https://" + "\u00e9" * 40 + ".com")
    body = _details_json({"address": address, **{f"n{i:02d}": "n" * 150 for i in range(48)}})
    out = json.loads(body)
    assert len(body) <= DETAILS_MAX and out["address"].endswith(address[-22:])
    assert out["address"].startswith("https://\u00e9"), out["address"]


def test_a_long_subdomain_keeps_its_registrable_domain_in_the_audit_form() -> None:
    # Security review portleo LOW-1: the left-hand clip showed https://docs.aws.amazon.com.reports.i... for an
    # attacker's host; the right end is kept instead.
    from insights_radar.core.urls import UrlGuard

    # With or without a trailing dot, which origin() once kept and site() dropped (code review portleo3 L1).
    for dot in ("", "."):
        form = UrlGuard.audit_form(f"https://docs.aws.amazon.com.reports.internal-wiki.attacker.example{dot}/feed")
        origin = form.split(" (sha256:")[0]
        assert origin == "https://\u2026.internal-wiki.attacker.example" and "amazon" not in origin


def test_a_long_unicode_host_is_cut_by_label_count() -> None:
    # Code review portleo5 L3: site() is now in ASCII form, so the cut counts labels; a suffix match on the
    # Unicode origin would stop cutting such hosts.
    from insights_radar.core.urls import UrlGuard

    form = UrlGuard.audit_form("https://" + "\u00e9" * 20 + ".bbbbbbbbbb.c.c.c.c.c.b\u00fccher.example/x")
    assert form.split(" (sha256:")[0] == "https://\u2026.c.c.c.c.c.b\u00fccher.example"


def test_the_audit_form_cuts_only_at_a_dot_and_never_inside_the_site() -> None:
    # Security review portleo2 LOW-1: a cut inside a label showed two owners' hosts the same.
    from insights_radar.core.urls import UrlGuard

    def origin(url: str) -> str:
        return UrlGuard.audit_form(url).split(" (sha256:")[0]

    for one, two in (
        ("https://averyveryverylongcompanyname-insights.com", "https://zaveryveryverylongcompanyname-insights.com"),
        ("https://aws-samples-reports-x.github.io", "https://evil-aws-samples-reports-x.github.io"),
        # A shared host site() does not list: the owner's label left of it is kept (security review portleo3 LOW-2).
        (
            "https://averyverylongcompanyname-insights.workers.dev",
            "https://zaveryverylongcompanyname-insights.workers.dev",
        ),
    ):
        assert origin(one) != origin(two) and origin(one) == one and origin(two) == two
    assert origin("https://a.bb.ccc.dddddddddddddd.example.com/x") == "https://\u2026.dddddddddddddd.example.com"
    ip = "2001:db8:1234:5678:9abc:def0:1234:5678"
    assert origin(f"https://[{ip}]/x") == f"https://[{ip}]"  # an IP literal is never cut


def test_a_host_holding_a_path_is_refused_and_never_written_to_an_audit_row() -> None:
    # Security review portleo2 MEDIUM-1: urlparse ends a host only at / ? #, so a backslash or %2F kept a
    # webhook's secret in the "host", and the right-hand clip wrote it to the row.
    from insights_radar.core.urls import REDACTED, UrlGuard

    for url in (
        "https://hooks.slack.com\\services\\T0AB12CD\\B0AB12CD\\Xq9TokenSecretValue24ch",
        "https://api.example.com%2Fv1%2Fkey%2Fsk-live-abcdef123456",
        "https://api.telegram.org\\bot123456-AAHsecret",
    ):
        assert UrlGuard.reason(url) == "URL host contains invalid characters", url
        assert UrlGuard.origin(url) == REDACTED
        form = UrlGuard.audit_form(url)
        assert "ecret" not in form and "sk-live" not in form and "\\" not in form and "%" not in form
    assert UrlGuard.reason("https://b\u00fccher.example/feed") is None  # letters of any script stay allowed
    # An IPv6 zone ID takes any text past the host check (security review portleo3 LOW-1).
    for url in (
        "https://[2606:4700::1%Xq9TokenSecretValue24ch\\services\\T0]/f",
        "https://[2606:4700::1%25Xq9TokenSecretValue24ch]/f",
    ):
        assert UrlGuard.reason(url) == "URL host must not have a zone ID", url
        assert UrlGuard.origin(url) == REDACTED and "ecret" not in UrlGuard.audit_form(url)


def test_a_hash_followed_by_a_newline_is_not_taken_for_a_hash_tail() -> None:
    # "$" matched before a final newline, so a value ending "(sha256:...)\n" lost its newline when clipped.
    text = "x" * 300 + " (sha256:0123456789ab)\n"
    body = _details_json({f"k{i}": text for i in range(12)})
    assert len(body) <= DETAILS_MAX and all(not v.endswith(")") for v in json.loads(body).values())


def test_the_marker_row_of_long_emoji_keys_stays_within_the_cap() -> None:
    # Code review portleo M1: 20 keys of 40 emoji came to about 9,600 characters as JSON.
    body = _details_json({f"{chr(0x1F600) * 40}{i:02d}": "v" for i in range(60)})
    marker = json.loads(body)
    assert len(body) <= DETAILS_MAX and marker["truncated"] is True and len(marker["keys"]) == 20
    keys = marker["keys"]
    # Each name is at most 40 JSON characters, and a cut name keeps a hash so twenty cut names stay distinct
    # (code review portleo2 L1).
    assert len(set(keys)) == 20 and all(len(json.dumps(k)) - 2 <= 40 and "~" in k for k in keys)


def test_a_source_update_of_long_emoji_names_keeps_its_fields_and_hashes() -> None:
    # Code review 43e7fee6 L2: emoji escape to 12 characters, and a source.update carries four long strings.
    from insights_radar.core.urls import UrlGuard

    before = UrlGuard.audit_form("https://" + "\U0001f600" * 60 + ".com")
    details = {
        "fields": ["name", "address"],
        "name": {"before": "\U0001f600" * 120, "after": "\U0001f600" * 119},
        "address": {"before": before, "after": UrlGuard.audit_form("https://" + "\u00e9" * 60)},
    }
    body = _details_json(details)
    out = json.loads(body)
    assert len(body) <= DETAILS_MAX and "truncated" not in out and out["fields"] == ["name", "address"]
    assert out["address"]["before"].endswith(before[-22:]) and out["name"]["before"].startswith("\U0001f600")


def test_the_last_pass_leaves_numbers_flags_and_deep_maps_as_they_are() -> None:
    details = {"count": 7, "ok": True, "none": None, "deep": {"a": {"b": {"c": {"d": {"e": 1}}}}}}
    details |= {f"s{i}": "\u00e9" * 300 for i in range(10)}
    out = json.loads(_details_json(details))
    assert out["count"] == 7 and out["ok"] is True and out["none"] is None and "truncated" not in out
    assert out["deep"]["a"]["b"]["c"] == "... 1 keys"


def test_a_row_of_hashes_that_cannot_fit_gives_the_marker() -> None:
    # Each address keeps its 22-character hash, so 300 of them pass the cap whatever the budget.
    from insights_radar.core.urls import UrlGuard

    details = {f"k{i}": [UrlGuard.audit_form(f"https://h{i}-{j}.example.com/") for j in range(10)] for i in range(30)}
    assert json.loads(_details_json(details))["truncated"] is True


def test_short_ids_and_digests_stay_whole_beside_many_long_names() -> None:
    # Code review de478c75 L2: an equal share cut the proposer and 16-character digests to 10 characters and gave
    # the names nothing, in a row 1,321 characters under the cap. Short strings stay whole, the names share the rest.
    details = {
        "proposed_by": "u-0123456789abcdef",
        "instructions_sha256": {"before": "a" * 16, "after": "b" * 16},
        **{f"names{i:02d}": ["n" * 120] * 10 for i in range(12)},
    }
    body = _details_json(details)
    row = json.loads(body)
    assert len(body) <= DETAILS_MAX and len(body) > DETAILS_MAX - 200  # the room is used, not left over
    assert row["proposed_by"] == "u-0123456789abcdef"
    assert row["instructions_sha256"] == {"before": "a" * 16, "after": "b" * 16}
    assert all(name for i in range(12) for name in row[f"names{i:02d}"])  # every name keeps a prefix


def test_the_level_shares_what_short_strings_leave_and_keeps_everything_when_it_fits() -> None:
    # Code review a48e2c10 L2: the fall-through was never reached from _details_json.
    assert _level([5, 50, 50], 40) == 17  # 5 whole, the two long ones share 35
    assert _level([1, 2], 10) == 10  # both fit whole
    assert _level([], 7) == 7


def test_a_long_host_s_clipped_address_is_kept_whole_beside_long_names() -> None:
    # Code review a48e2c10 N1: a clipped address JSON writes in 65 characters, one past the short limit, and its
    # hash tail was reserved twice, so its origin went first, often down to the bare tail.
    from insights_radar.core.urls import UrlGuard

    address = UrlGuard.audit_form("https://" + "h" * 31 + ".com/feed")  # a site, kept whole
    assert len(json.dumps(address)) - 2 == 65
    row = json.loads(_details_json({"address": address, **{f"n{i:02d}": ["n" * 150] * 10 for i in range(12)}}))
    assert row["address"] == address


def test_seeded_random_rows_never_pass_the_cap() -> None:
    # Code review portleo M1 came from a fuzz: escape-heavy values, emoji keys and real audit forms together.
    import random

    from insights_radar.core.urls import UrlGuard

    alphabet = ["a", "\u00e9", "\U0001f600", "\n", '"', "\\", "\ud800", " ", " (sha256:0123456789ab)"]
    rng = random.Random(7)

    def text(n: int) -> str:
        return "".join(rng.choice(alphabet) for _ in range(n))

    seen = {"whole": 0, "clipped": 0, "marker": 0}
    for _ in range(300):
        row: dict[str, object] = {}
        for i in range(rng.randint(1, 45)):
            kind = rng.random()
            key = f"k{i}" if kind < 0.6 else ("x" * rng.randint(1, 70) if kind < 0.8 else "\U0001f600" * 40 + str(i))
            pick = rng.random()
            if pick < 0.4:
                row[key] = text(rng.randint(0, 400))
            elif pick < 0.7:
                row[key] = [text(rng.randint(0, 200)) for _ in range(rng.randint(0, 15))]
            elif pick < 0.85:
                row[key] = UrlGuard.audit_form("https://" + text(rng.randint(1, 120)) + ".com/x")
            else:
                row[key] = {"before": text(300), "n": rng.randint(0, 10**9)}
        body = _details_json(row)
        out = json.loads(body)
        assert len(body) <= DETAILS_MAX and isinstance(out, dict)
        seen["marker" if out.get("truncated") is True else "whole" if out == row else "clipped"] += 1
    # The rows reach every outcome, so the cap is checked on each path (code review portleo2 L2).
    assert all(seen.values()), seen


def test_a_last_pass_that_misjudges_its_room_falls_back_to_the_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    # Security review portleo2 NIT-1: the last pass is checked against the cap, not trusted to fit.
    from insights_radar.audit import log

    monkeypatch.setattr(log, "_level", lambda _widths, _room: 10_000)
    body = _details_json({f"n{i:02d}": "\u00e9" * 200 for i in range(30)})
    assert len(body) <= DETAILS_MAX and json.loads(body)["truncated"] is True
