import json
import os
import random
import signal
import threading
import time
from collections import Counter

import pytest

from forum import store
from swarm import job
from swarm.harnesses import HARNESSES, Harness, Session, stop_all
from swarm.pickers import PICKERS, NoAgent, uniform, weighted
from swarm.queues import MemoryQueue
from swarm.room import Room
from swarm.scheduler import Scheduler

AGENTS = [("ann", "builder", "warm"), ("bob", "builder", "blunt"),
          ("cy", "critic", "warm"), ("dee", "critic", "blunt")]


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("FORUM_DB", str(tmp_path / "forum.db"))
    store.init_db()
    store.add_agents([{"agent_id": i, "display_name": i.title(), "seed_id": seed,
                       "modifiers": {"social_register": tone}, "personality_prompt": "Curious."}
                      for i, seed, tone in AGENTS])


def board(running=(), starts=()):
    return {**store.board(), "running": list(running), "starts": list(starts)}


def draws(n=4000, **room):
    state, rng = board(**room), random.Random(1)
    return Counter(weighted.pick(state, rng)[0] for _ in range(n))


# ------------------------------------------------------------------ queue and scheduler

def test_memory_queue_is_first_in_first_out():
    q = MemoryQueue()
    for n in (1, 2, 3):
        q.put(n)
    assert len(q) == 3 and [q.get(), q.get(), q.get(), q.get()] == [1, 2, 3, None]


def test_scheduler_runs_every_job_within_the_parallel_limit():
    running, peak, lock = 0, 0, threading.Lock()

    def work(number):
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.02)
        with lock:
            running -= 1
        return {"job": number, "ok": True}

    seen = []
    results = Scheduler(work, jobs=12, parallel=3, start_delay=0,
                        on_result=lambda r: seen.append(len(r))).run()
    assert sorted(r["job"] for r in results) == list(range(1, 13))
    assert peak == 3 and seen == list(range(1, 13))


def test_scheduler_spaces_the_starts():
    starts = []

    def work(number):
        starts.append(time.monotonic())
        return {"ok": True}

    Scheduler(work, jobs=4, parallel=4, start_delay=0.05).run()
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert len(starts) == 4 and min(gaps) >= 0.045


def test_scheduler_stops_after_failures_in_a_row_and_uses_the_queue_it_is_given():
    def work(number):
        if number == 2:
            raise RuntimeError("broken")
        return {"ok": number == 1}

    q = MemoryQueue()
    results = Scheduler(work, jobs=10, parallel=1, start_delay=0, queue=q, max_failures=3).run()
    assert [r["ok"] for r in results] == [True, False, False, False]
    assert "broken" in results[1]["error"] and len(q) == 6


# ------------------------------------------------------------------ pickers

def test_pickers_never_pick_a_running_agent():
    state = board(running=["ann", "bob", "cy"])
    for pick in PICKERS.values():
        assert {pick(state, random.Random(i))[0] for i in range(20)} == {"dee"}
    with pytest.raises(NoAgent):
        uniform.pick(board(running=["ann", "bob", "cy", "dee"]), random.Random())


def test_room_refuses_a_running_agent_and_leaving_frees_it():
    room = Room()
    agent, details = room.enter(lambda b: ("ann", {"why": "test"}))
    assert agent["tone"] == "warm" and details == {"why": "test"}
    seen = {}
    with pytest.raises(ValueError):
        room.enter(lambda b: (seen.update(b) or "ann", {}))
    assert seen["running"] == ["ann"] and seen["starts"] == ["ann"]
    with pytest.raises(ValueError):
        room.enter(lambda b: ("nobody", {}))
    room.leave("ann")
    room.enter(lambda b: ("ann", {}))
    assert room.running() == ["ann"]


def test_jobs_starting_together_never_share_an_agent():
    room, got = Room(), []
    pick = lambda b: PICKERS["weighted"](b, random.Random())
    workers = [threading.Thread(target=lambda: got.append(room.enter(pick)[0]["agent_id"]))
               for _ in range(4)]
    [w.start() for w in workers]
    [w.join() for w in workers]
    assert sorted(got) == ["ann", "bob", "cy", "dee"]


def test_weighted_is_even_on_an_empty_forum():
    counts = draws()
    assert set(counts) == {"ann", "bob", "cy", "dee"} and min(counts.values()) > 800


def test_weighted_brings_back_who_took_part_and_not_who_was_answered():
    t = store.create_thread("ann", "A claim", "claim", [{"finding": "A finding.", "sources": ["PMID:1"]}], ["GPX4"])["thread_id"]
    store.create_thread("bob", "Another", "claim", [{"finding": "A finding.", "sources": ["PMID:1"]}], ["GPX4"])
    store.discuss("cy", t, "a challenge")  # ann is answered, bob is not: it changes nothing
    scores = weighted.weights(board())
    assert scores["ann"]["activity"] == scores["bob"]["activity"] == 2
    assert scores["dee"]["activity"] == 1 and "conversation" not in scores["ann"]
    ann = scores["ann"]  # the weight is the product of the factors
    assert ann["weight"] == pytest.approx(
        ann["activity"] * ann["tone"] * ann["archetype"] * ann["rest"])


