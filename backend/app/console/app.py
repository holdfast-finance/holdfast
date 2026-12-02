"""The Holdfast console: a window onto the same reads as the plain commands."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import ClassVar

import httpx
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.notifications import SeverityLevel
from textual.reactive import reactive
from textual.screen import Screen
from textual.widgets import Footer, ListItem, ListView, Static
from textual.worker import Worker, WorkerState

from app import __version__
from app.console.control import doctor, fetch_snapshot, resolve, sign_out
from app.console.engine import (
    Snapshot,
    changes,
    empty_snapshot,
)
from app.console.errors import ControlError
from app.console.modals import CSS as MODAL_CSS
from app.console.modals import ConfirmModal, TextModal
from app.console.render import (
    account_detail,
    account_row,
    connection_detail,
    connection_row,
    import_detail,
    import_row,
    monitor,
    transaction_detail,
    transaction_row,
)
from app.console.store import SavedSession, load_session, load_settings, save_settings
from app.console.theme import DARK, LIGHT, Palette

CSS = (
    MODAL_CSS
    + """
Screen { background: $background; }

#monitor {
    height: auto;
    max-height: 70%;
    padding: 1 3;
    background: $background;
    border-bottom: solid $panel;
    overflow-y: auto;
}

#menu-title, #list-title {
    height: 1;
    margin-top: 1;
    padding: 0 3;
    color: $secondary;
}

#menu, #items {
    background: $background;
    padding: 1 2 0 1;
    scrollbar-size-vertical: 1;
}

#menu:focus, #items:focus { background-tint: $foreground 0%; }

#menu ListItem, #items ListItem {
    background: transparent;
    padding: 0 1;
    border-left: thick $background;
}

#items ListItem { margin-bottom: 1; }
TransactionsScreen #items ListItem, ImportsScreen #items ListItem { margin-bottom: 0; }

#menu ListItem.-highlight, #menu:focus ListItem.-highlight,
#items ListItem.-highlight, #items:focus ListItem.-highlight {
    color: $foreground;
    background: $surface;
    text-style: none;
    border-left: thick $primary;
}

#items ListItem.flash { background: $panel; }
ListItem Static.muted { color: $secondary; }
"""
)

HELP = """\
Everywhere
  ↑ ↓ or j k     move
  enter          choose
  esc            back
  ?              this list
  f              read everything again now
  ctrl+t         dark or light theme (remembered)
  q / ctrl+c     quit from the dashboard; ctrl+c anywhere

  Run holdfast-console --no-mouse (or set HOLDFAST_CONSOLE_MOUSE=0)
  to leave the mouse to tmux or another multiplexer.

Dashboard
  a  accounts    t  transactions
  c  connections i  imports

Lists
  enter  the highlighted row
  esc    back to the dashboard

This console only reads. It does not start a sync, an import, or Plaid Link,
and it does not change a category. Signing out ends the server session and
deletes the cookie on this machine. Nothing it starts keeps running after
the window closes.

