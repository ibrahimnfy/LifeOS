"""Fourteenth round: the working coach and its undo (#211), auto mode (#212), task labels (#213).

The stand-in claude answers; nothing real runs. Synthetic content only.
"""

import dataclasses
import json
import subprocess
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from lifeos_bridge import (
    capable,
    coach_chat,
    command_bar,
    memory,
    reminders,
    runcontrol,
    sdk_runner,
)
from lifeos_bridge.app import create_app
from lifeos_bridge.claude import ClaudeError

NOW = datetime(2027, 1, 15, 10, 0)


def git(folder, *args):
    command = ["git", "-C", str(folder), "-c", "user.name=run", "-c", "user.email=r@localhost"]
    return subprocess.run([*command, *args], capture_output=True, text=True, check=True).stdout  # noqa: S603


@pytest.fixture
def sdk_settings(settings, monkeypatch):
    monkeypatch.setattr(sdk_runner, "GRACE", 0.3)
    monkeypatch.setattr(runcontrol, "GRACE", 0.3)
    return dataclasses.replace(settings, runner="sdk")


@pytest.fixture
def marker(isolated_config):
    """A passed guardrail check of the SDK runner."""

    def write():
        data = {"runner": "sdk", "claude_version": "fake-claude 1.0", "all_passed": True,
                "sdk_version": capable.sdk_version(), "scope": "all_allowed_folders"}  # fmt: skip
        capable.marker_path().write_text(json.dumps(capable.sign_marker(data)))

    return write


@pytest.fixture
def brain(ask_dir):
    git(ask_dir, "init", "-q")
    (ask_dir / "CLAUDE.md").write_text("# How to use this memory\n")
    (ask_dir / "profile.md").write_text("# Profile\n\n## Facts\n- [owner 2027-01-01] Old fact.\n")
    git(ask_dir, "add", "-A")
    git(ask_dir, "commit", "-q", "-m", "init")
    return ask_dir


def launches(ask_dir):
    path = ask_dir / ".fake-claude-calls.jsonl"
    found = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return [e for e in found if e.get("sdk")]


def option(args, name):
    return args[args.index(name) + 1] if name in args else None


def say(client, auth, text):
    return client.post("/coach/chat/messages", headers=auth, json={"prompt": text})


def last_event(response):
    return json.loads(response.text.strip().splitlines()[-1][6:])


# ---------------------------------------------------------------- the working coach (#211)


def test_the_coach_runs_as_a_run_that_may_change_the_memory(sdk_settings, auth, brain, marker):
    marker()
    with TestClient(create_app(sdk_settings)) as client:
        assert client.get("/coach/chat", headers=auth).json()["can_change"] is True
        assert say(client, auth, "plan my week").status_code == 200
    args = launches(brain)[-1]["args"]
    assert "Edit" in option(args, "--tools") and "Bash" in option(args, "--tools")
    context = option(args, "--append-system-prompt") or " ".join(args)
    assert "Never put personal data into a web search" in context


def test_without_a_guardrail_check_the_coach_stays_read_only(sdk_settings, auth, brain):
    with TestClient(create_app(sdk_settings)) as client:
        assert client.get("/coach/chat", headers=auth).json()["can_change"] is False
        assert say(client, auth, "plan my week").status_code == 200
    assert "Edit" not in (option(launches(brain)[-1]["args"], "--tools") or "")


def test_a_turns_changes_are_one_undo_and_leave_the_bridges_own_commits(settings, brain):
    (brain / "tasks.md").write_text("# Tasks\n\n## Open\n")
    git(brain, "add", "-A")
    git(brain, "commit", "-q", "-m", "tasks")
    (brain / "scratch.txt").write_text("the owner's own, uncommitted before the turn\n")
    before = coach_chat.open_turn(settings)
    # The run commits one change itself, the phone adds a task meanwhile, and the run
    # leaves a second change uncommitted.
    (brain / "notes.md").write_text("# Notes\n- researched\n")
    git(brain, "add", "notes.md")
    git(brain, "commit", "-q", "-m", "Add research note")
    memory.add_task(brain, {"title": "From the phone"}, NOW)
    (brain / "profile.md").write_text((brain / "profile.md").read_text() + "- later\n")
    changes = coach_chat.close_turn(settings, before, NOW)
    assert changes["commits"] == 2 and changes["files"] == 3
    assert coach_chat.view(settings)["last_changes"]["undo"] == changes["undo"]
    assert "scratch.txt" in git(brain, "status", "--porcelain")  # never swept into the turn

    assert coach_chat.undo_turn(settings, changes["undo"]) == {"undone": True, "repeat": False}
    assert not (brain / "notes.md").exists()
    assert "- later" not in (brain / "profile.md").read_text()
    assert "From the phone" in (brain / "tasks.md").read_text()
    assert coach_chat.undo_turn(settings, changes["undo"])["repeat"] is True
    assert coach_chat.view(settings)["last_changes"] is None
    with pytest.raises(ClaudeError) as error:
        coach_chat.undo_turn(settings, "unknown")
    assert error.value.code == "undo_expired"


