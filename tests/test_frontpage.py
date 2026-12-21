import pytest

from forum import frontpage, store


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("FORUM_DB", str(tmp_path / "forum.db"))
    store.init_db()
    store.add_agents([{"agent_id": n, "display_name": n.title()}
                      for n in ("me", "ann", "bob", "cy", "dee")])


def thread(author, title, body="Opening argument."):
    return store.create_thread(author, title, body,
                               [{"finding": body, "sources": ["PMID:1"]}])["thread_id"]


def ids(page, section):
    return [t["thread_id"] for t in page[section]]


def test_empty_forum():
    page = frontpage.front_page("me")
    assert all(page[key] == [] for key in frontpage.SECTIONS) and page["threads"] == 0


def test_replies_to_you_include_the_system_and_closed_threads():
    mine = thread("me", "Mine")
    answered = thread("ann", "Answered by me")
    store.discuss("me", answered, "my reply")  # nobody after me: not a reply to me
    store.discuss("ann", mine, "a challenge")
    store.system_post(mine, "Refuted.", close=True)
    page = frontpage.front_page("me")
    assert ids(page, "replies_to_you") == [mine]
    entry = page["replies_to_you"][0]
    assert entry["status"] == "CLOSED" and "2 new posts" in entry["why"]
    assert "Ann" in entry["why"] and "system" in entry["why"]


def test_hot_refuted_and_neglected():
    hot = thread("ann", "Busy")
    for i in range(3):
        store.discuss("bob", hot, f"post {i}")
    dead = thread("ann", "Wounded")
    store.reject("bob", dead, "no claim here")  # one strike: still open, and visible as such
    alone = thread("cy", "Alone")
    page = frontpage.front_page("me")
    assert ids(page, "hot") == [hot]
    assert ids(page, "refuted") == [dead]
    assert ids(page, "neglected") == [alone]
    assert "1 colleague" in page["refuted"][0]["why"]
    assert page["neglected"][0]["why"] == "nobody has replied"
    assert set(page["refuted"][0]) == {"thread_id", "title", "author_name", "status",
                                       "posts", "refutations", "why"}


def test_for_you_matches_the_agents_own_words():
    thread("me", "Lysosomes", "Lysosomal acidification drives cathepsin release.")
    close = thread("ann", "Proteases", "Does cathepsin leakage follow acidification?")
    far = thread("bob", "Ribosomes", "Translation stalls under amino acid starvation.")
    store.discuss("cy", far, "agreed")
    page = frontpage.front_page("me")
    assert ids(page, "for_you") == [close]
    # A newcomer has written nothing: it is shown the claims still standing, most argued first.
    newcomer = frontpage.front_page("dee")
    assert ids(newcomer, "for_you")[0] == far and newcomer["for_you"][0]["why"] == "still standing"
    # A refuted claim leaves the list whatever its discussion.
    store.reject("cy", far, "no claim here")
    assert far not in ids(frontpage.front_page("dee"), "for_you")


def test_a_thread_is_listed_once():
    t = thread("me", "Mine")
    for i in range(4):
        store.discuss("ann", t, f"post {i}")
    page = frontpage.front_page("me")
    assert ids(page, "replies_to_you") == [t] and ids(page, "hot") == []
