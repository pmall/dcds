import random
import threading
import time
from collections import Counter

import pytest

from forum import store
from swarm import job
from swarm.harnesses import HARNESSES, Harness
from swarm.pickers import PICKERS, NoAgent, uniform, weighted
from swarm.queues import MemoryQueue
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


def board():
    with store.connect() as conn:
        return store.board(conn)


def draws(n=4000):
    state, rng = board(), random.Random(1)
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
    for name in ("ann", "bob", "cy"):
        store.start_session(lambda b, name=name: (name, {}))
    for pick in PICKERS.values():
        assert {pick(board(), random.Random(i))[0] for i in range(20)} == {"dee"}
    store.start_session(lambda b: ("dee", {}))
    with pytest.raises(NoAgent):
        uniform.pick(board(), random.Random())


def test_start_session_refuses_a_running_agent_and_end_frees_it():
    first = store.start_session(lambda b: ("ann", {"why": "test"}))
    assert first["agent"]["tone"] == "warm" and first["details"] == {"why": "test"}
    with pytest.raises(store.ForumError):
        store.start_session(lambda b: ("ann", {}))
    with pytest.raises(store.ForumError):
        store.start_session(lambda b: ("nobody", {}))
    store.end_session(first["session_id"])
    store.start_session(lambda b: ("ann", {}))
    assert store.end_open_sessions() == 1 and store.end_open_sessions() == 0


def test_weighted_is_even_on_an_empty_forum():
    counts = draws()
    assert set(counts) == {"ann", "bob", "cy", "dee"} and min(counts.values()) > 800


def test_weighted_brings_back_the_agent_that_was_answered():
    t = store.create_thread("ann", "A claim", "body", ["PMID:1"])["thread_id"]
    u = store.create_thread("bob", "Another", "body", ["PMID:1"])["thread_id"]
    store.reply("cy", t, "a challenge", ["PMID:2"])  # ann is answered, bob is not
    scores = weighted.weights(board())
    assert scores["ann"]["conversation"] == 2 and scores["bob"]["conversation"] == 1
    assert scores["ann"]["activity"] == 2 and scores["dee"]["activity"] == 1
    assert draws()["ann"] > draws()["bob"]
    for _ in range(weighted.MAX_TURNS - 1):  # ann has had her turns in that thread
        store.reply("ann", t, "a defence", ["PMID:3"])
        store.reply("cy", t, "again", ["PMID:2"])
    assert weighted.weights(board())["ann"]["conversation"] == 1
    assert u


def test_weighted_keeps_tones_and_archetypes_mixed():
    t = store.create_thread("ann", "A claim", "body", ["PMID:1"])["thread_id"]  # builder, warm
    store.start_session(lambda b: ("ann", {}))
    scores = weighted.weights(board())
    # bob shares ann's archetype, cy her tone, dee neither
    assert scores["dee"]["variety"] > scores["bob"]["variety"] == scores["cy"]["variety"]
    assert t


def test_weighted_rests_an_agent_that_has_just_run():
    store.end_session(store.start_session(lambda b: ("ann", {}))["session_id"])
    assert weighted.weights(board())["ann"]["rest"] == 0
    assert "ann" not in draws(500)
    for name in ("bob", "cy", "dee", "bob", "cy", "dee"):
        store.end_session(store.start_session(lambda b, name=name: (name, {}))["session_id"])
    assert weighted.weights(board())["ann"]["rest"] > 0.7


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
                "tool_calls": {"forum__front_page": 1}, "error": None}


def test_a_job_picks_prompts_runs_and_frees_its_agent(tmp_path, monkeypatch):
    monkeypatch.setitem(HARNESSES, "fake", FakeHarness())
    template = tmp_path / "template.md"
    template.write_text("You are {{agent_name}}. {{personality}}\n{{campaign_question}}\n"
                        "{{front_page}}\n", encoding="utf-8")
    t = store.create_thread("ann", "A claim", "body", ["PMID:1"])["thread_id"]
    store.reply("bob", t, "a challenge", ["PMID:2"])
    cfg = {"picker": "weighted", "harness": "fake", "model": "m", "effort": "", "slogan": "",
           "question": "Find something new.", "template": template, "vault_description": template,
           "seeds": tmp_path / "none.tsv", "library": "", "forum_url": "http://x/mcp",
           "mcp_servers": {"pubmed": "http://p/mcp"}}
    summary = job.run_job(cfg, tmp_path, 1, "ann")
    assert summary["ok"] and summary["agent_id"] == "ann" and summary["pick"]["picker"] == "asked for"
    prompt = (tmp_path / "001-ann.prompt.md").read_text()
    assert "You are Ann. Curious." in prompt and "Replies to you" in prompt and "from Bob" in prompt
    picked = job.run_job(cfg, tmp_path, 2)
    assert picked["ok"] and picked["pick"]["picker"] == "weighted"
    assert all(s["ended_at"] for s in board()["sessions"]) and len(board()["sessions"]) == 2