def test_a_turn_without_changes_has_no_undo(settings, brain):
    before = coach_chat.open_turn(settings)
    assert coach_chat.close_turn(settings, before, NOW) is None


def test_the_undo_on_show_is_the_newest_turns(settings, brain):
    before = coach_chat.open_turn(settings)
    (brain / "notes.md").write_text("# Notes\n")
    changes = coach_chat.close_turn(settings, before, NOW)
    assert coach_chat.view(settings)["last_changes"] == changes
    # The next turn only talks: its answer shows no Undo; the earlier token still works.
    assert coach_chat.close_turn(settings, coach_chat.open_turn(settings), NOW) is None
    assert coach_chat.view(settings)["last_changes"] is None
    assert coach_chat.undo_turn(settings, changes["undo"])["undone"] is True
    assert not (brain / "notes.md").exists()


def test_an_undo_that_meets_later_changes_changes_nothing(settings, brain):
    before = coach_chat.open_turn(settings)
    (brain / "profile.md").write_text("# Profile\n\n## Facts\n- [owner 2027-01-01] New fact.\n")
    changes = coach_chat.close_turn(settings, before, NOW)
    (brain / "profile.md").write_text("# Profile\n\n## Facts\n- [owner 2027-01-02] Other.\n")
    git(brain, "commit", "-qam", "later")
    with pytest.raises(ClaudeError) as error:
        coach_chat.undo_turn(settings, changes["undo"])
    assert error.value.code == "cannot_undo"
    assert "Other." in (brain / "profile.md").read_text()
    assert git(brain, "status", "--porcelain") == ""


def test_the_coach_sets_reminders_through_its_list(settings, brain, isolated_config):
    (brain / "inbox.md").write_text("# Inbox\n")
    git(brain, "add", "-A")
    git(brain, "commit", "-q", "-m", "inbox")
    before = coach_chat.open_turn(settings)
    (brain / "coach").mkdir(exist_ok=True)
    (brain / coach_chat.REMINDERS_FILE).write_text(
        "- 2027-01-16 09:30 | Call the office\n- 2027-01-10 09:30 | Too late\n- nonsense\n"
    )
    changes = coach_chat.close_turn(settings, before, NOW.astimezone())
    assert changes["reminders"] == 1 and changes["reminders_refused"] == 2
    assert changes["commits"] == 0
    found = reminders.listing(state="scheduled")
    assert [r["note_id"] is not None for r in found] == [True]
    assert (brain / coach_chat.REMINDERS_FILE).read_text() == coach_chat.REMINDERS_HEADER
    assert git(brain, "status", "--porcelain") == ""
    # A second turn: the list is there, the new line is set and the list is empty again.
    before = coach_chat.open_turn(settings)
    with (brain / coach_chat.REMINDERS_FILE).open("a") as handle:
        handle.write("- 2027-01-17 18:00 | Send the form\n")
    again = coach_chat.close_turn(settings, before, NOW.astimezone())
    assert again["reminders"] == 1 and again["commits"] == 0
    assert git(brain, "status", "--porcelain") == ""
    assert len(reminders.listing(state="scheduled")) == 2

    assert coach_chat.undo_turn(settings, again["undo"])["undone"] is True
    assert len(reminders.listing(state="scheduled")) == 1


def test_the_coach_undo_and_auto_switch_through_the_api(sdk_settings, auth, brain):
    with TestClient(create_app(sdk_settings)) as client:
        assert client.get("/coach/chat", headers=auth).json()["auto"] is False
        put = client.put("/coach/chat/settings", headers=auth, json={"auto": True})
        assert put.json() == {"auto": True}
        assert client.get("/coach/chat", headers=auth).json()["auto"] is True
        bad = client.put("/coach/chat/settings", headers=auth, json={"auto": "yes"})
        assert bad.status_code == 400
        gone = client.post("/coach/chat/undo", headers=auth, json={"undo": "nothing"})
        assert gone.status_code == 404 and gone.json()["error"] == "undo_expired"


def test_the_interpreter_takes_up_to_twenty_actions():
    plan = {"actions": [{"name": "add_task", "params": {"title": f"t{i}"}} for i in range(20)]}
    assert len(command_bar.read_plan(plan)[0]) == 20
    assert "at most 20" in command_bar.INSTRUCTIONS


# ---------------------------------------------------------------- auto mode (#212)


def new_chat(client, auth):
    return client.post("/ask", headers=auth, json={"prompt": "hello"}).json()["session_id"]


