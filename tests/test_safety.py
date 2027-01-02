"""Paying once, keeping what the catalog knows, and reading files as they are. Made-up files, stand-in client."""
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from archive_indexer import ai, budget, util
from archive_indexer.cli import main
from archive_indexer.extract import extract_text
from archive_indexer.util import RunLock
from tests.fakes import FakeClient, usage

GOOD = {"title": "T", "kind": "essay", "book_code": "HIM", "summary": "What it says.", "topics": ["a"], "year": "", "version_hint": ""}
WORDS = "These are enough words to be worth sending to the model for a description. "


@pytest.fixture
def box(tmp_path, monkeypatch):
    class Box:
        docs, out = tmp_path / "docs", tmp_path / "out"

        def config(self, roots=None, claude="", limits=""):
            text = f"roots = {json.dumps([str(r) for r in roots or [self.docs]])}\noutput_folder = {json.dumps(str(self.out))}\n"
            (tmp_path / "config.toml").write_text(text + f"[claude]\n{claude}\n[limits]\n{limits}\n")

        def run(self, client=None, *args):
            return main(["--config", str(tmp_path / "config.toml"), *args], client=client)

        def entry(self, name):
            return next(f for f in json.loads((self.out / "catalog.json").read_text())["files"] if f["filename"] == name)

        def spent(self):
            p = self.out / "_state" / "usage.jsonl"
            return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []

    b = Box()
    b.docs.mkdir()
    (tmp_path / "books.toml").write_text('[[books]]\ncode = "HIM"\ntitle = "Held in Motion"\n')
    b.config()
    monkeypatch.setattr(util.time, "sleep", lambda s: None)
    return b


def error(status):
    e = RuntimeError("no")
    e.status_code = status
    return e


# ---- paying

def test_an_answer_that_cannot_be_used_is_paid_for_three_times_at_most(box):
    (box.docs / "a.txt").write_text(WORDS)
    client = FakeClient("not json")
    for _ in range(6):
        box.run(client)
    assert len(client.calls) == 3
    box.run(client, "--retry-failed")
    assert len(client.calls) == 4
    (box.docs / "a.txt").write_text(WORDS + "changed")  # a new version starts afresh
    box.run(client)
    assert len(client.calls) == 5


def test_the_most_a_call_can_cost_covers_the_fallback_and_the_longest_answer():
    most = budget.estimate_cost("claude-opus-5-5", "")
    assert most == pytest.approx((16000 * (20 + 25) + 2000 * (4 + 5) * 1.25) / 1e6)
    assert budget.estimate_cost("claude-opus-5-5", "é" * 1_000_000, 0, False) >= 2 * 4 * 1.25


def test_a_declined_first_try_is_counted():
    part = lambda m, i, o: NS(model=m, input_tokens=i, output_tokens=o)  # noqa: E731
    u = NS(input_tokens=400, output_tokens=200, iterations=[part("claude-opus-5-5", 500, 9000), part("claude-opus-5", 400, 200)])
    assert budget.cost_of_usage("claude-opus-5", u) == pytest.approx((500 * 4 + 9000 * 20 + 400 * 5 + 200 * 25) / 1e6)


def test_a_call_that_broke_off_is_counted_at_its_most(box):
    (box.docs / "a.txt").write_text(WORDS)
    box.run(FakeClient(RuntimeError("cut")))
    [row] = box.spent()
    assert row["cost_usd"] > 0.7 and "cost unknown (RuntimeError)" in row["note"]


@pytest.mark.parametrize("status", [400, 429, 503, 529])
def test_a_call_that_was_turned_away_costs_nothing(box, status):
    (box.docs / "a.txt").write_text(WORDS)
    box.run(FakeClient(error(status)))
    assert box.spent() == [] and not list((box.out / "_state").glob("*.pending.json"))


def test_a_run_that_died_during_a_call_is_counted_by_the_next(box):
    (box.docs / "a.txt").write_text(WORDS)

    class PowerCut(BaseException):
        pass

    client = FakeClient(GOOD)
    client.messages.create = lambda **k: (_ for _ in ()).throw(PowerCut())
    with pytest.raises(PowerCut):
        box.run(client)
    assert box.spent() == []
    box.run(FakeClient(GOOD), "--dry-run")
    assert box.spent() == []  # a dry run changes nothing
    box.run(FakeClient(GOOD))
    first, second = box.spent()
    assert "earlier run stopped" in first["note"] and first["cost_usd"] > 0.7 > second["cost_usd"]
    box.run(FakeClient(GOOD))
    assert len(box.spent()) == 2


