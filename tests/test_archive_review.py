"""Independent regression cases. Only synthetic text and in-memory responses."""
import json

import pytest

from archive_indexer import indexer as ix
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import GOOD, catalog, desk, write


OTHER = "A field survey of nesting birds along the north shore in spring."
BIRDS = dict(GOOD, title="Field survey", summary="About nesting birds.")


def test_changed_copy_not_certified_at_cap(desk):
    write(desk, "a.txt")
    write(desk, "b.txt")
    ix.run(desk, [], client=FakeClient(GOOD))
    write(desk, "b.txt", OTHER)
    desk.monthly_cap = 0
    assert ix.run(desk, [], client=FakeClient(BIRDS))["stopped_by_cap"]
    assert not catalog(desk)["b.txt"].get("duplicate_of")


def test_earlier_paper_changed_during_next_call(desk, monkeypatch):
    write(desk, "a.txt")
    ix.run(desk, [], client=FakeClient(GOOD))
    write(desk, "b.txt", OTHER)
    client = FakeClient(BIRDS)
    answer = client.messages.create

    def edit(**kwargs):
        write(desk, "a.txt", OTHER)
        return answer(**kwargs)

    monkeypatch.setattr(client.messages, "create", edit)
    ix.run(desk, [], client=client)
    row = catalog(desk)["a.txt"]
    assert row.get("description_is_for_earlier_version") or row.get("summary") != GOOD["summary"]


def test_successful_retry_survives_failed_save(desk, monkeypatch):
    write(desk, "a.txt")
    ix.run(desk, [], client=FakeClient("REFUSE"))
    client = FakeClient(GOOD)

    def disk_full(*_):
        assert client.calls
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(ix, "save_catalog", disk_full)
        with pytest.raises(OSError, match="disk full"):
            ix.run(desk, [], client=client, retry_failed=True)
    assert list((desk.state / "answers").glob("*.json"))
    ix.run(desk, [], client=client)
    assert len(client.calls) == 1
    assert catalog(desk)["a.txt"]["status"] == "indexed"


def test_unchanged_copy_keeps_paid_description(desk):
    write(desk, "a.txt")
    write(desk, "z.txt")
    ix.run(desk, [], client=FakeClient(GOOD))
    write(desk, "a.txt", OTHER)
    client = FakeClient(BIRDS, GOOD)
    ix.run(desk, [], client=client)
    assert len(client.calls) == 1, "only the replacement needs a new answer"


def test_rename_does_not_reset_three_paid_attempts(desk):
    paper = write(desk, "a.txt")
    client = FakeClient("not JSON")
    for _ in range(3):
        ix.run(desk, [], client=client)
    assert len(client.calls) == 3
    paper.rename(paper.with_name("moved.txt"))
    ix.run(desk, [], client=client)
    assert len(client.calls) == 3


def test_timeout_counts_toward_file_limit(desk):
    write(desk, "a.txt")
    write(desk, "b.txt", OTHER)
    desk.max_files = 1
    client = FakeClient(TimeoutError("no response"), BIRDS)
    result = ix.run(desk, [], client=client)
    assert result["spent_usd"] > 0
    assert len(client.calls) == 1


def test_undated_charge_not_silently_ignored(desk):
    write(desk, "a.txt")
    desk.monthly_cap = 5
    path = desk.state / "usage.jsonl"
    ix.Budget(path, 5, 5).record(program="test", item="prior.txt", model=desk.model,
                                 usage=None, cost=5)
    charge = json.loads(path.read_text("utf-8"))
    del charge["time"]  # this month's full charge, damaged date only
    path.write_text(json.dumps(charge) + "\n", "utf-8")
    client = FakeClient(GOOD)
    ix.run(desk, [], client=client)
    assert not client.calls, "cannot establish room under the cap without the charge date"


def test_declined_replacement_retains_prior_description(desk):
    write(desk, "a.txt")
    declined = write(desk, "b.txt", OTHER)
    ix.run(desk, [], client=FakeClient(GOOD, "REFUSE"))
    declined.replace(desk.roots[0] / "a.txt")
    client = FakeClient("REFUSE")
    ix.run(desk, [], client=client)
    row = catalog(desk)["a.txt"]
    assert row.get("summary") == GOOD["summary"] and row.get("description_is_for_earlier_version")


def test_unrelated_broken_answer_does_not_block_preview(desk):
    write(desk, "a.txt")
    answers = desk.state / "answers"
    answers.mkdir(parents=True)
    (answers / ("0" * 64 + "-000000000000.json")).write_text("{")
    result = ix.run(desk, [], client=FakeClient(GOOD), dry_run=True)
    assert result["would_index"] == 1


def test_excluded_paper_is_not_missing(desk):
    paper = write(desk, "a.txt")
    ix.run(desk, [], client=FakeClient(GOOD))
    desk.exclude.append("a.txt")
    ix.run(desk, [], client=FakeClient(GOOD))
    assert paper.is_file()
    assert not catalog(desk)["a.txt"].get("missing_since")
