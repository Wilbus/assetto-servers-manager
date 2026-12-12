"""Browser tests: the real app under uvicorn, driven by headless Chromium.

Same fakes as the route tests (in-memory Docker, stub game server, fake steamcmd),
so everything a user can see and click is exercised without a daemon, a game
install or a Steam account. Run one with a visible browser:

    scripts/test.sh tests/browser/test_edit_ui.py --headed --slowmo 300
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
import uvicorn
from playwright.sync_api import Page, expect

from helpers import PASSWORD, free_port

# Generous for a loaded machine, still far shorter than Playwright's 30 s default.
expect.set_options(timeout=8_000)

# Long enough to see one status poll (every 5 s) land.
POLL_WAIT = 8_000


def pytest_collection_modifyitems(items) -> None:
    here = Path(__file__).parent
    for item in items:
        if here in Path(item.fspath).parents:
            item.add_marker(pytest.mark.browser)


class LiveServer:
    def __init__(self, app) -> None:
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=self.port, log_level="warning",
            lifespan="off",
            # Open SSE streams would otherwise hold shutdown up indefinitely.
            timeout_graceful_shutdown=1))
        self.thread = threading.Thread(target=self.server.run, daemon=True,
                                       name="live-server")
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("uvicorn did not start")
            time.sleep(0.02)

    def close(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)


class UI:
    """The page plus the bits of navigation every test repeats."""

    def __init__(self, page: Page, base: str) -> None:
        self.page = page
        self.base = base
        page.set_default_timeout(8_000)

    def url(self, path: str) -> str:
        return self.base + path

    def goto(self, path: str) -> Page:
        self.page.goto(self.url(path))
        return self.page

    def login(self) -> Page:
        self.goto("/login")
        self.page.fill("#password", PASSWORD)
        self.page.click("button[type=submit]")
        expect(self.page).to_have_url(self.url("/"))
        return self.page

    def toast(self, text: str):
        """The toast carrying `text`, once it is on screen."""
        toast = self.page.get_by_test_id("toast").filter(has_text=text)
        expect(toast).to_be_visible()
        return toast

    def settled(self) -> None:
        """Wait for HTMX to finish: no request in flight and nothing settling.

        Swapped-in elements only get their own hx- behaviour when the settle step
        runs (20 ms later), so interacting with a just-swapped control before then
        would be lost -- no person is that fast, but a test is.
        """
        self.page.wait_for_function(
            "() => !document.querySelector('.htmx-request, .htmx-swapping, .htmx-settling')")

    def mark_page(self) -> None:
        """Tag the window, so a later check can prove no full reload happened."""
        self.page.evaluate("window.__noReload = true")

    def assert_not_reloaded(self) -> None:
        assert self.page.evaluate("window.__noReload === true"), "the page reloaded"


@pytest.fixture
def live(app):
    server = LiveServer(app)
    yield server
    server.close()


@pytest.fixture
def ui(live, page: Page) -> UI:
    # `live` first, so teardown closes the page before stopping the server.
    return UI(page, live.url)


@pytest.fixture
def signed_in(ui) -> UI:
    ui.login()
    return ui
