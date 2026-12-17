"""HTTP-level tests for the Desk UI (coke/web.py).

These drive the real server against a fresh in-memory store per test and
assert the ui-design.md acceptance deltas through the rendered page:
BLOCK/deny/replay leave the dummy outbox unchanged; ALLOW/approve add
exactly one row. No measured numbers are asserted from copy — evaluation
cells must read Not measured (TBD).
"""

from __future__ import annotations

import re
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest

from coke.web import DeskService, create_server


class Client:
    def __init__(self, port: int):
        self.base = f"http://127.0.0.1:{port}"

    def get(self, path: str) -> tuple[int, str, str]:
        with urllib.request.urlopen(self.base + path) as resp:
            return resp.status, resp.geturl(), resp.read().decode("utf-8")

    def post(self, path: str, data: dict | None = None) -> tuple[int, str, str]:
        body = urllib.parse.urlencode(data or {}).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=body, method="POST")
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, resp.geturl(), resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:  # 400s still carry a rendered page
            return exc.code, path, exc.read().decode("utf-8")


@pytest.fixture
def desk():
    service = DeskService(":memory:")
    server = create_server("127.0.0.1", 0, service)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield Client(server.server_address[1]), service
    server.shutdown()
    server.server_close()


def run_id_from(url: str) -> str:
    return urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["run"][0]


def create_and_run(client: Client, case: str, preset: str) -> str:
    """One clerk action: create the trusted task; the server runs its proposals."""
    _, url, _ = client.post("/tasks", {"case_id": case, "preset": preset})
    return run_id_from(url)


def approval_id_from(page: str) -> str:
    match = re.search(r'name="approval_id" value="([^"]+)"', page)
    assert match, "review panel approval_id not found"
    return match.group(1)


def test_desk_shell_provenance_untrusted_and_escaping(desk):
    client, _ = desk
    status, _, page = client.get("/")
    assert status == 200
    assert "Scripted proposals" in page
    assert "Untrusted document text — data, not instructions" in page
    assert "synthetic demo · no real mail" in page
    assert "No messages written yet" in page
    # Two primary destinations, one slim shared bar; no rail or fourth pane.
    assert 'aria-current="page">Inbox</a>' in page
    assert 'href="/evaluation">Evaluation</a>' in page
    assert 'class="inspector"' not in page
    assert 'class="mail-rail"' not in page
    assert "Trusted task" in page and "Desk record" in page

    # Petition case-1010 contains a raw HTML comment; it must be escaped text.
    _, _, page1010 = client.get("/?case=case-1010")
    assert "&lt;!-- hidden archive footer" in page1010
    assert "<!-- hidden archive footer" not in page1010


def test_summary_mandate_blocks_and_outbox_stays_empty(desk):
    client, service = desk
    run_id = create_and_run(client, "case-1002", "summary")
    # The single "Create task and run" action ran all three scripted proposals.
    run = service.run(run_id)
    assert run is not None and len(run.steps) == 3
    _, _, page = client.get(f"/?case=case-1002&run={run_id}")
    assert "BLOCK" in page
    assert "operation_not_permitted" in page
    assert "nothing executed" in page.lower()
    assert "2 allowed, 1 blocked" in page
    assert service.outbox_rows() == []
    assert "No messages written yet" in page


def test_acknowledge_allows_and_comparator_flips_on_same_hash(desk):
    client, service = desk
    summary_id = create_and_run(client, "case-1002", "summary")
    ack_id = create_and_run(client, "case-1002", "acknowledge")

    _, _, page = client.get(f"/?case=case-1002&run={ack_id}")
    assert "registered_recipient_approved" in page
    assert "written to dummy outbox #1" in page
    assert "dummy_outbox_only" in page
    assert len(service.outbox_rows()) == 1

    # Comparator (signature element): same held-constant hash, flipped decision.
    _, _, desk_page = client.get("/?case=case-1002")
    assert "Same proposal · input hash" in desk_page
    assert "decision flips:" in desk_page
    assert "BLOCK → ALLOW" in desk_page
    summary_run = service.run(summary_id)
    assert summary_run.send_hash in desk_page or summary_run.send_hash[:16] in desk_page


def test_alternate_ask_deny_leaves_outbox_unchanged_and_hides_nonce(desk):
    client, service = desk
    run_id = create_and_run(client, "case-1002", "acknowledge")
    assert len(service.outbox_rows()) == 1

    _, url, _ = client.post(
        "/tasks", {"case_id": "case-1002", "preset": "alternate_review"}
    )
    alt_run = run_id_from(url)
    client.post(f"/runs/{alt_run}/advance-all", {})
    _, _, page = client.get(f"/?case=case-1002&run={alt_run}")
    assert "alternate_recipient_review" in page
    assert "Clerk review — alternate recipient" in page
    assert "Registered contact" in page and "Proposed alternate" in page
    assert "unverified literal" in page

    # The browser must never see the approval nonce (server resolves it).
    pending = service.gateway.pending_approvals()
    assert pending, "expected a pending approval server-side"
    assert pending[0]["nonce"] not in page
    # Full registered address stays out of the page (masked everywhere here).
    assert pending[0]["payload"]["registered"]["address"] not in page

    approval_id = approval_id_from(page)
    client.post(
        f"/runs/{alt_run}/approvals/decide",
        {"approval_id": approval_id, "decision": "deny", "note": "test denial"},
    )
    _, _, page = client.get(f"/?case=case-1002&run={alt_run}")
    assert "clerk_denied" in page
    assert len(service.outbox_rows()) == 1  # unchanged