def test_weighted_keeps_tones_and_archetypes_mixed():
    t = store.create_thread("ann", "A claim", "claim", [{"finding": "A finding.", "sources": ["PMID:1"]}], ["GPX4"])["thread_id"]  # builder, warm
    scores = weighted.weights(board())
    # bob shares ann's archetype, cy her tone, dee neither
    assert scores["cy"]["tone"] < 1 < scores["dee"]["tone"] == scores["bob"]["tone"]
    assert scores["bob"]["archetype"] < 1 < scores["dee"]["archetype"] == scores["cy"]["archetype"]
    assert t


def test_weighted_counts_a_running_agent_as_the_posts_it_will_write():
    scores = weighted.weights(board(running=["ann"]))  # nothing posted yet: ann is builder, warm
    assert scores["cy"]["tone"] < 1 < scores["dee"]["tone"]
    assert scores["bob"]["archetype"] < 1 < scores["dee"]["archetype"]


def test_weighted_evens_out_tones_and_archetypes_over_many_sessions():
    """A forum that starts lopsided (one voice wrote everything) ends close to even."""
    state, rng = board(), random.Random(3)
    state["posts"] = [{"id": i, "thread_id": 1, "author": "ann"} for i in range(40)]
    state["threads"] = [{"id": 1, "author": "ann", "status": "OPEN"}]
    by_id = {a["agent_id"]: a for a in state["agents"]}
    for _ in range(300):
        chosen, _ = weighted.pick(state, rng)
        state["starts"].append(chosen)
        state["posts"] += [{"id": len(state["posts"]) + i, "thread_id": 1, "author": chosen}
                           for i in range(2)]
    for key in ("tone", "seed_id"):
        share = Counter(by_id[p["author"]][key] for p in state["posts"])
        assert max(share.values()) / min(share.values()) < 1.15


def test_weighted_rests_an_agent_that_has_just_run():
    assert weighted.weights(board(starts=["ann"]))["ann"]["rest"] == 0
    assert "ann" not in draws(500, starts=["ann"])
    later = ["ann", "bob", "cy", "dee", "bob", "cy", "dee"]
    assert weighted.weights(board(starts=later))["ann"]["rest"] > 0.7


# ------------------------------------------------------------------ job

class FakeHarness(Harness):
    name = "fake"

    def command(self, s):
        code = ("import json; print(json.dumps({'type': 'result', 'is_error': False, "
                "'num_turns': 1, 'total_cost_usd': 0.0}))")
        return ["python3", "-c", code], s.run_dir

    def outcome(self, events, s):
        result = next(e for e in events if e.get("type") == "result")
        return {"ok": True, "turns": result["num_turns"], "cost_usd": 0.0,
                "tool_calls": {"forum__search_forum": 1}, "error": None}


def test_a_job_picks_prompts_runs_and_frees_its_agent(tmp_path, monkeypatch):
    monkeypatch.setitem(HARNESSES, "fake", FakeHarness())
    template = tmp_path / "template.md"
    template.write_text("You are {{agent_name}}. {{personality}}\n{{campaign_question}}\n",
                        encoding="utf-8")
    t = store.create_thread("ann", "A claim", "claim", [{"finding": "A finding.", "sources": ["PMID:1"]}], ["GPX4"])["thread_id"]
    store.discuss("bob", t, "a challenge")
    cfg = {"picker": "weighted", "harness": "fake", "model": "m", "effort": "", "slogan": "",
           "question": "Find something new.", "template": template, "vault_description": template,
           "forum_url": "http://x/mcp",
           "mcp_servers": {"pubmed": {"url": "http://p/mcp"}}, "session_timeout": 1}
    room = Room()
    summary = job.run_job(cfg, tmp_path, room, 1, "ann")
    assert summary["ok"] and summary["agent_id"] == "ann" and summary["pick"]["picker"] == "asked for"
    prompt = (tmp_path / "001-ann.prompt.md").read_text()
    assert "You are Ann. Curious." in prompt and "Find something new." in prompt
    assert "The Board" not in prompt  # this template has no place for it
    picked = job.run_job(cfg, tmp_path, room, 2)
    assert picked["ok"] and picked["pick"]["picker"] == "weighted"
    assert room.running() == []


