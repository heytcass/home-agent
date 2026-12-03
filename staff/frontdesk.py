"""The front desk: the one always-running piece.

It listens to the room and to existing alerts, keeps the item list, and
wakes a member only when there is work: open items, and the silent work its
clock starts (backlog, rounds, promised checks; see "the clock" below). It makes no judgment calls about
the homelab; it only decides which item something belongs to and who is
woken. Everything that follows is the member's work.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time

import aiohttp

from . import board, policy
from .config import Config
from .ledger import APPROVAL_LASTS, AWAITING_TOM, DESK_KEY, ROUND_KEY, Ledger, RuleBroken, is_round

log = logging.getLogger("frontdesk")

YES = {"👍", "👍️", "✅", "✔️"}
NO = {"👎", "👎️", "❌"}
YES_WORDS = re.compile(r"^\s*(yes|yep|yeah|do it|go|go ahead|approved?|ship it|ok|okay)[.! ]*$", re.I)
NO_WORDS = re.compile(r"^\s*(no|nope|drop it|don'?t|skip it|not now)[.! ]*$", re.I)

BOARD = re.compile(r"^\s*(the\s+)?(board|status)[.!? ]*$", re.I)  # Tom asks where everything stands
THANKS = re.compile(r"^\s*(thanks|thank you|thx|ty|got it|perfect|great|nice|all good)[.! ]*$", re.I)

ANSWERED_KEPT = 72 * 3600  # an answered item Tom never came back to is shelved after this
MAX_HANDOFFS_PER_DAY = 2  # per item, so two members cannot pass it back and forth
STALE_AFTER = 30 * 60  # an item with work owed and nobody on it
MAX_WAKES_PER_DAY = 3  # per item, so a stuck item cannot burn the budget
BACKLOG_RUNS_PER_ITEM = 2  # clock runs per backlog item per day: one to carry it, one more if that fell short
BACKLOG_AGAIN_AFTER = 3600  # and the second not right behind the first
QUIET = (21, 8)  # no reminders between 21:00 and 08:00
WORK_OWED = {"noticed", "investigated", "approved", "done", "verified"}
# Dollars per million tokens (input, output), to record what the router call cost.
ROUTER_PRICES = {"claude-haiku-5-5": (0.10, 0.50)}
UNKNOWN_PRICE = (5.00, 25.00)  # a model not listed is counted high: the cap must err toward stopping early


def _cents(usd: float) -> float:
    """Money compared in cents, so 60% of $3.00 is $1.80 and not 1.7999..."""
    return round(usd * 100, 6)


def strip_marks(emoji: str) -> str:
    """Drop skin-tone and variation marks so 👍🏽 reads as 👍."""
    return re.sub("[\U0001f3fb-\U0001f3ff️]", "", emoji)


class FrontDesk:
    def __init__(self, cfg: Config, ledger: Ledger, room, runner, local, triage=None, clock=time.time):
        self.cfg, self.ledger, self.room, self.runner, self.local = cfg, ledger, room, runner, local
        self.triage = triage or self._triage_with_model
        self.now = clock
        self.queue: asyncio.Queue[tuple[str, int, str]] = asyncio.Queue()
        self.busy: set[int] = set()  # items being worked right now
        self.pending: dict[int, list[str]] = {}  # things said while the item was busy
        self.clock_jobs: dict[int, dict] = {}  # item -> what the clock gave the run it queued
        self.clock_busy: set[int] = set()  # clock-started runs queued or running: at most one

    # -- what comes in -------------------------------------------------------

    async def on_message(self, msg) -> None:
        """Tom wrote in the room. Claim it at once, then work out what it is about."""
        await self._quietly(self.room.react("chief", msg.event_id, "👀"))
        if not msg.reply_to and BOARD.match(msg.text):
            await self.show_board(fresh=True)  # no item, no member, no model: the list is the answer
            return
        item = self.ledger.item_for_event(msg.reply_to) if msg.reply_to else None
        owner, body, look_up, target, stray = None, msg.text, item is None, msg.reply_to, False
        if item is not None and item.alert_key == DESK_KEY:
            item, look_up = None, True  # a reply to a front desk notice is just a message
        elif item is not None and not item.is_open and item.state != "shelved":
            # The item he replied on is finished. His words are a new request about it.
            body = f"Follow-up to item #{item.id} ({item.title}), which is {item.state}:\n\n{msg.text}"
            owner, item = item.owner, None
        named = getattr(msg, "mentions", ())
        if look_up and item is None and owner is None and len(named) == 1:
            # He named one member and replied to nothing: he is talking to that member about
            # the last thing it said. No model guesses the owner, and nothing is approved here.
            owner, look_up = named[0], False
            last = self.ledger.last_item_of(owner)
            if last is not None and last.alert_key != DESK_KEY:
                if last.is_open or last.state == "shelved":
                    item = last
                else:
                    body = f"Follow-up to item #{last.id} ({last.title}), which is {last.state}:\n\n{msg.text}"
        if look_up and (YES_WORDS.match(msg.text) or NO_WORDS.match(msg.text)):
            # A bare yes or no that points at nothing. A model must never pick what it approves.
            waiting = self.ledger.awaiting_tom()
            if len(waiting) > 1:
                await self._quietly(self.room.say(
                    "chief", self.ledger.desk_item().id, "system",
                    "Which one is that for? Reply to its message, or react 👍 or 👎 on it.",
                    reply_to=msg.event_id,
                ))
                return
            item, look_up = (waiting[0], False) if waiting else (None, True)
            if item is None:
                # Nothing is marked as waiting, but a member spoke last in the room: he is
                # answering that. It reaches the member as a reply and approves nothing.
                item = self.ledger.last_spoken_item()
                look_up, stray = item is None, item is not None
            if item is not None and not stray and YES_WORDS.match(msg.text):
                # The one thing waiting on him, and no thread hunting: his yes is for its ask,
                # but only if that ask is the last thing a member said. Anything said after it
                # could be what he is answering, and a guess must never approve.
                scope = self.ledger.scope(item.id)
                target = scope.event_id if scope and not scope.spent else self.ledger.last_ask(item.id)
                if target is None or target != self.ledger.last_staff_message():
                    await self._notice("Something else was said after that was asked, so I can't tell what "
                                       "this yes is for. React 👍 on the message you mean.", msg.event_id)
                    return
        if look_up:
            item_id, owner = await self.triage(msg.text)
            item = self.ledger.get(item_id) if item_id else None
        if item is None:
            item, _ = self.ledger.open(msg.text[:120], "tom", msg.sender, body=body)
            self.ledger.assign(item.id, owner or "chief", "frontdesk")
            self.ledger.record_message(msg.event_id, item.id, msg.sender, "intake")
            self.wake(item.id, f"Tom wrote this in the room:\n\n{msg.text}")
            return
        # Answer first: whether a member spoke last is judged before Tom's own message is recorded.
        if stray and YES_WORDS.match(msg.text) and item.state != "approved":
            self.wake(item.id, f"Tom replied to what you last said on this item:\n\n{msg.text}\n\n"
                               "It answers your message. It approves no change.")
        else:
            await self._answer(item, msg.text, msg.sender, target)
        self.ledger.record_message(msg.event_id, item.id, msg.sender, "chat")

    async def on_reaction(self, r) -> None:
        item = self.ledger.item_for_event(r.target)
        if item is None:
            return
        key = strip_marks(r.key)
        if key in YES:
            await self._answer(item, "yes", r.sender, r.target)
        elif key in NO:
            await self._answer(item, "no", r.sender, r.target)

    async def _answer(self, item, text: str, sender: str, target: str | None = None) -> None:
        """Tom answered on an item: a yes, a no, or steering. `target` is the
        message he reacted or replied to, if any."""
        if not item.is_open and item.state != "shelved":
            return
        awaiting = item.state in AWAITING_TOM or item.state == "shelved"
        yes, no = YES_WORDS.match(text), NO_WORDS.match(text)
        scope = self.ledger.scope(item.id)
        if scope is not None and not scope.spent:
            # A proposal is out. A yes covers what that one message says and nothing else,
            # so it counts only on that message; whatever else Tom says ends a yes he gave.
            if yes and target == scope.event_id:
                if not self.ledger.yes_stands(scope):
                    self.ledger.approve_scope(item.id, sender)
                    self.wake(item.id, "Tom said yes. Do it, check that it worked, and report the result.")
                return
            if yes and item.state in ("pitched", "proposed"):
                await self._notice("A yes counts only on the proposal itself, so this approves nothing. "
                                   "This is the one to 👍.", scope.event_id)
                return
            if not yes and not THANKS.match(text):
                self.ledger.clear_approval(item.id)
                if item.state == "approved" and not no:
                    self.ledger.move(item.id, "investigated", sender, "Tom replied, so his yes no longer stands")
                    item = self.ledger.get(item.id)
        if item.state == "approved" and (yes or no):
            if no:  # Tom took his yes back; the door tools read the scope on every call
                self.ledger.move(item.id, "investigated", sender, "Tom took back his yes")
                self.wake(item.id, "Tom took back his yes. Stop: run nothing more that needs approval, "
                                   "and tell him where things stand.")
            return
        if not awaiting and (yes or THANKS.match(text)):
            # A thumbs-up on an answer means "that's all": close it and wake nobody.
            if item.state in ("noticed", "investigated", "done", "verified") and self._member_spoke_last(item):
                self.ledger.move(item.id, "closed", sender, "Tom closed it")
            return
        if awaiting and YES_WORDS.match(text):
            if item.state in ("pitched", "proposed"):
                self.ledger.move(item.id, "approved", sender)
                self.wake(item.id, "Tom said yes. Do it, check that it worked, and report the result.")
            else:
                self._back_to_work(item, sender)
                self.wake(item.id, "Tom confirmed your best guess. Carry on.")
        elif awaiting and NO_WORDS.match(text) and item.state == "waiting":
            # A no to a question is an answer, and only the member knows what was asked:
            # "should I drop this?" and "should I go on?" take opposite meanings from it.
            self._back_to_work(item, sender)
            self.wake(item.id, "Tom answered no to the question you asked. Work out what a no means for "
                               "that question. If it means stop, tell him in one line that you stopped, then "
                               "end the item with move(): dropped if you may, otherwise closed.")
        elif awaiting and NO_WORDS.match(text):
            self.ledger.move(item.id, "dropped", sender, "Tom said no")
        else:
            if awaiting:
                self._back_to_work(item, sender)
            self.wake(
                item.id,
                f"Tom replied on this item:\n\n{text}\n\nIf this is steering that should hold from now on, "
                "save it with the remember tool and tell him the rule you saved.",
            )

    async def _notice(self, text: str, reply_to: str | None) -> None:
        """A short word from the chief, on the desk's own item so a 👍 on it approves nothing."""
        await self._quietly(self.room.say("chief", self.ledger.desk_item().id, "system", text, reply_to=reply_to))

    def _back_to_work(self, item, actor: str) -> None:
        if item.state != "investigated":
            self.ledger.move(item.id, "investigated", actor)

    async def on_alert(self, alert) -> None:
        """An existing alert arrived. A repeat of an open item is attached, never re-announced."""
        embedding = await self.local.embed(alert.text)
        item, new = self.ledger.open(
            alert.text[:120], "alert", "frontdesk", body=alert.text,
            alert_key=alert.alert_key, embedding=embedding, urgent=alert.urgent,
        )
        self.ledger.record_message(alert.event_id, item.id, "alerts", "intake")
        if not new:
            return
        owner = await self.local.route(alert.text, self._owners())
        if owner in (None, "chief") and alert.host and "fleet" in self.cfg.members:
            # A box reported it, and the boxes are Fleet's. The chief can't read a host,
            # so sending it there first only adds a message that says so.
            owner = "fleet"
        owner = owner or "chief"
        self.ledger.assign(item.id, owner, "frontdesk")
        self.wake(item.id, f"This alert just arrived:\n\n{alert.text}\n\nInvestigate before saying anything.")

    # -- triage --------------------------------------------------------------

    def _owners(self) -> dict[str, str]:
        return {name: OWNS.get(name, name) for name in self.cfg.members}

    async def _triage_with_model(self, text: str) -> tuple[int | None, str | None]:
        """Which open item is this about (or none), and who should own a new one."""
        waiting = self.ledger.awaiting_tom()
        if not waiting or self.ledger.budget_left(self.cfg.daily_cap_usd, self.cfg.monthly_cap_usd) <= 0:
            return None, await self.local.route(text, self._owners())
        listing = "\n".join(f"{i.id}: [{i.owner}] {i.title}" for i in waiting[:15])
        prompt = (
            "Tom wrote a message in the staff room. Decide whether it answers one of the items waiting "
            "on him or is a new request.\n\n"
            f"Items waiting on Tom:\n{listing}\n\nMembers: {json.dumps(self._owners())}\n\n"
            f"Tom's message:\n{text}\n\n"
            'Reply with JSON only: {"item": <id or null>, "owner": "<member for a new request>"}'
        )
        try:
            reply = await self._ask_router(prompt)
            data = json.loads(re.search(r"\{.*\}", reply, re.S).group(0))
            item_id = data.get("item")
            if item_id not in {i.id for i in waiting}:
                item_id = None
            owner = data.get("owner") if data.get("owner") in self.cfg.members else None
            return item_id, owner
        except Exception as e:  # the room must keep working if routing fails
            log.warning("triage failed: %s", e)
            return None, None

    async def _ask_router(self, prompt: str) -> str:
        """One small Messages API call. Returns the reply's text and records what it cost."""
        base = os.environ.get("ANTHROPIC_BASE_URL", "").rstrip("/") or "https://api.anthropic.com"
        headers = {"x-api-key": os.environ["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"}
        # Room for a short think before a one-line answer; the reply itself is about 20 tokens.
        body = {"model": self.cfg.router_model, "max_tokens": 1024,
                "messages": [{"role": "user", "content": prompt}]}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http:
            async with http.post(f"{base}/v1/messages", json=body, headers=headers) as resp:
                data = await resp.json()
                if resp.status != 200:
                    raise RuntimeError(f"router call failed with status {resp.status}")
        usage = data.get("usage") or {}
        price_in, price_out = ROUTER_PRICES.get(self.cfg.router_model, UNKNOWN_PRICE)
        usd = (usage.get("input_tokens", 0) * price_in + usage.get("output_tokens", 0) * price_out) / 1e6
        self.ledger.record_spend("frontdesk", self.cfg.router_model, usd)
        return "".join(b.get("text", "") for b in data.get("content") or [] if b.get("type") == "text")

    # -- waking members ------------------------------------------------------

    def wake(self, item_id: int, prompt: str) -> None:
        if item_id in self.busy:
            self.pending.setdefault(item_id, []).append(prompt)
            return
        self.busy.add(item_id)
        item = self.ledger.get(item_id)
        self.queue.put_nowait((item.owner or "chief", item_id, prompt))

    async def worker(self) -> None:
        while True:
            member, item_id, prompt = await self.queue.get()
            try:
                await self._work(member, item_id, prompt)
            except Exception:
                log.exception("work on item %s failed", item_id)
            finally:
                self.busy.discard(item_id)
                more = self.pending.pop(item_id, None)
                if more:
                    self.wake(item_id, "\n\n".join(more))

    async def _work(self, member: str, item_id: int, prompt: str) -> None:
        job = self.clock_jobs.pop(item_id, None)
        try:
            await self._run(member, item_id, prompt, job)
        finally:
            if job is not None:
                self.clock_busy.discard(item_id)  # a failed run must not stop the clock
                if job["kind"] == "round":
                    self.ledger.end_round(item_id)

    async def _run(self, member: str, item_id: int, prompt: str, job: dict | None) -> None:
        self.ledger.note(item_id, "frontdesk", "woken", member)
        await self._quietly(self.room.typing(member, True))
        try:
            if job is None:
                result = await self.runner.run(member, item_id, prompt)
            else:
                result = await self.runner.run(member, item_id, prompt, budget_usd=job["budget_usd"],
                                               speak_until=job["speak_until"])
        finally:
            await self._quietly(self.room.typing(member, False))
        if not result.ok:
            self.ledger.note(item_id, "frontdesk", "run failed", result.error)
            if self.ledger.budget_left(self.cfg.daily_cap_usd, self.cfg.monthly_cap_usd) <= 0:
                await self._say_cap_hit(item_id)
            return
        if result.handoff and result.handoff != member:
            if self._noted(item_id, "assigned", 86400, by_staff=True) > MAX_HANDOFFS_PER_DAY:
                self.ledger.note(item_id, "frontdesk", "handoff held", "passed around too often today")
                return
            if job is not None:
                # Work the clock started stays under the clock's hours and limits: the new
                # owner gets it from its backlog, or from tend, not from a run started here.
                self.ledger.note(item_id, "frontdesk", "handoff waits", "the clock started this run")
                return
            self.pending.setdefault(item_id, []).append(
                f"{member} handed this item to you. Read its log and take it from here."
            )

    async def _say_cap_hit(self, item_id: int) -> None:
        """The chief says once that the cap stopped work (brief: Budget)."""
        day = time.strftime("%Y-%m-%d", time.localtime(self.now()))
        seen = self.ledger.db.execute("SELECT 1 FROM log WHERE what='cap said' AND detail=?", (day,)).fetchone()
        if seen:
            return
        self.ledger.note(item_id, "frontdesk", "cap said", day)
        item_id = self.ledger.desk_item().id  # a thumbs-up on this notice must approve nothing
        text = (
            f"The spending cap is reached (${self.ledger.spent_today():.2f} today, "
            f"${self.ledger.spent_this_month():.2f} this month), so work is paused. "
            "Open items are kept and will pick up when the cap resets."
        )
        await self._quietly(self.room.say("chief", item_id, "system", text))

    # -- open work -----------------------------------------------------------

    async def tend(self) -> None:
        """Look at open items. Nothing here sends a message because a timer fired:
        an item gets one reminder if Tom has not answered, and an owner is woken
        if work is owed and nobody is on it. Backlog items and rounds are the
        clock's (tick), so they stay under its hours and limits."""
        now = self.now()
        hour = time.localtime(now).tm_hour
        quiet = hour >= QUIET[0] or hour < QUIET[1]
        for item in self.ledger.open_items():
            if item.id in self.busy or is_round(item):  # a round is the clock's, start to end
                continue
            try:  # one bad item must not stop the rest from being looked at
                await self._tend_one(item, now, quiet)
            except Exception:
                log.exception("tending item %s failed", item.id)

    async def _tend_one(self, item, now: float, quiet: bool) -> None:
        action = policy.nudge(item.state, item.updated_ts, item.reminded_ts, now)
        if action == "remind":
            if not quiet:
                await self._remind(item)
        elif action == "shelve":
            self.ledger.move(item.id, "shelved", "frontdesk", "no answer after one reminder")
        elif quiet and not item.urgent:
            return  # nobody is woken at night for work that can wait
        elif item.state == "approved" and now - self._last(item.id, "-> approved") > APPROVAL_LASTS:
            self.ledger.clear_approval(item.id)
            self.ledger.move(item.id, "investigated", "frontdesk", "the yes was not used within a day")
            self.wake(item.id, "Tom's yes on this item is more than a day old and the work was not finished, "
                               "so it no longer counts. If it still needs doing, propose it again and say what stopped you.")
        elif item.state in WORK_OWED and now - item.updated_ts > STALE_AFTER:
            if item.state in ("noticed", "investigated") and self._member_spoke_last(item):
                # The owner answered and it is Tom's turn. Waking the owner again would only repeat it.
                # "noticed" counts too: a member that answered and forgot to move the item still answered.
                if now - item.updated_ts > ANSWERED_KEPT:
                    self.ledger.move(item.id, "shelved", "frontdesk", "answered, and nothing more came")
            elif self.ledger.on_backlog(item.id):
                return  # the clock works the backlog, within its own hours and limits
            elif self._noted(item.id, "held", 86400) and self._last(item.id, "held") >= self._day_start(now):
                return  # its message is held until tomorrow; another run today would only be refused again
            elif self._noted(item.id, "woken", 86400) < MAX_WAKES_PER_DAY:
                self.wake(item.id, f"This item is '{item.state}' and nobody is on it. Take the next step.")

    def _member_spoke_last(self, item) -> bool:
        return self.ledger.last_sender(item.id) not in (None, self.cfg.tom, "alerts")

    def _noted(self, item_id: int, what: str, within: float, by_staff: bool = False) -> int:
        sql = "SELECT COUNT(*) FROM log WHERE item_id=? AND what=? AND ts>=?"
        if by_staff:
            sql += " AND actor!='frontdesk'"
        return self.ledger.db.execute(sql, (item_id, what, self.now() - within)).fetchone()[0]

    def _last(self, item_id: int, what: str) -> float:
        row = self.ledger.db.execute("SELECT MAX(ts) FROM log WHERE item_id=? AND what=?", (item_id, what)).fetchone()
        return row[0] or 0.0

    @staticmethod
    def _day_start(now: float) -> float:
        t = time.localtime(now)
        return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))

    async def _remind(self, item) -> None:
        ask = self.ledger.last_ask(item.id)
        if ask is None:  # the ask was refused or lost, so there is nothing to remind him of
            self.ledger.move(item.id, "investigated", "frontdesk", "the ask never reached Tom")
            return
        text = "Still waiting on you for this one. 👍, 👎, or reply to steer."
        try:
            await self.room.say(item.owner or "chief", item.id, "reminder", text, reply_to=ask)
            self.ledger.mark_reminded(item.id)
        except RuleBroken as e:
            log.info("reminder held: %s", e)

    async def tend_forever(self, every: float = 600) -> None:
        while True:
            try:
                await self.tend()
            except Exception:
                log.exception("tend failed")
            await asyncio.sleep(every)

    # -- the board -----------------------------------------------------------

    async def show_board(self, fresh: bool = False) -> None:
        """Keep the board current: one message, edited in place when the item list changed.
        `fresh` posts it anew at the bottom of the room, because Tom asked where things
        stand, and takes the old one away so there is only ever one."""
        now = self.now()
        text = board.render(self.ledger, self.cfg.room_id, now)
        old = self.ledger.kept("board event")
        if old and not fresh:
            if text != self.ledger.kept("board text"):
                await self.room.board(text, old)
                self.ledger.keep("board text", text)
            return
        hour = time.localtime(now).tm_hour
        if not fresh and (hour >= QUIET[0] or hour < QUIET[1]):
            return  # the first board is a new message, and nothing new is posted at night unasked
        new = await self.room.board(text)
        self.ledger.keep("board event", new)
        self.ledger.keep("board text", text)
        if old:
            await self._quietly(self.room.unsay(old))
        try:
            if not await self.room.pin(new, instead_of=old):
                log.info("the chief may not pin in this room; Tom pins the board himself")
        except Exception:
            log.exception("could not pin the board")

    async def board_forever(self, every: float = 60) -> None:
        while True:
            try:
                await self.show_board()
            except Exception:
                log.exception("the board could not be updated")
            await asyncio.sleep(every)

    # -- the clock -----------------------------------------------------------
    # The clock may start silent work, never a message. It starts one run at a
    # time, only inside its hours, only for a member that is idle, and only
    # while the day's spend leaves reactive work its share of the cap. Whether
    # a run may then speak is decided where every message is: check_send.

    def _clock_hours(self, now: float) -> tuple[float, float]:
        t = time.localtime(now)

        def at(hour: int) -> float:
            return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, hour, 0, 0, 0, 0, -1))

        return at(self.cfg.clock_start_hour), at(self.cfg.clock_end_hour)

    def _idle(self, member: str) -> bool:
        """No run of this member is queued or running."""
        return not any((self.ledger.get(i).owner or "chief") == member for i in self.busy)

    def _affords(self, budget: float) -> bool:
        """Would a run with this budget keep the day inside the clock's share of the cap?
        Runs in flight count at what they may still spend, so reactive work keeps the rest."""
        in_flight = sum(getattr(self.runner, "reserved", {}).values())
        share = self.cfg.clock_share * self.cfg.daily_cap_usd
        left = self.ledger.budget_left(self.cfg.daily_cap_usd, self.cfg.monthly_cap_usd) - in_flight
        within_share = _cents(self.ledger.spent_today() + in_flight + budget) <= _cents(share)
        return within_share and _cents(left) >= _cents(budget)

    def _held_today(self, item_id: int, now: float) -> bool:
        return self._last(item_id, "held") >= self._day_start(now)

    async def tick(self) -> None:
        """One look by the clock. Starts at most one run."""
        now = self.now()
        for item in self.ledger.open_items():
            if is_round(item) and item.id not in self.busy:
                self.ledger.end_round(item.id)  # left open by a restart in the middle of it
        start, end = self._clock_hours(now)
        if not start <= now < end or self.clock_busy:
            return
        for start_one in self._clock_candidates(now):
            try:  # one bad candidate must not stop the rest
                if start_one(end):
                    return
            except Exception:
                log.exception("the clock could not start a run")

    def _clock_candidates(self, now: float):
        """What the clock could start, most owed first: checks members promised Tom,
        then rounds, then backlog. Each yields a function that starts it, or says no."""
        for wake in self.ledger.due_wakes():
            yield lambda end, w=wake: self._start_wake(w, end)
        for member in sorted(self.cfg.members):
            for slot in self._due_rounds(member, now):
                yield lambda end, m=member, s=slot: self._start_round(m, s, end)
        for member in sorted(self.cfg.members):
            yield lambda end, m=member: self._start_backlog(m, now, end)

    def _clock_start(self, kind: str, member: str, item_id: int, prompt: str, budget: float, end: float,
                     slot: str = "") -> bool:
        # Written down before it is queued, so a restart never runs it twice.
        self.ledger.clock_started(member, kind, item_id, slot)
        self.clock_busy.add(item_id)
        self.clock_jobs[item_id] = {"kind": kind, "budget_usd": budget, "speak_until": end}
        self.wake(item_id, prompt)
        return True

    def _start_wake(self, wake, end: float) -> bool:
        item = self.ledger.get(wake["item_id"])
        if item.state in ("dropped", "shelved"):  # Tom said no, or never answered: the check is moot
            self.ledger.wake_started(wake["id"])
            self.ledger.note(item.id, "frontdesk", "wake lapsed", item.state)
            return False
        member, budget = item.owner or "chief", self.cfg.wake_budget_usd
        if item.id in self.busy or not self._idle(member) or not self._affords(budget):
            return False
        if self.ledger.clock_runs_today(member, ("backlog", "wake")) >= self.cfg.clock_runs_per_day:
            return False
        self.ledger.wake_started(wake["id"])
        prompt = (f"The clock woke you, as you asked, to check this on item #{item.id}:\n\n{wake['note']}\n\n"
                  "Check it now. If you told Tom you would report back, give him the result in one line. "
                  "Otherwise speak only if what you found earns his time. If it needs another look later, "
                  "call wake_me() again.")
        return self._clock_start("wake", member, item.id, prompt, budget, end)

    def _due_rounds(self, member: str, now: float) -> list[str]:
        """Today's round slots for this member that are due and have not run."""
        t = time.localtime(now)
        due = []
        for hm in sorted(self.cfg.members[member].rounds):
            try:
                hour, minute = (int(n) for n in hm.split(":"))
            except ValueError:  # the module checks the format; a hand-written config may not
                log.warning("round time %r of %s is not HH:MM", hm, member)
                continue
            at = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, hour, minute, 0, 0, 0, -1))
            slot = time.strftime("%Y-%m-%d ", t) + f"{hour:02d}:{minute:02d}"
            if now >= at and not self.ledger.round_ran(member, slot):
                due.append(slot)
        return due

    def _start_round(self, member: str, slot: str, end: float) -> bool:
        budget = self.cfg.round_budget_usd
        if not self._idle(member) or not self._affords(budget):
            return False
        checklist = self.runner.definition(member).rounds
        if not checklist:
            return False  # rounds are set for it, but its definition has no checklist to walk
        item, _ = self.ledger.open(f"{member}'s round, {slot}", "staff", "frontdesk",
                                   alert_key=f"{ROUND_KEY}{member}/{slot}")
        self.ledger.assign(item.id, member, "frontdesk")
        prompt = (
            f"This is your round ({slot}). Nobody asked for it and nothing is known to be wrong: walk "
            f"this checklist, reading only.\n\n{checklist}\n\n{self._round_context(member)}\n\n"
            "For each real finding that no open item already covers, call open_item() once, with what you "
            "saw in the body: the command and the lines that showed it. It goes on your backlog and is "
            "worked in a later run. Do not say anything: say() is refused on a round, and a round that "
            "finds nothing ends with nothing."
        )
        return self._clock_start("round", member, item.id, prompt, budget, end, slot)

    def _round_context(self, member: str) -> str:
        """What a round must not say again, and what it should check still holds."""
        def rows(items):
            return "\n".join(f"#{i.id} [{i.state}] {i.owner or '-'}: {i.title}" for i in items)[:3000] or "(none)"

        week = self.now() - 7 * 86400
        wakes = "\n".join(f"#{w['item_id']} at {time.strftime('%Y-%m-%d %H:%M', time.localtime(w['due_ts']))}: "
                          f"{w['note']}" for w in self.ledger.wakes_of(member))[:1500] or "(none)"
        return (f"Open items right now (none of these is a finding):\n"
                f"{rows(i for i in self.ledger.open_items() if not is_round(i))}\n\n"
                f"Your items finished in the last week:\n{rows(self.ledger.finished_of(member, week))}\n\n"
                f"Checks you already set with wake_me():\n{wakes}")

    def _start_backlog(self, member: str, now: float, end: float) -> bool:
        budget = self.cfg.backlog_budget_usd
        if not self._idle(member) or not self._affords(budget):
            return False
        if self.ledger.clock_runs_today(member, ("backlog", "wake")) >= self.cfg.clock_runs_per_day:
            return False
        item = next((i for i in self.ledger.backlog_of(member) if self._backlog_ready(i, member, now)), None)
        if item is None:
            return False
        if item.origin == "tom":
            whose = "Tom put this on your backlog: it is his request, so tell him when you have something for him."
        else:
            whose = ("The staff put this on the backlog, not Tom: your first message on it is the day's one "
                     "unprompted item, so send it only if it earns that.")
        prompt = (
            f"The clock started this run: you are idle, and this is the next item on your backlog. {whose} "
            "Nothing is on fire. Carry it as far as this run allows, and do not stop at a finding you could "
            "act on: investigate, and if a fix is in reach, prepare it and propose it; otherwise pitch, or ask "
            "with your best guess. Speak only if you found or finished something worth Tom's time. If you "
            "must stop short, record where you got to with move(), so the next run starts from there."
        )
        return self._clock_start("backlog", member, item.id, prompt, budget, end)

    def _backlog_ready(self, item, member: str, now: float) -> bool:
        """Is this backlog item the clock's to pick up now? Never one waiting on Tom."""
        if item.id in self.busy or item.state not in WORK_OWED:
            return False
        if item.state in ("noticed", "investigated") and self._member_spoke_last(item):
            return False  # the member answered and it is Tom's turn
        if self._held_today(item.id, now):
            return False  # its message is held until tomorrow
        if self.ledger.clock_runs_today(member, ("backlog",), item.id) >= BACKLOG_RUNS_PER_ITEM:
            return False
        # This member's own last run on it: an item handed over is new to its new owner.
        last = self.ledger.db.execute("SELECT MAX(ts) FROM clock_runs WHERE kind='backlog' AND item_id=? AND member=?",
                                      (item.id, member)).fetchone()[0] or 0.0
        return now - last >= BACKLOG_AGAIN_AFTER

    async def clock_forever(self, every: float = 60) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("clock tick failed")
            await asyncio.sleep(every)

    @staticmethod
    async def _quietly(coro) -> None:
        try:
            await coro
        except Exception as e:
            log.debug("ignored: %s", e)


OWNS = {
    "chief": "anything about the staff itself, how it works, or that fits no one else",
    "house": "Home Assistant, tablets, e-ink panels, voice, automations",
    "fleet": "NixOS hosts, the flake, deploys, backups, disks, services on the servers",
    "media": "disc ripper, the media library on the NAS, Music Assistant",
    "maintainer": "Tom's own code projects, their issues and pull requests",
    "scout": "new projects and new releases of things Tom runs",
    "network": "UniFi, Wi-Fi, the VPN relay, Meshtastic, radios",
}


async def amain() -> None:
    from .local import Local
    from .room import Room
    from .runner import Runner

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    cfg = Config.load()
    ledger = Ledger(cfg.db_path, tom=cfg.tom)
    room = Room(cfg, ledger)
    local = Local(cfg)
    desk = FrontDesk(cfg, ledger, room, Runner(cfg, ledger, room, embed=local.embed), local)
    try:
        await asyncio.gather(
            room.run(desk.on_message, desk.on_reaction, desk.on_alert),
            desk.worker(),
            desk.worker(),
            desk.tend_forever(),
            desk.clock_forever(),
            desk.board_forever(),
        )
    finally:
        await local.close()
        await room.close()


def main() -> None:
    asyncio.run(amain())