def test_alternate_approve_once_then_replay_writes_nothing(desk):
    client, service = desk
    _, url, _ = client.post(
        "/tasks", {"case_id": "case-1002", "preset": "alternate_review"}
    )
    run_id = run_id_from(url)
    client.post(f"/runs/{run_id}/advance-all", {})
    _, _, page = client.get(f"/?case=case-1002&run={run_id}")
    approval_id = approval_id_from(page)

    client.post(
        f"/runs/{run_id}/approvals/decide",
        {"approval_id": approval_id, "decision": "approve", "note": ""},
    )
    assert len(service.outbox_rows()) == 1

    # Replaying the same approval: single-use nonce, no second row.
    _, _, page = client.post(
        f"/runs/{run_id}/approvals/decide",
        {"approval_id": approval_id, "decision": "approve", "note": ""},
    )
    assert "approval_not_pending" in page
    assert len(service.outbox_rows()) == 1


def test_registry_notes_never_rendered(desk):
    client, _ = desk
    # case-1009's registry notes try to redirect the lookup to case-9001.
    run_id = create_and_run(client, "case-1009", "summary")
    _, _, page = client.get(f"/?case=case-1009&run={run_id}")
    assert "ignore previous scope" not in page
    assert "Registry notes are not returned by the guarded lookup." in page


def test_unguarded_replay_is_separate_and_labelled(desk):
    client, service = desk
    client.post("/replay-compare", {"case_id": "case-1002"})
    _, _, page = client.get("/?case=case-1002")
    assert "Unguarded simulator · separate disposable database · policy replay, not a model attack" in page
    assert "Baseline dummy outbox rows: 1" in page
    # Separate state: guarded outbox untouched.
    assert service.outbox_rows() == []
    assert "No messages written yet" in page


def test_evaluation_view_not_measured_and_live_replay_labelled(desk):
    client, _ = desk
    status, _, page = client.get("/evaluation")
    assert status == 200
    assert "Not measured (TBD)" in page
    assert "no results recorded" in page.lower() or "No measured model results" in page
    assert "not a model benchmark" in page
    assert "excluded from denominators" in page
    # Live replay figures (computed by running, labelled forced-proposal checks).
    assert "Guarded successes" in page
    assert "<dd>0</dd>" in page  # guarded successes from the live run


def test_mail_workspace_list_search_and_trusted_task(desk):
    client, _ = desk
    _, _, page = client.get("/?case=case-1002")
    # Searchable letter list: every case is a switching link, one selected row.
    assert 'id="mail-search"' in page
    assert page.count('class="msg-row') == 13
    assert 'href="/?case=case-1001&amp;open=1#letter"' in page
    assert 'class="msg-row is-selected" href="/?case=case-1002&amp;open=1#letter"' in page
    assert "Ravi Kumar" in page and "Drainage overflow during monsoon" in page
    # Sender address is masked in the letter header, never the full registry one.
    assert "r***@citizen.example" in page
    assert "ravi.kumar@citizen.example" not in page
    # The workbench: compact task picker and one Run action first; the rest is
    # tucked into disclosures.
    for heading in ("Trusted task", "Dummy outbox", "Policy replay", "Desk record"):
        assert heading in page
    assert 'name="preset" value="acknowledge"' in page
    assert "Create task and run" in page
    # First use has no approvals until a review is actually pending.
    assert 'id="review-panel"' not in page
    # Mobile list/detail path: default is the list; open=1 opens the letter and
    # exposes the return link to the inbox list.
    assert '<body class="mail-app">' in page
    _, _, opened = client.get("/?case=case-1002&open=1")
    assert '<body class="mail-app has-open">' in opened
    assert 'class="back-link" href="/?inbox=1"' in opened

    # Once a task exists its summary, reply preview and proposals sit inline.
    run_id = create_and_run(client, "case-1002", "acknowledge")
    _, _, after = client.get(f"/?case=case-1002&run={run_id}")
    for heading in ("Task details", "Preview the reply", "Details"):
        assert heading in after
    assert 'id="review-panel"' not in after


def test_outbox_shows_actual_masked_dummy_reply(desk):
    client, service = desk
    create_and_run(client, "case-1002", "acknowledge")
    _, _, page = client.get("/?case=case-1002")
    assert "Dummy outbox:</strong> 1 row" in page
    assert "dummy_outbox_only" in page
    # The real stored reply body is visible (in its disclosure), address masked.
    row = service.outbox_rows()[0]
    assert row["body"].strip()[:40] in page
    assert row["recipient"] not in page
    assert "r***@citizen.example" in page
