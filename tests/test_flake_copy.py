"""A member that writes patches gets a copy of the flake: the door publishes
main as a bundle, the worker fetches from it. Real git throughout; no network."""

import asyncio
import json
import stat
import subprocess
from datetime import datetime
from pathlib import Path

import pytest
from claude_agent_sdk import ResultMessage

from staff import worker
from staff.config import Config, Member
from staff.door import Door
from staff.ledger import Ledger
from staff.runner import Runner

from test_runner import TOM, Clock, Room, script_connect
from test_worker import JOB, rest, start

ID = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]


def git(where, *args) -> str:
    return subprocess.run(["git", "-C", str(where), *ID, *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def commit(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "--quiet", "-m", f"change {name}")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def world(tmp_path):
    """The repository on its server, a door that can reach it, and a member's work folder."""
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "--quiet", "--initial-branch=main")
    commit(origin, "flake.nix", "{ }\n")
    published = tmp_path / "source"
    published.mkdir()
    door = Door({"socket": "", "repo_url": str(origin), "checkout": str(tmp_path / "door" / "flake"),
                 "state_path": str(tmp_path / "door" / "state.json"), "ssh_key": "",
                 "source_bundle": str(published / "main.bundle"), "hosts": {}},
                now=lambda: datetime(2026, 11, 28, 12, 0))
    (tmp_path / "door").mkdir()
    work = tmp_path / "work"
    work.mkdir()
    return origin, door, published / "main.bundle", work / "flake"


async def ask(door, **req):
    return await door.handle(json.dumps(req).encode())


async def test_a_member_gets_main_and_its_patch_applies_at_the_door(world):
    origin, door, bundle, flake = world
    reply = await ask(door, op="source")
    assert reply == {"ok": True, "rev": git(origin, "rev-parse", "HEAD"), "bundle": str(bundle)}
    assert stat.S_IMODE(bundle.stat().st_mode) == 0o640  # the readers' group can read it

    assert worker.refresh_flake({"bundle": str(bundle), "rev": reply["rev"]}, "fleet", flake) == ""
    assert git(flake, "rev-parse", "HEAD") == reply["rev"] == git(flake, "rev-parse", "origin/main")
    assert (flake / "flake.nix").read_text() == "{ }\n"
    assert git(flake, "remote") == ""  # nothing to push to

    # What fleet.md tells Fleet to do, then the door's own check of the patch.
    git(flake, "switch", "--quiet", "-c", "item-7", "origin/main")
    (flake / "backup.nix").write_text("{ services.syncoid.enable = true; }\n")
    subprocess.run(["git", "-C", str(flake), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(flake), "commit", "--quiet", "-m", "back up monza"], check=True)  # its own identity
    assert git(flake, "log", "-1", "--format=%an <%ae>") == "fleet <fleet@home-staff.invalid>"
    patch = git(flake, "format-patch", "--stdout", "origin/main")
    prepared = await ask(door, op="prepare", item_id=7, patch=patch + "\n")
    assert prepared["ok"], prepared
    assert prepared["files"] == [{"path": "backup.nix", "added": 1, "removed": 0}]


async def test_main_moves_and_the_members_own_work_is_left_alone(world):
    origin, door, bundle, flake = world
    first = (await ask(door, op="source"))["rev"]
    worker.refresh_flake({"bundle": str(bundle)}, "fleet", flake)
    made = bundle.stat().st_mtime_ns

    assert (await ask(door, op="source"))["rev"] == first
    assert bundle.stat().st_mtime_ns == made  # main did not move, so nothing was written

    second = commit(origin, "hosts.nix", "{ }\n")
    assert (await ask(door, op="source"))["rev"] == second
    assert worker.refresh_flake({"bundle": str(bundle)}, "fleet", flake) == ""
    assert git(flake, "rev-parse", "HEAD") == second  # clean and on main: it follows

    # A branch with a commit, and an edit not yet committed: both survive the next refresh.
    git(flake, "switch", "--quiet", "-c", "item-9")
    mine = commit(flake, "mine.nix", "{ }\n")
    (flake / "draft.nix").write_text("unfinished\n")
    third = commit(origin, "more.nix", "{ }\n")
    await ask(door, op="source")
    assert worker.refresh_flake({"bundle": str(bundle)}, "fleet", flake) == ""
    assert git(flake, "rev-parse", "origin/main") == third
    assert git(flake, "rev-parse", "HEAD") == mine and (flake / "draft.nix").read_text() == "unfinished\n"
    git(flake, "add", "-A")
    git(flake, "commit", "--quiet", "-m", "draft")
    assert worker.refresh_flake({"bundle": str(bundle)}, "fleet", flake) == ""  # clean but ahead: not moved
    assert git(flake, "rev-parse", "HEAD~1") == mine


async def test_the_door_refuses_when_it_has_nowhere_to_publish(world):
    _, door, bundle, _ = world
    del door.cfg["source_bundle"]
    reply = await ask(door, op="source")
    assert not reply["ok"] and "source_bundle" in reply["error"] and not bundle.exists()


async def test_the_door_says_so_when_the_repository_cannot_be_reached(world, tmp_path):
    _, door, bundle, _ = world
    door.cfg["repo_url"] = str(tmp_path / "nowhere")
    reply = await ask(door, op="source")
    assert not reply["ok"] and "clone failed" in reply["error"] and not bundle.exists()


def test_a_copy_that_cannot_be_refreshed_is_a_sentence_not_a_crash(tmp_path):
    flake = tmp_path / "flake"
    said = worker.refresh_flake({"error": "git fetch failed: no route"}, "fleet", flake)
    assert "no route" in said and not flake.exists()
    said = worker.refresh_flake({"bundle": str(tmp_path / "missing.bundle")}, "fleet", flake)
    assert "could not be refreshed" in said
    assert "could not be refreshed" in worker.refresh_flake({}, "fleet", flake)


def done(sid="s"):
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                         num_turns=1, session_id=sid, total_cost_usd=0.01, result="done")


