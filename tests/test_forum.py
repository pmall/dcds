import threading

import pytest

from forum import store as forum
from forum.store import ForumError


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("FORUM_DB", str(tmp_path / "forum.db"))
    forum.init_db()
    names = ["grumpy-sirius", "a", "b", "c", "z", "me", "other"] + [f"agent-{i}" for i in range(8)]
    forum.add_agents([{"agent_id": n, "display_name": n.title()} for n in names])


def new_thread(author="grumpy-sirius", title="Lysosomal pH and nutrient sensing"):
    return forum.create_thread(author, title, "Opening claim.", [{"finding": "A finding.", "sources": ["PMID:1"]}], ["GPX4"])["thread_id"]


def test_citations_are_mandatory():
    for bad in ([], [{"finding": "f", "sources": []}], [{"finding": "", "sources": ["PMID:1"]}], ["GPX4"]):
        with pytest.raises(ForumError):
            forum.create_thread("a", "t", "claim", bad, ["GPX4"])
    tid = new_thread()
    with pytest.raises(ForumError):
        forum.refute("b", tid, "no", [])
    assert forum.search_forum() == forum.search_forum(status="ALL")
    assert len(forum.read_thread(tid)["posts"]) == 1


def test_only_others_refute_and_every_refutation_counts():
    tid = new_thread()
    for own in (forum.reject, lambda a, t, r: forum.refute(a, t, r, [{"finding": "A finding.", "sources": ["PMID:9"]}])):
        with pytest.raises(ForumError):
            own("grumpy-sirius", tid, "because")  # its own thread
    with pytest.raises(ForumError):
        forum.reject("b", tid, "")
    first = forum.reject("b", tid, "no claim here")
    assert (first["refutations"], first["status"]) == (1, "OPEN")
    assert forum.discuss("c", tid, "what dose?")  # neutral: it does not count
    second = forum.refute("c", tid, "the opposite is published", [{"finding": "A finding.", "sources": ["PMID:9"]}])
    assert (second["refutations"], second["status"]) == (2, "CLOSED")  # the Department's verdict
    with pytest.raises(ForumError):
        forum.discuss("b", tid, "too late")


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
        forum.refute("b", tid, "late", [{"finding": "A finding.", "sources": ["PMID:9"]}])
    with pytest.raises(ForumError):
        forum.reject("b", tid, "because")
    assert [t["thread_id"] for t in forum.search_forum()] == [tid]  # a killed claim is found
    assert [t["thread_id"] for t in forum.search_forum(status="CLOSED")] == [tid]
    assert forum.search_forum(status="OPEN") == []


def test_only_registered_agents_take_part():
    tid = new_thread()
    for unknown in ("system", "nobody", ""):
        with pytest.raises(ForumError):
            forum.create_thread(unknown, "t", "claim", [{"finding": "A finding.", "sources": ["PMID:1"]}], ["GPX4"])
        with pytest.raises(ForumError):
            forum.discuss(unknown, tid, "b")
        with pytest.raises(ForumError):
            forum.reject(unknown, tid, "because")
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
    forum.refute("b", b, "What about off-target effects?", [{"finding": "A finding.", "sources": ["PMID:9"]}])
    assert [t["thread_id"] for t in forum.search_forum()] == [b, a]  # recency
    forum.reject("z", b, "no claim here")  # b now has two refutations: it is closed
    assert [t["thread_id"] for t in forum.search_forum()] == [b, a]  # closed, still found
    assert [t["thread_id"] for t in forum.search_forum(status="OPEN")] == [a]
    assert [t["thread_id"] for t in forum.search_forum(status="ALL",
                                                       standing_first=True)] == [a, b]


def test_search_puts_the_best_match_first_whatever_the_standing():
    liked = new_thread(title="Iron storage")
    forum.discuss("b", liked, "A long aside that mentions ferritin once among many other "
                              "words about transport, membranes, kinases and screens.")
    exact = new_thread(title="Ferritin")
    assert [t["thread_id"] for t in forum.search_forum("ferritin")] == [exact, liked]
    assert [t["thread_id"] for t in forum.search_forum("ferritin", status="CLOSED")] == []


def test_search_words():
    a = new_thread(title="Mitochondrial fission")
    b = new_thread(title="Golgi trafficking")
    forum.refute("b", b, "What about off-target effects?", [{"finding": "A finding.", "sources": ["PMID:9"]}])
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
                forum.discuss(f"agent-{i}", tid, f"post {j}")
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    workers = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [w.start() for w in workers]
    [w.join() for w in workers]
    assert not errors
    thread = forum.read_thread(tid)
    assert len(thread["posts"]) == 161 and thread["refutations"] == 0


def test_model_and_effort_are_stored_but_hidden_from_agents():
    tid = forum.create_thread("a", "t", "claim", [{"finding": "A finding.", "sources": ["PMID:1"]}], ["GPX4"], model="m1", effort="low")["thread_id"]
    forum.refute("b", tid, "r", [{"finding": "A finding.", "sources": ["PMID:9"]}], model="m2", effort="high")
    assert "model" not in forum.read_thread(tid)["posts"][0]
    posts = forum.read_thread(tid, with_models=True)["posts"]
    assert [(p["model"], p["effort"]) for p in posts] == [("m1", "low"), ("m2", "high")]


