"""Data types used by the sync engine."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

TASK_MANAGER_PLUGINS = (
    "org.kde.plasma.icontasks",
    "org.kde.plasma.taskmanager",
)


@dataclass(frozen=True)
class Grouping:
    """The grouping mode and two unordered sets used by Plasma."""

    strategy: int
    app_ids: frozenset[str]
    launcher_urls: frozenset[str]

    @classmethod
    def from_record(cls, record: Any) -> Grouping:
        if isinstance(record, dict):
            strategy = record.get("groupingStrategy")
            app_ids = record.get("groupingAppIdBlacklist")
            urls = record.get("groupingLauncherUrlBlacklist")
            if (
                type(strategy) is int
                and strategy in (0, 1)
                and isinstance(app_ids, list)
                and isinstance(urls, list)
                and all(isinstance(item, str) for item in app_ids + urls)
            ):
                return cls(strategy, frozenset(app_ids), frozenset(urls))
        raise ValueError("Invalid task manager grouping settings")

    def to_record(self) -> dict[str, int | list[str]]:
        return {
            "groupingStrategy": self.strategy,
            "groupingAppIdBlacklist": sorted(self.app_ids),
            "groupingLauncherUrlBlacklist": sorted(self.launcher_urls),
        }


@dataclass(frozen=True)
class TaskManager:
    """A Plasma task manager and its synced settings."""

    panel: int
    screen: int
    widget: int
    plugin: str
    root: str
    general: str
    launchers: str
    grouping: Grouping | None = None


@dataclass(frozen=True)
class SyncDecision:
    """The launcher list chosen for one sync pass."""

    launchers: str | None
    conflict: bool = False


@dataclass(frozen=True)
class SyncResult:
    """The result of one sync pass."""

    managers: int
    changed: bool
    conflict: bool
    launchers: str | None
