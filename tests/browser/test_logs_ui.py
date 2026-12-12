"""The container log page: streaming into the pane, end of stream, wrap toggle."""

from __future__ import annotations

from playwright.sync_api import expect


def test_lines_stream_in_then_the_end_is_marked(signed_in, new_instance, docker) -> None:
    instance = new_instance()
    docker.logs[instance.id] = ["[server] booting", "[network] Listening to UDP 9700"]
    page = signed_in.goto(f"/instances/{instance.id}/logs")
    log = page.locator("#log")
    expect(log).to_contain_text("[server] booting")
    expect(log).to_contain_text("Listening to UDP 9700")
    expect(log).to_contain_text("[log ended — reload to follow again]")
    expect(page.get_by_test_id("log-state")).to_have_text("ended")
    expect(page.get_by_role("link", name="Reconnect")).to_be_visible()


def test_follow_keeps_the_pane_at_the_bottom(signed_in, new_instance, docker) -> None:
    instance = new_instance()
    docker.logs[instance.id] = [f"line {i}" for i in range(400)]
    page = signed_in.goto(f"/instances/{instance.id}/logs")
    expect(page.locator("#log")).to_contain_text("line 399")
    expect(page.locator("#log")).to_contain_text("[log ended")
    at_bottom = page.evaluate(
        "(el => el.scrollHeight - el.scrollTop - el.clientHeight < 40)"
        "(document.getElementById('log'))")
    assert at_bottom


def test_wrap_toggle_is_remembered(signed_in, new_instance) -> None:
    instance = new_instance()
    page = signed_in.goto(f"/instances/{instance.id}/logs")
    log = page.locator("#log")
    expect(log).not_to_have_class("log nowrap")
    page.uncheck("#wrap")
    expect(log).to_have_class("log nowrap")
    page.reload()
    expect(page.locator("#wrap")).not_to_be_checked()
    expect(page.locator("#log")).to_have_class("log nowrap")
