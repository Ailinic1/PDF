"""One open document per tab.

A :class:`DocumentTab` owns everything that belongs to a single document - the PDF
itself, its canvas, its rasteriser, its undo history and its chapter scan - so opening a
second file cannot disturb the first. The window keeps only what is genuinely shared:
the toolbars, the chapters dock and the status bar, all of which follow whichever tab is
in front.

Tabs can be gathered into groups, the way Chrome does it (see :mod:`.groups`): each group
is one unbroken run of tabs with a coloured chip at its head and a line of its colour
underneath, and can be named, recoloured, folded down to the chip, dragged as a whole,
ungrouped or closed together.
"""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QStackedLayout,
    QStackedWidget,
    QTabBar,
    QTabWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .commands import UndoStack
from .document import PdfDocument
from .groups import GROUP_COLORS, GroupChip, GroupEditor, TabGroup
from .navhistory import NavigationHistory
from .outline import Chapter, ChapterFinder
from .render import PageRenderer
from .viewer import PdfView
from .widgets import swatch_icon
from .xfa_view import XfaFormView

log = logging.getLogger(__name__)

#: Page-bitmap budget for the tab you are looking at, and for the ones you are not.
#: Background tabs keep enough to come back instantly without holding a cache each.
ACTIVE_CACHE_BYTES = 160 * 1024 * 1024
BACKGROUND_CACHE_BYTES = 24 * 1024 * 1024

#: Size of the cross on each tab's close button, in pixels.
CLOSE_ICON_PX = 12
#: Thickness of the line in a group's colour under each of its tabs.
GROUP_LINE_PX = 3


def close_icon(color: str) -> QIcon:
    """A small cross, drawn rather than shipped so it follows the theme."""
    pixmap = QPixmap(CLOSE_ICON_PX, CLOSE_ICON_PX)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(QColor(color))
    pen.setWidthF(1.6)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    inset = 3
    far = CLOSE_ICON_PX - inset
    painter.drawLine(inset, inset, far, far)
    painter.drawLine(far, inset, inset, far)
    painter.end()
    return QIcon(pixmap)


