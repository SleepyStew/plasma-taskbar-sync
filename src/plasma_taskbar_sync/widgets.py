"""Conservative, opt-in synchronization of panel widget layout."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
import time
from typing import Any, Protocol

from plasma_taskbar_sync.model import TASK_MANAGER_PLUGINS
from plasma_taskbar_sync.state import read_state, write_state

# Do not clone desktop launchers, trays/containments, app launchers, spacers,
# personal widgets, or arbitrary third-party code as a side effect of editing a panel.
_EDGE_NAMES = ("top", "bottom", "left", "right")
WIDGET_PLUGINS = (
    "org.kde.plasma.analogclock",
    "org.kde.plasma.digitalclock",
    "org.kde.plasma.minimizeall",
    "org.kde.plasma.pager",
    "org.kde.plasma.showdesktop",
)
STATE_KEY = "panel_widgets"


@dataclass(frozen=True)
class WidgetScope:
    panels: tuple[int, ...]
    plugins: tuple[str, ...]

    def __post_init__(self) -> None:
        if (
            len(self.panels) < 2 or len(set(self.panels)) != len(self.panels)
            or any(type(panel) is not int or not 0 < panel <= 2**31 - 1 for panel in self.panels)
            or not self.plugins or not set(self.plugins) <= set(WIDGET_PLUGINS)
        ):
            raise ValueError("widget sync requires distinct panel IDs and allowlisted plugins")

    def to_record(self) -> dict[str, list[int] | list[str]]:
        return {"panels": list(self.panels), "plugins": list(self.plugins)}


@dataclass(frozen=True)
class WidgetResult:
    status: str
    detail: str = ""

    @property
    def message(self) -> str:
        return f"Panel widgets: {self.status}" + (f" ({self.detail})" if self.detail else "")


class WidgetClient(Protocol):
    def panel_edit_mode(self) -> bool: ...

    def panel_snapshot(self, panel_ids: tuple[int, ...]) -> dict[str, Any]: ...

    def edit_panel_widgets(
        self, expected: dict[str, Any], operations: Mapping[int, Sequence[str | int]],
        *, scope: WidgetScope, phase: str,
    ) -> dict[str, list[int]]: ...


class PanelsNotReady(ValueError):
    """The selected panels do not currently form a safe sync group."""


def _panel_applets(
    snapshot: dict[str, Any], scope: WidgetScope,
) -> dict[int, list[tuple[int, str]]]:
    version = snapshot.get("version")
    if not isinstance(version, str):
        raise PanelsNotReady("could not determine the Plasma version")
    try:
        major, minor = (int(value) for value in version.split(".")[:2])
    except ValueError as error:
        raise PanelsNotReady("could not determine the Plasma version") from error
    if (major, minor) < (6, 8):
        raise PanelsNotReady("widget layout sync requires Plasma 6.8 or newer")
    if snapshot.get("locked") is not False:
        raise PanelsNotReady("Plasma widgets are locked or unavailable")
    panels = snapshot.get("panels")
    if not isinstance(panels, list) or len(panels) != len(scope.panels):
        raise PanelsNotReady("not all selected panels are available")

    edges = set()
    screens = set()
    managers = set()
    applets: dict[int, list[tuple[int, str]]] = {}
    for panel_id, panel in zip(scope.panels, panels):
        if not isinstance(panel, dict) or panel.get("id") != panel_id:
            raise PanelsNotReady(f"panel {panel_id} is unavailable")
        if panel.get("type") != "org.kde.panel" or panel.get("locked") is not False:
            raise PanelsNotReady(f"panel {panel_id} is locked or is not a standard Plasma panel")
        screen = panel.get("screen")
        if type(screen) is not int or screen < 0 or panel.get("active") is not True:
            raise PanelsNotReady(f"panel {panel_id} is not on an active screen")
        if screen in screens:
            raise PanelsNotReady("selected panels must be on different screens")
        screens.add(screen)
        edge = panel.get("edge")
        if edge not in _EDGE_NAMES:
            raise PanelsNotReady(f"panel {panel_id} is not on a supported screen edge")
        edges.add(edge)
        widgets = panel.get("applets")
        if not isinstance(widgets, list) or not widgets or not all(
            isinstance(item, list) and len(item) == 2 and type(item[0]) is int
            and item[0] > 0 and isinstance(item[1], str) and item[1]
            for item in widgets
        ) or len({item[0] for item in widgets}) != len(widgets):
            raise PanelsNotReady(f"panel {panel_id} has no complete widget order yet")
        task_managers = [plugin for _, plugin in widgets if plugin in TASK_MANAGER_PLUGINS]
        if len(task_managers) != 1:
            raise PanelsNotReady(f"panel {panel_id} must have exactly one task manager")
        managers.add(task_managers[0])
        applets[panel_id] = [tuple(item) for item in widgets]

    if len(edges) != 1 or len(managers) != 1:
        raise PanelsNotReady("selected panels must have the same edge and task manager type")
    return applets


def _protected_layout(layout: list[str], scope: WidgetScope) -> tuple[str, ...]:
    return tuple(plugin for plugin in layout if plugin not in scope.plugins)


def _read_layouts(
    applets: dict[int, list[tuple[int, str]]], scope: WidgetScope,
) -> dict[int, list[str]]:
    layouts = {panel: [plugin for _, plugin in items] for panel, items in applets.items()}
    for panel, layout in layouts.items():
        if any(layout.count(plugin) > 1 for plugin in scope.plugins):
            raise PanelsNotReady(f"panel {panel} has duplicate selected widgets")
    protected = {_protected_layout(layout, scope) for layout in layouts.values()}
    if len(protected) != 1:
        raise PanelsNotReady("unselected widgets must have the same types and relative order")
    return layouts


def _panel_assignments(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {key: value for key, value in panel.items() if key != "applets"}
        for panel in snapshot["panels"]
    ]


def _observe_phase(
    client: WidgetClient, scope: WidgetScope, previous: dict[str, Any],
    expected: dict[int, list[tuple[int, str]]], *, order_matters: bool,
) -> dict[str, Any]:
    previous_applets = _panel_applets(previous, scope)
    # Plasma's panel saves AppletOrder for new widgets with Qt.callLater().
    # Only wait for an incomplete order, not an actual concurrent edit.
    for attempt in range(5):
        live = client.panel_snapshot(scope.panels)
        try:
            applets = _panel_applets(live, scope)
        except PanelsNotReady:
            if attempt == 4:
                raise
            time.sleep(0.1)
            continue
        def matches(panel: int, items: list[tuple[int, str]]) -> bool:
            if order_matters:
                return items == expected[panel]
            # Insertion can place new IDs anywhere, but may not move the
            # pre-existing IDs relative to one another.
            old = dict(previous_applets[panel])
            return (
                len(items) == len(expected[panel])
                and set(items) == set(expected[panel])
                and [item for item in items if item[0] in old] == previous_applets[panel]
            )

        if (
            live.get("screens") != previous.get("screens")
            or live.get("version") != previous.get("version")
            or _panel_assignments(live) != _panel_assignments(previous)
            or not all(matches(panel, items) for panel, items in applets.items())
        ):
            raise ValueError("panel widget changes could not be verified; layout or screens changed")
        return live
    raise AssertionError("unreachable")


def _apply_layout(
    client: WidgetClient, scope: WidgetScope, snapshot: dict[str, Any],
    applets: dict[int, list[tuple[int, str]]], target: list[str],
) -> None:
    additions: dict[int, list[str]] = {}
    for panel, items in applets.items():
        installed = {plugin for _, plugin in items}
        missing = [plugin for plugin in target if plugin not in installed]
        if missing:
            additions[panel] = list(missing)
    if additions:
        added = client.edit_panel_widgets(snapshot, additions, scope=scope, phase="add")
        expected = {panel: items.copy() for panel, items in applets.items()}
        if set(added) != {str(panel) for panel in additions}:
            raise ValueError("Plasma did not report all added panel widgets")
        for panel, plugins in additions.items():
            ids = added[str(panel)]
            if len(ids) != len(plugins) or any(type(widget_id) is not int for widget_id in ids):
                raise ValueError("Plasma did not return valid IDs for added panel widgets")
            expected[panel].extend(zip(ids, plugins))
        snapshot = _observe_phase(client, scope, snapshot, expected, order_matters=False)
        applets = _panel_applets(snapshot, scope)

    reorder = {}
    removals = {}
    final = {}
    intermediate = {}
    for panel, items in applets.items():
        # Consume same-plugin protected instances in their original relative order.
        by_plugin: dict[str, list[int]] = {}
        for widget_id, plugin in items:
            by_plugin.setdefault(plugin, []).append(widget_id)
        final[panel] = [(by_plugin[plugin].pop(0), plugin) for plugin in target]
        desired = iter(final[panel])
        intermediate[panel] = [item if item[1] not in target else next(desired) for item in items]
        if intermediate[panel] != items:
            reorder[panel] = [widget_id for widget_id, _ in intermediate[panel]]
        extras = [widget_id for widget_id, plugin in items if plugin not in target]
        if extras:
            removals[panel] = extras

    if reorder:
        client.edit_panel_widgets(snapshot, reorder, scope=scope, phase="reorder")
        snapshot = _observe_phase(client, scope, snapshot, intermediate, order_matters=True)
    if removals:
        client.edit_panel_widgets(snapshot, removals, scope=scope, phase="remove")
        _observe_phase(client, scope, snapshot, final, order_matters=True)


def sync_panel_widgets(
    client: WidgetClient, path: Path, scope: WidgetScope, *,
    dry_run: bool = False, status_only: bool = False,
) -> WidgetResult:
    """Inspect or reconcile one explicit group, with the caller holding the sync lock for writes."""
    state = read_state(path)
    saved = state.get(STATE_KEY)
    if saved is not None and saved["scope"] != scope.to_record():
        return WidgetResult("paused", "the saved panel or plugin selection differs; use a different --state-file")
    if client.panel_edit_mode():
        return WidgetResult("paused", "exit Plasma Edit Mode to sync")
    try:
        snapshot = client.panel_snapshot(scope.panels)
        applets = _panel_applets(snapshot, scope)
        layouts = _read_layouts(applets, scope)
    except PanelsNotReady as error:
        return WidgetResult("paused", str(error))
    current = list(layouts.values())
    agreed = all(layout == current[0] for layout in current)

    pending = saved.get("pending") if saved is not None else None
    if pending is not None and not (agreed and current[0] == pending):
        return WidgetResult("paused", "an interrupted write needs review; expected order: " + ", ".join(pending))

    if agreed:
        if not (dry_run or status_only) and (saved is None or saved.get("layout") != current[0] or pending is not None):
            state[STATE_KEY] = {"scope": scope.to_record(), "layout": current[0]}
            write_state(path, state)
        return WidgetResult("in sync")
    if saved is None:
        return WidgetResult("paused", "match the selected panels manually to establish the initial baseline")

    previous = saved["layout"]
    if _protected_layout(current[0], scope) != _protected_layout(previous, scope):
        return WidgetResult("paused", "unselected layout changed; match the selected panels manually to resume")
    changed = {tuple(layout) for layout in current if layout != previous}
    if len(changed) != 1:
        return WidgetResult("paused", "conflicting edits; match the selected panels manually to resume")
    if status_only:
        return WidgetResult("out of sync")
    if dry_run:
        return WidgetResult("would sync")
    target = list(next(iter(changed)))
    # Journal before the first D-Bus write. Never treat a partial/unknown outcome
    # (including a process exit or D-Bus timeout) as an edit from another panel.
    state[STATE_KEY] = {"scope": scope.to_record(), "layout": previous, "pending": target}
    write_state(path, state)
    _apply_layout(client, scope, snapshot, applets, target)
    state[STATE_KEY] = {"scope": scope.to_record(), "layout": target}
    write_state(path, state)
    return WidgetResult("synced")
