from archive_indexer.indexer import run
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import GOOD, desk, write
import pytest
from archive_indexer import indexer


def test_restart_uses_saved_answer_before_sending_a_copy(desk, monkeypatch):
    paper = write(desk, "z.txt")
    client = FakeClient(GOOD)

    def stop(*args):
        raise InterruptedError

    with monkeypatch.context() as m, pytest.raises(InterruptedError):
        m.setattr(indexer, "save_catalog", stop)
        run(desk, [], client=client)
    write(desk, "a.txt", paper.read_text("utf-8"))
    assert run(desk, [], client=client)["recovered"] == 1
    assert len(client.calls) == 1
