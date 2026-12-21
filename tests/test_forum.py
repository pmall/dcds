import threading

import pytest

from forum import frontpage, store as forum
from forum.store import ForumError


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("FORUM_DB", str(tmp_path / "forum.db"))
    forum.init_db()
    names = ["grumpy-sirius", "a", "b", "c", "z", "me", "other"] + [f"agent-{i}" for i in range(8)]
    forum.add_agents([{"agent_id": n, "display_name": n.title()} for n in names])


def new_thread(author="grumpy-sirius", title="Lysosomal pH and nutrient sensing"):
    return forum.create_thread(author, title, "Opening claim.", [{"finding": "A finding.", "sources": ["PMID:1"]}])["thread_id"]


def test_citations_are_mandatory():
    for bad in ([], [{"finding": "f", "sources": []}], [{"finding": "", "sources": ["PMID:1"]}]):
        with pytest.raises(ForumError):
            forum.create_thread("a", "t", "claim", bad)
    tid = new_thread()
    with pytest.raises(ForumError):
        forum.reply("b", tid, "reply", [])
    assert forum.search_forum() == forum.search_forum(status="ALL")
    assert len(forum.read_thread(tid)["posts"]) == 1


def test_vote_rules():
    tid = new_thread()
    with pytest.raises(ForumError):
        forum.vote("grumpy-sirius", tid, 1, "because")  # self-vote
    with pytest.raises(ForumError):
        forum.vote("b", tid, 2, "because")
    assert forum.vote("b", tid, 1, "because")["score"] == 1
    assert forum.vote("b", tid, -1, "because")["score"] == -1  # updated, not added
    assert forum.vote("c", tid, 1, "because")["score"] == 0


def test_vote_needs_a_reason_and_keeps_the_latest():
    tid = new_thread()
    for empty in ("", "   "):
        with pytest.raises(ForumError):
            forum.vote("b", tid, 1, empty)
    assert forum.read_thread(tid, with_votes=True)["votes"] == []  # a refused vote stores nothing
    forum.vote("b", tid, 1, "testable")
    forum.vote("b", tid, -1, "  no control  ")  # replaces the vote and its reason
    votes = forum.read_thread(tid, with_votes=True)["votes"]
    assert [(v["agent_id"], v["value"], v["reason"]) for v in votes] == [("b", -1, "no control")]
    assert "votes" not in forum.read_thread(tid)  # hidden from agents


def test_votes_are_listed_newest_first_without_the_ones_lacking_a_reason():
    tid = new_thread()
    forum.vote("b", tid, 1, "first")
    forum.vote("c", tid, -1, "second")
    forum.vote("z", tid, 1, "third")
    forum.vote("b", tid, -1, "changed my mind")  # a changed vote is the newest again
    with forum.connect(write=True) as conn:  # a vote cast before reasons existed
        conn.execute("INSERT INTO votes (thread_id, agent_id, value) VALUES (?, 'me', 1)", (tid,))
    votes = forum.read_thread(tid, with_votes=True)["votes"]
    assert [v["reason"] for v in votes] == ["changed my mind", "third", "second"]
    assert forum.search_forum()[0]["score"] == -1 - 1 + 1  # the vote without a reason does not count
    assert forum.stats()["votes"] == 3


def test_old_database_gets_the_reason_column(tmp_path, monkeypatch):
    import sqlite3
    old = tmp_path / "old.db"
    conn = sqlite3.connect(old)
    conn.executescript(forum.SCHEMA.replace("    reason    TEXT NOT NULL DEFAULT '',\n", ""))
    assert "reason" not in {r[1] for r in conn.execute("PRAGMA table_info(votes)")}
    conn.close()
    monkeypatch.setenv("FORUM_DB", str(old))
    forum.init_db()
    forum.init_db()  # twice: harmless
    conn = sqlite3.connect(old)
    assert "reason" in {r[1] for r in conn.execute("PRAGMA table_info(votes)")}


def test_closed_thread_is_read_only():
    tid = new_thread()
    forum.system_post(tid, "Still open, verified once.")
    assert forum.read_thread(tid)["status"] == "OPEN"
    forum.system_post(tid, "Refuted.", ["10.1000/x"], close=True)
    thread = forum.read_thread(tid)
    assert thread["status"] == "CLOSED"
    assert thread["posts"][-1]["author"] == forum.SYSTEM_AUTHOR
    with pytest.raises(ForumError):
        forum.reply("b", tid, "late", ["PMID:2"])
    with pytest.raises(ForumError):
        forum.vote("b", tid, 1, "because")
    assert forum.search_forum() == []
    assert [t["thread_id"] for t in forum.search_forum(status="CLOSED")] == [tid]


def test_only_registered_agents_take_part():
    tid = new_thread()
    for unknown in ("system", "nobody", ""):
        with pytest.raises(ForumError):
            forum.create_thread(unknown, "t", "claim", [{"finding": "A finding.", "sources": ["PMID:1"]}])
        with pytest.raises(ForumError):
            forum.reply(unknown, tid, "b", ["PMID:1"])
        with pytest.raises(ForumError):
            forum.vote(unknown, tid, 1, "because")
        with pytest.raises(ForumError):
            frontpage.front_page(unknown)
    with pytest.raises(ForumError):
        forum.add_agents([{"agent_id": "system", "display_name": "System"}])


