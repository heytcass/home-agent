"""The rehearsal: one change driven through the whole loop, in one process.

An alert arrives in the room, the front desk opens an item and runs Fleet,
Fleet proposes a patch, Tom reacts, Fleet deploys through the door, and the
door puts the commit on main. Real here: git (a bare repository stands in for
the flake's origin), the door and its socket, the ledger, the runner and its
tools and hooks, the worker core and its flake copy, the front desk, and the
room's own code (classify, the rule-6 check, recording). Faked: the Matrix
homeserver, the local model (no embedding, no routing), the hosts behind the
door's `remote` seam, `nix eval` behind the door's `run` seam (a build
sandbox has no Nix daemon), Fleet's `ssh` reads, and the model itself: a script that
does what members/fleet.md tells Fleet to do, through the same tool stubs and
hook stubs the SDK would call.
"""

import asyncio
import hashlib
import io
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, TextBlock

from staff import worker
from staff.config import Config, Member
from staff.door import Door
from staff.frontdesk import STALE_AFTER, FrontDesk
from staff.ledger import Ledger
from staff.room import Room, classify

from test_runner import TOM, worker_connect

pytestmark = pytest.mark.skipif(not shutil.which("git"), reason="git is not installed")

FLEET_MD = (Path(__file__).resolve().parent.parent / "members" / "fleet.md").read_text()


def fleet_md_says(words: str) -> None:
    """The scripted step follows these words of members/fleet.md, so it fails here if they go."""
    assert " ".join(words.split()) in " ".join(FLEET_MD.split()), words
MODULE = "modules/disk-health.nix"
BROKEN = 'StateDirectory = "disk-healht";'
FIXED = 'StateDirectory = "disk-health";'
UNIT = "disk-health.service"
HOSTS = ("suzuka", "spa", "silverstone", "monza")
ID = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=main"]


