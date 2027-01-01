from archive_indexer.indexer import run
from tests.fakes import FakeClient
from tests.test_paid_check_repairs import GOOD, catalog, desk, write


def test_monthly_stop_does_not_present_old_summary_as_current(desk):
    client = FakeClient(GOOD)
    write(desk, "b.txt")
    first = run(desk, [], client=client)
    write(desk, "a.txt", "A short account of the nesting habits of swifts.")
    write(desk, "b.txt", "An unrelated field study of tides in a small bay.")
    # One reservation fits; the first actual charge leaves too little for another.
    estimate = run(desk, [], client=client, dry_run=True)["estimated_usd"] / 2
    desk.monthly_cap = first["month_spent_usd"] + estimate + 0.005
    result = run(desk, [], client=client)
    assert len(client.calls) == 2 and "monthly" in result["stopped_by_cap"]
    assert catalog(desk)["b.txt"].get("description_is_for_earlier_version")
