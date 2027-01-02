"""A first answer without a description is not a described paper (found by GPT)."""
from archive_indexer import indexer as ix
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import GOOD, catalog, desk, write


def test_a_first_blank_description_is_not_counted_as_indexed(desk):
    write(desk, "a.txt", "Made-up field notes about nesting seabirds.")
    client = FakeClient(dict(GOOD, summary="  "))
    result = ix.run(desk, [], client=client)
    row = catalog(desk)["a.txt"]
    assert len(client.calls) == 1
    assert (result["indexed"], result["failed"], row["status"], row["attempts"]) == (0, 1, "error", 1)
    assert row["cost_usd"] > 0
