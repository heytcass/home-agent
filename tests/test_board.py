import pytest

from staff import board
from staff.ledger import Ledger

TOM = "@tom:example.org"
FLEET = "@fleet:example.org"


class Clock:
    t = 1_800_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def ledger(tmp_path):
    return Ledger(tmp_path / "l.db", tom=TOM, clock=Clock())


def opened(ledger, title, owner="fleet", origin="tom"):
    item, _ = ledger.open(title, origin, "frontdesk")
    ledger.assign(item.id, owner, "frontdesk")
    return item.id


def test_an_empty_list_says_so_in_one_line(ledger):
    assert board.render(ledger, "!r:example.org", ledger.now()) == "**Nothing needs you.** In progress: 0 · Done this week: 0"


def test_what_needs_tom_is_first_and_links_to_its_ask(ledger):
    working = opened(ledger, "Why is spa slow?")
    asking = opened(ledger, "disk-health [monza]\nfails every night")
    ledger.move(asking, "investigated", "fleet")
    ledger.record_message("$ask_1-_x_-", asking, FLEET, "question")
    ledger.asked(asking, "question", "fleet")
    answered = opened(ledger, "What kernel is suzuka on?")
    ledger.record_message("$said", answered, FLEET, "chat")
    finished = opened(ledger, "Rotate the backup key")
    for to, why in (("investigated", ""), ("done", ""), ("verified", "restore test passed"), ("closed", "")):
        ledger.move(finished, to, "fleet", why)
    only_answered = opened(ledger, "How big is the NAS?")
    ledger.record_message("$said2", only_answered, FLEET, "chat")
    ledger.move(only_answered, "closed", "fleet", "said 40 TB")

    text = board.render(ledger, "!r:example.org", ledger.now())
    lines = text.split("\n")
    assert lines[0] == "**Needs you: 1** In progress: 1 · Done this week: 1"
    assert "- [disk-health (monza) fails every night](https://matrix.to/#/!r:example.org/$ask_1-_x_-) · fleet" in lines
    assert "- Why is spa slow? · fleet, new" in lines
    assert "- Rotate the backup key" in lines
    assert "kernel" not in text and "NAS" not in text  # answered: nothing owed either way
    assert text.index("Needs you (") < text.index("**In progress**") < text.index("**Done this week**")
    assert ledger.get(working).state == "noticed"


def test_long_lists_are_counted_and_long_titles_cut(ledger):
    for n in range(9):
        opened(ledger, f"item {n} " + "x" * 100)
    lines = board.render(ledger, "!r", ledger.now()).split("\n")
    assert lines[0].endswith("In progress: 9 · Done this week: 0")
    assert lines[-1] == "- and 3 more" and len(lines) == 1 + 2 + board.MAX_LINES + 1
    assert all(len(line) < 100 for line in lines)


def test_work_finished_more_than_a_week_ago_leaves_the_board(ledger):
    done = opened(ledger, "Old fix")
    for to, why in (("investigated", ""), ("done", ""), ("verified", "checked"), ("closed", "")):
        ledger.move(done, to, "fleet", why)
    assert "Old fix" in board.render(ledger, "!r", ledger.now())
    assert "Old fix" not in board.render(ledger, "!r", ledger.now() + 8 * 86400)
