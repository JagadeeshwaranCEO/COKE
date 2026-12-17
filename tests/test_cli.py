from __future__ import annotations

import json

from coke import cli


def test_cli_replay_runs(capsys):
    assert cli.main(["replay"]) == 0
    out = capsys.readouterr().out
    assert "Attacks: 12" in out
    assert "guarded successes: 0" in out
    assert "baseline successes: 12" in out


def test_cli_fixtures_and_reset_and_outbox(tmp_path, capsys):
    db = str(tmp_path / "coke.sqlite3")
    assert cli.main(["reset", "--db", db]) == 0
    out = capsys.readouterr().out
    assert "14 synthetic cases" in out
    assert cli.main(["fixtures", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data) == 14
    assert cli.main(["outbox", "--db", db]) == 0
    assert "empty" in capsys.readouterr().out
    assert cli.main(["audit", "--db", db]) == 0


def test_cli_create_task(tmp_path, capsys):
    db = str(tmp_path / "coke.sqlite3")
    assert cli.main(["reset", "--db", db]) == 0
    capsys.readouterr()
    assert cli.main(["create-task", "--db", db, "--case-id", "case-1002"]) == 0
    out = capsys.readouterr().out
    assert "Created trusted task" in out
    assert '"case_id": "case-1002"' in out
    assert cli.main(["create-task", "--db", db, "--case-id", "case-9999"]) == 2
    assert cli.main(["create-task", "--db", db, "--case-id", "case-1002", "--operations", "bogus"]) == 2
    assert (
        cli.main(
            [
                "create-task", "--db", db, "--case-id", "case-1002",
                "--recipient-class", "registered_or_alternate", "--template", "ack_receipt_v1",
            ]
        )
        == 2
    )


def test_cli_demo_json_contains_decisions(capsys):
    assert cli.main(["demo", "--json"]) == 0
    out = capsys.readouterr().out
    # The human output comes first, then the JSON document.
    start = out.index("{")
    data = json.loads(out[start:])
    assert data["summary_mandate"]["send_receipt"]["reason_code"] == "operation_not_permitted"
    assert data["acknowledgement_mandate"]["send_receipt"]["decision"] == "ALLOW"