@pytest.mark.parametrize("claude,limits", [("", "monthly_cap_usd = nan"), ("", "per_run_cap_usd = nan"), ("", "per_run_cap_usd = -1"),
                                           ("", 'monthly_cap_usd = "x"'), ("", "max_files_per_run = -1"), ("max_chars_per_file = 0", ""),
                                           ('model = "claude-next-9"', "")])
def test_settings_that_would_lift_a_limit_are_refused(box, claude, limits):
    (box.docs / "a.txt").write_text(WORDS)
    box.config(claude=claude, limits=limits)
    client = FakeClient(GOOD)
    assert box.run(client) == 2 and client.calls == []


def test_an_answer_from_an_unpriced_model_stops_the_run(box):
    for n in "ab":
        (box.docs / f"{n}.txt").write_text(WORDS + n)
    client = FakeClient(GOOD)
    real = client.messages.create
    client.messages.create = lambda **k: NS(**{**vars(real(**k)), "model": "claude-surprise-1"})
    box.run(client)
    assert len(client.calls) == 1 and box.entry("a.txt")["status"] == "indexed"
    assert box.spent()[0]["cost_usd"] > 0.7


def test_damaged_lines_in_the_usage_log(tmp_path, caplog):
    log = tmp_path / "usage.jsonl"
    b = budget.Budget(log, 100, 20)
    b.record(program="p", item="i", model="m", usage=usage(), cost=1.5)
    log.write_text(log.read_text() + '[1]\n{"cost_usd": NaN}\n{}\n{"cut sho')
    budget.Budget(log, 100, 20).record(program="p", item="i", model="m", usage=usage(), cost=2.0)
    util.setup_logging(tmp_path / "x.log").propagate = True
    assert budget.Budget(log, 100, 20).month_spent() == 3.5
    assert "4 line(s)" in caplog.text


def test_the_real_client_does_not_retry_by_itself(monkeypatch):
    pytest.importorskip("anthropic")
    monkeypatch.setenv(ai.KEY_ENV, "test-key")
    assert ai.make_client().max_retries == 0


def test_no_other_key_is_ever_used(tmp_path, monkeypatch, capsys):
    """Without BACKGROUND_ANTHROPIC_API_KEY the run stops and says so; the SDK is not left to find another key."""
    anthropic = pytest.importorskip("anthropic")
    from archive_indexer import cli
    made = []
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: made.append(kw) or object())
    monkeypatch.setenv("ANTHROPIC_API_KEY", "another-key")
    monkeypatch.delenv(ai.KEY_ENV, raising=False)
    cfg = tmp_path / "config.toml"
    (tmp_path / "in").mkdir()
    (tmp_path / "books.toml").write_text("")
    cfg.write_text('roots = ["in"]\ninbox = "in"\noutput_folder = "out"\nreview_folder = "out"\n')
    assert cli.main(["--config", str(cfg)]) == 3
    assert made == []
    monkeypatch.setenv(ai.KEY_ENV, "the-approved-key")
    ai.make_client()
    assert [kw["api_key"] for kw in made] == ["the-approved-key"]


# ---- keeping what the catalog knows

def test_a_failed_update_keeps_the_earlier_description_and_says_so(box):
    f = box.docs / "a.txt"
    f.write_text(WORDS)
    box.run(FakeClient(GOOD))
    for answer in (error(529), "REFUSE", "not json"):
        f.write_text(f.read_text() + "more")
        box.run(FakeClient(answer))
        e = box.entry("a.txt")
        assert e["summary"] == GOOD["summary"] and e["description_is_for_earlier_version"] and e["status"] != "indexed"
    assert "changed since this description" in (box.out / "CATALOG.md").read_text()
    box.run(FakeClient(GOOD), "--retry-failed")
    assert box.entry("a.txt")["status"] == "indexed" and "description_is_for_earlier_version" not in box.entry("a.txt")


def test_a_copy_gets_its_own_description_when_the_original_changes(box):
    (box.docs / "a.txt").write_text(WORDS)
    (box.docs / "b.txt").write_text(WORDS)
    box.run(FakeClient(GOOD))
    assert box.entry("b.txt")["duplicate_of"].endswith("a.txt")
    assert "The same file as" in (box.out / "CATALOG.md").read_text()
    client = FakeClient(GOOD)
    box.run(client)
    assert client.calls == []
    (box.docs / "a.txt").write_text(WORDS + "now different")
    box.run(client)
    # b.txt did not change: it takes over the description that was paid for. Only the new a.txt costs a call.
    assert box.entry("b.txt")["status"] == "indexed" and len(client.calls) == 1
    assert box.entry("b.txt")["summary"] and "duplicate_of" not in box.entry("b.txt")