def git(where, *args) -> str:
    return subprocess.run(["git", "-C", str(where), *ID, *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class Clock:
    """One clock for the ledger, the front desk, and the door. The door's waits move it."""

    def __init__(self):
        self.t = time.mktime((2026, 11, 28, 12, 0, 0, 0, 0, -1))  # noon: no night rule applies

    def __call__(self):
        return self.t

    def local(self):
        return datetime.fromtimestamp(self.t)

    async def sleep(self, s):
        self.t += s
        await asyncio.sleep(0)


# -- the hosts behind the door ------------------------------------------------

class Host:
    """A small model of one host's forced command. Its running system is the
    tree the door last sent it, and a unit fails while that tree has the bug."""

    def __init__(self, name, clock, tree):
        self.name, self.clock = name, clock
        self.running, self.old, self.new = tree, tree, None
        self.system = f"/nix/store/{name}-old"
        self.rev = self.active_rev = ""
        self.switch, self.revert_pending, self.revert_at = "none", "no", None
        self.polls = 0
        self.sick = False  # the new system comes up with a unit failed that was fine before
        self.verbs: list[str] = []
        self.dry_trees: list[dict] = []

    def failed(self) -> list[str]:
        units = [UNIT] if BROKEN in self.running.get(MODULE, "") else []
        if self.sick and self.running is self.new:
            units.append("nginx.service")
        return units

    def status(self) -> str:
        if self.switch in ("building", "activating"):
            self.polls += 1
            if self.switch == "building" and self.polls > 1:  # built: activate, arm the revert
                self.switch, self.revert_pending, self.running = "activating", "yes", self.new
                self.system, self.revert_at = f"/nix/store/{self.name}-new", self.clock() + 300
            elif self.switch == "activating":
                self.switch, self.active_rev = "succeeded", self.rev
        if self.revert_pending == "yes" and self.clock() >= self.revert_at:  # nobody confirmed
            self.running, self.system = self.old, f"/nix/store/{self.name}-old"
            self.switch, self.revert_pending, self.active_rev = "failed", "no", ""
        failed = self.failed()
        lines = {"current_system": self.system, "rev": self.rev, "active_rev": self.active_rev,
                 "switch": self.switch, "revert_pending": self.revert_pending,
                 "system_running": "degraded" if failed else "running",
                 "failed_units": len(failed), "log": "", "failed_list": " ".join(failed)}
        return "".join(f"{k}={v}\n" for k, v in lines.items())

    def answer(self, verb_line: str, stdin: bytes | None) -> tuple[int, str]:
        self.verbs.append(verb_line)
        verb, *rest = verb_line.split()
        if verb == "status":
            return 0, self.status()
        if verb == "dry-activate":
            self.dry_trees.append(untar(stdin))
            return 0, f"would restart the following units: {UNIT}"
        if verb == "switch":
            self.new, self.rev, self.polls = untar(stdin), rest[0], 0
            self.switch, self.revert_pending, self.active_rev = "building", "no", ""
            return 0, "switch started"
        if verb == "confirm" and self.revert_pending == "yes":
            self.revert_pending, self.old = "no", self.running
            return 0, "confirmed"
        return 2, f"refused: {verb_line}"

    def read(self, command: str) -> str:
        """What Fleet's read-only ssh login sees."""
        failed = self.failed()
        if command.startswith("systemctl list-units --failed"):
            return "\n".join(f"  {u} loaded failed failed" for u in failed) or "0 loaded units listed."
        if command.startswith("systemctl is-failed"):
            return "failed" if command.split()[-1] in failed else "active"
        if command.startswith("journalctl"):
            return ("disk-health[812]: cannot write /var/lib/disk-health/smart/sda.txt: No such file or directory"
                    if UNIT in failed else "disk-health[901]: saved 2 reports")
        return ""


async def evaluate(argv, cwd):
    """`nix eval` of one host's drvPath, standing in for nix: a host's system is
    its own file and the modules it imports, and an unclosed brace is an error."""
    host = argv[-1].split("#nixosConfigurations.")[1].split(".")[0]
    where = Path(cwd)
    names = [f"hosts/{host}.nix"]
    names += [f"modules/{m}" for m in re.findall(r"\.\./modules/([\w.-]+)", (where / names[0]).read_text())]
    for name in names:
        text = (where / name).read_text()
        if text.count("{") != text.count("}"):
            return 1, b"", f"error: syntax error, unexpected end of file\n       at {name}:3:1"
    digest = hashlib.sha1("".join((where / n).read_text() for n in names).encode()).hexdigest()[:32]
    return 0, f"/nix/store/{digest}-nixos-system-{host}.drv".encode(), ""


def untar(data: bytes) -> dict[str, str]:
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return {m.name: tar.extractfile(m).read().decode() for m in tar.getmembers() if m.isfile()}


class Hosts:
    def __init__(self, clock, tree):
        self.by_name = {h: Host(h, clock, tree) for h in HOSTS}

    def __getitem__(self, name):
        return self.by_name[name]

    async def remote(self, host, verb_line, stdin=None):
        return self.by_name[host].answer(verb_line, stdin)


# -- the room's homeserver ----------------------------------------------------

class Matrix:
    """Every event the staff sends, in order. Stands in for the homeserver only."""

    def __init__(self):
        self.sent = []

    def client(self, member):
        matrix = self

        class Client:
            async def room_send(self, room_id, type, content):
                eid = f"$staff{len(matrix.sent) + 1}"
                matrix.sent.append(SimpleNamespace(member=member, type=type, content=content, event_id=eid))
                return SimpleNamespace(event_id=eid)

            async def room_typing(self, *args, **kw):
                pass

            async def close(self):
                pass

        return Client()

    def messages(self, member=None):
        return [s for s in self.sent if s.type == "m.room.message" and member in (None, s.member)]


class Local:
    """Silverstone's local model is off: no embedding, no routing."""

    async def embed(self, text):
        return None

    async def route(self, text, members, min_confidence=0.6):
        return None


# -- Fleet, as a script --------------------------------------------------------

class Hand:
    """What Fleet's model does in one run: Bash, Write, and the staff tools,
    each through the stub the SDK would call, so every hook and tool is the
    front desk's own decision."""

    def __init__(self, options, prompt, world):
        self.options, self.prompt, self.world = options, prompt, world
        self.tools = {t.name: t for t in options.mcp_servers["staff"]}
        self.hooks = {m.matcher: m.hooks[0] for m in options.hooks["PreToolUse"]}
        self.item = int(re.search(r"^Item #(\d+):", options.system_prompt, re.M).group(1))

    async def _allowed(self, matcher, tool_input):
        verdict = await self.hooks[matcher]({"tool_input": tool_input}, "t", {})
        if verdict:
            raise AssertionError(f"the front desk refused {tool_input}: {verdict}")

    async def bash(self, command: str) -> str:
        await self._allowed("Bash", {"command": command})
        if command.startswith("ssh "):
            _, host, rest = command.split(" ", 2)
            return self.world.hosts[host].read(rest)
        done = subprocess.run(command, shell=True, cwd=self.world.work, capture_output=True, text=True)
        assert done.returncode == 0, (command, done.stderr)
        return done.stdout

    async def write(self, path: str, text: str) -> None:
        target = str(self.world.work / path)
        await self._allowed("Edit|Write", {"file_path": target})
        Path(target).write_text(text)

    async def call(self, name: str, **args) -> tuple[bool, str]:
        assert name in self.tools, f"fleet.md says to call {name}(), but it is not offered"
        out = await self.tools[name].handler(args)
        return not out.get("is_error"), out["content"][0]["text"]

    async def must(self, name: str, **args) -> str:
        ok, text = await self.call(name, **args)
        assert ok, f"{name}({args}) failed: {text}"
        return text


class Script:
    """Stands in for claude_agent_sdk.query: each run plays the next scripted step."""

    def __init__(self, world):
        self.world, self.steps, self.prompts, self.failures = world, [], [], []

    def __call__(self, *, prompt, options):
        self.prompts.append(prompt)
        return self._run(prompt, options)

    async def _run(self, prompt, options):
        yield SystemMessage(subtype="init", data={"session_id": "fleet-session"})
        assert self.steps, f"Fleet was run with nothing scripted: {prompt[:200]}"
        step = self.steps.pop(0)
        try:
            await step(Hand(options, prompt, self.world))
        except BaseException as e:
            self.failures.append(e)
            raise
        yield AssistantMessage(content=[TextBlock(text="done")], model="m")
        yield ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=5,
                            session_id="fleet-session", total_cost_usd=0.05, result="done")


# -- the world -----------------------------------------------------------------

@pytest.fixture
async def world(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "create_sdk_mcp_server", lambda name, tools: tools)  # the stubs, reachable
    clock = Clock()

    # The flake's origin, as the git server holds it.
    origin, seed = tmp_path / "origin.git", tmp_path / "seed"
    git(tmp_path, "init", "--quiet", "--bare", str(origin))
    git(tmp_path, "init", "--quiet", str(seed))
    files = {"flake.nix": "{ outputs = { self }: { }; }\n",
             MODULE: f"{{\n  systemd.services.disk-health.serviceConfig.{BROKEN}\n}}\n",
             **{f"hosts/{h}.nix": "{ imports = [ ../modules/disk-health.nix ]; }\n" for h in ("suzuka", "monza")},
             **{f"hosts/{h}.nix": "{ }\n" for h in ("spa", "silverstone")}}
    for name, text in files.items():
        (seed / name).parent.mkdir(parents=True, exist_ok=True)
        (seed / name).write_text(text)
    git(seed, "add", "-A")
    git(seed, "commit", "--quiet", "-m", "the homelab")
    git(seed, "push", "--quiet", str(origin), "HEAD:refs/heads/main")

    hosts = Hosts(clock, files)
    sock_dir = Path(tempfile.mkdtemp(prefix="door"))  # a socket path must stay short
    bundle = tmp_path / "source" / "main.bundle"
    bundle.parent.mkdir()
    door = Door({"socket": str(sock_dir / "door.sock"), "repo_url": str(origin),
                 "checkout": str(tmp_path / "door" / "flake"), "state_path": str(tmp_path / "door" / "state.json"),
                 "ssh_key": "", "source_bundle": str(bundle),
                 "hosts": {h: f"{h}.example.org" for h in HOSTS}},
                remote=hosts.remote, now=clock.local, sleep=clock.sleep)

    async def run(argv, stdin=None, cwd=None):  # the door's own commands; nix stands in
        return await (evaluate(argv, cwd) if argv[0] == "nix" else door._run(argv, stdin=stdin, cwd=cwd))

    door.run = run
    serving = asyncio.create_task(door.serve())
    while not (sock_dir / "door.sock").exists():
        await asyncio.sleep(0.01)

    work = tmp_path / "members" / "fleet" / "work"
    work.mkdir(parents=True)
    monkeypatch.chdir(work)  # the unit's WorkingDirectory
    (tmp_path / "memory" / "playbooks").mkdir(parents=True)
    cfg = Config(
        homeserver="https://matrix.example.org", room_id="!room:example.org", tom=TOM,
        alerts_user="@alerts:example.org", db_path=str(tmp_path / "desk" / "items.db"),
        memory_dir=str(tmp_path / "memory"),
        members_dir=str(Path(__file__).resolve().parent.parent / "members"),
        door_socket=str(sock_dir / "door.sock"),
        members={
            "chief": Member("chief", "@chief:example.org", "/dev/null", "claude-haiku-5-5"),
            "fleet": Member("fleet", "@fleet:example.org", "/dev/null", "claude-sonnet-5-5",
                            workdir=str(work), source_bundle=str(bundle)),
        },
    )
    (tmp_path / "desk").mkdir()
    ledger = Ledger(cfg.db_path, tom=TOM, clock=clock)
    matrix = Matrix()
    room = Room(cfg, ledger)
    room._clients = {name: matrix.client(name) for name in cfg.members}

    w = SimpleNamespace(clock=clock, origin=origin, hosts=hosts, door=door, work=work, ledger=ledger,
                        matrix=matrix, cfg=cfg)
    w.script = Script(w)
    from staff.runner import Runner

    async def triage(text):
        raise AssertionError("nothing in the rehearsal should need the router model")

    w.desk = FrontDesk(cfg, ledger, room, Runner(cfg, ledger, room, connect=worker_connect(w.script)),
                       Local(), triage=triage, clock=clock)
    yield w
    serving.cancel()
    await asyncio.gather(serving, return_exceptions=True)
    shutil.rmtree(sock_dir, ignore_errors=True)


async def deliver(w, source: dict) -> None:
    """One raw room event, through the room's own classification, to the front desk."""
    got = classify(w.cfg, {"event_id": f"$in{len(w.matrix.sent)}-{source['type']}", **source})
    assert got is not None, source
    handler = {"Incoming": w.desk.on_message, "Reaction": w.desk.on_reaction, "Alert": w.desk.on_alert}
    await handler[type(got).__name__](got)


async def settle(w) -> None:
    """Let the front desk's worker run every queued wake, as it does in production."""
    task = asyncio.create_task(w.desk.worker())
    try:
        while w.desk.busy or not w.desk.queue.empty():
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    if w.script.failures:
        raise w.script.failures[0]


def alert_event():
    return {"type": "m.room.message", "sender": "@alerts:example.org",
            "content": {"msgtype": "m.text", "body": f"monza: {UNIT} failed",
                        "alert": {"host": "monza", "source": "systemd", "key": UNIT, "level": "warn"}}}


def react(target: str, key: str) -> dict:
    return {"type": "m.reaction", "sender": TOM,
            "content": {"m.relates_to": {"rel_type": "m.annotation", "event_id": target, "key": key}}}


# -- what fleet.md tells Fleet to do -------------------------------------------

async def investigate_and_propose(fleet: Hand) -> None:
    """Steps 1 to 3 of fleet.md."""
    assert "This alert just arrived" in fleet.prompt
    assert "Note from the front desk" not in fleet.prompt  # the flake copy was refreshed
    fleet_md_says("`systemctl list-units --failed`")
    failed = await fleet.bash("ssh monza systemctl list-units --failed")
    log = await fleet.bash(f"ssh monza journalctl -u {UNIT} -n 20")
    assert UNIT in failed and "No such file" in log
    await fleet.must("move", state="investigated", detail=f"{UNIT} fails: its state directory name is misspelled")

    n = fleet.item
    fleet_md_says("`cd flake && git switch -c item-<n> origin/main`")
    fleet_md_says("run `git format-patch --stdout origin/main` to get the patch")
    await fleet.bash(f"cd flake && git switch -c item-{n} origin/main")
    module = (fleet.world.work / "flake" / MODULE).read_text()
    await fleet.write(f"flake/{MODULE}", module.replace(BROKEN, FIXED))
    await fleet.bash("cd flake && git commit --quiet -am 'disk-health: spell its state directory right'")
    patch = await fleet.bash("cd flake && git format-patch --stdout origin/main")

    text = ("disk-health fails on monza, so no disk is being checked:\n"
            f"```\n{log}\n```\n"
            "The shared module misspells its state directory. I fixed the name. "
            "I will check the unit is active on each host. "
            "Rollback: each switch reverts by itself unless healthy. Deploy to suzuka, then monza?")
    said = await fleet.must("propose_change", patch=patch, hosts="suzuka, monza", text=text)
    assert "Nothing runs until Tom says yes" in said


async def deploy_verify_finish(fleet: Hand) -> None:
    """Steps 5 and 6 of fleet.md, after the yes."""
    assert "Tom said yes" in fleet.prompt
    for host in ("suzuka", "monza"):  # suzuka first, monza last, each once
        await fleet.must("deploy", host=host, action="dry-activate")
        await fleet.must("deploy", host=host, action="switch")
    for host in ("suzuka", "monza"):
        assert await fleet.bash(f"ssh {host} systemctl is-failed {UNIT}") == "active"
        assert '"revert_pending": false' in await fleet.must("host_status", host=host)
    await fleet.must("finish")
    await fleet.must("move", state="done", detail="switched suzuka and monza")
    await fleet.must("move", state="verified", detail=f"{UNIT} is active on suzuka and monza")
    await fleet.must("say", kind="result", text=f"Fixed: {UNIT} runs again on suzuka and monza, and it is on main.")
    fleet_md_says('post a short result, and move the item to "closed"')
    await fleet.must("move", state="closed", detail="fixed and checked")


def proposal(w):
    found = [m for m in w.matrix.messages("fleet") if "What a yes covers" in m.content["body"]]
    assert len(found) == 1
    return found[0]


# -- the stories ---------------------------------------------------------------

async def test_an_alert_becomes_a_fix_on_main_after_one_thumbs_up(world):
    w = world
    main_before = git(w.origin, "rev-parse", "main")
    w.script.steps = [investigate_and_propose, deploy_verify_finish]

    await deliver(w, alert_event())
    await settle(w)
    item = w.ledger.open_items()[0]
    assert item.owner == "fleet" and item.state == "proposed"
    shown = proposal(w).content["body"]
    assert f"-  systemd.services.disk-health.serviceConfig.{BROKEN}" in shown
    assert f"+  systemd.services.disk-health.serviceConfig.{FIXED}" in shown
    assert "Hosts: suzuka, monza" in shown
    assert "Evaluates on all four hosts. Changes suzuka and monza; spa and silverstone are untouched." in shown
    assert all(h.verbs == [] for h in w.hosts.by_name.values())  # nothing reached a host before the yes

    await deliver(w, react(proposal(w).event_id, "👍"))
    await settle(w)

    rev = w.ledger.scope(item.id).rev
    assert git(w.origin, "rev-parse", "main") == rev and git(w.origin, "rev-parse", f"{rev}~1") == main_before
    assert w.hosts["suzuka"].verbs[0] == f"dry-activate {rev}"
    for name in ("suzuka", "monza"):
        host = w.hosts[name]
        assert [v.split()[0] for v in host.verbs if v != "status"] == ["dry-activate", "switch", "confirm"]
        assert host.dry_trees[0][MODULE] == host.running[MODULE]  # it ran exactly what Tom saw
        assert FIXED in host.running[MODULE] and host.failed() == []
    assert w.hosts["spa"].verbs == [] and w.hosts["silverstone"].verbs == []
    first_switch = next(i for i, s in enumerate(w.ledger.history(item.id))
                        if "deploy" in s["detail"] and "switch" in s["detail"])
    assert "suzuka" in w.ledger.history(item.id)[first_switch]["detail"]  # the canary went first

    assert w.ledger.get(item.id).state == "closed"
    fleet_said = [m.content["body"] for m in w.matrix.messages("fleet")]
    assert len(fleet_said) == 2 and fleet_said[1].startswith("Fixed:")  # the proposal, then one result

    # Nothing is owed, so nobody is woken again and nothing more is said.
    w.clock.t += STALE_AFTER + 60
    await w.desk.tend()
    await settle(w)
    assert len(w.script.prompts) == 2 and len(w.matrix.messages()) == 2


async def test_a_thumbs_down_drops_the_patch_and_nothing_reaches_a_host(world):
    w = world
    main_before = git(w.origin, "rev-parse", "main")
    w.script.steps = [investigate_and_propose]
    await deliver(w, alert_event())
    await settle(w)
    item = w.ledger.open_items()[0]

    await deliver(w, react(proposal(w).event_id, "👎"))
    await settle(w)
    assert w.ledger.get(item.id).state == "dropped"
    assert len(w.script.prompts) == 1  # nobody was woken
    assert all(h.verbs == [] for h in w.hosts.by_name.values())
    assert git(w.origin, "rev-parse", "main") == main_before
    assert git(w.origin, "for-each-ref", "--format=%(refname)") == "refs/heads/main"

    # The same alert again stays quiet: his no holds.
    await deliver(w, alert_event())
    await settle(w)
    assert len(w.script.prompts) == 1 and len(w.matrix.messages()) == 1


async def typo_then_fix(fleet: Hand) -> None:
    """Step 2 when the first patch does not evaluate: the error comes back, Fleet fixes and proposes again."""
    await fleet.must("move", state="investigated", detail=f"{UNIT} fails: its state directory name is misspelled")
    await fleet.bash(f"cd flake && git switch -c item-{fleet.item} origin/main")
    module = fleet.world.work / "flake" / MODULE
    good = module.read_text().replace(BROKEN, FIXED)
    await fleet.write(f"flake/{MODULE}", good.rstrip().removesuffix("}"))  # the closing brace is lost
    await fleet.bash("cd flake && git commit --quiet -am 'disk-health: spell its state directory right'")
    text = "The disk-health module misspells its state directory; this fixes the name. Deploy to suzuka, then monza?"
    ok, said = await fleet.call("propose_change", patch=await fleet.bash("cd flake && git format-patch --stdout "
                                                                            "origin/main"), hosts="suzuka, monza", text=text)
    assert not ok and "does not evaluate for suzuka" in said and "unexpected end of file" in said
    assert fleet.world.matrix.messages() == []  # Tom saw nothing
    fleet_md_says("A patch that does not evaluate comes back to you with nix's error: fix it, commit again, "
                  "and propose again.")
    await fleet.write(f"flake/{MODULE}", good)
    await fleet.bash("cd flake && git commit --quiet --amend -a --no-edit")
    await fleet.must("propose_change", patch=await fleet.bash("cd flake && git format-patch --stdout origin/main"),
                     hosts="suzuka, monza", text=text)


async def test_a_patch_that_does_not_evaluate_goes_back_to_fleet_and_tom_sees_only_the_fix(world):
    w = world
    w.script.steps = [typo_then_fix]
    await deliver(w, alert_event())
    await settle(w)
    item = w.ledger.open_items()[0]
    assert item.state == "proposed" and len(w.matrix.messages()) == 1
    assert FIXED in proposal(w).content["body"] and "Changes suzuka and monza" in proposal(w).content["body"]
    assert all(h.verbs == [] for h in w.hosts.by_name.values())
    refused = [r["detail"] for r in w.ledger.history(item.id) if r["what"] == "door"]
    assert [d.split(":")[0] for d in refused] == ["prepare", "prepare"] and "does not evaluate" in refused[0]
    # The door's branch is the evaluated commit, the one Tom is asked about.
    assert git(w.door.checkout, "rev-parse", f"staff/item-{item.id}") == w.ledger.scope(item.id).rev


async def stop_after_failed_canary(fleet: Hand) -> None:
    """Step 5 when the canary does not come back healthy: what fleet.md says to do."""
    await fleet.must("deploy", host="suzuka", action="dry-activate")
    ok, said = await fleet.call("deploy", host="suzuka", action="switch")
    assert not ok and "The host is on its previous system" in said
    assert "Tom's yes is used up" in said
    for host in ("suzuka", "monza"):  # the failed canary used the yes: no second try, no later host
        ok, refused = await fleet.call("deploy", host=host, action="switch")
        assert not ok and "Tom has not said yes" in refused
    await fleet.must("say", kind="result", text=f"The switch of suzuka failed its health check and went back by "
                                                 f"itself; monza was not touched. The door said: {said[:300]}")
    fleet_md_says("Tell Tom once what the door said.")


async def test_a_canary_that_fails_its_health_check_goes_back_and_stops_the_roll(world):
    w = world
    main_before = git(w.origin, "rev-parse", "main")
    w.hosts["suzuka"].sick = True
    w.script.steps = [investigate_and_propose, stop_after_failed_canary]
    await deliver(w, alert_event())
    await settle(w)
    item = w.ledger.open_items()[0]
    await deliver(w, react(proposal(w).event_id, "👍"))
    await settle(w)

    suzuka = w.hosts["suzuka"]
    assert BROKEN in suzuka.running[MODULE] and suzuka.system.endswith("-old")  # its own timer reverted it
    assert not any(v.startswith("confirm") for v in suzuka.verbs)
    assert sum(v.startswith("switch") for v in suzuka.verbs) == 1  # one yes, one try
    assert w.hosts["monza"].verbs == []
    assert git(w.origin, "rev-parse", "main") == main_before
    assert w.ledger.get(item.id).state == "investigated"
    assert w.door.state["hosts"] == {} and w.door.state["pending"] == {}

    # Tom was told once, and the front desk does not wake Fleet to try again on its own.
    w.clock.t += STALE_AFTER + 60
    await w.desk.tend()
    await settle(w)
    assert len(w.script.prompts) == 2
    assert [m.content["body"][:24] for m in w.matrix.messages("fleet")][-1] == "The switch of suzuka fai"
