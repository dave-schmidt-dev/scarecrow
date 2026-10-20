"""REAL-ROUTE M5: one picker row per top-level app, helpers folded into it.

The identifiers below come from the M1 hardware receipt's observed HAL rows
(Slack: a parent plus ``.helper`` processes); paths and the unobserved-parent case
are synthetic. The picker keeps selecting top-level apps; the routing set that the
tap receives (and reads back) is the parent plus every observed helper inside it.
"""

from types import SimpleNamespace

import pytest

from scarecrow.audio_app_inventory import AppObservation, AudioAppInventory
from scarecrow.capture_preferences import CapturePreferences
from scarecrow.tap_routing import SelfIdentityProof, TapIdentity, compile_description
from scarecrow.tap_routing_binding import strict_process_observations
from tests.test_audio_app_inventory import ProcessAPI

SLACK = "com.tinyspeck.slackmacgap"
SLACK_HELPER = "com.tinyspeck.slackmacgap.helper"


def _slack_rows(parent_observed=True):
    def row(bundle_id, pid, active):
        return AppObservation(
            bundle_id,
            pid,
            output_active=active,
            app_bundle_id=SLACK,
            app_name="Slack",
        )

    rows = [row(SLACK_HELPER, 61709, False), row(SLACK_HELPER, 61710, True)]
    return [*rows, row(SLACK, 61698, False)] if parent_observed else rows


def test_helpers_fold_into_one_top_level_row_with_merged_activity():
    inventory = AudioAppInventory(lambda: [*_slack_rows(), AppObservation("com.x", 9)])
    apps = inventory.refresh()["apps"]
    assert [a["bundle_id"] for a in apps] == [SLACK, "com.x"]
    slack = apps[0]
    assert slack["name"] == "Slack"
    assert slack["helper_bundle_ids"] == [SLACK_HELPER]
    assert sorted(slack["pids"]) == [61698, 61709, 61710]
    assert slack["output_active"] is True and slack["selectable"] is True
    assert "name" not in apps[1] and apps[1]["helper_bundle_ids"] == []


def test_parent_bundle_names_the_row_even_when_only_helpers_play_audio():
    inventory = AudioAppInventory(lambda: _slack_rows(parent_observed=False))
    apps = inventory.refresh()["apps"]
    assert [a["bundle_id"] for a in apps] == [SLACK]
    assert apps[0]["helper_bundle_ids"] == [SLACK_HELPER]
    assert inventory.routing_bundle_ids([SLACK]) == (SLACK, SLACK_HELPER)


def test_unresolved_helpers_stay_exact_separate_rows():
    inventory = AudioAppInventory(
        lambda: [AppObservation(SLACK, 1), AppObservation(SLACK_HELPER, 2)]
    )
    apps = inventory.refresh()["apps"]
    assert [a["bundle_id"] for a in apps] == [SLACK, SLACK_HELPER]
    assert inventory.routing_bundle_ids([SLACK]) == (SLACK,)


def test_routing_set_is_parent_plus_observed_helpers_and_passes_unknown_through():
    inventory = AudioAppInventory(lambda: [*_slack_rows(), AppObservation("com.x", 9)])
    revision = inventory.refresh()["revision"]
    assert inventory.routing_bundle_ids(
        [SLACK, "com.gone", "com.x"], expected_revision=revision
    ) == tuple(sorted([SLACK, SLACK_HELPER, "com.gone", "com.x"]))
    with pytest.raises(ValueError, match="stale app inventory revision"):
        inventory.routing_bundle_ids([SLACK], expected_revision=revision + 1)


def test_applied_selection_collapses_only_a_fully_applied_group():
    inventory = AudioAppInventory(lambda: _slack_rows())
    inventory.refresh()
    assert inventory.selection_from_routing([SLACK, SLACK_HELPER]) == [SLACK]
    # A short readback is never shown as the whole app being applied.
    assert inventory.selection_from_routing([SLACK]) == [SLACK]
    assert inventory.selection_from_routing([SLACK_HELPER]) == [SLACK_HELPER]
    assert inventory.selection_from_routing([SLACK, SLACK_HELPER, "com.x"]) == [
        SLACK,
        "com.x",
    ]