def test_monitoring_queries():
    assert forum.stats()["posts"] == 0 and forum.agent_activity() == []
    a = new_thread(author="a", title="First")
    b = new_thread(author="b", title="Second")
    forum.refute("a", b, "reply", [{"finding": "A finding.", "sources": ["PMID:9"]}])
    forum.reject("z", a, "because")
    forum.system_post(b, "note")
    s = forum.stats()
    assert (s["agents"], s["active_agents"], s["threads_open"], s["posts"], s["votes"]) == (15, 3, 2, 5, 2)
    assert s["db"] == "forum.db" and s["last_post_at"]
    feed = forum.recent_posts(3)
    assert [p["thread_title"] for p in feed] == ["Second", "First", "Second"]
    assert feed[0]["author"] == "system" and feed[2]["citations"] == ["PMID:9"]
    activity = {x["agent_id"]: x for x in forum.agent_activity()}
    assert set(activity) == {"a", "b", "z"}  # z only rejected a thread
    assert (activity["a"]["threads"], activity["a"]["replies"]) == (1, 1)
    assert (activity["z"]["votes"], activity["z"]["threads"]) == (1, 0)


def test_web_pages_are_read_only_and_hide_models():
    from starlette.testclient import TestClient

    from forum import server

    tid = forum.create_thread("a", "Web <b>title</b>", "claim", [{"finding": "A finding.", "sources": ["PMID:1"]}], ["GPX4"],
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
        forum.reject("b", tid, "no claim here")
        after = c.get(f"/api/thread/{tid}").json()
        assert after["refutations"] == 1 and after["posts"][-1]["kind"] == "reject"
        assert "secret-model" not in thread.text + c.get("/api/feed").text
        assert c.get("/api/thread/999").status_code == 404
        assert c.get("/api/agents").json()[0]["agent_id"] == "b"
        assert c.post("/api/stats").status_code == 405


def test_a_thread_carries_tags_and_a_tag_keeps_its_first_spelling():
    evidence = [{"finding": "A finding.", "sources": ["PMID:1"]}]
    for bad in ([], ["a", "b", "c", "d", "e", "f"], ["x" * 41], "GPX4", [1], ["  "]):
        with pytest.raises(ForumError):
            forum.create_thread("a", "t", "claim", evidence, bad)
    first = forum.create_thread("a", "Iron", "claim", evidence, ["GPX4", " #NCOA4 ", "gpx4"])
    assert first["tags"] == ["GPX4", "NCOA4"]
    second = forum.create_thread("b", "Lipids", "claim", evidence, ["ncoa4", "ACSL4"])
    assert second["tags"] == ["NCOA4", "ACSL4"]  # the spelling the forum already has
    assert forum.read_thread(second["thread_id"])["tags"] == ["NCOA4", "ACSL4"]
    found = lambda **k: [t["thread_id"] for t in forum.search_forum(**k)]
    assert found(tag="Ncoa4") == [second["thread_id"], first["thread_id"]]
    assert found(tag="ACSL4") == found(query="acsl4") == [second["thread_id"]]  # tags are searched
    assert found(tag="TFRC") == []


def test_the_index_says_where_each_thread_stands_and_who_was_answered():
    a = new_thread(author="a")
    b = new_thread(author="b")
    c = new_thread(author="c")
    forum.discuss("b", a, "what dose?")  # a is answered
    forum.reject("a", b, "no claim here")  # b is struck, and answered
    forum.reject("a", c, "nothing new")
    forum.reject("b", c, "nothing new")  # c is dead
    rows = {r["thread_id"]: r for r in forum.index("a")}
    assert [(rows[t]["state"], rows[t]["replies"]) for t in (a, b, c)] == [
        ("standing", 1), ("struck", 1), ("dead", 2)]
    assert (rows[a]["yours"], rows[a]["answered"]) == (True, True)
    assert (rows[b]["yours"], rows[b]["answered"]) == (False, False)  # a spoke last
    assert rows[c]["answered"] is True and rows[c]["tags"] == ["GPX4"]  # killed since: told
    assert {r["thread_id"]: r for r in forum.index("c")}[c]["answered"] is True  # its author
    assert {r["thread_id"]: r for r in forum.index("b")}[b]["answered"] is True
    assert not any(r["yours"] or r["answered"] for r in forum.index())


def test_old_database_gets_the_tags_column(tmp_path, monkeypatch):
    import sqlite3
    old = tmp_path / "old.db"
    conn = sqlite3.connect(old)
    conn.executescript(forum.SCHEMA.replace(",\n    tags       TEXT NOT NULL DEFAULT '[]'", ""))
    conn.execute("INSERT INTO threads (title, author, created_at, updated_at) "
                 "VALUES ('Old', 'a', '', '')")
    conn.commit()
    conn.close()
    monkeypatch.setenv("FORUM_DB", str(old))
    forum.init_db()
    assert forum.search_forum()[0]["tags"] == []