async def test_the_worker_refreshes_before_the_run_and_tells_the_member_of_a_failure(world, monkeypatch):
    _, door, bundle, flake = world
    await ask(door, op="source")
    monkeypatch.chdir(flake.parent)
    prompts = []

    async def query(*, prompt, options):
        prompts.append(prompt)
        yield done()

    reader, _, task = await start(query, job={**JOB, "source": {"bundle": str(bundle)}})
    await rest(reader)
    await task
    assert prompts == ["go"] and (flake / "flake.nix").exists()

    reader, _, task = await start(query, job={**JOB, "source": {"error": "the door is busy"}})
    await rest(reader)
    await task
    assert prompts[1].startswith("Note from the front desk:") and "the door is busy" in prompts[1]
    assert prompts[1].endswith("go")

    reader, _, task = await start(query, job=JOB)  # a member with no copy: nothing is touched or said
    await rest(reader)
    await task
    assert prompts[2] == "go"


@pytest.fixture
def desk(tmp_path):
    members_dir = Path(__file__).resolve().parent.parent / "members"
    (tmp_path / "memory" / "playbooks").mkdir(parents=True)
    cfg = Config(
        homeserver="https://hs", room_id="!r", tom=TOM, alerts_user="@alerts:x",
        db_path=str(tmp_path / "t.db"), memory_dir=str(tmp_path / "memory"), members_dir=str(members_dir),
        members={
            "chief": Member("chief", "@chief:x", "/dev/null", "claude-haiku-5-5"),
            "fleet": Member("fleet", "@fleet:x", "/dev/null", "claude-sonnet-5-5",
                            workdir=str(tmp_path), source_bundle="/published/main.bundle"),
        },
    )
    return cfg, Ledger(cfg.db_path, tom=TOM, clock=Clock())


RESULT = {"event": "result", "session_id": "s", "total_cost_usd": 0.01, "num_turns": 1,
          "is_error": False, "subtype": "success", "errors": [], "result": "done"}


async def run(cfg, ledger, door, member):
    seen = []
    runner = Runner(cfg, ledger, Room(), door=door, connect=script_connect(RESULT, seen=seen))
    iid = ledger.open("monza backups", "alert", "frontdesk", body="body")[0].id
    ledger.assign(iid, member, "frontdesk")
    await runner.run(member, iid, "go")
    return seen[0]["job"], iid


async def test_the_front_desk_asks_the_door_only_for_a_member_with_a_copy(desk):
    cfg, ledger = desk
    asked = []

    async def door(request):
        asked.append(request)
        return {"ok": True, "rev": "a" * 40, "bundle": "/somewhere/else"}

    job, _ = await run(cfg, ledger, door, "fleet")
    assert asked == [{"op": "source"}]
    assert job["source"] == {"bundle": "/published/main.bundle", "rev": "a" * 40}  # the path is the desk's own

    job, _ = await run(cfg, ledger, door, "chief")
    assert len(asked) == 1 and "source" not in job


@pytest.mark.parametrize("failure", ["refuses", "raises", "hangs"])
async def test_a_door_that_cannot_publish_does_not_stop_the_run(desk, failure, monkeypatch):
    cfg, ledger = desk
    monkeypatch.setattr("staff.runner.SOURCE_WAIT_S", 0.05)

    async def door(request):
        if failure == "raises":
            raise OSError("gone")
        if failure == "hangs":
            await asyncio.sleep(30)
        return {"ok": False, "error": "git fetch failed: no route"}

    job, iid = await run(cfg, ledger, door, "fleet")
    assert set(job["source"]) == {"error"}
    notes = [r["detail"] for r in ledger.history(iid) if r["what"] == "door"]
    assert len(notes) == 1 and notes[0].startswith("source: ")