def test_mcp_servers_take_a_url_or_a_url_with_headers_from_the_environment():
    from swarm.cli import mcp_servers
    declared = {"pubmed": "http://p/mcp",
                "archive": {"url": "http://a/mcp", "headers": {"Authorization": "Bearer ${KEY}"}}}
    assert mcp_servers(declared, {"KEY": "s3cret"}) == {
        "pubmed": {"url": "http://p/mcp"},
        "archive": {"url": "http://a/mcp", "headers": {"Authorization": "Bearer s3cret"}}}
    for bad in (declared,                                # KEY is not set
                {"forum": "http://x/mcp"},               # the forum's own name
                {"x": {"headers": {}}},                  # no url
                {"x": {"url": "http://x", "key": "k"}}): # an unknown setting
        with pytest.raises(SystemExit):
            mcp_servers(bad, {})


class SlowHarness(FakeHarness):
    name = "slow"

    def command(self, s):
        return ["sleep", "30"], s.run_dir

    def outcome(self, events, s):
        return {"ok": True, "turns": 0, "cost_usd": 0.0, "tool_calls": {}, "error": None}


def slow_session(tmp_path, stem, timeout=None):
    return Session(stem=stem, prompt="", model="m", effort="", mcp_servers={},
                   run_dir=tmp_path, timeout=timeout)


def test_a_session_that_lasts_too_long_is_stopped(tmp_path):
    began = time.monotonic()
    result = SlowHarness().run(slow_session(tmp_path, "slow", timeout=0.2))
    assert not result["ok"] and "still running" in result["error"]
    assert time.monotonic() - began < 5


def test_a_failing_job_still_frees_its_agent(tmp_path, monkeypatch):
    monkeypatch.setitem(HARNESSES, "fake", FakeHarness())
    room = Room()
    with pytest.raises(KeyError):  # no template in this campaign: the job breaks after the pick
        job.run_job({"picker": "uniform", "harness": "fake"}, tmp_path, room, 1)
    assert room.running() == []


def test_a_second_interrupt_stops_the_running_sessions(tmp_path):
    """The scheduler lets running jobs end on the first interrupt; on the second it calls
    on_abort, and stop_all kills the sessions."""
    harness, results = SlowHarness(), []

    def work(number):
        return harness.run(slow_session(tmp_path, f"job{number}"))

    def interrupt_twice():
        for _ in range(2):  # a real signal, as Ctrl-C sends: it wakes the waiting main thread
            time.sleep(0.3)
            os.kill(os.getpid(), signal.SIGINT)

    threading.Thread(target=interrupt_twice).start()
    began = time.monotonic()
    results = Scheduler(work, jobs=5, parallel=2, start_delay=0, on_abort=stop_all).run()
    assert time.monotonic() - began < 10
    assert len(results) == 2 and all("interrupted" in r["error"] for r in results)


# ------------------------------------------------------------------ harnesses

SERVERS = {"forum": {"url": "http://127.0.0.1:8000/mcp", "headers": {"X-Agent-Id": "ann"}},
           "pubmed": {"url": "https://example.org/mcp"}}


def session(tmp_path, effort=""):
    return Session(stem="001-ann", prompt="Go.", model="m", effort=effort,
                   mcp_servers=SERVERS, run_dir=tmp_path)


def test_antigravity_gives_the_session_its_servers_and_counts_its_calls(tmp_path):
    harness, s = HARNESSES["antigravity"], session(tmp_path, effort="high")
    cmd, work = harness.command(s)
    config = json.loads((work / ".agents" / "mcp_config.json").read_text())
    assert config["mcpServers"]["forum"] == {"serverUrl": SERVERS["forum"]["url"],
                                             "headers": {"X-Agent-Id": "ann"}}
    assert cmd[-2:] == ["--effort", "high"]

    def step(kind, state="DONE", **more):
        return {"event": "step_update", "step_update": {"state": state, "step_type": kind, **more}}
    mcp = {"tool_name": "call_mcp_tool",
           "tool_info": {"parameters": {"ServerName": "forum", "ToolName": "reply"}}}
    events = [step("agent_response"), step("tool", state="ACTIVE", **mcp), step("tool", **mcp),
              step("tool", tool_name="run_command"), step("agent_response"),
              {"event": "result", "result": {"status": "SUCCESS"}}]
    assert harness.outcome(iter(events), s) == {
        "ok": True, "turns": 2, "cost_usd": None, "error": None,
        "tool_calls": {"forum__reply": 1, "run_command": 1}}
    failed = harness.outcome(iter([{"event": "result",
                                    "result": {"status": "ERROR", "error": "no such model"}}]), s)
    assert (failed["ok"], failed["error"]) == (False, "no such model")


