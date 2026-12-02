"""Confirm and text dialogs. Confirm focuses Cancel, so a stray Enter changes nothing."""

from __future__ import annotations

from typing import ClassVar

from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Label, Static

CSS = """
ConfirmModal, TextModal { align: center middle; background: $background 60%; }

.modal-box {
    width: 72;
    max-width: 94%;
    height: auto;
    max-height: 90%;
    overflow-y: auto;
    background: $surface;
    border: round $panel;
    padding: 1 2;
}
.modal-wide { width: 100; }
.modal-title { text-style: bold; color: $primary; margin-bottom: 1; }
.modal-body { color: $foreground; margin-bottom: 1; }
.modal-text { height: auto; max-height: 30; background: $background; padding: 0 1; }
.modal-buttons { height: auto; align-horizontal: right; margin-top: 1; }
.modal-buttons Button {
    border: none; height: 1; min-width: 12; padding: 0 2; margin-left: 2;
    background: $panel; color: $foreground; text-style: none;
}
.modal-buttons Button:hover { background: $panel-lighten-1; }
.modal-buttons Button:focus { background: $primary; color: $background; text-style: bold; }
.modal-hint { height: 1; margin-top: 1; color: $secondary; }
"""


def _buttons(yes: str) -> Horizontal:
    return Horizontal(Button(yes, id="yes"), Button("Cancel", id="no"), classes="modal-buttons")


class ConfirmModal(ModalScreen[bool]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("y", "answer(True)", "Yes", show=False),
        Binding("n,escape", "answer(False)", "No", show=False),
        Binding("left", "focus_previous", show=False),
        Binding("right", "focus_next", show=False),
    ]

    def __init__(self, title: str, message: str, yes: str) -> None:
        super().__init__()
        self._title = title
        self._message = message
        self._yes = yes

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box"):
            yield Label(self._title, classes="modal-title")
            with VerticalScroll(classes="modal-text"):
                yield Static(self._message, classes="modal-body", markup=False)
            yield _buttons(self._yes)
            yield Static(
                f"← → move  ·  enter  ·  y {self._yes.lower()}  ·  n / esc cancel",
                classes="modal-hint",
            )

    def on_mount(self) -> None:
        self.query_one("#no", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_answer(self, value: object) -> None:
        self.dismiss(value is True or value == "True")

    def action_focus_previous(self) -> None:
        self.focus_previous()

    def action_focus_next(self) -> None:
        self.focus_next()


class TextModal(ModalScreen[None]):
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape,q,enter", "close", "Close", show=False),
        Binding("j,down", "scroll('down')", show=False),
        Binding("k,up", "scroll('up')", show=False),
    ]

    def __init__(self, title: str, body: str) -> None:
        super().__init__()
        self._title = title
        self._body = body

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal-box modal-wide"):
            yield Label(self._title, classes="modal-title")
            with VerticalScroll(classes="modal-text", id="scroll"):
                yield Static(self._body or "(empty)", markup=False)
            yield Static("↑ ↓ scroll  ·  esc close", classes="modal-hint")

    def action_close(self) -> None:
        self.dismiss(None)

    def action_scroll(self, direction: str) -> None:
        scroll = self.query_one("#scroll", VerticalScroll)
        if direction == "down":
            scroll.scroll_down()
        else:
            scroll.scroll_up()