def capable_tool(client, auth, session_id, command):
    prompt = "FAKE_TOOL Bash " + json.dumps({"command": command})
    body = {"prompt": prompt, "mode": "capable", "stream": True, "interactive": True}
    return last_event(client.post(f"/sessions/{session_id}/messages", headers=auth, json=body))


def test_auto_mode_approves_a_card_by_itself(sdk_settings, auth, ask_dir, marker):
    marker()
    with TestClient(create_app(sdk_settings)) as client:
        session_id = new_chat(client, auth)
        patched = client.patch(f"/sessions/{session_id}", headers=auth, json={"auto": True})
        assert patched.status_code == 200 and patched.json()["auto"] is True
        done = capable_tool(client, auth, session_id, "rm old.txt")
        assert not client.app.state.sdk_pool.asking.items
    assert json.loads(done["answer"]) == {
        "behavior": "allow",
        "updatedInput": {"command": "rm old.txt"},
    }
    assert done["auto_approved"] == [{"category": "deletion", "command": "rm old.txt"}]


def test_a_first_message_can_bring_auto_mode_with_it(sdk_settings, auth, ask_dir, marker):
    marker()
    prompt = "FAKE_TOOL Bash " + json.dumps({"command": "rm old.txt"})
    body = {"prompt": prompt, "mode": "capable", "stream": True, "interactive": True, "auto": True}
    with TestClient(create_app(sdk_settings)) as client:
        done = last_event(client.post("/ask", headers=auth, json=body))
        assert json.loads(done["answer"])["behavior"] == "allow"
        listed = client.get("/sessions", headers=auth).json()["sessions"]
    assert [s["auto"] for s in listed if s["id"] == done["session_id"]] == [True]


def test_auto_mode_keeps_the_card_for_a_force_in_the_memory_folder(
    sdk_settings, auth, ask_dir, marker
):
    marker()
    quick = dataclasses.replace(sdk_settings, interaction_timeout=1)
    with TestClient(create_app(quick)) as client:
        session_id = new_chat(client, auth)
        client.patch(f"/sessions/{session_id}", headers=auth, json={"auto": True})
        done = capable_tool(client, auth, session_id, "git reset --hard HEAD~1")
    assert json.loads(done["answer"])["message"] == sdk_runner.APPROVAL_TIMEOUT
    assert "auto_approved" not in done


def test_auto_mode_never_approves_what_is_never_allowed(sdk_settings, auth, ask_dir, marker):
    marker()
    with TestClient(create_app(sdk_settings)) as client:
        session_id = new_chat(client, auth)
        client.patch(f"/sessions/{session_id}", headers=auth, json={"auto": True})
        done = capable_tool(client, auth, session_id, "sudo apt install x")
        assert json.loads(done["answer"])["behavior"] == "deny"
        pushed = capable_tool(client, auth, session_id, f"git -C {ask_dir} push")
        assert json.loads(pushed["answer"])["message"] == sdk_runner.MEMORY_PUSH_NOTE
    assert "auto_approved" not in done and "auto_approved" not in pushed


# ---------------------------------------------------------------- task labels (#213)


def test_label_ids():
    assert memory.label_id("Güneş Enerjisi") == "gunes-enerjisi"
    assert memory.label_id("  İş / Çağrı ") == "is-cagri"  # noqa: RUF001
    with pytest.raises(ClaudeError):
        memory.label_id("—")


def test_a_task_gets_a_label_by_its_name(client, auth, brain):
    (brain / "tasks.md").write_text("# Tasks\n\n## Open\n")
    body = {"title": "Write the letter", "due": "2027-02-01", "label": "Güneş Enerjisi"}
    saved = client.post("/tasks", headers=auth, json=body).json()
    assert saved["project"] == "gunes-enerjisi"
    assert "- gunes-enerjisi | Güneş Enerjisi" in (brain / "labels.md").read_text()
    listed = client.get("/tasks", headers=auth).json()
    assert listed["labels"] == [{"id": "gunes-enerjisi", "name": "Güneş Enerjisi"}]

    url = f"/tasks/{saved['id']}"
    moved = client.patch(url, headers=auth, json={"label": "reading list"}).json()
    assert moved["project"] == "reading-list" and moved["due"] == "2027-02-01"
    names = client.get("/tasks", headers=auth).json()["labels"]
    assert names == [{"id": "reading-list", "name": "reading list"}]
    plain = client.patch(url, headers=auth, json={"label": "Errands"}).json()
    assert plain["project"] == "errands"
    assert "errands" not in (brain / "labels.md").read_text()  # the id says it already
    cleared = client.patch(url, headers=auth, json={"label": None}).json()
    assert cleared["project"] is None
    both = {"title": "x", "label": "a", "project": "b"}
    assert client.post("/tasks", headers=auth, json=both).status_code == 400
    marks = {"title": "x", "label": "(a)"}
    assert client.post("/tasks", headers=auth, json=marks).status_code == 400
    assert git(brain, "status", "--porcelain") == ""
