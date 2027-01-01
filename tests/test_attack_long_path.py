from archive_indexer.indexer import run
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import GOOD, desk
from archive_indexer import indexer


def test_markdown_marks_a_moved_long_path_missing(desk):
    folder = desk.roots[0]
    for _ in range(5):
        folder = folder / ("études" * 8)
    folder.mkdir(parents=True)
    paper = folder / "résumé.txt"
    paper.write_text("An old essay about logic and the excluded middle.", "utf-8")
    client = FakeClient(GOOD)
    run(desk, [], client=client)
    paper.rename(desk.roots[0] / "new.txt")
    run(desk, [], client=client)
    assert indexer.load_catalog(desk.output / "catalog.json")[str(paper)]["missing_since"]
    markdown = (desk.output / "CATALOG.md").read_text("utf-8")
    assert str(paper) not in markdown or "missing" in markdown.lower()
