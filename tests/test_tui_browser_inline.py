from __future__ import annotations

import pytest
from textual import on
from textual.app import App
from textual.screen import ModalScreen
from textual.widgets import Switch

from flowly.tui.panes import browser_modal as browser_mod
from flowly.tui.panes.browser_modal import BrowserModal, BrowserPanel
from flowly.tui.panes.composer import Composer


async def _stub_refresh(panel: BrowserPanel) -> None:
    panel._initial_enabled = False
    panel._browser_connected = None
    panel._sync_primary_action()


@pytest.mark.asyncio
async def test_browser_panel_is_plain_widget_focuses_toggle_and_dismisses(
    monkeypatch,
) -> None:
    monkeypatch.setattr(BrowserPanel, "_refresh_state", _stub_refresh)
    dismissed: list[object] = []

    class _Host(App):
        def compose(self):
            yield BrowserPanel()

        @on(BrowserPanel.Dismissed)
        def _on_dismissed(self, event: BrowserPanel.Dismissed) -> None:
            dismissed.append(event.result)

    assert not issubclass(BrowserPanel, ModalScreen)
    assert issubclass(BrowserModal, ModalScreen)

    app = _Host()
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        assert app.focused is app.query_one("#enabled-switch", Switch)

        await pilot.press("escape")
        await pilot.pause()

    assert dismissed == [None]


@pytest.mark.asyncio
async def test_browser_panel_uses_composer_inline_prompt_surface(monkeypatch) -> None:
    monkeypatch.setattr(BrowserPanel, "_refresh_state", _stub_refresh)

    class _Host(App):
        def compose(self):
            yield Composer()

    app = _Host()
    async with app.run_test(size=(120, 36)) as pilot:
        composer = app.query_one(Composer)
        await composer.show_picker(BrowserPanel(), inline=True)
        await pilot.pause()

        panel = app.query_one(BrowserPanel)
        picker_host = app.query_one("#composer-picker")

        assert composer.has_class("picker-inline-open")
        assert not app.query_one("#composer-input-row").display
        assert picker_host.styles.overlay != "screen"
        assert panel.styles.background.a == 0
        assert panel.region.width == picker_host.content_region.width
        assert panel.region.height <= 24
        assert app.focused is app.query_one("#enabled-switch", Switch)



@pytest.mark.asyncio
async def test_browser_panel_speaks_of_flowlys_browser_and_reads_its_status(monkeypatch) -> None:
    import re

    from textual.widgets import Label, Static

    asked: list[str] = []

    class _Response:
        status_code = 200

        def json(self) -> dict:
            return {"ok": True, "connected": True, "active_provider": "flowly-embedded-browser", "providers": []}

    class _Client:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc) -> None:
            return None

        async def get(self, url: str) -> _Response:
            asked.append(url)
            return _Response()

    monkeypatch.setattr("httpx.AsyncClient", _Client)

    class _Host(App):
        def compose(self):
            yield BrowserPanel()

    app = _Host()
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        panel = app.query_one(BrowserPanel)
        text = "\n".join(str(widget.render()) for widget in panel.query(Static)) + "\n" + "\n".join(
            str(widget.render()) for widget in panel.query(Label)
        )

    assert asked and all(url.endswith("/api/browser/status") for url in asked)
    assert "Flowly's browser connected" in text
    assert not re.search(r"extension|web store|side panel|chrome", text, re.IGNORECASE)
    assert "open_store" not in {binding[1] for binding in BrowserPanel.BINDINGS}
