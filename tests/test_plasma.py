from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from unittest.mock import patch

from plasma_taskbar_sync.plasma import (
    QUERY_SCRIPT,
    PlasmaClient,
    find_kbuildsycoca,
    find_qdbus,
)
from plasma_taskbar_sync.state import empty_state
from plasma_taskbar_sync.widgets import WidgetScope


class StubClient(PlasmaClient):
    def __init__(self, payload: object) -> None:
        self.payload = payload
        self.qdbus = "/usr/bin/qdbus6"
        self.timeout = 8
        self.scripts: list[str] = []
        self.refreshes = 0

    def evaluate(self, script: str) -> str:
        self.scripts.append(script)
        return json.dumps(self.payload)

    def refresh_launcher_model(self) -> None:
        self.refreshes += 1


class PanelScriptTests(unittest.TestCase):
    scope = WidgetScope((10, 20), ("org.kde.plasma.digitalclock",))

    def test_write_needs_plasma_acknowledgment(self) -> None:
        client = StubClient({"error": "panel layout or screen assignments changed before the write"})
        with patch.object(client, "panel_edit_mode", return_value=False):
            with self.assertRaisesRegex(ValueError, "changed before the write"):
                client.edit_panel_widgets({}, {20: [12, 14]}, scope=self.scope, phase="reorder")
        script = client.scripts[-1]
        self.assertIn("widget.index = i", script)
        self.assertIn("!equal(before, expected)", script)
        self.assertNotIn("writeConfig", script)
        self.assertEqual(client.refreshes, 0)

    @unittest.skipUnless(shutil.which("node"), "Node.js is optional for testing the Plasma script")
    def test_script_applies_all_three_phases_and_rejects_stale_snapshots(self) -> None:
        class ScriptClient(StubClient):
            def panel_edit_mode(self):
                return False

            def evaluate(self, script):
                result = subprocess.run(["node"], input=self.payload + script, text=True,
                                        capture_output=True, check=True)
                return result.stdout.strip()

        fixture = r'''
var locked = false, applicationVersion = "6.8.4", screenCount = 2;
var knownWidgetTypes = ["org.kde.plasma.digitalclock"];
function print(text) { console.log(text); }
function screenGeometry(i) { return {x: 100 * i, y: 0, width: 100, height: 100}; }
function makePanel(id, items) {
    var panel = {id, screen: id === 10 ? 0 : 1, locked: false, location: "bottom", type: "org.kde.panel"};
    var order = items.map(pair => ({id: pair[0], type: pair[1], geometry: {width: 10}}));
    function wrap(widget) {
        return {
            ...widget,
            get index() { return order.indexOf(widget); },
            set index(i) {
                order.splice(order.indexOf(widget), 1);
                order.splice(Math.min(i, order.length - 1), 0, widget);
            },
            remove() { order.splice(order.indexOf(widget), 1); }
        };
    }
    panel.widgets = () => [...order].reverse().map(wrap);
    panel.readConfig = () => order.map(w => w.id).join(";");
    panel.widgetById = id => wrap(order.find(w => w.id === id));
    panel.addWidget = type => {
        order.unshift({id: 100, type, geometry: {width: 10}});
        return wrap(order[0]);
    };
    return panel;
}
var panels = {
    10: makePanel(10, [[11, "org.kde.plasma.icontasks"], [12, "org.kde.plasma.digitalclock"]]),
    20: makePanel(20, [[21, "org.kde.plasma.icontasks"], [22, "org.kde.plasma.systemtray"]])
};
function panelById(id) { return panels[id]; }
'''
        client = ScriptClient(fixture)
        before = client.panel_snapshot(self.scope.panels)
        self.assertEqual([item[0] for item in before["panels"][0]["applets"]], [11, 12])
        add = {20: [self.scope.plugins[0]]}
        self.assertEqual(client.edit_panel_widgets(before, add, scope=self.scope, phase="add"), {"20": [100]})
        self.assertEqual(client.edit_panel_widgets(before, {10: [12, 11]}, scope=self.scope, phase="reorder"), {})
        self.assertEqual(client.edit_panel_widgets(before, {10: [12]}, scope=self.scope, phase="remove"), {})
        with self.assertRaisesRegex(ValueError, "outside the selection"):
            client.edit_panel_widgets(before, {20: [22]}, scope=self.scope, phase="remove")
        before["panels"][1]["screen"] = 0
        with self.assertRaisesRegex(ValueError, "changed before the write"):
            client.edit_panel_widgets(before, add, scope=self.scope, phase="add")

    def test_no_script_write_when_edit_mode_starts(self) -> None:
        client = StubClient({})
        with patch.object(client, "panel_edit_mode", return_value=True):
            with self.assertRaisesRegex(ValueError, "entered Edit Mode"):
                client.edit_panel_widgets({}, {20: [14]}, scope=self.scope, phase="remove")
        self.assertEqual(client.scripts, [])