class DocumentTab(QWidget):
    """One open PDF: its canvas, renderer, undo stack and chapter scan."""

    def __init__(self, doc: PdfDocument, parent: QWidget | None = None):
        super().__init__(parent)
        self.doc = doc
        self.renderer = PageRenderer(self, cache_bytes=BACKGROUND_CACHE_BYTES)
        self.view = PdfView(self)
        self.undo_stack = UndoStack(self)
        self.nav_history = NavigationHistory(self)
        self.chapter_finder = ChapterFinder(self)
        self.chapters: list[Chapter] = []
        self.chapters_source = "loading"
        #: Page and zoom are restored the first time the tab is shown: a hidden
        #: canvas has no real size to fit to.
        self.restored = False
        #: The group this tab belongs to, if any.
        self.group: TabGroup | None = None
        #: Per-tab debounced autosave timer, driven by :class:`MainWindow`.
        self.autosave_timer = QTimer(self)
        self.autosave_timer.setSingleShot(True)
        self.autosave_first_dirty: float | None = None

        self.xfa_view: XfaFormView | None = None
        self._xfa_banner: QFrame | None = None
        self._stack: QStackedWidget | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.renderer.set_document(doc)
        self.view.set_document(doc, self.renderer)

        if doc.has_xfa:
            self._stack = QStackedWidget(self)

            # Page 0: standard PDF canvas with a slim banner to open XFA Form View
            pdf_page = QWidget(self._stack)
            pdf_layout = QVBoxLayout(pdf_page)
            pdf_layout.setContentsMargins(0, 0, 0, 0)
            pdf_layout.setSpacing(0)

            banner = QFrame(pdf_page)
            banner.setObjectName("xfaPdfBanner")
            b_layout = QHBoxLayout(banner)
            b_layout.setContentsMargins(12, 6, 12, 6)
            msg = (
                "Dynamic XFA form detected (such as FDA eSTAR). Use XFA Form View to fill all fields."
                if doc.is_dynamic_xfa
                else "This PDF contains an XFA form."
            )
            b_label = QLabel(msg, banner)
            b_btn = QPushButton("Open XFA Form View", banner)
            b_btn.clicked.connect(lambda: self.toggle_xfa_view(True))
            b_layout.addWidget(b_label, 1)
            b_layout.addWidget(b_btn)
            pdf_layout.addWidget(banner)
            pdf_layout.addWidget(self.view, 1)
            self._xfa_banner = banner

            # Page 1: interactive XFA form editor
            self.xfa_view = XfaFormView(doc, self._stack)
            self.xfa_view.switchToPdfRequested.connect(
                lambda: self.toggle_xfa_view(False)
            )

            self._stack.addWidget(pdf_page)
            self._stack.addWidget(self.xfa_view)
            self._stack.setCurrentIndex(1 if doc.is_dynamic_xfa else 0)
            layout.addWidget(self._stack)
        else:
            layout.addWidget(self.view)

    # -- identity -----------------------------------------------------------

    @property
    def path(self) -> Path | None:
        return self.doc.path if self.doc is not None else None

    @property
    def title(self) -> str:
        """Tab label: the file name, marked when there is something unsaved."""
        name = self.doc.display_name if self.doc is not None else "Untitled"
        return f"*{name}" if self.doc is not None and self.doc.dirty else name

    @property
    def dirty(self) -> bool:
        return self.doc is not None and self.doc.dirty

    # -- lifecycle ----------------------------------------------------------

    @property
    def showing_xfa(self) -> bool:
        return self._stack is not None and self._stack.currentIndex() == 1

    def toggle_xfa_view(self, show_xfa: bool) -> None:
        if self._stack is None or self.xfa_view is None:
            return
        if not show_xfa:
            self.xfa_view.commit_active_edit()
        self._stack.setCurrentIndex(1 if show_xfa else 0)

    def apply_colors(self, colors: dict[str, str]) -> None:
        self.view.apply_colors(colors)
        if self.xfa_view is not None:
            self.xfa_view.apply_colors(colors)
        if self._xfa_banner is not None:
            surface = colors.get("surface", colors.get("panel", "#252526"))
            border = colors.get("border", "#3c3c3c")
            text = colors.get("text", "#e0e0e0")
            self._xfa_banner.setStyleSheet(
                f"QFrame#xfaPdfBanner {{ background: {surface}; color: {text}; "
                f"border-bottom: 1px solid {border}; }}"
            )

    def set_active(self, active: bool) -> None:
        """Give the visible tab the page cache; leave the others a small one."""
        self.renderer.set_cache_bytes(
            ACTIVE_CACHE_BYTES if active else BACKGROUND_CACHE_BYTES
        )

    def shutdown(self) -> None:
        """Stop this tab's threads and close its document."""
        self.autosave_timer.stop()
        self.autosave_first_dirty = None
        self.view.cancel_text()
        self.chapter_finder.shutdown()
        self.renderer.shutdown()
        if self.doc is not None:
            self.doc.close()
            self.doc = None