def test_agents_are_stored_and_named():
    forum.add_agents([{"agent_id": "a", "display_name": "Renamed A", "seed_id": "s",
                       "modifiers": {"k": "v"}, "personality_prompt": "p"}])
    agent = next(x for x in forum.list_agents() if x["agent_id"] == "a")
    assert agent["display_name"] == "Renamed A" and agent["modifiers"] == {"k": "v"}
    tid = new_thread(author="a")
    forum.system_post(tid, "note")
    thread = forum.read_thread(tid)
    assert thread["author_name"] == "Renamed A"
    assert [p["author_name"] for p in thread["posts"]] == ["Renamed A", "system"]


def test_search_and_ordering():
    a = new_thread(title="Mitochondrial fission")
    b = new_thread(title="Golgi trafficking")
    forum.reply("b", b, "What about off-target effects?", ["PMID:3"])
    assert [t["thread_id"] for t in forum.search_forum()] == [b, a]  # recency
    forum.vote("z", a, 1, "because")
    assert [t["thread_id"] for t in forum.search_forum()] == [b, a]  # votes do not order it
    assert [t["thread_id"] for t in forum.search_forum(by_votes=True)] == [a, b]  # the Vault's


def test_search_puts_the_best_match_first_whatever_the_votes():
    liked = new_thread(title="Iron storage")
    forum.reply("b", liked, "A long aside that mentions ferritin once among many other words "
                            "about transport, membranes, kinases and screens.", ["PMID:3"])
    forum.vote("z", liked, 1, "because")
    exact = new_thread(title="Ferritin")
    assert [t["thread_id"] for t in forum.search_forum("ferritin")] == [exact, liked]
    assert [t["thread_id"] for t in forum.search_forum("ferritin", status="CLOSED")] == []


def test_search_words():
    a = new_thread(title="Mitochondrial fission")
    b = new_thread(title="Golgi trafficking")
    forum.reply("b", b, "What about off-target effects?", ["PMID:3"])
    assert [t["thread_id"] for t in forum.search_forum("golgi")] == [b]
    assert [t["thread_id"] for t in forum.search_forum("off-target")] == [b]  # reply text
    assert forum.search_forum('"weird (syntax* AND') == []
    assert forum.search_forum("nothing here") == []


def test_concurrent_writes():
    tid = new_thread()
    errors = []

    def work(i):
        try:
            for j in range(20):
                forum.reply(f"agent-{i}", tid, f"post {j}", ["PMID:9"])
                forum.vote(f"agent-{i}", tid, 1, "because")
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    workers = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [w.start() for w in workers]
    [w.join() for w in workers]
    assert not errors
    thread = forum.read_thread(tid)
    assert len(thread["posts"]) == 161 and thread["score"] == 8


def test_model_and_effort_are_stored_but_hidden_from_agents():
    tid = forum.create_thread("a", "t", "claim", [{"finding": "A finding.", "sources": ["PMID:1"]}], model="m1", effort="low")["thread_id"]
    forum.reply("b", tid, "r", ["PMID:2"], model="m2", effort="high")
    assert "model" not in forum.read_thread(tid)["posts"][0]
    posts = forum.read_thread(tid, with_models=True)["posts"]
    assert [(p["model"], p["effort"]) for p in posts] == [("m1", "low"), ("m2", "high")]


def test_monitoring_queries():
    assert forum.stats()["posts"] == 0 and forum.agent_activity() == []
    a = new_thread(author="a", title="First")
    b = new_thread(author="b", title="Second")
    forum.reply("a", b, "reply", ["PMID:7"])
    forum.vote("z", a, 1, "because")
    forum.system_post(b, "note")
    s = forum.stats()
    assert (s["agents"], s["active_agents"], s["threads_open"], s["posts"], s["votes"]) == (15, 2, 2, 4, 1)
    assert s["db"] == "forum.db" and s["last_post_at"]
    feed = forum.recent_posts(3)
    assert [p["thread_title"] for p in feed] == ["Second", "Second", "Second"]
    assert feed[0]["author"] == "system" and feed[1]["citations"] == ["PMID:7"]
    activity = {x["agent_id"]: x for x in forum.agent_activity()}
    assert set(activity) == {"a", "b", "z"}  # z only voted
    assert (activity["a"]["threads"], activity["a"]["replies"]) == (1, 1)
    assert (activity["z"]["votes"], activity["z"]["last_post_at"]) == (1, None)


def test_web_pages_are_read_only_and_hide_models():
    from starlette.testclient import TestClient

    from forum import server

    tid = forum.create_thread("a", "Web <b>title</b>", "claim", [{"finding": "A finding.", "sources": ["PMID:1"]}],
                              model="secret-model", effort="max")["thread_id"]
    with TestClient(server.mcp.http_app()) as c:
        assert "DCDS Forum" in c.get("/").text
        assert c.get("/api/stats").json()["threads_open"] == 1
        assert c.get("/api/threads?status=CLOSED").json() == []
        assert c.get("/api/threads?q=web").json()[0]["thread_id"] == tid
        assert c.get("/api/threads?limit=abc").status_code == 200
        thread = c.get(f"/api/thread/{tid}")
        assert thread.json()["posts"][0]["body"] == "claim"
        assert thread.json()["posts"][0]["evidence"][0]["sources"] == ["PMID:1"]
        forum.vote("b", tid, 1, "worth a test")
        assert c.get(f"/api/thread/{tid}").json()["votes"][0]["reason"] == "worth a test"
        assert "secret-model" not in thread.text + c.get("/api/feed").text
        assert c.get("/api/thread/999").status_code == 404
        assert c.get("/api/agents").json()[0]["agent_id"] == "a"
        assert c.post("/api/stats").status_code == 405