class DiscoveryTests(unittest.TestCase):
    def test_both_standard_task_manager_plugins_are_queried(self) -> None:
        self.assertIn("org.kde.plasma.icontasks", QUERY_SCRIPT)
        self.assertIn("org.kde.plasma.taskmanager", QUERY_SCRIPT)
        self.assertNotIn("dmsManaged", QUERY_SCRIPT)

    def test_records_are_sorted_by_screen_panel_and_widget(self) -> None:
        records = [
            {
                "panel": 20,
                "screen": 1,
                "widget": 5,
                "plugin": "org.kde.plasma.taskmanager",
                "root": "b",
                "general": "b",
            },
            {
                "panel": 10,
                "screen": 0,
                "widget": 3,
                "plugin": "org.kde.plasma.icontasks",
                "root": "a",
                "general": "a",
            },
        ]
        managers = StubClient(records).task_managers(empty_state())
        self.assertEqual([item.widget for item in managers], [3, 5])

    def test_invalid_record_is_rejected(self) -> None:
        records = [{"panel": 1}]
        with self.assertRaises(ValueError):
            StubClient(records).task_managers(empty_state())

    def test_unsupported_plugin_is_rejected(self) -> None:
        records = [
            {
                "panel": 1,
                "screen": 0,
                "widget": 2,
                "plugin": "example.unsupported",
                "root": "",
                "general": "",
            }
        ]
        with self.assertRaises(ValueError):
            StubClient(records).task_managers(empty_state())

    def test_set_all_writes_both_plasma_keys(self) -> None:
        client = StubClient([])
        client.set_all_launchers("a,b")
        script = client.scripts[-1]
        self.assertIn('currentConfigGroup = []', script)
        self.assertIn('currentConfigGroup = ["General"]', script)
        self.assertIn('var target = ["a", "b"]', script)
        self.assertEqual(client.refreshes, 1)


class GroupingTests(unittest.TestCase):
    def test_grouping_is_read_with_typed_defaults_and_compared_as_sets(self) -> None:
        record = {
            "panel": 10,
            "screen": 0,
            "widget": 3,
            "plugin": "org.kde.plasma.icontasks",
            "root": "a",
            "general": "a",
            "grouping": {
                "groupingStrategy": 0,
                "groupingAppIdBlacklist": ["b", "a", "b"],
                "groupingLauncherUrlBlacklist": ["applications:a,b.desktop", ""],
            },
        }
        client = StubClient([record])
        self.assertIsNone(client.task_managers(empty_state())[0].grouping)
        grouping = client.task_managers(empty_state(), include_grouping=True)[0].grouping
        assert grouping is not None
        self.assertEqual(grouping.to_record(), {
            "groupingStrategy": 0,
            "groupingAppIdBlacklist": ["a", "b"],
            "groupingLauncherUrlBlacklist": ["", "applications:a,b.desktop"],
        })
        script = client.scripts[-1]
        self.assertIn('var includeGrouping = true;', script)
        self.assertIn('readConfig("groupingStrategy", 1)', script)
        self.assertIn('readConfig("groupingAppIdBlacklist", [])', script)
        self.assertIn('readConfig("groupingLauncherUrlBlacklist", [])', script)

    def test_writes_use_general_reload_and_no_launcher_cache_rebuild(self) -> None:
        client = StubClient([])
        client.set_grouping({12: {
            "groupingStrategy": 0,
            "groupingAppIdBlacklist": [],
            "groupingLauncherUrlBlacklist": ["applications:a,b.desktop"],
        }})
        script = client.scripts[-1]
        self.assertIn('var targets = {"12":', script)
        self.assertIn('"groupingStrategy": 0', script)
        self.assertIn('"groupingAppIdBlacklist": []', script)
        self.assertIn('["applications:a,b.desktop"]', script)
        self.assertIn('if (!target || !supported[widget.type]) continue;', script)
        self.assertIn('currentConfigGroup = ["General"]', script)
        self.assertIn('widget.writeConfig(key, target[key]);', script)
        self.assertIn('widget.reloadConfig();', script)
        self.assertNotIn('"launchers"', script)
        self.assertEqual(client.refreshes, 0)


class QdbusTests(unittest.TestCase):
    def test_explicit_command_must_exist(self) -> None:
        with patch("plasma_taskbar_sync.plasma.shutil.which", return_value=None):
            with self.assertRaises(FileNotFoundError):
                find_qdbus("missing-qdbus")

    def test_qdbus6_is_preferred(self) -> None:
        with patch(
            "plasma_taskbar_sync.plasma.shutil.which",
            side_effect=lambda name: f"/usr/bin/{name}" if name == "qdbus6" else None,
        ):
            self.assertEqual(find_qdbus(), "/usr/bin/qdbus6")


class LauncherRefreshTests(unittest.TestCase):
    def test_kbuildsycoca6_is_required(self) -> None:
        with patch("plasma_taskbar_sync.plasma.shutil.which", return_value=None):
            with self.assertRaises(FileNotFoundError):
                find_kbuildsycoca()

    def test_full_cache_rebuild_triggers_launcher_refresh(self) -> None:
        client = PlasmaClient.__new__(PlasmaClient)
        client.kbuildsycoca = "/usr/bin/kbuildsycoca6"
        with patch("plasma_taskbar_sync.plasma.subprocess.run") as run:
            client.refresh_launcher_model()
        run.assert_called_once_with(
            ["/usr/bin/kbuildsycoca6", "--noincremental"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        )


if __name__ == "__main__":
    unittest.main()