class DocumentTabBar(QTabBar):
    """The tab strip, underlining each group's tabs in its colour."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        #: Where a dragged group would land, while its chip is being dragged.
        self.drop_x: int | None = None

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        owner = self.parentWidget()
        if not isinstance(owner, DocumentTabs):
            return
        painter = QPainter(self)
        for index in range(self.count()):
            tab = owner.tab_at(index)
            if tab is None or tab.group is None or not self.isTabVisible(index):
                continue
            rect = self.tabRect(index)
            # Edge to edge, margin included, so a group reads as one unbroken line.
            painter.fillRect(
                QRect(rect.left(), rect.bottom() - GROUP_LINE_PX + 1, rect.width(), GROUP_LINE_PX),
                QColor(tab.group.hex),
            )
        if self.drop_x is not None:
            painter.fillRect(QRect(self.drop_x - 1, 2, 3, self.height() - 4), QColor(owner.accent))
        painter.end()


class DocumentTabs(QTabWidget):
    """The tab strip, plus the placeholder shown when nothing is open."""

    #: The user asked to close a tab; the window decides whether it may.
    closeRequested = Signal(int)
    #: The user asked to close every tab in a group; the window asks about each.
    closeGroupRequested = Signal(object)
    #: The user asked to open a file straight into a group.
    openInGroupRequested = Signal(object)
    #: A group was made, changed, moved, folded or emptied: the session is out of date.
    groupsChanged = Signal()
    #: Something worth a line in the status bar.
    message = Signal(str)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setTabBar(DocumentTabBar(self))
        self.setObjectName("documentTabs")
        self.setDocumentMode(True)
        self.setMovable(True)
        self.setTabsClosable(True)
        self.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.setUsesScrollButtons(True)
        # Qt's own close button is drawn by the style and disappears under a
        # stylesheet, so each tab gets one Emberleaf draws itself.
        self.setTabsClosable(False)
        self._close_color = "#b0b0b0"
        self.accent = "#858585"
        self.groups: list[TabGroup] = []
        #: The tab under the pointer when a drag on the strip began, and the order then.
        self._pressed: DocumentTab | None = None
        self._order: list[DocumentTab] = []
        #: The group editor last opened, while it is open.
        self.editor: GroupEditor | None = None
        self.tabCloseRequested.connect(self.closeRequested)
        self.currentChanged.connect(self._on_current_changed)
        self.tabBar().setChangeCurrentOnDrag(True)
        # Middle-click closes, the way every other tabbed application behaves.
        self.tabBar().setMouseTracking(True)
        self.tabBar().installEventFilter(self)
        self.tabBar().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tabBar().customContextMenuRequested.connect(self._on_context_menu)

    def eventFilter(self, watched, event) -> bool:
        if watched is self.tabBar():
            kind = event.type()
            if kind == event.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._pressed = self.tab_at(self.tabBar().tabAt(event.position().toPoint()))
                self._order = self.tabs()
            elif kind == event.Type.MouseButtonRelease:
                if event.button() == Qt.MouseButton.MiddleButton:
                    index = self.tabBar().tabAt(event.position().toPoint())
                    if index >= 0:
                        self.closeRequested.emit(index)
                        return True
                elif event.button() == Qt.MouseButton.LeftButton and self._pressed is not None:
                    # Qt is still animating the tab into place; settle once it has.
                    QTimer.singleShot(0, self._settle_drag)
        return super().eventFilter(watched, event)

    # -- access -------------------------------------------------------------

    def current_tab(self) -> DocumentTab | None:
        widget = self.currentWidget()
        return widget if isinstance(widget, DocumentTab) else None

    def tab_at(self, index: int) -> DocumentTab | None:
        widget = self.widget(index)
        return widget if isinstance(widget, DocumentTab) else None

    def tabs(self) -> list[DocumentTab]:
        found = [self.tab_at(index) for index in range(self.count())]
        return [tab for tab in found if tab is not None]

    def find_path(self, path: Path) -> int:
        """Index of the tab already showing ``path``, or -1."""
        target = Path(path).expanduser().resolve()
        for index, tab in enumerate(self.tabs()):
            if tab.path is not None and tab.path == target:
                return index
        return -1

    def reachable(self) -> list[int]:
        """Indices of the tabs that can be switched to: all but those folded away."""
        return [
            index
            for index, tab in enumerate(self.tabs())
            if tab.group is None or not tab.group.collapsed
        ]

    def add_document(self, tab: DocumentTab) -> int:
        index = self.addTab(tab, tab.title)
        self.setTabToolTip(index, str(tab.path or tab.title))
        self.tabBar().setTabButton(
            index, QTabBar.ButtonPosition.RightSide, self._close_button(tab)
        )
        return index

    def removeTab(self, index: int) -> None:
        """Remove a tab, handing its group's chip on if it was carrying it."""
        tab = self.tab_at(index)
        left = QTabBar.ButtonPosition.LeftSide
        if self.tabBar().tabButton(index, left) is not None:
            # Qt deletes a removed tab's buttons, and the chip belongs to the group.
            self.tabBar().setTabButton(index, left, None)
        super().removeTab(index)
        if tab is not None and tab.group is not None:
            group, tab.group = tab.group, None
            if not self.members(group):
                self._drop(group)
            self._dress()
            self.groupsChanged.emit()

    def _close_button(self, tab: DocumentTab) -> QToolButton:
        button = QToolButton(self)
        button.setObjectName("tabClose")
        button.setAutoRaise(True)
        button.setCursor(Qt.CursorShape.ArrowCursor)
        button.setIcon(close_icon(self._close_color))
        button.setIconSize(QSize(CLOSE_ICON_PX, CLOSE_ICON_PX))
        button.setFixedSize(QSize(CLOSE_ICON_PX + 6, CLOSE_ICON_PX + 6))
        button.setToolTip("Close this document")
        # Look the tab up by widget: closing or dragging tabs renumbers them.
        button.clicked.connect(lambda: self.closeRequested.emit(self.indexOf(tab)))
        return button

    def set_colors(self, colors: dict[str, str]) -> None:
        """Re-draw the close crosses when the theme changes."""
        self._close_color = colors.get("text_dim", self._close_color)
        self.accent = colors.get("accent", self.accent)
        for index in range(self.count()):
            button = self.tabBar().tabButton(index, QTabBar.ButtonPosition.RightSide)
            if isinstance(button, QToolButton):
                button.setIcon(close_icon(self._close_color))

    def refresh_title(self, tab: DocumentTab) -> None:
        index = self.indexOf(tab)
        if index < 0:
            return
        if self._folded_host(index):
            # A folded group's chip stands in for its first tab's label.
            self.setTabToolTip(index, f"{tab.group.label} (folded)")
            return
        self.setTabText(index, tab.title)
        self.setTabToolTip(index, str(tab.path or tab.title))

    def step(self, delta: int) -> None:
        """Move to the next or previous tab, wrapping around, skipping folded groups."""
        reachable = self.reachable()
        if len(reachable) < 2:
            return
        current = self.currentIndex()
        if current in reachable:
            position = reachable.index(current) + delta
        else:
            position = 0 if delta > 0 else -1
        self.setCurrentIndex(reachable[position % len(reachable)])

    # -- groups ---------------------------------------------------------------

    def members(self, group: TabGroup) -> list[DocumentTab]:
        """The group's tabs, left to right."""
        return [tab for tab in self.tabs() if tab.group is group]

    def new_group(
        self,
        tabs: list[DocumentTab],
        name: str = "",
        color: str | None = None,
    ) -> TabGroup:
        """Gather ``tabs`` into a new group, where the leftmost of them is."""
        tabs = sorted(tabs, key=self.indexOf)
        group = TabGroup(name=name, color=color if color in GROUP_COLORS else self._next_color())
        chip = GroupChip(group, self.tabBar())
        chip.hide()
        chip.toggled.connect(lambda: self.set_collapsed(group, not group.collapsed))
        chip.menuRequested.connect(lambda: self.edit_group(group))
        chip.dragged.connect(self._on_chip_dragged)
        chip.dropped.connect(lambda point: self._on_chip_dropped(group, point))
        group.chip = chip
        self.groups.append(group)
        for tab in tabs:
            self._leave_group(tab)
        for tab in tabs:
            tab.group = group
        for before, tab in zip(tabs, tabs[1:]):
            self._place_after(tab, before)
        self._dress()
        self.groupsChanged.emit()
        return group

    def add_to_group(self, tab: DocumentTab, group: TabGroup) -> None:
        """Move ``tab`` to the end of ``group`` and make it a member."""
        if tab.group is group or group not in self.groups:
            return
        last = self.members(group)[-1]
        self._leave_group(tab)
        self._place_after(tab, last)
        tab.group = group
        # Something was just put in the group: show it.
        group.collapsed = False
        self._dress()
        self.groupsChanged.emit()

    def remove_from_group(self, tab: DocumentTab) -> None:
        """Take ``tab`` out of its group, setting it down just to the group's right."""
        if tab.group is None:
            return
        self._leave_group(tab)
        self._dress()
        self.groupsChanged.emit()

    def ungroup(self, group: TabGroup) -> None:
        """Dissolve ``group``, leaving its tabs where they are."""
        for tab in self.members(group):
            tab.group = None
        self._drop(group)
        self._dress()
        self.groupsChanged.emit()

    def rename_group(self, group: TabGroup, name: str) -> None:
        group.name = name.strip()
        self._dress()
        self.groupsChanged.emit()

    def recolor_group(self, group: TabGroup, color: str) -> None:
        if color in GROUP_COLORS:
            group.color = color
            self._dress()
            self.groupsChanged.emit()

    def set_collapsed(self, group: TabGroup, collapsed: bool) -> bool:
        """Fold ``group`` down to its chip, or open it again.

        The document in front cannot be folded away, so folding its group first moves to
        the nearest tab outside the group; with nowhere to go, the group stays open.
        """
        if group.collapsed == collapsed or group not in self.groups:
            return True
        current = self.current_tab()
        if collapsed and current is not None and current.group is group:
            members = self.members(group)
            first, last = self.indexOf(members[0]), self.indexOf(members[-1])
            outside = [index for index in self.reachable() if not first <= index <= last]
            if not outside:
                self.message.emit("The group holds every open document, so it stays open")
                return False
            after = [index for index in outside if index > last]
            self.setCurrentIndex(after[0] if after else outside[-1])
        group.collapsed = collapsed
        self._dress()
        self.groupsChanged.emit()
        return True

    def move_group(self, group: TabGroup, boundary: int) -> None:
        """Move the whole of ``group`` to the gap before tab ``boundary`` (``count()`` for
        the end), or to the nearer end of another group the gap would split."""
        members = self.members(group)
        if not members:
            return
        tabs = self.tabs()
        others = [tab for tab in tabs if tab.group is not group]
        slot = sum(1 for tab in tabs[:boundary] if tab.group is not group)
        slot = self._clear_of_groups(others, slot)
        self._apply_order(others[:slot] + members + others[slot:])
        self._dress()
        self.groupsChanged.emit()

    def edit_group(self, group: TabGroup) -> GroupEditor | None:
        """Open the group's editor under its chip, the bubble Chrome shows."""
        chip = group.chip
        if chip is None or group not in self.groups:
            return None
        editor = GroupEditor(group, self)
        editor.renamed.connect(lambda name: self.rename_group(group, name))
        editor.recolored.connect(lambda color: self.recolor_group(group, color))
        editor.openRequested.connect(lambda: self.openInGroupRequested.emit(group))
        editor.foldRequested.connect(lambda: self.set_collapsed(group, not group.collapsed))
        editor.ungroupRequested.connect(lambda: self.ungroup(group))
        editor.closeRequested.connect(lambda: self.closeGroupRequested.emit(group))
        editor.destroyed.connect(self._forget_editor)
        editor.show_at(chip.mapToGlobal(QPoint(0, chip.height() + 4)))
        self.editor = editor
        return editor

    def _forget_editor(self, *_args) -> None:
        self.editor = None

    def tab_menu(self, index: int) -> QMenu | None:
        """The right-click menu for the tab at ``index``."""
        tab = self.tab_at(index)
        if tab is None:
            return None
        menu = QMenu(self)
        menu.addAction("Add tab to new group").triggered.connect(
            lambda: self.edit_group(self.new_group([tab]))
        )
        others = [group for group in self.groups if group is not tab.group]
        if others:
            submenu = menu.addMenu("Add tab to group")
            for group in others:
                action = submenu.addAction(swatch_icon(group.hex, 14), group.label)
                action.triggered.connect(
                    lambda _checked=False, target=group: self.add_to_group(tab, target)
                )
        if tab.group is not None:
            menu.addAction("Remove from group").triggered.connect(
                lambda: self.remove_from_group(tab)
            )
        menu.addSeparator()
        menu.addAction("Close tab").triggered.connect(
            lambda: self.closeRequested.emit(self.indexOf(tab))
        )
        return menu

    def _on_context_menu(self, point: QPoint) -> None:
        menu = self.tab_menu(self.tabBar().tabAt(point))
        if menu is not None:
            menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            menu.popup(self.tabBar().mapToGlobal(point))

    # -- keeping groups whole ----------------------------------------------------

    def _on_current_changed(self, index: int) -> None:
        """Whatever brought a folded tab forward, open its group to show it."""
        tab = self.tab_at(index)
        if tab is not None and tab.group is not None and tab.group.collapsed:
            tab.group.collapsed = False
            self._dress()
            self.groupsChanged.emit()

    def _settle_drag(self) -> None:
        """A tab was dragged: decide which group, if any, it now belongs to.

        Dropped between two tabs of one group it joins that group; dropped next to its
        own group it stays; anywhere else it leaves. A folded group cannot be dropped
        into, and dragging a folded group's chip-only tab brings the rest along.
        """
        moved, before = self._pressed, self._order
        self._pressed, self._order = None, []
        if moved is None or self.indexOf(moved) < 0 or self.tabs() == before:
            return
        own = moved.group
        if own is not None and own.collapsed:
            following = [tab for tab in before if tab.group is own and tab is not moved]
            self._regroup_around(moved, [moved] + following)
        else:
            index = self.indexOf(moved)
            left = self.tab_at(index - 1).group if index > 0 else None
            right = self.tab_at(index + 1).group if index + 1 < self.count() else None
            if left is not None and left is right:
                target = left
            elif own is not None and own in (left, right):
                target = own
            else:
                target = None
            if target is not None and target.collapsed:
                # Not into a folded group, where it would vanish: set it down after one.
                self._place_after(moved, self.members(target)[-1])
                target = None
            moved.group = target
            if own is not None and own is not target and not self.members(own):
                self._drop(own)
        self._dress()
        self.groupsChanged.emit()

    def _regroup_around(self, anchor: DocumentTab, members: list[DocumentTab]) -> None:
        """Lay ``members`` out together where ``anchor`` now sits."""
        tabs = self.tabs()
        others = [tab for tab in tabs if tab not in members]
        slot = sum(1 for tab in tabs[: self.indexOf(anchor)] if tab not in members)
        slot = self._clear_of_groups(others, slot)
        self._apply_order(others[:slot] + members + others[slot:])

    @staticmethod
    def _clear_of_groups(others: list[DocumentTab], slot: int) -> int:
        """Nudge a gap in ``others`` to the nearer end of any group it would split."""
        if not 0 < slot < len(others):
            return slot
        group = others[slot - 1].group
        if group is None or others[slot].group is not group:
            return slot
        start = slot
        while start > 0 and others[start - 1].group is group:
            start -= 1
        end = slot
        while end < len(others) and others[end].group is group:
            end += 1
        return start if slot - start <= end - slot else end

    def _on_chip_dragged(self, point: QPoint) -> None:
        bar = self.tabBar()
        boundary = self._boundary_at(point.x())
        visible = [i for i in range(self.count()) if bar.isTabVisible(i)]
        if boundary < self.count() and bar.isTabVisible(boundary):
            bar.drop_x = bar.tabRect(boundary).left()
        elif visible:
            bar.drop_x = bar.tabRect(visible[-1]).right()
        bar.update()

    def _on_chip_dropped(self, group: TabGroup, point: QPoint) -> None:
        self.tabBar().drop_x = None
        self.tabBar().update()
        self.move_group(group, self._boundary_at(point.x()))

    def _boundary_at(self, x: int) -> int:
        """The gap between tabs nearest ``x``, as the index of the tab after it."""
        bar = self.tabBar()
        for index in range(self.count()):
            if bar.isTabVisible(index) and x < bar.tabRect(index).center().x():
                return index
        return self.count()

    def _leave_group(self, tab: DocumentTab) -> None:
        """Take ``tab`` out of its group, moving it clear of the rest of the group."""
        group = tab.group
        if group is None:
            return
        members = self.members(group)
        if tab is not members[-1]:
            self._place_after(tab, members[-1])
        tab.group = None
        if len(members) == 1:
            self._drop(group)

    def _drop(self, group: TabGroup) -> None:
        """Forget an empty or dissolved group, and its chip."""
        if group in self.groups:
            self.groups.remove(group)
        chip, group.chip = group.chip, None
        if chip is not None:
            bar = self.tabBar()
            for index in range(self.count()):
                if bar.tabButton(index, QTabBar.ButtonPosition.LeftSide) is chip:
                    bar.setTabButton(index, QTabBar.ButtonPosition.LeftSide, None)
            chip.hide()
            chip.deleteLater()

    def _place_after(self, tab: DocumentTab, anchor: DocumentTab) -> None:
        source, target = self.indexOf(tab), self.indexOf(anchor)
        destination = target + 1 if source > target else target
        if source != destination:
            self.tabBar().moveTab(source, destination)

    def _apply_order(self, order: list[DocumentTab]) -> None:
        for position, tab in enumerate(order):
            source = self.indexOf(tab)
            if source != position:
                self.tabBar().moveTab(source, position)

    def _next_color(self) -> str:
        """The first colour no group is using yet, as Chrome hands them out."""
        used = [group.color for group in self.groups]
        for key in GROUP_COLORS:
            if key not in used:
                return key
        return list(GROUP_COLORS)[len(self.groups) % len(GROUP_COLORS)]

    def _folded_host(self, index: int) -> bool:
        """Whether the tab at ``index`` is standing in for a folded group's chip."""
        tab = self.tab_at(index)
        return (
            tab is not None
            and tab.group is not None
            and tab.group.collapsed
            and (index == 0 or self.tab_at(index - 1).group is not tab.group)
        )

    def _dress(self) -> None:
        """Make the strip show the groups as they are.

        The chip rides on the left of each group's first tab. A folded group keeps only
        that tab, emptied down to the chip, and hides the rest.
        """
        bar = self.tabBar()
        left, right = QTabBar.ButtonPosition.LeftSide, QTabBar.ButtonPosition.RightSide
        wanted: list = []
        previous = None
        for index in range(self.count()):
            tab = self.tab_at(index)
            group = tab.group if tab is not None else None
            wanted.append(group.chip if group is not None and group is not previous else None)
            previous = group
        # Unhook first, so a chip that moves is never on two tabs at once.
        for index, chip in enumerate(wanted):
            current = bar.tabButton(index, left)
            if current is not None and current is not chip:
                bar.setTabButton(index, left, None)
        for group in self.groups:
            if group.chip is not None:
                group.chip.refresh(len(self.members(group)))
        for index, chip in enumerate(wanted):
            tab = self.tab_at(index)
            if chip is not None and bar.tabButton(index, left) is not chip:
                bar.setTabButton(index, left, chip)
            folded = tab is not None and tab.group is not None and tab.group.collapsed
            host = chip is not None
            if bar.isTabVisible(index) != (host or not folded):
                bar.setTabVisible(index, host or not folded)
            close = bar.tabButton(index, right)
            if folded and close is not None:
                bar.setTabButton(index, right, None)
                close.deleteLater()
            elif not folded and close is None and tab is not None:
                bar.setTabButton(index, right, self._close_button(tab))
            if tab is not None:
                if folded and host:
                    self.setTabText(index, "")
                    self.setTabToolTip(index, f"{tab.group.label} (folded)")
                else:
                    # Set even when unchanged: it is what makes the strip re-measure a
                    # chip that has grown or shrunk.
                    self.setTabText(index, tab.title)
                    self.setTabToolTip(index, str(tab.path or tab.title))
        bar.update()


class EmptyState(QWidget):
    """What the window shows when every tab has been closed."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("emptyState")
        label = QLabel(
            "No document open\n\nCtrl+O to open a PDF, or drop one here", self
        )
        label.setObjectName("emptyStateLabel")
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout = QVBoxLayout(self)
        layout.addWidget(label)


class Workspace(QWidget):
    """Swaps between the tab strip and the empty state."""

    def __init__(self, tabs: DocumentTabs, parent: QWidget | None = None):
        super().__init__(parent)
        self.tabs = tabs
        self.empty = EmptyState(self)
        self._layout = QStackedLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.addWidget(self.empty)
        self._layout.addWidget(tabs)
        self.refresh()

    def refresh(self) -> None:
        self._layout.setCurrentWidget(self.tabs if self.tabs.count() else self.empty)
