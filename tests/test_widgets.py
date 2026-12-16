from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from plasma_taskbar_sync.core import sync_once
from plasma_taskbar_sync.model import TASK_MANAGER_PLUGINS
from plasma_taskbar_sync.state import read_state, write_state
from plasma_taskbar_sync.widgets import STATE_KEY, WidgetScope, sync_panel_widgets

from tests.test_core import FakeClient as LauncherClient, manager

CLOCK = "org.kde.plasma.digitalclock"
DESKTOP = "org.kde.plasma.showdesktop"
TRAY = "org.kde.plasma.systemtray"
TASKS = TASK_MANAGER_PLUGINS[0]
SCOPE = WidgetScope((10, 20, 30), (CLOCK, DESKTOP))


class FakePlasma:
    def __init__(self) -> None:
        self.live = {
            "version": "6.8.4", "locked": False, "screens": [0, 1, 2],
            "panels": [
                {"id": i, "type": "org.kde.panel", "edge": "bottom", "locked": False,
                 "active": True, "screen": screen,
                 "applets": [[i + 1, TASKS], [i + 2, CLOCK], [i + 3, TRAY]]}
                for screen, i in enumerate(SCOPE.panels)
            ],
        }
        self.edit_mode = False
        self.next_id = 100
        self.writes = []
        self.timeout_phase = None
        self.ignore_phase = None

    def panel_edit_mode(self):
        return self.edit_mode

    def panel_snapshot(self, panel_ids):
        return deepcopy(self.live)

    def edit_panel_widgets(self, expected, operations, *, scope, phase):
        assert expected == self.live
        self.writes.append(phase)
        added = {}
        for panel in self.live["panels"]:
            items = operations.get(panel["id"])
            if items is None or phase == self.ignore_phase:
                continue
            widgets = panel["applets"]
            if phase == "add":
                new = []
                for plugin in items:
                    new.append(self.next_id)
                    widgets.insert(0, [self.next_id, plugin])
                    self.next_id += 1
                added[str(panel["id"])] = new
            elif phase == "reorder":
                plugins = dict(widgets)
                panel["applets"] = [[widget_id, plugins[widget_id]] for widget_id in items]
            else:
                panel["applets"] = [widget for widget in widgets if widget[0] not in items]
            if self.timeout_phase == phase:
                raise subprocess.TimeoutExpired("qdbus6", 8)
        return added


class PanelWidgetTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "state.json"
        self.client = FakePlasma()
        self.panels = self.client.live["panels"]

    def run_sync(self, **kwargs):
        return sync_panel_widgets(self.client, self.path, SCOPE, **kwargs)

    def baseline(self):
        self.assertEqual(self.run_sync().status, "in sync")
        self.assertEqual(self.client.writes, [])

    def types(self):
        return [[plugin for _, plugin in panel["applets"]] for panel in self.panels]

    def test_requires_matching_initial_baseline_and_dry_run_does_not_save(self):
        self.assertEqual(self.run_sync(dry_run=True).status, "in sync")
        self.assertFalse(self.path.exists())
        self.panels[0]["applets"].append([50, DESKTOP])
        self.assertIn("initial baseline", self.run_sync().detail)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.client.writes, [])

    def test_add_and_reorder_from_secondary_then_remove_last_selected_widget(self):
        self.baseline()
        self.panels[1]["applets"].append([50, DESKTOP])
        self.assertEqual(self.run_sync(dry_run=True).status, "would sync")
        self.assertEqual(self.run_sync(status_only=True).status, "out of sync")
        self.assertEqual(self.client.writes, [])
        self.assertEqual(self.run_sync().status, "synced")
        self.assertEqual(self.client.writes, ["add", "reorder"])
        self.assertEqual(self.types(), [[TASKS, CLOCK, TRAY, DESKTOP]] * 3)
        self.panels[2]["applets"].insert(0, self.panels[2]["applets"].pop())
        self.assertEqual(self.run_sync().status, "synced")
        self.assertEqual(self.types(), [[DESKTOP, TASKS, CLOCK, TRAY]] * 3)
        self.panels[1]["applets"] = [[21, TASKS], [23, TRAY]]
        self.assertEqual(self.run_sync().status, "synced")
        for i, panel in zip(SCOPE.panels, self.panels):
            self.assertEqual(panel["applets"], [[i + 1, TASKS], [i + 3, TRAY]])
        self.assertEqual(self.run_sync().status, "in sync")
        self.assertEqual(self.client.writes, ["add", "reorder", "reorder", "remove"])

    def test_matching_edits_win_but_competing_edits_pause(self):
        self.baseline()
        self.panels[0]["applets"].append([50, DESKTOP])
        self.panels[1]["applets"].insert(0, [51, DESKTOP])
        self.assertIn("conflicting edits", self.run_sync().detail)
        self.assertEqual(self.client.writes, [])
        self.panels[1]["applets"].append(self.panels[1]["applets"].pop(0))
        self.assertEqual(self.run_sync().status, "synced")
        self.assertEqual(self.types(), [[TASKS, CLOCK, TRAY, DESKTOP]] * 3)

    def test_ignores_absent_panel_or_incomplete_layout_and_picks_up_after_return(self):
        self.baseline()
        self.panels[2]["active"] = False
        self.panels[0]["applets"].pop(1)
        before = self.path.read_bytes()
        self.assertIn("active screen", self.run_sync().detail)
        self.panels[2]["active"] = True
        saved = self.panels[2]["applets"]
        self.panels[2]["applets"] = None
        self.assertIn("complete widget order", self.run_sync().detail)
        self.assertEqual(self.path.read_bytes(), before)
        self.panels[2]["applets"] = saved
        self.assertEqual(self.run_sync().status, "synced")

    def test_edit_mode_pauses(self):
        self.baseline()
        self.client.edit_mode = True
        self.panels[0]["applets"].pop(1)
        self.assertIn("Edit Mode", self.run_sync().detail)
        self.assertEqual(self.client.writes, [])

    def test_never_resyncs_unselected_type_order_or_duplicates(self):
        self.baseline()
        self.panels[0]["applets"].reverse()
        self.assertIn("unselected widgets", self.run_sync().detail)
        self.assertEqual(self.client.writes, [])
        self.panels[0]["applets"].reverse()
        self.panels[0]["applets"].append([50, CLOCK])
        self.assertIn("duplicate", self.run_sync().detail)
        self.assertEqual(self.client.writes, [])

    def test_scope_and_version_guards(self):
        self.client.live["version"] = "6.7.9"
        self.assertIn("6.8 or newer", self.run_sync().detail)
        self.client.live["version"] = "6.10.0"
        self.baseline()
        other = WidgetScope((10, 20), (CLOCK,))
        self.assertIn("selection differs", sync_panel_widgets(self.client, self.path, other).detail)
        self.panels[0]["edge"] = "top"
        self.assertIn("same edge", self.run_sync().detail)
        self.panels[0]["edge"] = "bottom"
        self.panels[0]["applets"][0][1] = TASK_MANAGER_PLUGINS[1]
        self.assertIn("task manager type", self.run_sync().detail)

    def test_partial_timeout_cannot_be_promoted_to_a_new_edit(self):
        self.baseline()
        self.panels[0]["applets"].pop(1)
        self.client.timeout_phase = "remove"
        with self.assertRaises(subprocess.TimeoutExpired):
            self.run_sync()
        self.assertEqual(read_state(self.path)[STATE_KEY]["pending"], [TASKS, TRAY])
        self.assertIn("interrupted write", self.run_sync().detail)
        self.assertEqual(self.client.writes, ["remove"])
        self.panels[2]["applets"].pop(1)
        self.assertEqual(self.run_sync().status, "in sync")
        self.assertNotIn("pending", read_state(self.path)[STATE_KEY])

    def test_failed_or_noop_reorder_never_reaches_removals(self):
        self.baseline()
        self.panels[0]["applets"] = [[50, DESKTOP], [11, TASKS], [13, TRAY]]
        # Fake widget insertion puts Show Desktop first. Request it last instead.
        self.panels[0]["applets"].append(self.panels[0]["applets"].pop(0))
        self.client.ignore_phase = "reorder"
        with self.assertRaisesRegex(ValueError, "could not be verified"):
            self.run_sync()
        self.assertEqual(self.client.writes, ["add", "reorder"])
        self.assertIn("interrupted write", self.run_sync().detail)
        self.assertIn(CLOCK, self.types()[1])

    def test_launcher_only_pass_keeps_widget_history(self):
        self.baseline()
        saved = read_state(self.path)[STATE_KEY]
        sync_once(LauncherClient([manager(1, 0, "x")]), self.path)
        self.assertEqual(read_state(self.path)[STATE_KEY], saved)

    def test_corrupt_widget_state_cannot_trigger_writes(self):
        self.baseline()
        state = read_state(self.path)
        state[STATE_KEY]["pending"] = []
        write_state(self.path, state)
        with self.assertRaisesRegex(ValueError, "Invalid panel widget state"):
            self.run_sync()
        self.assertEqual(self.client.writes, [])

    def test_add_waits_for_deferred_panel_order(self):
        self.baseline()
        self.panels[0]["applets"].append([50, DESKTOP])
        original = self.client.panel_snapshot
        delayed = deepcopy(self.client.live)
        delayed["panels"][1]["applets"] = None
        observed = False

        def snapshot(panel_ids):
            nonlocal observed
            if not observed and self.client.writes == ["add"]:
                observed = True
                return delayed
            return original(panel_ids)

        with patch.object(self.client, "panel_snapshot", side_effect=snapshot), patch("plasma_taskbar_sync.widgets.time.sleep") as sleep:
            self.assertEqual(self.run_sync().status, "synced")
        sleep.assert_called_once_with(0.1)
