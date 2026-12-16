"""KDE Plasma scripting through qdbus."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import os
import shutil
import subprocess
from typing import Any

from plasma_taskbar_sync.core import effective_launchers
from plasma_taskbar_sync.model import TASK_MANAGER_PLUGINS as SUPPORTED_PLUGINS
from plasma_taskbar_sync.model import Grouping, TaskManager
from plasma_taskbar_sync.state import State, previous_for_widget
from plasma_taskbar_sync.widget_scripts import EDIT, SNAPSHOT
from plasma_taskbar_sync.widgets import WidgetScope


CACHE_REFRESH_TIMEOUT = 30

QUERY_SCRIPT = """
var supported = {
    "org.kde.plasma.icontasks": true,
    "org.kde.plasma.taskmanager": true
};
var result = [];
for (var panelIndex = 0; panelIndex < panelIds.length; ++panelIndex) {
    var panel = panelById(panelIds[panelIndex]);
    if (!panel) continue;
    var widgets = panel.widgets();
    for (var widgetIndex = 0; widgetIndex < widgets.length; ++widgetIndex) {
        var widget = widgets[widgetIndex];
        if (!supported[widget.type]) continue;
        widget.currentConfigGroup = [];
        var root = widget.readConfig("launchers", "");
        widget.currentConfigGroup = ["General"];
        var general = widget.readConfig("launchers", "");
        var record = {
            panel: panel.id,
            screen: panel.screen,
            widget: widget.id,
            plugin: widget.type,
            root: String(root || ""),
            general: String(general || "")
        };
        if (includeGrouping) {
            record.grouping = {
                groupingStrategy: widget.readConfig("groupingStrategy", 1),
                groupingAppIdBlacklist: widget.readConfig("groupingAppIdBlacklist", []),
                groupingLauncherUrlBlacklist: widget.readConfig("groupingLauncherUrlBlacklist", [])
            };
        }
        result.push(record);
    }
}
print(JSON.stringify(result));
"""


def find_qdbus(explicit: str | None = None) -> str:
    """Find a Qt 6 qdbus command used by common distributions."""

    requested = explicit or os.environ.get("PLASMA_TASKBAR_SYNC_QDBUS")
    if requested:
        resolved = shutil.which(requested)
        if not resolved:
            raise FileNotFoundError(f"qdbus command not found: {requested}")
        return resolved

    for name in ("qdbus6", "qdbus-qt6"):
        resolved = shutil.which(name)
        if resolved:
            return resolved
    raise FileNotFoundError(
        "Qt 6 qdbus was not found; install your distribution's Qt 6 tools package"
    )


def find_kbuildsycoca() -> str:
    """Find KDE's application cache builder."""

    resolved = shutil.which("kbuildsycoca6")
    if resolved:
        return resolved
    raise FileNotFoundError(
        "kbuildsycoca6 was not found; install your distribution's KDE tools package"
    )


def _launcher_array(launchers: str) -> str:
    return json.dumps([item for item in launchers.split(",") if item])


