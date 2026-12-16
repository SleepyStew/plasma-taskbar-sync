from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from plasma_taskbar_sync.core import (
    choose_launchers,
    effective_launchers,
    sync_once,
)
from plasma_taskbar_sync.model import Grouping, SyncResult, TaskManager
from plasma_taskbar_sync.state import empty_state, read_state, write_state


def manager(widget: int, screen: int, launchers: str) -> TaskManager:
    return TaskManager(
        panel=screen + 10,
        screen=screen,
        widget=widget,
        plugin="org.kde.plasma.icontasks",
        root=launchers,
        general=launchers,
        launchers=launchers,
    )


def saved_state(selected: str, values: dict[int, str]) -> dict[str, object]:
    return {
        "version": 1,
        "selected": selected,
        "widgets": {
            str(widget): {
                "panel": widget + 10,
                "screen": widget,
                "plugin": "org.kde.plasma.icontasks",
                "effective": value,
            }
            for widget, value in values.items()
        },
    }


class FakeClient:
    def __init__(self, managers: list[TaskManager]) -> None:
        self.managers = managers
        self.writes: list[str] = []

    def task_managers(self, _state: object, *, include_grouping: bool = False) -> list[TaskManager]:
        return self.managers

    def set_all_launchers(self, launchers: str) -> None:
        self.writes.append(launchers)
        self.managers = [
            replace(
                item,
                root=launchers,
                general=launchers,
                launchers=launchers,
            )
            for item in self.managers
        ]


class LauncherChoiceTests(unittest.TestCase):
    def test_first_sync_uses_screen_zero_even_when_not_first(self) -> None:
        decision = choose_launchers(
            [manager(2, 1, "a"), manager(1, 0, "")],
            empty_state(),
        )
        self.assertEqual(decision.launchers, "")
        self.assertFalse(decision.conflict)

    def test_one_reorder_wins(self) -> None:
        old = saved_state("a,b", {1: "a,b", 2: "a,b"})
        decision = choose_launchers(
            [manager(1, 0, "a,b"), manager(2, 1, "b,a")],
            old,
        )
        self.assertEqual(decision.launchers, "b,a")
        self.assertFalse(decision.conflict)

    def test_one_pin_wins(self) -> None:
        old = saved_state("a", {1: "a", 2: "a"})
        decision = choose_launchers(
            [manager(1, 0, "a,b"), manager(2, 1, "a")],
            old,
        )
        self.assertEqual(decision.launchers, "a,b")

    def test_removing_final_launcher_wins(self) -> None:
        old = saved_state("a", {1: "a", 2: "a"})
        decision = choose_launchers(
            [manager(1, 0, "a"), manager(2, 1, "")],
            old,
        )
        self.assertEqual(decision.launchers, "")

    def test_conflict_uses_screen_zero(self) -> None:
        old = saved_state("a,b", {1: "a,b", 2: "a,b"})
        decision = choose_launchers(
            [manager(1, 0, "b,c"), manager(2, 1, "c,a")],
            old,
        )
        self.assertEqual(decision.launchers, "b,c")
        self.assertTrue(decision.conflict)

    def test_conflict_without_screen_zero_uses_first_manager(self) -> None:
        old = saved_state("a", {1: "a", 2: "a"})
        decision = choose_launchers(
            [manager(1, 2, "b"), manager(2, 3, "c")],
            old,
        )
        self.assertEqual(decision.launchers, "b")
        self.assertTrue(decision.conflict)

    def test_new_task_manager_adopts_saved_list(self) -> None:
        old = saved_state("a", {1: "a"})
        decision = choose_launchers(
            [manager(1, 0, "a"), manager(2, 1, "new-default")],
            old,
        )
        self.assertEqual(decision.launchers, "a")
        self.assertFalse(decision.conflict)


class EffectiveLauncherTests(unittest.TestCase):
    def test_empty_root_edit_is_kept(self) -> None:
        self.assertEqual(effective_launchers("", "a", "a"), "")

    def test_empty_general_edit_is_kept(self) -> None:
        self.assertEqual(effective_launchers("a", "", "a"), "")

    def test_general_is_used_without_history(self) -> None:
        self.assertEqual(effective_launchers("a", "b", None), "b")

    def test_root_is_fallback_without_history(self) -> None:
        self.assertEqual(effective_launchers("a", "", None), "a")