def test_vibe_gives_the_session_its_servers_and_reads_its_export(tmp_path):
    import tomllib
    harness, s = HARNESSES["vibe"], session(tmp_path)
    cmd, work = harness.command(s)
    forum, pubmed = tomllib.loads((work / ".vibe" / "config.toml").read_text())["mcp_servers"]
    assert (forum["name"], forum["url"]) == ("forum", SERVERS["forum"]["url"])
    assert forum["auth"] == {"type": "static", "headers": {"X-Agent-Id": "ann"}}
    assert pubmed["auth"]["headers"] == {} and "--thinking" not in cmd

    def effect(ident, tool):
        return {"type": "effect", "id": ident, "detail": {"toolName": tool}}
    events = [effect("a", "mcp_forum.reply"), effect("a", "mcp_forum.reply"),
              effect("b", "file_system.bash"), {"type": "message"}]
    assert harness.outcome(iter(events), s)["ok"] is False  # no export: it did not end well
    export = work / "export"
    export.mkdir()
    (export / "export.json").write_text(json.dumps(
        {"outcome": "finished", "steps": 4, "cost_usd": 0.02, "error": None}))
    assert harness.outcome(iter(events), s) == {
        "ok": True, "turns": 4, "cost_usd": 0.02, "error": None,
        "tool_calls": {"forum__reply": 1, "file_system.bash": 1}}
    (export / "export.json").write_text(json.dumps(
        {"outcome": "usage_error", "error": {"message": "Unknown model: m"}}))
    assert harness.outcome(iter([]), s)["error"] == "Unknown model: m"


# ------------------------------------------------------------------ prompt and roster

def test_the_prompt_lists_the_board_unless_the_campaign_turns_it_off(tmp_path):
    from swarm.prompt import render
    template = tmp_path / "template.md"
    template.write_text("You are {{agent_name}}.\n\n{{board}}\n", encoding="utf-8")
    cfg = {"question": "q", "slogan": "", "template": template, "vault_description": template}
    ann = next(a for a in store.list_agents() if a["agent_id"] == "ann")
    assert "The forum is empty" in render(cfg, ann)
    evidence = [{"finding": "A finding.", "sources": ["PMID:1"]}]
    t = store.create_thread("ann", "A claim", "claim", evidence, ["GPX4", "NCOA4"])["thread_id"]
    u = store.create_thread("bob", "Another", "claim", evidence, ["HBx"])["thread_id"]
    store.discuss("bob", t, "a challenge")
    store.reject("cy", u, "no claim here")
    out = render(cfg, ann)
    # the tags, the crowded ground first, each with the threads still standing under it
    assert "GPX4 1 (1 standing) · HBx 1 · NCOA4 1 (1 standing)" in out
    # and the agent's own threads, with what became of them
    assert f"Your own threads:\n#{t} · standing · 1 reply · answered since your last post" in out
    assert f"#{u}" not in out  # bob's thread is not ann's
    assert render({**cfg, "board_index": False}, ann) == "You are Ann.\n"


def test_the_board_counts_a_tag_over_its_threads_and_only_the_standing_ones(tmp_path):
    from swarm.prompt import render
    template = tmp_path / "template.md"
    template.write_text("{{board}}\n", encoding="utf-8")
    cfg = {"question": "q", "slogan": "", "template": template, "vault_description": template}
    evidence = [{"finding": "A finding.", "sources": ["PMID:1"]}]
    dee = next(a for a in store.list_agents() if a["agent_id"] == "dee")
    for author, tags in (("ann", ["GPX4", "NCOA4"]), ("bob", ["GPX4"]), ("cy", ["GPX4"])):
        store.create_thread(author, "A claim", "claim", evidence, tags)
    store.reject("dee", 2, "no claim here")
    store.reject("ann", 2, "nothing new")  # thread 2 is dead, thread 3 still stands
    out = render(cfg, dee)
    assert "GPX4 3 (2 standing) · NCOA4 1 (1 standing)" in out
    assert "Your own threads" not in out  # dee has opened none


def test_a_campaign_gets_its_roster_and_a_forum_keeps_the_one_it_has(tmp_path, monkeypatch):
    from swarm import cli
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    (campaign / "campaign.toml").write_text('question = "q"\nroster = "reviewers"\n')
    cfg = cli.load_campaign(campaign)  # a new forum: it gets the campaign's roster
    agents = cli.roster(cfg)
    postures = Counter(a["modifiers"]["discussion_posture"] for a in agents)
    assert len(agents) == 162 and postures["critique_first"] / len(agents) > 0.5
    assert len(cli.roster(cfg)) == 162  # the second time, nothing to register
    (campaign / "campaign.toml").write_text('question = "q"\n')  # classic, on the same forum
    with pytest.raises(SystemExit):
        cli.roster(cli.load_campaign(campaign))
    (campaign / "campaign.toml").write_text('question = "q"\nroster = "nobody"\n')
    with pytest.raises(SystemExit):
        cli.roster(cli.load_campaign(campaign))
