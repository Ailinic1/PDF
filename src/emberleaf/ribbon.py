"""IndependentCAD-style AppBar, Ribbon, color-coded icon tiles, and hover readout.

Layout adopted from IndependentCAD (App.tsx, FileMenu.tsx, Ribbon.tsx, main.css):
- Top AppBar: app identity, File and View dropdown menus, current document name,
  and quick-access square icon buttons.
- Ribbon:
  - Row 1: uppercase tracked tab strip with a 2px accent underline on the active
    tab, plus a dedicated tool-name readout box on the right that updates
    immediately as the pointer hovers any tool or control.
  - Row 2: named tool groups separated by thin 1px dividers, each containing
    compact square color-coded icon buttons (and inline controls) with the
    uppercase tracked group name centered beneath.
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QEvent, QObject, QSize, Qt, Signal
from PySide6.QtGui import QAction, QIcon, QKeySequence
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .icons import icon_color, tool_icon


@dataclass(frozen=True)
class ToolInfo:
    """Metadata shown in the dedicated hover tool-name area."""

    name: str
    shortcut: str = ""
    hint: str = ""
    icon_name: str = "file"


class ToolHoverReadout(QFrame):
    """Dedicated readout box displaying the hovered tool's colour, name, shortcut, and hint."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("toolHoverBox")
        self.setFixedHeight(24)
        self.setMinimumWidth(280)
        self.setMaximumWidth(560)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        self._theme = "dark"
        self._active_info = ToolInfo("Select", "S", "Select annotations or drag text", "select")
        self._hover_info: ToolInfo | None = None

        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 0, 8, 0)
        layout.setSpacing(6)

        self.swatch = QLabel(self)
        self.swatch.setObjectName("toolHoverSwatch")
        self.swatch.setFixedSize(10, 10)
        layout.addWidget(self.swatch)

        self.name_label = QLabel(self)
        self.name_label.setObjectName("toolHoverName")
        layout.addWidget(self.name_label)

        self.shortcut_label = QLabel(self)
        self.shortcut_label.setObjectName("toolHoverShortcut")
        layout.addWidget(self.shortcut_label)

        self.hint_label = QLabel(self)
        self.hint_label.setObjectName("toolHoverHint")
        self.hint_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        layout.addWidget(self.hint_label, 1)

        self._render()

    @property
    def hovered_name(self) -> str:
        return self._hover_info.name if self._hover_info is not None else ""

    @property
    def displayed_name(self) -> str:
        return self.name_label.text()

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self._render()

    def set_active_tool(self, info: ToolInfo) -> None:
        self._active_info = info
        if self._hover_info is None:
            self._render()

    def show_hover(self, info: ToolInfo) -> None:
        self._hover_info = info
        self._render()

    def clear_hover(self) -> None:
        if self._hover_info is not None:
            self._hover_info = None
            self._render()

    def _render(self) -> None:
        info = self._hover_info if self._hover_info is not None else self._active_info
        color = icon_color(info.icon_name, self._theme)
        self.swatch.setStyleSheet(
            f"background: {color}; border: 1px solid #00000055; border-radius: 0px;"
        )
        self.name_label.setText(info.name)
        if info.shortcut:
            self.shortcut_label.setText(info.shortcut)
            self.shortcut_label.setVisible(True)
        else:
            self.shortcut_label.setText("")
            self.shortcut_label.setVisible(False)
        self.hint_label.setText(info.hint)
        self.hint_label.setVisible(bool(info.hint))


class HoverTracker(QObject):
    """Event filter that feeds hover enter/leave from any widget into ``ToolHoverReadout``."""

    def __init__(self, readout: ToolHoverReadout, parent: QObject | None = None):
        super().__init__(parent)
        self._readout = readout
        self._map: dict[QWidget, ToolInfo] = {}

    def register(self, widget: QWidget, info: ToolInfo) -> None:
        self._map[widget] = info
        widget.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        widget.installEventFilter(self)

    def update_info(self, widget: QWidget, info: ToolInfo) -> None:
        self._map[widget] = info

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if isinstance(watched, QWidget) and watched in self._map:
            etype = event.type()
            if etype in (QEvent.Type.Enter, QEvent.Type.HoverEnter):
                self._readout.show_hover(self._map[watched])
            elif etype in (QEvent.Type.Leave, QEvent.Type.HoverLeave):
                self._readout.clear_hover()
        return super().eventFilter(watched, event)