class SyncOnceTests(unittest.TestCase):
    def test_sync_writes_plasma_and_state(self) -> None:
        client = FakeClient([manager(1, 0, "a"), manager(2, 1, "b")])
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            result = sync_once(client, state_path)

            self.assertTrue(result.changed)
            self.assertEqual(client.writes, ["a"])
            state = read_state(state_path)
            self.assertEqual(state["selected"], "a")
            self.assertEqual(state["widgets"]["2"]["effective"], "a")

    def test_dry_run_writes_nothing(self) -> None:
        client = FakeClient([manager(1, 0, "a"), manager(2, 1, "b")])
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            result = sync_once(client, state_path, dry_run=True)

            self.assertTrue(result.changed)
            self.assertEqual(client.writes, [])
            self.assertFalse(state_path.exists())

    def test_sync_reconciles_different_plasma_keys(self) -> None:
        stale = replace(manager(1, 0, "b"), root="a")
        client = FakeClient([stale, manager(2, 1, "b")])
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            result = sync_once(client, state_path)

            self.assertTrue(result.changed)
            self.assertEqual(client.writes, ["b"])
            self.assertTrue(
                all(item.root == item.general == "b" for item in client.managers)
            )

    def test_no_managers_is_a_noop(self) -> None:
        client = FakeClient([])
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "state.json"
            result = sync_once(client, state_path)

            self.assertEqual(result.managers, 0)
            self.assertFalse(state_path.exists())


class GroupingClient(FakeClient):
    def __init__(self) -> None:
        super().__init__([manager(1, 0, "a"), manager(2, 1, "a")])
        self.grouping_writes: list[dict[int, dict[str, int | list[str]]]] = []
        self.set_current_grouping(0, Grouping(1, frozenset(), frozenset()))
        self.set_current_grouping(1, self.managers[0].grouping)

    def set_current_grouping(self, index: int, grouping: Grouping | None) -> None:
        self.managers[index] = replace(self.managers[index], grouping=grouping)

    def set_grouping(self, changes: dict[int, dict[str, int | list[str]]]) -> None:
        self.grouping_writes.append(changes)
        for index, item in enumerate(self.managers):
            if item.widget in changes:
                assert item.grouping is not None
                current = item.grouping.to_record()
                current.update(changes[item.widget])
                self.set_current_grouping(index, Grouping.from_record(current))


class GroupingSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.json"
        self.client = GroupingClient()
        self.ungrouped = Grouping(1, frozenset({"test.desktop"}), frozenset({"applications:test.desktop"}))

    def sync(self, *, dry_run: bool = False) -> SyncResult:
        return sync_once(self.client, self.path, sync_grouping=True, dry_run=dry_run)

    def test_grouping_is_opt_in(self) -> None:
        self.client.set_current_grouping(1, self.ungrouped)
        self.assertFalse(sync_once(self.client, self.path).changed)
        self.assertEqual(self.client.grouping_writes, [])
        self.assertNotIn("grouping", read_state(self.path))

    def test_first_grouping_sync_prefers_screen_zero_with_launcher_history(self) -> None:
        write_state(self.path, saved_state("a", {1: "a", 2: "a"}))
        self.client.set_current_grouping(0, self.ungrouped)
        self.assertTrue(self.sync().changed)
        self.assertEqual(self.client.grouping_writes, [{2: {
            "groupingAppIdBlacklist": ["test.desktop"],
            "groupingLauncherUrlBlacklist": ["applications:test.desktop"],
        }}])
        self.assertEqual(self.client.writes, [])
        self.assertFalse(self.sync().changed)

    def test_secondary_can_ungroup_then_regroup_clearing_both_lists(self) -> None:
        self.sync()
        original = self.client.managers[0].grouping
        self.client.set_current_grouping(1, self.ungrouped)
        self.assertTrue(self.sync().changed)
        self.assertEqual(self.client.managers[0].grouping, self.ungrouped)
        self.client.set_current_grouping(1, original)
        self.assertTrue(self.sync().changed)
        self.assertEqual(self.client.grouping_writes[-1], {1: {
            "groupingAppIdBlacklist": [],
            "groupingLauncherUrlBlacklist": [],
        }})
        self.assertFalse(self.sync().changed)

    def test_strategy_propagates_independently_of_launchers(self) -> None:
        self.sync()
        self.client.set_current_grouping(1, Grouping(0, frozenset(), frozenset()))
        self.client.managers[0] = manager(1, 0, "b")
        self.client.set_current_grouping(0, Grouping(1, frozenset(), frozenset()))
        self.assertTrue(self.sync().changed)
        self.assertEqual(self.client.grouping_writes, [{1: {"groupingStrategy": 0}}])
        self.assertEqual(self.client.writes, ["b"])

    def test_conflicting_grouping_edits_use_screen_zero(self) -> None:
        self.sync()
        self.client.set_current_grouping(0, self.ungrouped)
        self.client.set_current_grouping(1, Grouping(0, frozenset(), frozenset()))
        self.assertTrue(self.sync().conflict)
        self.assertEqual(self.client.managers[1].grouping, self.ungrouped)

    def test_new_widget_adopts_previous_grouping_after_launcher_only_pass(self) -> None:
        self.sync()
        self.client.managers.append(replace(manager(3, 2, "a"), grouping=self.ungrouped))
        sync_once(self.client, self.path)
        self.assertTrue(self.sync().changed)
        self.assertEqual(self.client.managers[2].grouping, self.client.managers[0].grouping)

    def test_grouping_dry_run_changes_neither_plasma_nor_state(self) -> None:
        self.client.set_current_grouping(1, self.ungrouped)
        self.assertTrue(self.sync(dry_run=True).changed)
        self.assertEqual(self.client.grouping_writes, [])
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
