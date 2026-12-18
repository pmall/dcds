import threading

import pytest

import forum
from forum import ForumError


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("FORUM_DB", str(tmp_path / "forum.db"))
    forum.init_db()


def new_thread(author="grumpy-sirius", title="Lysosomal pH and nutrient sensing"):
    return forum.create_thread(author, title, "Opening argument.", ["PMID:1"])["thread_id"]


def test_citations_are_mandatory():
    for bad in ([], [""], ["  "]):
        with pytest.raises(ForumError):
            forum.create_thread("a", "t", "b", bad)
    tid = new_thread()
    with pytest.raises(ForumError):
        forum.reply("b", tid, "reply", [])
    assert forum.search_forum() == forum.search_forum(status="ALL")
    assert len(forum.read_thread(tid)["posts"]) == 1


def test_vote_rules():
    tid = new_thread()
    with pytest.raises(ForumError):
        forum.vote("grumpy-sirius", tid, 1)  # self-vote
    with pytest.raises(ForumError):
        forum.vote("b", tid, 2)
    assert forum.vote("b", tid, 1)["score"] == 1
    assert forum.vote("b", tid, -1)["score"] == -1  # updated, not added
    assert forum.vote("c", tid, 1)["score"] == 0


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
        forum.vote("b", tid, 1)
    assert forum.search_forum() == []
    assert [t["thread_id"] for t in forum.search_forum(status="CLOSED")] == [tid]


def test_system_author_is_reserved():
    with pytest.raises(ForumError):
        forum.create_thread("system", "t", "b", ["PMID:1"])


def test_search_and_ordering():
    a = new_thread(title="Mitochondrial fission")
    b = new_thread(title="Golgi trafficking")
    forum.reply("b", b, "What about off-target effects?", ["PMID:3"])
    assert [t["thread_id"] for t in forum.search_forum()] == [b, a]  # recency
    forum.vote("z", a, 1)
    assert [t["thread_id"] for t in forum.search_forum()] == [a, b]  # score first
    assert [t["thread_id"] for t in forum.search_forum("golgi")] == [b]
    assert [t["thread_id"] for t in forum.search_forum("off-target")] == [b]  # reply text
    assert forum.search_forum('"weird (syntax* AND') == []
    assert forum.search_forum("nothing here") == []


def test_my_messages():
    a = new_thread(author="me")
    b = new_thread(author="other")
    c = new_thread(author="other")
    forum.reply("me", b, "reply", ["PMID:4"])
    forum.reply("other", a, "reply", ["PMID:5"])
    mine = forum.my_messages("me")
    assert [t["thread_id"] for t in mine] == [a, b]
    assert mine[0]["last_post_by"] == "other"
    assert c not in [t["thread_id"] for t in mine]


def test_concurrent_writes():
    tid = new_thread()
    errors = []

    def work(i):
        try:
            for j in range(20):
                forum.reply(f"agent-{i}", tid, f"post {j}", ["PMID:9"])
                forum.vote(f"agent-{i}", tid, 1)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    workers = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [w.start() for w in workers]
    [w.join() for w in workers]
    assert not errors
    thread = forum.read_thread(tid)
    assert len(thread["posts"]) == 161 and thread["score"] == 8


def test_model_and_effort_are_stored_but_hidden_from_agents():
    tid = forum.create_thread("a", "t", "b", ["PMID:1"], model="m1", effort="low")["thread_id"]
    forum.reply("b", tid, "r", ["PMID:2"], model="m2", effort="high")
    assert "model" not in forum.read_thread(tid)["posts"][0]
    posts = forum.read_thread(tid, with_models=True)["posts"]
    assert [(p["model"], p["effort"]) for p in posts] == [("m1", "low"), ("m2", "high")]
