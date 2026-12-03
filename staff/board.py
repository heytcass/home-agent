"""The board: one room message that shows where everything stands.

Tom should not have to hold the state of every thread in his head, or scroll
to find what is waiting on him. The front desk keeps this one message current
by editing it in place, so it adds nothing to the room and notifies nobody.
What needs him comes first, and each of those lines is a link to the message
his thumb goes on.
"""

from __future__ import annotations

from .ledger import AWAITING_TOM, Item, Ledger, is_round

MAX_LINES = 6  # per section; the rest is counted, not listed
MAX_TITLE = 70
WEEK = 7 * 86400
DOING = {
    "noticed": "new",
    "investigated": "being looked into",
    "approved": "approved, being done",
    "done": "done, being checked",
    "verified": "checked",
}


def _title(item: Item) -> str:
    """One line that cannot break a markdown link."""
    title = " ".join(item.title.split()).replace("[", "(").replace("]", ")")
    return title if len(title) <= MAX_TITLE else title[: MAX_TITLE - 1].rstrip() + "…"


def _section(name: str, lines: list[str]) -> list[str]:
    if not lines:
        return []
    more = len(lines) - MAX_LINES
    shown = lines[:MAX_LINES] + ([f"- and {more} more"] if more > 0 else [])
    return ["", f"**{name}**", *shown]


def render(ledger: Ledger, room_id: str, now: float) -> str:
    needs, doing = [], []
    for item in ledger.awaiting_tom():
        ask = ledger.last_ask(item.id)
        name = f"[{_title(item)}](https://matrix.to/#/{room_id}/{ask})" if ask else _title(item)
        needs.append(f"- {name} · {item.owner or 'chief'}")
    for item in ledger.open_items():
        if item.state in AWAITING_TOM or is_round(item):
            continue
        if item.state in ("noticed", "investigated") and ledger.last_sender(item.id) not in (None, ledger.tom, "alerts"):
            continue  # a member answered and nothing is owed: not his to answer, not being worked
        doing.append(f"- {_title(item)} · {item.owner or 'chief'}, {DOING.get(item.state, item.state)}")
    done = [f"- {_title(item)}" for item in ledger.finished_since(now - WEEK)]

    head = f"**Needs you: {len(needs)}**" if needs else "**Nothing needs you.**"
    head += f" In progress: {len(doing)} · Done this week: {len(done)}"
    return "\n".join([head, *_section("Needs you (👍 or 👎 on the linked message)", needs),
                      *_section("In progress", doing), *_section("Done this week", done)])
