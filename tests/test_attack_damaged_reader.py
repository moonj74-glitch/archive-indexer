from archive_indexer.indexer import run
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import GOOD, catalog, desk, write


def test_damaged_docx_does_not_block_readable_text_copy(desk):
    paper = write(desk, "a.docx")
    client = FakeClient(GOOD)
    run(desk, [], client=client)
    assert catalog(desk)["a.docx"]["status"] == "error"
    write(desk, "b.txt", paper.read_text("utf-8"))
    run(desk, [], client=client)
    assert len(client.calls) == 1
