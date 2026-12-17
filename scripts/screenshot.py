"""Playwright screenshots for the COKE Desk UI (docs/ui-design.md).

Assumes the Desk server is already running (the webapp-testing skill's
with_server.py helper manages that lifecycle). Example, from the repo root:

    python scripts/screenshot.py

Override the base URL with COKE_WEB_URL (default http://127.0.0.1:8931; pick a
port that is free on your machine). Writes PNGs into screenshots/ and fails
(exit 1) on any console error, overflow, or missing expected decision text.
Everything shown is driven through the real gateway and the real one-action
"Create task and run" workflow - no fabricated state.
"""

from __future__ import annotations

import os
import re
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

        def no_h_overflow(page, label: str) -> None:
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), label

        # --- desktop journey (1366x768): list, summary BLOCK, acknowledge ALLOW ---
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

        def pick_and_run(preset: str) -> None:
            page.locator(f'input[name="preset"][value="{preset}"]').check()
            page.get_by_role("button", name="Create task and run").click()
            page.wait_for_load_state("networkidle")

        def choose_another() -> None:
            page.get_by_role("link", name="Choose another task").click()
            page.wait_for_load_state("networkidle")

        # One action: Summary only -> read + lookup allowed, send blocked.
        pick_and_run("summary")
        assert page.locator("text=operation_not_permitted").first.is_visible()
        assert page.locator("text=Nothing was written to the dummy outbox").first.is_visible()
        page.screenshot(path=str(OUT / "desk-summary.png"))

        # Same letter, Acknowledge -> send allowed, one dummy outbox row.
        choose_another()
        pick_and_run("acknowledge")
        assert page.locator("text=registered_recipient_approved").first.is_visible()
        assert page.locator("text=decision flips:").first.is_visible()
        assert page.locator("text=One reply is in the dummy outbox").first.is_visible()
        page.screenshot(path=str(OUT / "desk-desktop.png"))

        # Task details and reply preview live inside the dark task strip.
        summaries = page.locator(".task-summary .task-details summary")
        for idx in range(summaries.count()):
            summaries.nth(idx).click()
        page.wait_for_timeout(120)
        page.screenshot(path=str(OUT / "desk-task-details.png"))
        for idx in range(summaries.count()):
            summaries.nth(idx).click()

        # Desk record (disclosure) shows the real masked dummy reply.
        page.locator("#record > summary").click()
        assert page.locator("#record").get_attribute("open") is not None
        assert page.locator("#outbox", has_text="dummy_outbox_only").is_visible()
        page.locator("#outbox").scroll_into_view_if_needed()
        page.screenshot(path=str(OUT / "desk-outbox.png"))

        # --- alternate review: ASK pauses, both actions visible, keyboard Deny ---
        page.locator("#record > summary").click()  # close the drawer again
        choose_another()
        pick_and_run("alternate_review")
        review = page.locator("#review-panel")
        review.wait_for(state="visible")
        assert page.locator("text=alternate_recipient_review").first.is_visible()
        assert page.locator("text=Nothing is written until you decide").first.is_visible()
        # Element shot first (fast): the 30 s review window is ticking.
        deny = page.get_by_role("button", name=re.compile(r"^Deny"))
        approve = page.get_by_role("button", name="Approve this reply")
        for label, button in (("Deny", deny), ("Approve", approve)):
            bounds = button.bounding_box()
            assert bounds and 0 <= bounds["y"] <= 768 - bounds["height"], (label, bounds)
        page.screenshot(path=str(OUT / "desk-approval.png"))
        review.screenshot(path=str(OUT / "desk-review-ask.png"))
        deny.focus()
        deny.press("Enter")
        page.wait_for_load_state("networkidle")
        page.wait_for_function(
            "document.getElementById('live-status').textContent.includes('clerk_denied')",
            timeout=8000,
        )
        status_text = page.locator("#live-status").inner_text()
        assert "clerk_denied" in status_text, f"deny did not land; status: {status_text}"
        assert page.locator("text=Denied. Outbox unchanged").first.is_visible()
        # The inline result lands in view after the decision, inside the pane.
        outcome = page.locator("text=Denied. Outbox unchanged").first
        obox = outcome.bounding_box()
        assert obox and 0 <= obox["y"] <= 768 - obox["height"], obox
        page.screenshot(path=str(OUT / "desk-after-deny.png"))
        ctx.close()

        # --- mobile (390): list -> detail with return path, then ASK ---
        mctx = browser.new_context(viewport={"width": 390, "height": 844})
        mpage = wire(mctx.new_page())
        mpage.goto(BASE + "/")
        mpage.wait_for_load_state("networkidle")
        no_h_overflow(mpage, "mobile list")
        assert mpage.locator(".letter-pane").is_hidden(), "mobile starts on the list"
        mpage.screenshot(path=str(OUT / "desk-mobile.png"))

        mpage.locator('a.msg-row[href*="case-1002"]').click()
        mpage.wait_for_load_state("networkidle")
        no_h_overflow(mpage, "mobile letter")
        assert mpage.locator(".letter-pane").is_visible()
        assert mpage.locator(".list-pane").is_hidden()
        back = mpage.locator("a.back-link")
        assert back.is_visible()
        mpage.screenshot(path=str(OUT / "desk-mobile-letter.png"))

        back.click()
        mpage.wait_for_load_state("networkidle")
        assert mpage.locator(".list-pane").is_visible()
        assert mpage.locator(".letter-pane").is_hidden()

        # Open the letter again and run Alternate review -> ASK on mobile.
        mpage.locator('a.msg-row[href*="case-1002"]').click()
        mpage.wait_for_load_state("networkidle")
        mpage.locator('input[name="preset"][value="alternate_review"]').check()
        mpage.get_by_role("button", name="Create task and run").click()
        mpage.wait_for_load_state("networkidle")
        mreview = mpage.locator("#review-panel")
        mreview.wait_for(state="visible")
        no_h_overflow(mpage, "mobile ASK")
        for label, button in (
            ("Deny", mpage.get_by_role("button", name=re.compile(r"^Deny"))),
            ("Approve", mpage.get_by_role("button", name="Approve this reply")),
        ):
            bounds = button.bounding_box()
            assert bounds and 0 <= bounds["y"] <= 844 - bounds["height"], (label, bounds)
        mpage.screenshot(path=str(OUT / "desk-mobile-ask.png"))
        mctx.close()

        # --- tablet (820) ---
        tctx = browser.new_context(viewport={"width": 820, "height": 1000})
        tpage = wire(tctx.new_page())
        tpage.goto(BASE + "/?case=case-1002&open=1")
        tpage.wait_for_load_state("networkidle")
        no_h_overflow(tpage, "tablet")
        tpage.screenshot(path=str(OUT / "desk-tablet.png"))
        tpage.locator("#workbench").scroll_into_view_if_needed()
        tpage.screenshot(path=str(OUT / "desk-tablet-letter.png"))
        tctx.close()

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
