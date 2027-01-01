from archive_indexer.indexer import run
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import GOOD, desk, write
import pytest
from archive_indexer.budget import Budget


def test_restart_does_not_count_a_flushed_charge_twice(desk, monkeypatch):
    write(desk, "a.txt")
    client = FakeClient(GOOD)

    def stop(self):
        raise InterruptedError

    with monkeypatch.context() as m, pytest.raises(InterruptedError):
        m.setattr(Budget, "cancel", stop)  # after usage fsync, before pending clears
        run(desk, [], client=client)
    log = desk.state / "usage.jsonl"
    recorded = Budget(log, 100, 20).month_spent()
    result = run(desk, [], client=client)
    assert len(client.calls) == 1
    assert result["month_spent_usd"] == pytest.approx(recorded)