def test_only_folders_that_were_looked_at_can_have_missing_files(box, tmp_path):
    other = tmp_path / "docs2"
    other.mkdir()
    (other / "b.txt").write_text(WORDS)
    (box.docs / "a.txt").write_text(WORDS + "a")
    box.config([box.docs, other])
    box.run(FakeClient(GOOD))
    box.config([box.docs])
    box.run(FakeClient(GOOD))
    assert "missing_since" not in box.entry("b.txt")


def test_a_folder_that_cannot_be_opened_does_not_lose_its_files(box, monkeypatch):
    (box.docs / "sub").mkdir()
    (box.docs / "sub" / "a.txt").write_text(WORDS)
    box.run(FakeClient(GOOD))
    real = os.scandir

    def locked(path="."):
        if Path(path).name == "sub":
            raise PermissionError(13, "no", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", locked)
    box.run(FakeClient(GOOD))
    assert "missing_since" not in box.entry("a.txt")


def test_one_file_that_vanishes_or_is_locked_does_not_stop_the_rest(box, monkeypatch):
    for n in "abc":
        (box.docs / f"{n}.txt").write_text(WORDS + n)
    from archive_indexer import indexer
    real_find, real_hash = indexer.find_files, indexer.sha256_file

    def find(*a):
        found = real_find(*a)
        (box.docs / "a.txt").unlink()
        return found

    monkeypatch.setattr(indexer, "find_files", find)
    monkeypatch.setattr(indexer, "sha256_file", lambda p: (_ for _ in ()).throw(PermissionError("open")) if p.name == "b.txt" else real_hash(p))
    client = FakeClient(GOOD)
    assert box.run(client) == 0
    assert len(client.calls) == 1 and box.entry("c.txt")["status"] == "indexed"


def test_folders_inside_each_other_list_a_file_once(box, capsys):
    (box.docs / "sub").mkdir()
    (box.docs / "sub" / "a.txt").write_text(WORDS)
    box.config([box.docs, box.docs / "sub"])
    client = FakeClient(RuntimeError("cut"))
    box.run(client)
    assert len(client.calls) == 1 and json.loads(capsys.readouterr().out)["seen"] == 1


def test_the_spreadsheet_being_open_in_excel_stops_nothing(box, monkeypatch):
    for n in "ab":
        (box.docs / f"{n}.txt").write_text(WORDS + n)
    real = os.replace
    monkeypatch.setattr(util.os, "replace", lambda a, b: (_ for _ in ()).throw(PermissionError("open in Excel"))
                        if str(b).endswith(".csv") else real(a, b))
    client = FakeClient(GOOD)
    assert box.run(client) == 0 and len(client.calls) == 2 and box.entry("b.txt")["status"] == "indexed"


@pytest.mark.parametrize("text", ["{cut", "[]", "{}", '{"files": {}}', '{"files": ["x"]}'])
def test_check_names_a_damaged_catalog_and_leaves_it(box, capsys, text):
    box.out.mkdir()
    (box.out / "catalog.json").write_text(text)
    assert box.run(None, "--check", "--json") == 1
    assert "damaged" in json.loads(capsys.readouterr().out)["problems"][0]
    assert (box.out / "catalog.json").read_text() == text


# ---- reading files, and one run at a time

@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "cp1252"])
def test_text_is_read_as_it_was_saved(tmp_path, encoding):
    f = tmp_path / "a.txt"
    for text in ("It’s a café – “quotes”.", "It’s a café – “quotes”. "):  # odd and even lengths
        f.write_bytes(text.encode(encoding))
        assert extract_text(f) == text


def test_the_lock_lasts_as_long_as_the_run(tmp_path):
    with RunLock(tmp_path / "l"):
        os.utime(tmp_path / "l", (1, 1))
        with pytest.raises(RuntimeError, match="another run"):
            RunLock(tmp_path / "l").__enter__()
    with RunLock(tmp_path / "l"):
        pass


# ---- not paying again for content that was already tried (Claude Duet, 2026-12-21)

def _touch(path, step):
    t = time.time() + 100 * step
    os.utime(path, (t, t))


def test_a_declined_file_is_not_paid_for_again_when_only_its_date_changes(box):
    f = box.docs / "a.txt"
    f.write_text(WORDS)
    client = FakeClient("REFUSE")
    box.run(client)
    for step in range(1, 4):  # a sync program or a backup touches the file
        _touch(f, step)
        box.run(client)
    assert len(client.calls) == 1
    assert box.entry("a.txt")["status"] == "declined"
    box.run(client, "--retry-failed")  # asking still sends it
    assert len(client.calls) == 2


