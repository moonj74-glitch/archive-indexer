from archive_indexer.indexer import run
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import GOOD, catalog, desk
from archive_indexer.indexer import check_catalog


def test_run_does_not_overwrite_incomplete_catalog_as_healthy(desk):
    desk.output.mkdir()
    path = desk.output / "catalog.json"
    damaged = '{"count": 1, "files": []}'
    path.write_text(damaged, "utf-8")
    assert not check_catalog(desk)["ok"]
    try:
        run(desk, [], client=FakeClient(GOOD))
    except (ValueError, RuntimeError):
        pass
    assert path.read_text("utf-8") == damaged
