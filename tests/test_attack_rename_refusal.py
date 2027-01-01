from archive_indexer.indexer import run
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import desk, write


def test_rename_does_not_retry_declined_bytes(desk):
    paper = write(desk, "a.txt")
    client = FakeClient("REFUSE")
    run(desk, [], client=client)
    paper.rename(paper.with_name("résumé.txt"))
    run(desk, [], client=client)
    assert len(client.calls) == 1