class RibbonToolButton(QToolButton):
    """Square-cornered color-coded icon button wired to a QAction and hover readout."""

    def __init__(
        self,
        action: QAction,
        info: ToolInfo,
        tracker: HoverTracker,
        *,
        object_name: str = "ribbonTool",
        button_size: tuple[int, int] = (28, 28),
        icon_px: int = 18,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setObjectName(object_name)
        self._info = info
        self._icon_px = icon_px
        self.setDefaultAction(action)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.setIconSize(QSize(icon_px, icon_px))
        self.setFixedSize(*button_size)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        tracker.register(self, info)

    @property
    def tool_info(self) -> ToolInfo:
        return self._info


class RibbonGroup(QWidget):
    """One named group of tools in the ribbon, with its uppercase title centered underneath."""

    def __init__(self, title: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("ribbonGroup")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(5, 3, 5, 2)
        outer.setSpacing(2)

        self.row = QHBoxLayout()
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setSpacing(2)
        self.row.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        outer.addLayout(self.row, 1)

        self.title_label = QLabel(title.upper(), self)
        self.title_label.setObjectName("ribbonGroupName")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom)
        outer.addWidget(self.title_label)

        self._slots: dict[str, QWidget] = {}

    def add_widget(self, widget: QWidget) -> None:
        self.row.addWidget(widget)

    def add_pair(self, primary: QWidget, secondary: QWidget) -> None:
        """Place a tool tile and its color swatch tightly side by side."""
        holder = QWidget(self)
        holder.setStyleSheet("background: transparent;")
        pair = QHBoxLayout(holder)
        pair.setContentsMargins(0, 0, 0, 0)
        pair.setSpacing(0)
        pair.addWidget(primary)
        pair.addWidget(secondary)
        self.row.addWidget(holder)

    def add_slot(self, key: str, width_hint: int | None = None) -> QWidget:
        """Reserve a slot that hosts a shared stateful widget when this tab is active."""
        slot = QWidget(self)
        slot.setStyleSheet("background: transparent;")
        box = QHBoxLayout(slot)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(0)
        if width_hint is not None:
            slot.setFixedWidth(width_hint)
        self.row.addWidget(slot)
        self._slots[key] = slot
        return slot

    def slot(self, key: str) -> QWidget | None:
        return self._slots.get(key)


class RibbonPage(QWidget):
    """Horizontal strip of ``RibbonGroup``s separated by 1px vertical rules."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("ribbonToolStrip")
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(4, 0, 4, 0)
        self._layout.setSpacing(0)
        self._groups: list[RibbonGroup] = []
        self._stretch_added = False

    def add_group(self, title: str) -> RibbonGroup:
        insert_at = self._layout.count() - 1 if self._stretch_added else self._layout.count()
        if self._groups:
            div = QFrame(self)
            div.setObjectName("ribbonGroupDivider")
            div.setFrameShape(QFrame.Shape.VLine)
            div.setFixedWidth(1)
            div.setContentsMargins(0, 4, 0, 4)
            self._layout.insertWidget(insert_at, div)
            insert_at += 1
        group = RibbonGroup(title, self)
        self._groups.append(group)
        self._layout.insertWidget(insert_at, group)
        return group

    def finish(self) -> None:
        if not self._stretch_added:
            self._layout.addStretch(1)
            self._stretch_added = True

    def find_slot(self, key: str) -> QWidget | None:
        for group in self._groups:
            found = group.slot(key)
            if found is not None:
                return found
        return None


class AppBar(QWidget):
    """IndependentCAD-style compact top application bar with menus and quick actions."""

    def __init__(
        self,
        title: str,
        app_icon: QIcon | None,
        file_menu: QMenu,
        view_menu: QMenu,
        tracker: HoverTracker,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setObjectName("appBar")
        self.setFixedHeight(32)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 0, 8, 0)
        layout.setSpacing(6)

        if app_icon is not None and not app_icon.isNull():
            logo = QLabel(self)
            logo.setStyleSheet("background: transparent;")
            logo.setPixmap(app_icon.pixmap(16, 16))
            layout.addWidget(logo)

        title_lbl = QLabel(title, self)
        title_lbl.setObjectName("appTitle")
        layout.addWidget(title_lbl)

        self.file_button = QToolButton(self)
        self.file_button.setObjectName("appMenuButton")
        self.file_button.setText("File")
        self.file_button.setMenu(file_menu)
        self.file_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.file_button.setFixedHeight(24)
        self.file_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        tracker.register(
            self.file_button,
            ToolInfo("File menu", "", "Open, recent files, save, print, and close", "file"),
        )
        layout.addWidget(self.file_button)

        self.view_button = QToolButton(self)
        self.view_button.setObjectName("appMenuButton")
        self.view_button.setText("View")
        self.view_button.setMenu(view_menu)
        self.view_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.view_button.setFixedHeight(24)
        self.view_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        tracker.register(
            self.view_button,
            ToolInfo("View menu", "", "Panels, layout, zoom presets, rotation, and theme", "view"),
        )
        layout.addWidget(self.view_button)

        self._menu_layout = layout
        self._tracker = tracker
        self._menu_insert_index = layout.indexOf(self.view_button) + 1

        div = QFrame(self)
        div.setObjectName("appBarDivider")
        div.setFixedHeight(16)
        layout.addWidget(div)

        self.doc_label = QLabel("No document", self)
        self.doc_label.setObjectName("appDocName")
        self.doc_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        layout.addWidget(self.doc_label, 1)

        self.quick_layout = QHBoxLayout()
        self.quick_layout.setContentsMargins(0, 0, 0, 0)
        self.quick_layout.setSpacing(2)
        layout.addLayout(self.quick_layout)

    def set_document_name(self, name: str, dirty: bool = False) -> None:
        suffix = " \u2022" if dirty else ""
        self.doc_label.setText(f"{name}{suffix}")

    def add_quick_widget(self, widget: QWidget) -> None:
        self.quick_layout.addWidget(widget)

    def add_menu_button(self, text: str, menu: QMenu) -> QToolButton:
        button = QToolButton(self)
        button.setObjectName("appMenuButton")
        button.setText(text)
        button.setMenu(menu)
        button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        button.setFixedHeight(24)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._menu_layout.insertWidget(self._menu_insert_index, button)
        self._menu_insert_index += 1
        return button


class RibbonBar(QWidget):
    """IndependentCAD-style multi-tab ribbon with a dedicated hover tool-name area."""

    tabChanged = Signal(str)

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("ribbonBar")
        self._tabs: list[tuple[str, QPushButton, RibbonPage]] = []
        self._shared_widgets: dict[str, QWidget] = {}
        self._action_buttons: dict[QAction, list[QToolButton]] = {}
        self._action_icons: list[tuple[QAction, str]] = []
        self._theme = "dark"

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # Row 1: Tab strip + dedicated hover tool name readout
        tab_strip = QWidget(self)
        tab_strip.setObjectName("ribbonTabStrip")
        tab_strip.setFixedHeight(30)
        tab_row = QHBoxLayout(tab_strip)
        tab_row.setContentsMargins(6, 0, 6, 0)
        tab_row.setSpacing(2)

        self._tab_row = QHBoxLayout()
        self._tab_row.setContentsMargins(0, 0, 0, 0)
        self._tab_row.setSpacing(2)
        tab_row.addLayout(self._tab_row)

        tab_row.addStretch(1)

        self.hover_readout = ToolHoverReadout(tab_strip)
        self.hover_tracker = HoverTracker(self.hover_readout, self)
        tab_row.addWidget(self.hover_readout)

        outer.addWidget(tab_strip)

        # Row 2: Scrollable tool strip (scrollbars hidden, matching CAD's .scroll-hidden)
        self._scroll = QScrollArea(self)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setFixedHeight(54)

        self._stack = QStackedWidget(self._scroll)
        self._stack.setObjectName("ribbonToolStrip")
        self._scroll.setWidget(self._stack)
        outer.addWidget(self._scroll)

    @property
    def active_tab(self) -> str:
        index = self._stack.currentIndex()
        if 0 <= index < len(self._tabs):
            return self._tabs[index][0]
        return ""

    def tab_names(self) -> list[str]:
        return [name for name, _btn, _page in self._tabs]

    def register_action_icon(self, action: QAction, icon_name: str) -> None:
        self._action_icons.append((action, icon_name))
        action.setIcon(tool_icon(icon_name, self._theme, size=20))

    def register_shared_widget(self, key: str, widget: QWidget, info: ToolInfo | None = None) -> None:
        self._shared_widgets[key] = widget
        if info is not None:
            self.hover_tracker.register(widget, info)

    def make_tool_button(
        self,
        action: QAction,
        info: ToolInfo,
        *,
        object_name: str = "ribbonTool",
        button_size: tuple[int, int] = (28, 28),
        icon_px: int = 18,
    ) -> RibbonToolButton:
        btn = RibbonToolButton(
            action,
            info,
            self.hover_tracker,
            object_name=object_name,
            button_size=button_size,
            icon_px=icon_px,
            parent=self,
        )
        self._action_buttons.setdefault(action, []).append(btn)
        return btn

    def button_for_action(self, action: QAction) -> QToolButton | None:
        buttons = self._action_buttons.get(action)
        if not buttons:
            return None
        for btn in buttons:
            if btn.isVisible():
                return btn
        return buttons[0]

    def add_tab(self, name: str) -> RibbonPage:
        button = QPushButton(name.upper(), self)
        button.setObjectName("ribbonTab")
        button.setCheckable(True)
        button.setFixedHeight(29)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.clicked.connect(lambda _checked=False, target=name: self.set_active_tab(target))
        self._tab_row.addWidget(button)

        page = RibbonPage(self._stack)
        self._stack.addWidget(page)
        self._tabs.append((name, button, page))
        return page

    def set_active_tab(self, name: str) -> None:
        target_index = -1
        for idx, (tab_name, btn, _page) in enumerate(self._tabs):
            active = tab_name.upper() == name.upper()
            btn.setChecked(active)
            if active:
                target_index = idx
        if target_index < 0:
            return
        self._stack.setCurrentIndex(target_index)
        page = self._tabs[target_index][2]
        for key, widget in self._shared_widgets.items():
            slot = page.find_slot(key)
            if slot is not None:
                layout = slot.layout()
                if widget.parentWidget() is not slot:
                    widget.setParent(slot)
                    layout.addWidget(widget)
                widget.show()
        self.tabChanged.emit(self._tabs[target_index][0])

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        for action, icon_name in self._action_icons:
            action.setIcon(tool_icon(icon_name, theme, size=20))
        self.hover_readout.set_theme(theme)


class ToolbarProxy:
    """Backward-compatible toolbar facade for tests querying ``actions()`` / ``widgetForAction()``."""

    def __init__(self, ribbon: RibbonBar, actions: list[QAction], tab_name: str | None = None):
        self._ribbon = ribbon
        self._actions = list(actions)
        self._tab_name = tab_name
        self._extra_group: RibbonGroup | None = None

    def _group(self) -> RibbonGroup | None:
        if self._extra_group is not None:
            return self._extra_group
        if not self._tab_name:
            return None
        for name, _btn, page in self._ribbon._tabs:
            if name.upper() == self._tab_name.upper():
                self._extra_group = page.add_group("Tools")
                return self._extra_group
        return None

    def actions(self) -> list[QAction]:
        return list(self._actions)

    def widgetForAction(self, action: QAction) -> QToolButton | None:
        return self._ribbon.button_for_action(action)

    def addAction(self, action: QAction) -> QAction:
        return self.insertAction(None, action)

    def insertAction(self, before: QAction | None, action: QAction) -> QAction:
        if before is not None and before in self._actions:
            self._actions.insert(self._actions.index(before), action)
        elif action not in self._actions:
            self._actions.append(action)
        group = self._group()
        if group is not None:
            info = ToolInfo(
                action.text().replace("&", ""),
                action.shortcut().toString(QKeySequence.SequenceFormat.NativeText),
                action.toolTip() or action.text().replace("&", ""),
                "select",
            )
            btn = self._ribbon.make_tool_button(action, info)
            group.add_widget(btn)
        return action

    def addWidget(self, widget: QWidget) -> QAction | None:
        return self.insertWidget(None, widget)

    def insertWidget(self, _before: QAction | None, widget: QWidget) -> QAction | None:
        group = self._group()
        if group is not None:
            group.add_widget(widget)
        return None

    def addSeparator(self) -> QAction | None:
        return self.insertSeparator(None)

    def insertSeparator(self, _before: QAction | None) -> QAction | None:
        return None