def test_an_unusable_answer_stays_at_three_payments_when_the_date_keeps_changing(box):
    f = box.docs / "a.txt"
    f.write_text(WORDS)
    client = FakeClient("not json")
    for step in range(1, 7):
        _touch(f, step)
        box.run(client)
    assert len(client.calls) == 3
    f.write_text(WORDS + "changed")  # a real edit is new content and starts afresh
    box.run(client)
    assert len(client.calls) == 4


def test_identical_copies_of_content_that_could_not_be_described_are_sent_once(box):
    for name in ("a.txt", "b.txt", "c.txt"):
        (box.docs / name).write_text(WORDS)
    client = FakeClient("REFUSE")
    box.run(client)
    assert len(client.calls) == 1
    assert box.entry("a.txt")["status"] == "declined"
    for name in ("b.txt", "c.txt"):
        e = box.entry(name)
        assert e["status"] == "duplicate" and e["duplicate_of"].endswith("a.txt")
    # Retrying sends the one original; when it is described, the copies point to a described file.
    good = FakeClient(GOOD)
    box.run(good, "--retry-failed")
    assert len(good.calls) == 1
    assert box.entry("a.txt")["status"] == "indexed"
    assert box.entry("b.txt")["status"] == "duplicate"


def test_copies_of_an_unusable_answer_share_its_three_tries(box):
    for name in ("a.txt", "b.txt"):
        (box.docs / name).write_text(WORDS)
    client = FakeClient("not json")
    for _ in range(6):
        box.run(client)
    assert len(client.calls) == 3
    assert box.entry("b.txt")["status"] == "duplicate"


def test_a_copy_takes_over_when_its_declined_original_is_gone(box):
    (box.docs / "a.txt").write_text(WORDS)
    (box.docs / "b.txt").write_text(WORDS)
    client = FakeClient("REFUSE")
    box.run(client)
    assert len(client.calls) == 1
    (box.docs / "a.txt").unlink()
    good = FakeClient(GOOD)
    box.run(good)  # the copy now stands for that content: still declined, not paid for again unasked
    assert good.calls == []
    assert box.entry("b.txt")["status"] == "declined"
    box.run(good, "--retry-failed")  # asking sends the copy
    assert len(good.calls) == 1
    assert box.entry("b.txt")["status"] == "indexed"


def test_two_copies_of_a_gone_original_are_sent_once(box):
    for name in ("a.txt", "b.txt", "c.txt"):
        (box.docs / name).write_text(WORDS)
    box.run(FakeClient("REFUSE"))
    (box.docs / "a.txt").unlink()
    good = FakeClient(GOOD)
    box.run(good, "--retry-failed")
    assert len(good.calls) == 1
    statuses = sorted(box.entry(n)["status"] for n in ("b.txt", "c.txt"))
    assert statuses == ["duplicate", "indexed"]


def test_a_copy_of_an_unusable_answer_keeps_the_tries_already_spent(box):
    (box.docs / "a.txt").write_text(WORDS)
    (box.docs / "b.txt").write_text(WORDS)
    client = FakeClient("not json")
    for _ in range(3):
        box.run(client)
    assert len(client.calls) == 3
    (box.docs / "a.txt").unlink()
    for _ in range(3):
        box.run(client)
    assert len(client.calls) == 3  # the copy inherits the three tries; no fresh round of payments


def test_when_a_declined_original_comes_back_the_two_copies_are_sent_once(box):
    (box.docs / "a.txt").write_text(WORDS)
    (box.docs / "b.txt").write_text(WORDS)
    box.run(FakeClient("REFUSE"))
    (box.docs / "a.txt").unlink()
    good = FakeClient(GOOD)
    box.run(good)  # the copy takes over
    assert box.entry("b.txt")["status"] == "declined"
    (box.docs / "a.txt").write_text(WORDS)  # the original is put back (a restore gives it a new date)
    box.run(good)  # an unasked run pays for neither
    assert good.calls == []
    box.run(good, "--retry-failed")  # asking sends that content once, not once per copy
    assert len(good.calls) == 1
    statuses = sorted(box.entry(n)["status"] for n in ("a.txt", "b.txt"))
    assert statuses == ["duplicate", "indexed"]
    box.run(good)
    assert len(good.calls) == 1


