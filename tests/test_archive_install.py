"""Offline installation checks: invented papers and the repository's fake client only."""
import errno
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from archive_indexer import indexer as ix
from tests.fakes import FakeClient


PAPER = "A survey of three invented islands and their nesting seabirds."
REVISION = "New field notes about the winter migration of small blue whales near the reef."
ISLANDS = dict(title="Three islands", kind="essay", book_code="", summary="A survey of seabirds.",
               topics=["birds", "islands", "nests"], year="", version_hint="")
WHALES = dict(ISLANDS, title="Winter", summary="A study of migrating whales.")


class InstallReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = ix.Settings({"roots": ["papers"]}, Path(tmp.name))
        self.root = self.s.roots[0]
        self.root.mkdir()
        self.paper = self.root / "a.txt"
        self.paper.write_text(PAPER, encoding="utf-8")
        self.catalog = self.s.output / "catalog.json"

    def scan(self, client):
        return ix.run(self.s, [], client=client)

    def test_catalog_stat_denied_preserves_history(self):
        self.scan(FakeClient(ISLANDS))
        self.paper.unlink()  # The catalog is now the only record of this paper.
        stat = os.stat
        denied = []

        def busy(path, *args, **kwargs):
            if not denied and not isinstance(path, int) and Path(path) == self.catalog:
                denied.append(path)
                raise PermissionError(errno.EACCES, "temporary sync lock", str(path))
            return stat(path, *args, **kwargs)

        with patch("os.stat", busy):
            try:
                self.scan(FakeClient(ISLANDS))
            except OSError:
                pass  # Stopping safely instead of publishing an empty catalog is fine.
        self.assertIn(str(self.paper), ix.load_catalog(self.catalog))

    def test_interrupted_answer_rename_does_not_rebuy(self):
        client = FakeClient(ISLANDS)
        replace = os.replace

        def stop(src, dst):
            if Path(dst).parent == self.s.state / "answers":
                # The complete answer has already been written, flushed and closed.
                self.assertEqual(json.loads(Path(src).read_text("utf-8"))["data"], ISLANDS)
                raise KeyboardInterrupt
            return replace(src, dst)

        with patch("archive_indexer.util.os.replace", stop), self.assertRaises(KeyboardInterrupt):
            self.scan(client)
        self.scan(client)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(ix.load_catalog(self.catalog)[str(self.paper)]["summary"], ISLANDS["summary"])

    def test_new_backup_keeps_paid_answer(self):
        client = FakeClient(ISLANDS, WHALES, ISLANDS)
        self.scan(client)
        backup = self.root / "z-backup.txt"
        backup.write_bytes(self.paper.read_bytes())
        self.paper.write_text(REVISION, encoding="utf-8")
        self.scan(client)
        self.assertEqual(len(client.calls), 2, "Only the revision needed a new description")
        self.assertEqual(ix.load_catalog(self.catalog)[str(backup)]["summary"], ISLANDS["summary"])

    def test_declined_duplicate_retains_earlier_summary(self):
        (self.root / "b.txt").write_text(REVISION, encoding="utf-8")
        client = FakeClient(ISLANDS, "REFUSE")
        self.scan(client)
        self.paper.write_text(REVISION, encoding="utf-8")
        self.scan(client)
        row = ix.load_catalog(self.catalog)[str(self.paper)]
        self.assertEqual(row.get("summary"), ISLANDS["summary"])
        self.assertTrue(row.get("description_is_for_earlier_version"))

    def test_blank_summary_cannot_erase_previous_answer(self):
        client = FakeClient(ISLANDS, dict(WHALES, summary="  "))
        self.scan(client)
        self.paper.write_text(REVISION, encoding="utf-8")
        self.scan(client)
        row = ix.load_catalog(self.catalog)[str(self.paper)]
        self.assertEqual(row.get("summary"), ISLANDS["summary"])
        self.assertTrue(row.get("description_is_for_earlier_version"))
