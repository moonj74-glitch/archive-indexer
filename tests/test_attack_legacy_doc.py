from archive_indexer.indexer import run
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import GOOD, catalog, desk, write


def test_old_doc_is_listed_or_warned_about(desk, caplog):
    # README promises a listing with a note even for an unreadable old .doc.
    write(desk, "legacy.doc")
    run(desk, [], client=FakeClient(GOOD))
    assert "legacy.doc" in catalog(desk) or "legacy.doc" in caplog.text
