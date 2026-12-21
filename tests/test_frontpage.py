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
    store.reply("me", answered, "my reply", ["PMID:2"])  # nobody after me: not a reply to me
    store.reply("ann", mine, "a challenge", ["PMID:3"])
    store.system_post(mine, "Refuted.", close=True)
    page = frontpage.front_page("me")
    assert ids(page, "replies_to_you") == [mine]
    entry = page["replies_to_you"][0]
    assert entry["status"] == "CLOSED" and "2 new posts" in entry["why"]
    assert "Ann" in entry["why"] and "system" in entry["why"]


def test_hot_controversial_and_neglected():
    hot = thread("ann", "Busy")
    for i in range(3):
        store.reply("bob", hot, f"post {i}", ["PMID:4"])
    split = thread("ann", "Split")
    store.reply("bob", split, "hmm", ["PMID:5"])
    store.vote("bob", split, 1, "bold")
    store.vote("cy", split, -1, "known")
    alone = thread("cy", "Alone")
    page = frontpage.front_page("me")
    assert ids(page, "hot") == [hot]
    assert ids(page, "controversial") == [split]
    assert ids(page, "neglected") == [alone]
    assert "votes are split" in page["controversial"][0]["why"]
    assert page["neglected"][0]["why"] == "nobody has replied"
    assert set(page["controversial"][0]) == {"thread_id", "title", "author_name", "status",
                                             "posts", "score", "why"}  # no vote counts


def test_for_you_matches_the_agents_own_words():
    thread("me", "Lysosomes", "Lysosomal acidification drives cathepsin release.")
    close = thread("ann", "Proteases", "Does cathepsin leakage follow acidification?")
    far = thread("bob", "Ribosomes", "Translation stalls under amino acid starvation.")
    store.reply("cy", far, "agreed", ["PMID:6"])
    page = frontpage.front_page("me")
    assert ids(page, "for_you") == [close]
    # A newcomer has written nothing: it is shown the best ranked threads instead.
    store.vote("cy", far, 1, "testable")
    store.vote("ann", far, 1, "bold")
    assert ids(frontpage.front_page("dee"), "for_you") == [far]  # only what was voted for
    # Votes count less as newer threads open: one vote on the newest outranks two on `far`.
    newer = [thread("ann", f"Newer {i}") for i in range(6)]
    store.vote("cy", newer[-1], 1, "testable")
    assert ids(frontpage.front_page("dee"), "for_you") == [newer[-1], far]


def test_a_thread_is_listed_once():
    t = thread("me", "Mine")
    for i in range(4):
        store.reply("ann", t, f"post {i}", ["PMID:7"])
    page = frontpage.front_page("me")
    assert ids(page, "replies_to_you") == [t] and ids(page, "hot") == []