class PlasmaClient:
    """Read and write task manager settings through Plasma."""

    def __init__(self, qdbus: str | None = None, timeout: float = 8) -> None:
        self.qdbus = find_qdbus(qdbus)
        self.kbuildsycoca = find_kbuildsycoca()
        self.timeout = timeout

    def evaluate(self, script: str) -> str:
        """Run a script inside Plasma and return its printed output."""

        result = subprocess.run(
            [
                self.qdbus,
                "org.kde.plasmashell",
                "/PlasmaShell",
                "org.kde.PlasmaShell.evaluateScript",
                script,
            ],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=self.timeout,
        )
        return result.stdout.strip()

    def panel_edit_mode(self) -> bool:
        result = subprocess.run(
            [self.qdbus, "org.kde.plasmashell", "/PlasmaShell",
             "org.kde.PlasmaShell.editMode"],
            check=True, text=True, capture_output=True, timeout=self.timeout,
        ).stdout.strip()
        if result not in ("true", "false"):
            raise ValueError("could not determine whether Plasma is in Edit Mode")
        return result == "true"

    def panel_snapshot(self, panel_ids: tuple[int, ...]) -> dict[str, Any]:
        script = f"var panelSelection = {json.dumps(panel_ids)};\n" + SNAPSHOT
        output = json.loads(self.evaluate(script + "print(JSON.stringify(snapshot()));"))
        if not isinstance(output, dict):
            raise ValueError("Plasma did not return a panel layout")
        return output

    def edit_panel_widgets(
        self, expected: dict[str, Any], operations: Mapping[int, Sequence[str | int]],
        *, scope: WidgetScope, phase: str,
    ) -> dict[str, list[int]]:
        if self.panel_edit_mode():
            raise ValueError("Plasma entered Edit Mode before the widget write")
        script = "".join(
            f"var {key} = {json.dumps(value)};\n" for key, value in {
                "panelSelection": scope.panels,
                "expected": expected,
                "operations": dict(operations),
                "allowed": scope.plugins,
                "phase": phase,
            }.items()
        ) + SNAPSHOT + EDIT
        output = json.loads(self.evaluate(script))
        if isinstance(output, dict):
            if "error" in output:
                raise ValueError(f"Plasma widget write rejected: {output['error']}")
            added = output.get("added")
            if isinstance(added, dict) and all(isinstance(ids, list) for ids in added.values()):
                return added
        raise ValueError("Plasma did not acknowledge the widget write")

    def refresh_launcher_model(self) -> None:
        """Make Plasma redraw launcher changes written through its script API."""

        subprocess.run(
            [self.kbuildsycoca, "--noincremental"],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=CACHE_REFRESH_TIMEOUT,
        )

    def task_managers(
        self, state: State, *, include_grouping: bool = False,
    ) -> list[TaskManager]:
        script = (
            f"var includeGrouping = {json.dumps(include_grouping)};\n" + QUERY_SCRIPT
        )
        output = self.evaluate(script)
        records = json.loads(output or "[]")
        if not isinstance(records, list):
            raise ValueError("Plasma returned invalid task manager data")

        managers = [
            self._parse_manager(record, state, include_grouping=include_grouping)
            for record in records
        ]
        return sorted(
            managers,
            key=lambda item: (item.screen, item.panel, item.widget),
        )

    @staticmethod
    def _parse_manager(
        record: Any, state: State, *, include_grouping: bool,
    ) -> TaskManager:
        if not isinstance(record, dict):
            raise ValueError("Plasma returned an invalid task manager record")
        try:
            panel = int(record["panel"])
            screen = int(record["screen"])
            widget = int(record["widget"])
            plugin = str(record["plugin"])
            root = str(record["root"])
            general = str(record["general"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError(
                "Plasma returned an invalid task manager record"
            ) from error
        if plugin not in SUPPORTED_PLUGINS:
            raise ValueError(f"Plasma returned an unsupported task manager: {plugin}")
        previous = previous_for_widget(state, widget)
        launchers = effective_launchers(root, general, previous)
        grouping = (
            Grouping.from_record(record.get("grouping")) if include_grouping else None
        )
        return TaskManager(
            panel=panel,
            screen=screen,
            widget=widget,
            plugin=plugin,
            root=root,
            general=general,
            launchers=launchers,
            grouping=grouping,
        )

    def set_grouping(self, changes: dict[int, dict[str, int | list[str]]]) -> None:
        """Apply grouping changes via the applets' live config notifications."""

        targets = json.dumps(changes)
        plugins = json.dumps({plugin: True for plugin in SUPPORTED_PLUGINS})
        script = f"""
var targets = {targets};
var supported = {plugins};
var keys = ["groupingStrategy", "groupingAppIdBlacklist", "groupingLauncherUrlBlacklist"];
for (var panelIndex = 0; panelIndex < panelIds.length; ++panelIndex) {{
    var panel = panelById(panelIds[panelIndex]);
    if (!panel) continue;
    var widgets = panel.widgets();
    for (var widgetIndex = 0; widgetIndex < widgets.length; ++widgetIndex) {{
        var widget = widgets[widgetIndex];
        var target = targets[widget.id];
        if (!target || !supported[widget.type]) continue;
        widget.currentConfigGroup = ["General"];
        for (var i = 0; i < keys.length; ++i) {{
            var key = keys[i];
            if (key in target) widget.writeConfig(key, target[key]);
        }}
        widget.reloadConfig();
    }}
}}
"""
        self.evaluate(script)

    def set_all_launchers(self, launchers: str) -> None:
        target = _launcher_array(launchers)
        plugins = json.dumps({plugin: True for plugin in SUPPORTED_PLUGINS})
        script = f"""
var target = {target};
var supported = {plugins};
for (var panelIndex = 0; panelIndex < panelIds.length; ++panelIndex) {{
    var panel = panelById(panelIds[panelIndex]);
    if (!panel) continue;
    var widgets = panel.widgets();
    for (var widgetIndex = 0; widgetIndex < widgets.length; ++widgetIndex) {{
        var widget = widgets[widgetIndex];
        if (!supported[widget.type]) continue;
        widget.currentConfigGroup = [];
        widget.writeConfig("launchers", target);
        widget.currentConfigGroup = ["General"];
        widget.writeConfig("launchers", target);
        widget.currentConfigGroup = [];
        widget.reloadConfig();
    }}
}}
"""
        self.evaluate(script)
        self.refresh_launcher_model()

    def set_widget_keys(self, widget_id: int, root: str, general: str) -> None:
        root_target = _launcher_array(root)
        general_target = _launcher_array(general)
        plugins = json.dumps({plugin: True for plugin in SUPPORTED_PLUGINS})
        script = f"""
var targetWidget = {int(widget_id)};
var rootTarget = {root_target};
var generalTarget = {general_target};
var supported = {plugins};
for (var panelIndex = 0; panelIndex < panelIds.length; ++panelIndex) {{
    var panel = panelById(panelIds[panelIndex]);
    if (!panel) continue;
    var widgets = panel.widgets();
    for (var widgetIndex = 0; widgetIndex < widgets.length; ++widgetIndex) {{
        var widget = widgets[widgetIndex];
        if (widget.id !== targetWidget) continue;
        if (!supported[widget.type]) continue;
        widget.currentConfigGroup = [];
        widget.writeConfig("launchers", rootTarget);
        widget.currentConfigGroup = ["General"];
        widget.writeConfig("launchers", generalTarget);
        widget.currentConfigGroup = [];
        widget.reloadConfig();
    }}
}}
"""
        self.evaluate(script)
