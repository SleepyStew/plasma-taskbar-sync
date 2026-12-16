"""Launcher selection and sync rules."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Protocol

from plasma_taskbar_sync.model import Grouping, SyncDecision, SyncResult, TaskManager
from plasma_taskbar_sync.state import (
    State,
    from_managers,
    previous_for_widget,
    read_state,
    write_state,
)


class PlasmaSyncClient(Protocol):
    def task_managers(
        self, state: State, *, include_grouping: bool = False,
    ) -> list[TaskManager]: ...

    def set_all_launchers(self, launchers: str) -> None: ...

    def set_grouping(self, changes: dict[int, dict[str, int | list[str]]]) -> None: ...


def _primary_manager(managers: list[TaskManager]) -> TaskManager:
    """Return the screen 0 manager, or the first manager when it is absent."""

    return next((manager for manager in managers if manager.screen == 0), managers[0])


def effective_launchers(root: str, general: str, previous: str | None) -> str:
    """Resolve Plasma's two launcher keys without losing an empty edit."""

    if root == general:
        return root
    if previous is not None:
        root_changed = root != previous
        general_changed = general != previous
        if root_changed and not general_changed:
            return root
        if general_changed and not root_changed:
            return general
        if root_changed:
            return root
    return general if general else root


def choose_launchers(managers: list[TaskManager], state: State) -> SyncDecision:
    """Choose the list changed since the last pass."""

    if not managers:
        return SyncDecision(None)

    if state.get("selected") is None and not state.get("widgets"):
        return SyncDecision(_primary_manager(managers).launchers)

    saved_widgets = state.get("widgets", {})
    known_widget_ids = (
        set(saved_widgets) if isinstance(saved_widgets, dict) else set()
    )
    changed = [
        manager
        for manager in managers
        if str(manager.widget) in known_widget_ids
        and manager.launchers != previous_for_widget(state, manager.widget)
    ]
    if not changed:
        selected = state.get("selected")
        value = (
            selected
            if isinstance(selected, str)
            else _primary_manager(managers).launchers
        )
        return SyncDecision(value)

    changed_values = {manager.launchers for manager in changed}
    if len(changed_values) == 1:
        return SyncDecision(changed[0].launchers)

    return SyncDecision(_primary_manager(managers).launchers, conflict=True)


def _choose_grouping(
    managers: list[TaskManager], state: State,
) -> tuple[Grouping, bool]:
    primary = _primary_manager(managers).grouping
    if primary is None or any(manager.grouping is None for manager in managers):
        raise ValueError("Plasma did not return grouping settings for all task managers")
    if "grouping" not in state:
        return primary, False

    saved = state["grouping"]
    previous = Grouping.from_record(saved["selected"])
    known_widgets = set(saved["widgets"])
    changed = {
        manager.grouping
        for manager in managers
        if manager.widget in known_widgets and manager.grouping != previous
    }
    if not changed:
        return previous, False
    if len(changed) == 1:
        chosen = next(iter(changed))
        assert chosen is not None
        return chosen, False
    return primary, True


def sync_once(
    client: PlasmaSyncClient,
    state_path: Path,
    *,
    dry_run: bool = False,
    sync_grouping: bool = False,
) -> SyncResult:
    """Run one sync pass against a Plasma client."""

    state = read_state(state_path)
    managers = client.task_managers(state, include_grouping=sync_grouping)
    decision = choose_launchers(managers, state)
    if decision.launchers is None:
        return SyncResult(
            managers=0,
            changed=False,
            conflict=False,
            launchers=None,
        )

    needs_write = any(
        item.root != decision.launchers or item.general != decision.launchers
        for item in managers
    )
    synced = [
        replace(
            item,
            root=decision.launchers,
            general=decision.launchers,
            launchers=decision.launchers,
        )
        for item in managers
    ]
    new_state = from_managers(synced, decision.launchers)
    grouping_changes: dict[int, dict[str, int | list[str]]] = {}
    grouping_conflict = False
    if sync_grouping:
        grouping, grouping_conflict = _choose_grouping(managers, state)
        target = grouping.to_record()
        for manager in managers:
            assert manager.grouping is not None
            current = manager.grouping.to_record()
            changes = {
                key: value for key, value in target.items() if current[key] != value
            }
            if changes:
                grouping_changes[manager.widget] = changes
        new_state["grouping"] = {
            "selected": target,
            "widgets": [manager.widget for manager in managers],
        }
    elif "grouping" in state:
        new_state["grouping"] = state["grouping"]
    if "panel_widgets" in state:
        new_state["panel_widgets"] = state["panel_widgets"]

    if not dry_run:
        if needs_write:
            client.set_all_launchers(decision.launchers)
        if grouping_changes:
            client.set_grouping(grouping_changes)
        if new_state != state:
            write_state(state_path, new_state)

    return SyncResult(
        managers=len(managers),
        changed=needs_write or bool(grouping_changes),
        conflict=decision.conflict or grouping_conflict,
        launchers=decision.launchers,
    )
