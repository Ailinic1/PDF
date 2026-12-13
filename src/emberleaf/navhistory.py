"""Per-tab Back and Forward navigation history for page jumps."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QObject, Signal

#: Maximum number of positions kept in each direction per tab.
MAX_HISTORY = 100
#: Distance threshold (in PDF points) below which two spots count as the same.
SAME_SPOT_TOLERANCE_PT = 2.0


@dataclass(frozen=True)
class NavLocation:
    """One reading position: page index plus page-relative scroll offsets in PDF points."""

    pno: int
    x_offset: float = 0.0
    y_offset: float = 0.0

    def is_close(self, other: NavLocation, tol: float = SAME_SPOT_TOLERANCE_PT) -> bool:
        """Return whether ``other`` represents effectively the same reading spot."""
        return (
            self.pno == other.pno
            and abs(self.y_offset - other.y_offset) <= tol
            and abs(self.x_offset - other.x_offset) <= tol
        )


class NavigationHistory(QObject):
    """Per-tab Back/Forward stack of :class:`NavLocation` spots."""

    changed = Signal()

    def __init__(self, parent: QObject | None = None, *, max_entries: int = MAX_HISTORY):
        super().__init__(parent)
        self._max_entries = max(1, int(max_entries))
        self._back: list[NavLocation] = []
        self._forward: list[NavLocation] = []

    @property
    def can_go_back(self) -> bool:
        return bool(self._back)

    @property
    def can_go_forward(self) -> bool:
        return bool(self._forward)

    @property
    def back_target(self) -> NavLocation | None:
        return self._back[-1] if self._back else None

    @property
    def forward_target(self) -> NavLocation | None:
        return self._forward[-1] if self._forward else None

    @property
    def back_count(self) -> int:
        return len(self._back)

    @property
    def forward_count(self) -> int:
        return len(self._forward)

    def record(self, location: NavLocation) -> None:
        """Record the reading spot before a jump and clear the forward stack."""
        if not self._back or not self._back[-1].is_close(location):
            self._back.append(location)
            if len(self._back) > self._max_entries:
                del self._back[: len(self._back) - self._max_entries]
        self._forward.clear()
        self.changed.emit()

    def go_back(self, current: NavLocation) -> NavLocation | None:
        """Pop the previous spot and push ``current`` onto the forward stack."""
        if not self._back:
            return None
        target = self._back.pop()
        self._forward.append(current)
        if len(self._forward) > self._max_entries:
            del self._forward[: len(self._forward) - self._max_entries]
        self.changed.emit()
        return target

    def go_forward(self, current: NavLocation) -> NavLocation | None:
        """Pop the next spot and push ``current`` onto the back stack."""
        if not self._forward:
            return None
        target = self._forward.pop()
        self._back.append(current)
        if len(self._back) > self._max_entries:
            del self._back[: len(self._back) - self._max_entries]
        self.changed.emit()
        return target

    def clear(self) -> None:
        """Drop all recorded back and forward positions."""
        if not self._back and not self._forward:
            return
        self._back.clear()
        self._forward.clear()
        self.changed.emit()