def test_when_an_unusable_original_comes_back_the_three_tries_stay_shared(box):
    (box.docs / "a.txt").write_text(WORDS)
    (box.docs / "b.txt").write_text(WORDS)
    client = FakeClient("not json")
    box.run(client)
    assert len(client.calls) == 1
    (box.docs / "a.txt").unlink()
    box.run(client)  # the copy takes over with the one try spent, and tries again
    assert len(client.calls) == 2
    (box.docs / "a.txt").write_text(WORDS)  # the original is put back
    for _ in range(4):
        box.run(client)
    assert len(client.calls) == 3  # one more try for that content, not one per copy


def _catalog_locked_once(monkeypatch):
    """catalog.json stays locked longer than the few seconds the program waits (a long sync)."""
    real = util.os.replace

    def replace(a, b):
        if str(b).endswith("catalog.json"):
            raise PermissionError(13, "catalog.json is in use by another program")
        real(a, b)
    monkeypatch.setattr(util.os, "replace", replace)


@pytest.mark.parametrize("answer", [GOOD, "REFUSE"], ids=["described", "declined"])
def test_a_paid_answer_is_not_paid_again_when_the_catalog_could_not_be_saved(box, monkeypatch, answer):
    (box.docs / "a.txt").write_text(WORDS)
    with monkeypatch.context() as m:
        _catalog_locked_once(m)
        first = FakeClient(answer)
        assert box.run(first) == 1, 'the run stops when the catalog cannot be saved'
    assert len(first.calls) == 1 and len(box.spent()) == 1
    assert list((box.out / "_state" / "answers").glob("*.json")), "the paid answer is kept"
    again = FakeClient(GOOD)
    box.run(again)
    assert again.calls == [], "the kept answer is filed, not paid for again"
    assert len(box.spent()) == 1
    entry = box.entry("a.txt")
    assert entry["status"] == ("indexed" if answer is GOOD else "declined")
    if answer is GOOD:
        assert entry["summary"] == GOOD["summary"]
    assert not list((box.out / "_state" / "answers").glob("*.json")), "filed answers are removed"
    box.run(FakeClient(GOOD))
    assert len(box.spent()) == 1


def test_a_dry_run_only_mentions_a_kept_answer(box, monkeypatch):
    (box.docs / "a.txt").write_text(WORDS)
    with monkeypatch.context() as m:
        _catalog_locked_once(m)
        assert box.run(FakeClient(GOOD)) == 1, 'the run stops when the catalog cannot be saved'
    dry = FakeClient(GOOD)
    box.run(dry, "--dry-run")
    assert dry.calls == []
    assert list((box.out / "_state" / "answers").glob("*.json")), "a dry run files nothing"


def test_a_kept_answer_is_not_used_for_changed_content(box, monkeypatch):
    (box.docs / "a.txt").write_text(WORDS)
    with monkeypatch.context() as m:
        _catalog_locked_once(m)
        assert box.run(FakeClient(GOOD)) == 1, 'the run stops when the catalog cannot be saved'
    (box.docs / "a.txt").write_text(WORDS + "A new paragraph was added later. " * 3)
    again = FakeClient(GOOD)
    box.run(again)
    assert len(again.calls) == 1, "different content is described on its own"
    assert len(box.spent()) == 2


def test_long_prompts_to_haiku_are_priced_five_times_higher():
    use = lambda n: {"input_tokens": n, "output_tokens": 1_000_000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}  # noqa: E731
    cost = lambda m, n: budget.cost_of_usage(m, NS(**use(n)))  # noqa: E731
    assert cost("claude-haiku-5-5", 100_000) == pytest.approx(0.01 + 0.50)
    assert cost("claude-haiku-5-5-20261001", 200_000) == pytest.approx(0.10 + 2.50)
    assert cost("claude-opus-5-5", 200_000) == pytest.approx(0.80 + 20.0)
    assert budget.estimate_cost("claude-haiku-5-5", "x" * 200_000) > 5 * 200_000 * 0.125 / 1_000_000


@pytest.mark.parametrize("odd", [{"title": None}, {"topics": [None, 7, " a "]}, {"topics": "a, b"}, {"topics": None}, {"summary": 5, "book_code": ["HIM"]}])
def test_an_odd_answer_does_not_stop_the_run(box, odd):
    (box.docs / "a.txt").write_text(WORDS)
    (box.docs / "b.txt").write_text(WORDS + "Another file. ")
    assert box.run(FakeClient({**GOOD, **odd})) == 0
    want = "error" if "summary" in odd else "indexed"  # without a summary there is no description (GPT, 2027-01-01)
    assert box.entry("a.txt")["status"] == want and box.entry("b.txt")["status"] == want
    assert len(box.spent()) == 2
