"""Claude (claude-opus-5-6), 2027-01-01. Found by GPT in 01b2e1d: a first answer without a summary counted as indexed.
Made-up papers and the fake client only."""
from archive_indexer import indexer as ix
from tests.fakes import FakeClient
from tests.test_archive_install import ISLANDS, InstallReview as Setup

BLANK = dict(ISLANDS, summary="  ")


class EmptyFirstAnswer(Setup):
    def row(self):
        return ix.load_catalog(self.catalog)[str(self.paper)]

    def test_is_an_error_and_is_tried_again_only_so_often(self):
        client = FakeClient(*[BLANK] * 9)
        counts = self.scan(client)
        self.assertEqual((counts["indexed"], counts["failed"], self.row()["status"]), (0, 1, "error"))
        self.assertGreater(self.row()["cost_usd"], 0)
        for _ in range(6):
            self.scan(client)
        self.assertEqual(len(client.calls), ix.MAX_ATTEMPTS)

    def test_a_good_answer_afterwards_is_indexed(self):
        self.scan(FakeClient(BLANK))
        counts = self.scan(FakeClient(ISLANDS))
        self.assertEqual((counts["indexed"], self.row()["status"], self.row()["summary"]),
                         (1, "indexed", ISLANDS["summary"]))

    def test_an_identical_copy_is_not_paid_for(self):
        (self.root / "b.txt").write_bytes(self.paper.read_bytes())
        client = FakeClient(BLANK, BLANK)
        self.scan(client)
        self.assertEqual(len(client.calls), 1)


del Setup