def test_a_group_containing_our_own_process_is_unselectable_and_self_identified():
    rows = [
        AppObservation("com.me", 5, app_bundle_id="com.me"),
        AppObservation("com.me.helper", 6, app_bundle_id="com.me"),
        AppObservation("com.other", 7),
    ]
    inventory = AudioAppInventory(lambda: rows, self_bundle_ids={"com.me"})
    apps = {a["bundle_id"]: a for a in inventory.refresh()["apps"]}
    assert apps["com.me"]["selectable"] is False
    assert apps["com.other"]["selectable"] is True
    assert {"com.me", "com.me.helper"} <= inventory.self_bundle_ids


def test_observation_grouping_fields_are_validated_not_trusted():
    row = AppObservation.parse(
        {"pid": 3, "bundle_id": "com.a", "app_bundle_id": "bad id", "app_name": " "}
    )
    assert row.app_bundle_id is None and row.app_name is None
    row = AppObservation.parse(
        {"pid": 3, "bundle_id": "com.a", "app_bundle_id": "com.p", "app_name": "P"}
    )
    assert (row.app_bundle_id, row.app_name) == ("com.p", "P")
    assert AppObservation.parse(row) == row


def test_strict_observations_group_through_an_injected_resolver():
    parents = {101: ("com.parent", "Parent"), 102: ("com.parent", "Parent")}
    rows = strict_process_observations(ProcessAPI(), app_resolver=parents.get)
    assert [(r.bundle_id, r.app_bundle_id, r.app_name) for r in rows] == [
        ("com.app", "com.parent", "Parent"),
        ("com.app.helper", "com.parent", "Parent"),
        (None, None, None),
    ]


def test_resolver_failure_never_fails_the_observation_and_default_stays_hermetic():
    api = ProcessAPI()

    def broken(_pid):
        raise OSError("path unreadable")

    rows = strict_process_observations(api, app_resolver=broken)
    assert [r.app_bundle_id for r in rows] == [None, None, None]
    # An injected api with no resolver never reaches the real libproc lookup.
    assert [r.app_bundle_id for r in strict_process_observations(api)] == [None] * 3
    api.get_audio_process_app_bundle = lambda pid: ("com.api", "Api")
    assert strict_process_observations(api)[0].app_bundle_id == "com.api"


def _compile(inventory, **fields):
    snapshot = inventory.snapshot()
    return compile_description(
        TapIdentity("5", "tap-uuid"),
        CapturePreferences(revision=4, **fields),
        inventory,
        SelfIdentityProof(inventory.self_bundle_ids, snapshot["generation"]),
        SimpleNamespace(generation=3),
    )


def test_tap_description_carries_the_full_routing_set_for_include_and_exclude():
    inventory = AudioAppInventory(lambda: [*_slack_rows(), AppObservation("com.x", 9)])
    inventory.refresh()
    only = _compile(inventory, routing_mode="include", include_bundle_ids=(SLACK,))
    assert only.exclusive is False
    assert only.bundle_ids == (SLACK, SLACK_HELPER)
    skip = _compile(inventory, routing_mode="exclude", exclude_bundle_ids=(SLACK,))
    assert skip.exclusive is True
    assert set(skip.bundle_ids) == {
        SLACK,
        SLACK_HELPER,
        *inventory.self_bundle_ids,
    }


def test_a_helper_that_appears_later_changes_the_next_description():
    rows = _slack_rows(parent_observed=False)[:1]
    inventory = AudioAppInventory(lambda: rows)
    inventory.refresh()
    first = _compile(inventory, routing_mode="include", include_bundle_ids=(SLACK,))
    rows[:] = _slack_rows()
    inventory.refresh()
    later = _compile(inventory, routing_mode="include", include_bundle_ids=(SLACK,))
    assert first.bundle_ids == (SLACK, SLACK_HELPER) == later.bundle_ids
    rows.append(
        AppObservation(
            "com.tinyspeck.slackmacgap.helper.Renderer",
            61800,
            app_bundle_id=SLACK,
        )
    )
    inventory.refresh()
    final = _compile(inventory, routing_mode="include", include_bundle_ids=(SLACK,))
    assert final.bundle_ids == (
        SLACK,
        SLACK_HELPER,
        "com.tinyspeck.slackmacgap.helper.Renderer",
    )
    assert final.inventory_revision > first.inventory_revision