State stays in $XDG_STATE_HOME/holdfast/console/ (or HOLDFAST_STATE_DIR),
readable only by you. The session file holds the cookie, not a password
and not a ledger row.
"""

MenuEntries = list[tuple[str, str]]
BACK = ("← back", "back")
FLASH_S = 2
REMOTE_INTERVAL_S = 30
BACKGROUND = frozenset({"remote"})


class MenuItem(ListItem):
    def __init__(self, label: str, action_id: str) -> None:
        body = Static(label, markup=False)
        if action_id == "back":
            body.add_class("muted")
        super().__init__(body)
        self.action_id = action_id


class Row(ListItem):
    def __init__(self, key: str, text: Text, state: str = "") -> None:
        super().__init__(Static(text))
        self.key = key
        self.state = state

    def update_text(self, text: Text) -> None:
        self.query_one(Static).update(text)


class Monitor(Static):
    def on_mount(self) -> None:
        self.watch(self.app, "generation", self._redraw)
        self.watch(self.app, "theme", self._redraw)

        def tick() -> None:
            self.refresh(layout=True)

        self.set_interval(1, tick)

    def _redraw(self, _value: object = None) -> None:
        self.refresh(layout=True)

    def render(self) -> Text:
        app: HoldfastConsole = self.app  # type: ignore[assignment]
        width = (self.size.width or 80) - 2
        return monitor(app.snap, __version__, width, app.palette)


class DashboardScreen(Screen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("a", "app.open('accounts')", "Accounts"),
        Binding("t", "app.open('transactions')", "Transactions"),
        Binding("c", "app.open('connections')", "Connections"),
        Binding("i", "app.open('imports')", "Imports"),
        Binding("question_mark", "app.help", "Help"),
        Binding("escape,left", "menu_back", "Back", show=False),
        Binding("q", "app.quit", "Quit"),
        Binding("j", "cursor('down')", show=False),
        Binding("k", "cursor('up')", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._stack: list[tuple[str, MenuEntries]] = []

    def compose(self) -> ComposeResult:
        yield Monitor(id="monitor")
        yield Static("", id="menu-title")
        yield ListView(id="menu")
        yield Footer()

    async def on_mount(self) -> None:
        self.query_one("#menu", ListView).focus()
        await self._push("menu", self._root())

    def _root(self) -> MenuEntries:
        return [
            ("Watch accounts", "accounts"),
            ("Watch transactions", "transactions"),
            ("Watch connections", "connections"),
            ("Watch import runs", "imports"),
            ("Sign out…", "sign-out"),
            ("Refresh now", "refresh"),
            ("Check the server (doctor)", "doctor"),
            ("Theme…", "theme-menu"),
            ("Keys and help", "help"),
            ("Quit", "quit"),
        ]

    def _theme_entries(self) -> MenuEntries:
        app: HoldfastConsole = self.app  # type: ignore[assignment]
        current = app.theme
        entries = [
            (f"{'●' if current == theme.name else '  '} {label}", f"theme:{theme.name}")
            for label, theme in (("dark", DARK), ("light", LIGHT))
        ]
        return [*entries, BACK]

    async def _push(self, title: str, entries: MenuEntries) -> None:
        self._stack.append((title, entries))
        await self._draw_menu()

    async def _pop(self) -> None:
        if len(self._stack) > 1:
            self._stack.pop()
            await self._draw_menu()

    async def _draw_menu(self) -> None:
        # The separator is the design-system breadcrumb, not a greater-than sign.
        self.query_one("#menu-title", Static).update(" › ".join(title for title, _ in self._stack))  # noqa: RUF001
        menu = self.query_one("#menu", ListView)
        await menu.clear()
        await menu.extend(MenuItem(label, action) for label, action in self._stack[-1][1])
        menu.index = 0

    async def on_list_view_selected(self, event: ListView.Selected) -> None:
        if isinstance(event.item, MenuItem):
            await self._dispatch(event.item.action_id)

    async def _dispatch(self, action: str) -> None:
        app: HoldfastConsole = self.app  # type: ignore[assignment]
        if action == "back":
            await self._pop()
            return
        if action == "theme-menu":
            await self._push("theme", self._theme_entries())
            return
        if action.startswith("theme:"):
            app.set_theme_name(action.split(":", 1)[1])
            await self._pop()
            return
        actions: dict[str, Callable[[], None]] = {
            "accounts": lambda: app.action_open("accounts"),
            "transactions": lambda: app.action_open("transactions"),
            "connections": lambda: app.action_open("connections"),
            "imports": lambda: app.action_open("imports"),
            "sign-out": app.action_sign_out,
            "refresh": app.action_refresh_now,
            "doctor": app.action_doctor,
            "help": app.action_help,
            "quit": app.exit,
        }
        chosen = actions.get(action)
        if chosen is not None:
            chosen()

    async def action_menu_back(self) -> None:
        await self._pop()

    def action_cursor(self, direction: str) -> None:
        menu = self.query_one("#menu", ListView)
        if direction == "down":
            menu.action_cursor_down()
        else:
            menu.action_cursor_up()


class LiveList(Screen[None]):
    TITLE_TEXT = ""
    EMPTY_TEXT = "nothing yet"
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape,q", "app.pop_screen", "Back"),
        Binding("question_mark", "app.help", "Help"),
        Binding("enter", "open_row", "Open", priority=True),
        Binding("j", "cursor('down')", show=False),
        Binding("k", "cursor('up')", show=False),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._keys: list[str] = []

    def compose(self) -> ComposeResult:
        yield Static(self.TITLE_TEXT, id="list-title")
        yield ListView(id="items")
        yield Footer()

    async def on_mount(self) -> None:
        self.query_one("#items", ListView).focus()
        self.watch(self.app, "generation", self._rebuild)
        self.watch(self.app, "theme", self._rebuild)
        await self._rebuild()

    def rows(self, palette: Palette) -> list[tuple[str, Text, str]]:
        raise NotImplementedError

    def detail(self, key: str) -> str | None:
        return None

    async def _rebuild(self, _value: object = None) -> None:
        app: HoldfastConsole = self.app  # type: ignore[assignment]
        listview = self.query_one("#items", ListView)
        rows = self.rows(app.palette)
        if not rows:
            rows = [("", Text(self.EMPTY_TEXT, style=app.palette.muted), "")]
        keys = [key for key, _text, _state in rows]
        if keys == self._keys:
            for item, (_key, text, state) in zip(listview.query(Row), rows, strict=False):
                item.update_text(text)
                if state != item.state:
                    item.state = state
                    self._flash(item)
            return
        previous = self.highlighted()
        await listview.clear()
        await listview.extend(Row(key, text, state) for key, text, state in rows)
        self._keys = keys
        listview.index = keys.index(previous) if previous in keys else 0

    def _flash(self, item: Row) -> None:
        if item.has_class("flash"):
            return
        item.add_class("flash")

        def clear() -> None:
            item.remove_class("flash")

        self.set_timer(FLASH_S, clear)

    def highlighted(self) -> str | None:
        item = self.query_one("#items", ListView).highlighted_child
        if isinstance(item, Row) and item.key:
            return item.key
        return None

    def action_cursor(self, direction: str) -> None:
        items = self.query_one("#items", ListView)
        if direction == "down":
            items.action_cursor_down()
        else:
            items.action_cursor_up()

    def action_open_row(self) -> None:
        key = self.highlighted()
        if not key:
            return
        body = self.detail(key)
        if body:
            self.app.push_screen(TextModal("Row", body))


class AccountsScreen(LiveList):
    TITLE_TEXT = "accounts · enter the row · esc back"
    EMPTY_TEXT = "No accounts yet. Link a bank or import a statement in the web app."

    def rows(self, palette: Palette) -> list[tuple[str, Text, str]]:
        app: HoldfastConsole = self.app  # type: ignore[assignment]
        view = app.snap.accounts
        if view.error:
            return [("", Text(view.error, style=palette.warn), view.error)]
        return [
            (item.id, account_row(item, palette), f"{item.balance}|{item.hidden}|{item.currency}")
            for item in view.items
        ]

    def detail(self, key: str) -> str | None:
        app: HoldfastConsole = self.app  # type: ignore[assignment]
        for item in app.snap.accounts.items:
            if item.id == key:
                return account_detail(item)
        return None


class TransactionsScreen(LiveList):
    TITLE_TEXT = "transactions · newest first · enter the row · esc back"
    EMPTY_TEXT = "No transactions yet. They show up after a sync or an import."

    def rows(self, palette: Palette) -> list[tuple[str, Text, str]]:
        app: HoldfastConsole = self.app  # type: ignore[assignment]
        view = app.snap.transactions
        if view.error:
            return [("", Text(view.error, style=palette.warn), view.error)]
        names = {item.id: item.name for item in app.snap.accounts.items}
        return [
            (
                item.id,
                transaction_row(item, names.get(item.account_id, item.account_id), palette),
                f"{item.amount}|{item.needs_review}|{item.pending}|{item.transfer}",
            )
            for item in view.items
        ]

    def detail(self, key: str) -> str | None:
        app: HoldfastConsole = self.app  # type: ignore[assignment]
        names = {item.id: item.name for item in app.snap.accounts.items}
        for item in app.snap.transactions.items:
            if item.id == key:
                return transaction_detail(item, names.get(item.account_id, item.account_id))
        return None


class ConnectionsScreen(LiveList):
    TITLE_TEXT = "connections · enter the row · esc back"
    EMPTY_TEXT = (
        "No connections yet. Add one in the web app. This console does not open Plaid Link."
    )

    def rows(self, palette: Palette) -> list[tuple[str, Text, str]]:
        app: HoldfastConsole = self.app  # type: ignore[assignment]
        view = app.snap.connections
        if view.error:
            return [("", Text(view.error, style=palette.warn), view.error)]
        return [
            (
                item.id,
                connection_row(item, palette),
                f"{item.status}|{item.last_synced_at}|{item.mapped_accounts}|{item.pending_accounts}",
            )
            for item in view.items
        ]

    def detail(self, key: str) -> str | None:
        app: HoldfastConsole = self.app  # type: ignore[assignment]
        for item in app.snap.connections.items:
            if item.id == key:
                return connection_detail(item)
        return None


class ImportsScreen(LiveList):
    TITLE_TEXT = "imports · running first · enter the row · esc back"
    EMPTY_TEXT = "No import runs yet. Upload a statement in the web app."

    def rows(self, palette: Palette) -> list[tuple[str, Text, str]]:
        app: HoldfastConsole = self.app  # type: ignore[assignment]
        view = app.snap.imports
        if view.error:
            return [("", Text(view.error, style=palette.warn), view.error)]
        ranked = sorted(
            enumerate(view.items),
            key=lambda pair: (_import_rank(pair[1].status), pair[0]),
        )
        return [
            (
                item.id,
                import_row(item, palette),
                f"{item.status}|{item.reconcile_status}|{item.rows_inserted}",
            )
            for _index, item in ranked
        ]

    def detail(self, key: str) -> str | None:
        app: HoldfastConsole = self.app  # type: ignore[assignment]
        for item in app.snap.imports.items:
            if item.id == key:
                return import_detail(item)
        return None


def _import_rank(status: str) -> int:
    if status == "running":
        return 0
    if status == "queued":
        return 1
    return 2


SCREENS: dict[str, type[LiveList]] = {
    "accounts": AccountsScreen,
    "transactions": TransactionsScreen,
    "connections": ConnectionsScreen,
    "imports": ImportsScreen,
}


class HoldfastConsole(App[None]):
    TITLE = "holdfast"
    CSS = CSS
    ENABLE_COMMAND_PALETTE = False
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+c", "quit", "Quit", show=False, priority=True),
        Binding("ctrl+t", "toggle_theme", "Theme", show=False),
        Binding("f", "refresh_now", "Refresh", show=False),
    ]

    generation: reactive[int] = reactive(0)

    def __init__(
        self,
        *,
        state_dir: Path,
        open_view: str | None = None,
        url: str | None = None,
        poll: bool = True,
        initial: Snapshot | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__()
        self._state_dir = state_dir
        self._open_view = open_view
        self._url = url
        self._poll = poll
        self._transport = transport
        self._busy: set[str] = set()
        self._boot_error: str | None = None
        try:
            session = resolve(state_dir, url, False)
        except ControlError as exc:
            self._boot_error = str(exc)
            session = SavedSession("https://localhost", False, None)
        self.snap = initial or empty_snapshot(session.base_url, insecure=session.insecure)

    @property
    def palette(self) -> Palette:
        return Palette.from_theme(self.current_theme)

    def on_mount(self) -> None:
        self.register_theme(DARK)
        self.register_theme(LIGHT)
        saved_name = DARK.name
        try:
            saved = load_settings(self._state_dir)
        except ControlError as exc:
            self._note(str(exc), "warning", timeout=8)
            saved = {}
        chosen = saved.get("theme")
        if chosen in {DARK.name, LIGHT.name}:
            saved_name = chosen
        self.theme = saved_name
        self.push_screen(DashboardScreen())
        if self._open_view in SCREENS:
            self.push_screen(SCREENS[self._open_view]())
        if self._boot_error:
            self._note(self._boot_error, "error", timeout=8)
        if self._poll:

            def poll() -> None:
                self._poll_remote()

            self.set_interval(REMOTE_INTERVAL_S, poll)
            self._poll_remote()

    def _lane(self, name: str, read: Callable[[], object], apply: Callable[[object], None]) -> None:
        if name in self._busy:
            if name not in BACKGROUND:
                self._note("Still working on the last request", "warning")
            return
        self._busy.add(name)

        def release() -> None:
            self._busy.discard(name)

        def blocking() -> None:
            try:
                value = read()
            finally:
                self.call_from_thread(release)
            self.call_from_thread(apply, value)

        self.run_worker(blocking, thread=True, group=name, exit_on_error=False, name=name)

    def _poll_remote(self) -> None:
        def read() -> Snapshot:
            session = resolve(self._state_dir, self._url, False)
            return fetch_snapshot(session, self._transport)

        def apply(value: object) -> None:
            if not isinstance(value, Snapshot):
                return
            for severity, message in changes(self.snap, value):
                self._note(message, severity, timeout=8 if severity == "error" else 5)
            self.snap = value
            self.generation += 1

        self._lane("remote", read, apply)

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        if event.state is not WorkerState.ERROR:
            return
        group = event.worker.group
        if isinstance(group, str):
            self._busy.discard(group)
        error = event.worker.error
        if isinstance(error, ControlError):
            message = str(error)
        else:
            message = f"{event.worker.name} failed: {error}"
        self._note(message, "warning" if group in BACKGROUND else "error", timeout=8)

    def action_open(self, view: str) -> None:
        screen = SCREENS.get(view)
        if screen is None or isinstance(self.screen, screen):
            return
        self.push_screen(screen())

    def action_help(self) -> None:
        if isinstance(self.screen, TextModal):
            return
        self.push_screen(TextModal("Keys and help", HELP))

    def action_refresh_now(self) -> None:
        if "remote" in self._busy:
            self._note("Still working on the last request", "warning")
            return
        self._poll_remote()

    def action_doctor(self) -> None:
        def read() -> str:
            session = resolve(self._state_dir, self._url, False)
            report = doctor(self._state_dir, session, self._transport)
            return report.report

        def apply(value: object) -> None:
            self.push_screen(TextModal("Doctor", str(value)))
            self._poll_remote()

        self._lane("doctor", read, apply)

    def action_sign_out(self) -> None:
        try:
            saved = load_session(self._state_dir)
        except ControlError as exc:
            self._note(str(exc), "error", timeout=8)
            return
        if (saved is None or saved.cookie is None) and self.snap.session.status != "ok":
            self._note("No session is saved")
            return

        def confirmed(yes: bool | None) -> None:
            if yes is True:
                self._lane("sign-out", self._sign_out, self._after_sign_out)

        self.push_screen(
            ConfirmModal(
                "Sign out",
                "This ends the server session and deletes the cookie on this machine. "
                "The ledger is not changed.",
                "Sign out",
            ),
            confirmed,
        )

    def _sign_out(self) -> str:
        session = resolve(self._state_dir, self._url, False)
        return sign_out(self._state_dir, session, transport=self._transport)

    def _after_sign_out(self, value: object) -> None:
        self._note(str(value))
        self.action_refresh_now()

    def _note(self, message: str, severity: str = "information", *, timeout: int = 5) -> None:
        """Toast plain text. Server names and filenames are data, not markup."""
        if severity == "error":
            level: SeverityLevel = "error"
        elif severity == "warning":
            level = "warning"
        else:
            level = "information"
        self.notify(message, severity=level, timeout=timeout, markup=False)

    def set_theme_name(self, name: str) -> None:
        if name not in {DARK.name, LIGHT.name}:
            return
        self.theme = name

        def save() -> str:
            current = load_settings(self._state_dir)
            current["theme"] = name
            save_settings(self._state_dir, current)
            return name

        def apply(_value: object) -> None:
            return

        self._lane("theme-save", save, apply)

    def action_toggle_theme(self) -> None:
        self.set_theme_name(LIGHT.name if self.theme == DARK.name else DARK.name)
