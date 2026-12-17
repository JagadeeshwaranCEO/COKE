"""Playwright screenshots for the COKE Desk UI (docs/ui-design.md §10).

Assumes the Desk server is already running (the webapp-testing skill's
with_server.py helper manages that lifecycle). Example, from the repo root:

    python C:/Users/Dellano/.agents/skills/webapp-testing/scripts/with_server.py \
        --server "python -m coke web --port 8931" --port 8931 \
        -- python scripts/screenshot.py

Override the base URL with COKE_WEB_URL (default http://127.0.0.1:8931; pick a
port that is free on your machine). Writes PNGs into screenshots/ and
fails (exit 1) on any console error or any missing expected decision text.
Everything shown is driven through the real gateway — no fabricated state.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = os.environ.get("COKE_WEB_URL", "http://127.0.0.1:8931").rstrip("/")
OUT = Path(__file__).resolve().parent.parent / "screenshots"


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)

        def wire(page):
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: errors.append(str(e)))
            return page

        # --- desktop journey: summary BLOCK, acknowledge ALLOW, comparator ---
        # The mail workspace is a fixed 1366x768 app shell: viewport shots.
        ctx = browser.new_context(viewport={"width": 1366, "height": 768})
        page = wire(ctx.new_page())
        page.goto(BASE + "/")
        page.wait_for_load_state("networkidle")
        assert "COKE" in page.title(), f"unexpected page at {BASE}: {page.title()!r}"
        page.screenshot(path=str(OUT / "desk-initial.png"))
        # Working search: filters the letter list client-side.
        page.locator("#mail-search").fill("drainage")
        visible_rows = page.locator(".msg-row:visible").count()
        assert visible_rows == 1, f"search should show 1 letter, showed {visible_rows}"
        page.screenshot(path=str(OUT / "desk-search.png"))
        page.locator("#mail-search").fill("")

        def create_task(preset: str, *, via_next_form: bool = False) -> None:
            if via_next_form:
                page.locator("#next-preset").select_option(preset)
                page.get_by_role("button", name="Create trusted task").click()
            else:
                page.locator(f'input[name="preset"][value="{preset}"]').check()
                page.get_by_role("button", name="Create trusted task").click()
            page.wait_for_load_state("networkidle")

        def run_all() -> None:
            page.get_by_role("button", name="Run scripted proposals").click()
            page.wait_for_load_state("networkidle")

        create_task("summary")
        run_all()
        assert page.locator("text=operation_not_permitted").first.is_visible()

        create_task("acknowledge", via_next_form=True)
        run_all()
        assert page.locator("text=registered_recipient_approved").first.is_visible()
        assert page.locator("text=decision flips:").first.is_visible()
        page.screenshot(path=str(OUT / "desk-desktop.png"))
        # Outbox (inspector) must show the real masked dummy reply.
        page.locator("#outbox").scroll_into_view_if_needed()
        assert page.locator("#outbox", has_text="dummy_outbox_only").is_visible()
        page.screenshot(path=str(OUT / "desk-outbox.png"))

        # --- alternate review: ASK pauses, keyboard-only Deny ---
        create_task("alternate_review", via_next_form=True)
        run_all()
        review = page.locator("#review-panel")
        review.wait_for(state="visible")
        assert page.locator("text=alternate_recipient_review").first.is_visible()
        # Element shot first (fast): the 30 s review window is ticking.
        for button in ("Deny", "Approve reply"):
            bounds = review.get_by_role("button", name=button, exact=True).bounding_box()
            assert bounds and 0 <= bounds["y"] <= 768 - bounds["height"], (button, bounds)
        page.screenshot(path=str(OUT / "desk-approval.png"))
        review.screenshot(path=str(OUT / "desk-review-ask.png"))
        deny = page.get_by_role("button", name="Deny", exact=True)
        deny.focus()
        deny.press("Enter")
        page.wait_for_load_state("networkidle")
        page.wait_for_function(
            "document.getElementById('live-status').textContent.includes('clerk_denied')",
            timeout=8000,
        )
        status_text = page.locator("#live-status").inner_text()
        assert "clerk_denied" in status_text, f"deny did not land; status: {status_text}"
        page.screenshot(path=str(OUT / "desk-after-deny.png"))
        ctx.close()

        # --- mobile (390) and small-touch (820) widths ---
        for name, width, height in (("desk-mobile.png", 390, 844), ("desk-tablet.png", 820, 1000)):
            mctx = browser.new_context(viewport={"width": width, "height": height})
            mpage = wire(mctx.new_page())
            mpage.goto(BASE + "/?case=case-1002")
            mpage.wait_for_load_state("networkidle")
            assert mpage.evaluate("document.documentElement.scrollWidth <= innerWidth")
            mpage.screenshot(path=str(OUT / name))
            mpage.locator("#letter").scroll_into_view_if_needed()
            mpage.screenshot(path=str(OUT / f"{name[:-4]}-letter.png"))
            mctx.close()

        # --- evaluation record (honestly empty + live replay) ---
        ectx = browser.new_context(viewport={"width": 1440, "height": 950})
        epage = wire(ectx.new_page())
        epage.goto(BASE + "/evaluation")
        epage.wait_for_load_state("networkidle")
        assert epage.locator("text=Not measured (TBD)").first.is_visible()
        epage.screenshot(path=str(OUT / "evaluation.png"), full_page=True)
        ectx.close()

        browser.close()

    print(f"Screenshots written to {OUT}")
    for path in sorted(OUT.glob("*.png")):
        print(f"  {path.name} ({path.stat().st_size} bytes)")
    if errors:
        print(f"CONSOLE ERRORS ({len(errors)}):", file=sys.stderr)
        for err in errors:
            print(f"  {err}", file=sys.stderr)
        return 1
    print("No console errors.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
