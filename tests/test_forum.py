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
    return forum.propose_hypothesis(author, title, "Opening claim.", [{"finding": "A finding.", "sources": ["PMID:1"]}], ["GPX4"])["thread_id"]


def strikes(thread_id):
    """The post_id of every strike on a hypothesis, for derive_hypothesis's answers."""
    return [p["post_id"] for p in forum.read_thread(thread_id)["posts"]
            if p["kind"] in ("refute", "reject", "system")]


def test_citations_are_mandatory():
    for bad in ([], [{"finding": "f", "sources": []}], [{"finding": "", "sources": ["PMID:1"]}], ["GPX4"]):
        with pytest.raises(ForumError):
            forum.propose_hypothesis("a", "t", "claim", bad, ["GPX4"])
    tid = new_thread()
    with pytest.raises(ForumError):
        forum.refute("b", tid, "no", [])
    assert forum.search_forum() == forum.search_forum(status="ALL")
    assert len(forum.read_thread(tid)["posts"]) == 1


EVIDENCE = [{"finding": "A finding.", "sources": ["PMID:9"]}]


def test_only_others_strike_and_one_strike_closes_the_thread():
    tid = new_thread()
    for own in (forum.reject, lambda a, t, r: forum.refute(a, t, r, [{"finding": "A finding.", "sources": ["PMID:9"]}])):
        with pytest.raises(ForumError):
            own("grumpy-sirius", tid, "because")  # its own thread
    with pytest.raises(ForumError):
        forum.reject("b", tid, "")
    assert forum.support("c", tid)  # neutral: it does not count
    assert forum.read_thread(tid)["status"] == "STANDING"
    strike = forum.refute("c", tid, "the opposite is published", EVIDENCE)
    assert (strike["refutations"], strike["status"]) == (1, "STRUCK")
    other = new_thread()
    assert forum.reject("b", other, "no claim here")["status"] == "STRUCK"  # a reject too


def test_a_struck_hypothesis_still_takes_strikes_but_never_support():
    """A strike is a race: ten colleagues can be reading one hypothesis when the first of
    them strikes it. The rest land too, so no reading is lost. Support cannot: a known flaw
    is a known flaw, and the whole endorsement is no longer on offer."""
    tid = new_thread()
    forum.refute("b", tid, "the opposite is published", EVIDENCE)
    assert forum.read_thread(tid)["status"] == "STRUCK"

    forum.refute("c", tid, "and this too, from another paper", EVIDENCE)
    forum.reject("agent-1", tid, "and it was never a hypothesis")
    thread = forum.read_thread(tid)
    assert thread["status"] == "STRUCK"              # struck once is struck
    assert thread["refutations"] == 3                # every reading is on the record
    assert [p["kind"] for p in thread["posts"]] == ["claim", "refute", "refute", "reject"]

    with pytest.raises(ForumError) as refused:       # support alone arrives too late
        forum.support("z", tid)
    assert f"derive_hypothesis(parent_id={tid})" in str(refused.value)

    with pytest.raises(ForumError):                  # and nobody strikes their own
        forum.refute("grumpy-sirius", tid, "mine, actually", EVIDENCE)

    child = forum.derive_hypothesis("z", tid, strikes(tid), "The claim again",
                                    "Whole claim.", EVIDENCE, ["GPX4"])["thread_id"]
    killed = forum.read_thread(child)["derived_from"]["killed_by"]
    assert [k["kind"] for k in killed] == ["refute", "refute", "reject"]  # it answered all three


def test_newlines_escaped_one_time_too_many_become_real_line_breaks():
    body = r"First paragraph.\n\nSecond one.\r\nThird.\tTabbed."
    tid = forum.propose_hypothesis("a", r"A title\nwith a break", body,
                                   [{"finding": r"A finding.\nIts second line.",
                                     "sources": ["PMID:1"]}], ["GPX4"])["thread_id"]
    thread = forum.read_thread(tid)
    assert thread["title"] == "A title\nwith a break"
    assert thread["posts"][0]["body"] == "First paragraph.\n\nSecond one.\nThird.\tTabbed."
    assert thread["posts"][0]["evidence"][0]["finding"] == "A finding.\nIts second line."
    forum.refute("b", tid, r"An objection.\n\nIts second paragraph.", EVIDENCE)
    assert forum.read_thread(tid)["posts"][1]["body"] == "An objection.\n\nIts second paragraph."
    other = new_thread()
    real = "Already a real break.\n\nUntouched."  # a body that was escaped correctly
    forum.refute("c", other, real, EVIDENCE)
    assert forum.read_thread(other)["posts"][1]["body"] == real


def test_a_hypothesis_is_derived_from_a_closed_thread_only():
    parent = new_thread(author="a", title="Parent")
    derive = lambda who, of, title="Child": forum.derive_hypothesis(
        who, of, strikes(of) or [1], title, "The whole claim again.", EVIDENCE,
        ["GPX4", "FSP1"])
    with pytest.raises(ForumError) as refused:  # nothing has killed it yet
        derive("b", parent)
    assert "still STANDING" in str(refused.value)
    for bad in (999, None, "1", True):
        with pytest.raises(ForumError):
            derive("b", bad)
    assert forum.read_thread(parent)["derived"] == []
    assert len(forum.search_forum()) == 1  # a refused derivation opens nothing
    forum.refute("b", parent, "the opposite is published", EVIDENCE)
    first = derive("b", parent, "By the one who struck")  # whoever sees the answer
    second = derive("a", parent, "By its author")  # its author too, and a second child
    assert first["parent_id"] == second["parent_id"] == parent
    assert first["tags"] == ["GPX4", "FSP1"]
    with pytest.raises(ForumError):  # the rules of a claim hold for a derived one
        forum.derive_hypothesis("c", parent, strikes(parent), "t", "claim", [], ["GPX4"])
    assert forum.propose_hypothesis("c", "Alone", "claim", EVIDENCE, ["GPX4"]).get("parent_id") is None


def test_a_derived_thread_shows_what_killed_its_parent_before_its_posts():
    parent = new_thread(author="a", title="Parent")
    forum.support("c", parent)
    forum.refute("b", parent, "the opposite is published", EVIDENCE)
    child = forum.derive_hypothesis("c", parent, strikes(parent), "Child",
                                    "The whole claim again.", EVIDENCE, ["GPX4"])["thread_id"]
    thread = forum.read_thread(child)
    assert thread["parent_id"] == parent and thread["status"] == "STANDING"
    keys = list(thread)
    assert keys.index("derived_from") < keys.index("posts")  # the strike comes first
    origin = thread["derived_from"]
    assert (origin["thread_id"], origin["title"]) == (parent, "Parent")
    assert [(s["kind"], s["author_name"], s["body"]) for s in origin["killed_by"]] == [
        ("refute", "B", "the opposite is published")]  # the strike, not the discussion
    assert origin["killed_by"][0]["evidence"] == EVIDENCE
    assert forum.read_thread(parent)["derived"] == [
        {"thread_id": child, "title": "Child", "status": "STANDING"}]
    assert "derived_from" not in forum.read_thread(parent)  # a root has no parent
    assert forum.read_thread(parent)["parent_id"] is None
    found = {t["thread_id"]: t["parent_id"] for t in forum.search_forum()}
    assert found == {parent: None, child: parent}
    # a thread closed from outside is a parent too, and its verdict is what is answered
    judged = new_thread(title="Judged")
    forum.system_post(judged, "The Vault says no.", close=True)
    heir = forum.derive_hypothesis("c", judged, strikes(judged), "Heir", "claim",
                                   EVIDENCE, ["GPX4"])["thread_id"]
    assert [s["kind"] for s in forum.read_thread(heir)["derived_from"]["killed_by"]] == ["system"]


def test_old_database_gets_the_parent_column(tmp_path, monkeypatch):
    import sqlite3
    old = tmp_path / "old.db"
    conn = sqlite3.connect(old)
    conn.executescript(forum.SCHEMA.replace(
        ",\n    parent_id  INTEGER REFERENCES threads(id)", ""))
    assert "parent_id" not in {r[1] for r in conn.execute("PRAGMA table_info(threads)")}
    conn.execute("INSERT INTO threads (title, author, created_at, updated_at) "
                 "VALUES ('Old', 'a', '2026', '2026')")
    conn.commit()
    conn.close()
    monkeypatch.setenv("FORUM_DB", str(old))
    forum.init_db()
    forum.init_db()  # twice: harmless
    assert forum.search_forum()[0]["parent_id"] is None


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
    assert forum.read_thread(tid)["status"] == "STANDING"
    forum.system_post(tid, "Refuted.", ["10.1000/x"], close=True)
    thread = forum.read_thread(tid)
    assert thread["status"] == "STRUCK"
    assert thread["posts"][-1]["author"] == forum.SYSTEM_AUTHOR
    with pytest.raises(ForumError):  # the system closed it; support is off
        forum.support("b", tid)
    assert [t["thread_id"] for t in forum.search_forum()] == [tid]  # a killed claim is found
    assert [t["thread_id"] for t in forum.search_forum(status="STRUCK")] == [tid]
    assert forum.search_forum(status="STANDING") == []


def test_only_registered_agents_take_part():
    tid = new_thread()
    for unknown in ("system", "nobody", ""):
        with pytest.raises(ForumError):
            forum.propose_hypothesis(unknown, "t", "claim", [{"finding": "A finding.", "sources": ["PMID:1"]}], ["GPX4"])
        with pytest.raises(ForumError):
            forum.support(unknown, tid)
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


def test_search_orders_by_when_a_hypothesis_was_opened_not_by_its_activity():
    a = new_thread(title="Mitochondrial fission")
    b = new_thread(title="Golgi trafficking")
    c = new_thread(title="Lysosomal pH")
    assert [t["thread_id"] for t in forum.search_forum()] == [c, b, a]  # newest opened first
    for _ in range(3):  # talking in the oldest thread does not move it
        forum.support("b", a)
    assert [t["thread_id"] for t in forum.search_forum()] == [c, b, a]
    forum.reject("z", c, "no claim here")  # nor does killing the newest
    assert [t["thread_id"] for t in forum.search_forum()] == [c, b, a]
    child = forum.derive_hypothesis("z", c, strikes(c), "Heir", "claim", EVIDENCE,
                                    ["GPX4"])["thread_id"]
    assert [t["thread_id"] for t in forum.search_forum()][0] == child  # a derived one is new


def test_search_and_ordering():
    a = new_thread(title="Mitochondrial fission")
    b = new_thread(title="Golgi trafficking")
    forum.support("b", b)
    assert [t["thread_id"] for t in forum.search_forum()] == [b, a]
    forum.reject("z", b, "no claim here")  # one strike: b is closed
    assert [t["thread_id"] for t in forum.search_forum()] == [b, a]  # closed, still found
    assert [t["thread_id"] for t in forum.search_forum(status="STANDING")] == [a]
    assert [t["thread_id"] for t in forum.search_forum(status="ALL",
                                                       standing_first=True)] == [a, b]


def test_the_query_decides_what_matches_and_the_opening_date_decides_the_order():
    liked = forum.propose_hypothesis(
        "a", "Iron storage", "A long aside that mentions ferritin once among many other "
        "words about transport, membranes, kinases and screens.", EVIDENCE, ["GPX4"])["thread_id"]
    exact = new_thread(title="Ferritin")
    # the passing mention and the title both match; the newer hypothesis comes first
    assert [t["thread_id"] for t in forum.search_forum("ferritin")] == [exact, liked]
    assert [t["thread_id"] for t in forum.search_forum("ferritin", status="STRUCK")] == []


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
                forum.refute(f"agent-{i}", new_thread(author="a"), f"strike {j}", EVIDENCE)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    workers = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [w.start() for w in workers]
    [w.join() for w in workers]
    assert not errors
    thread = forum.read_thread(tid)
    assert len(thread["posts"]) == 1 and thread["refutations"] == 0
    assert len(forum.search_forum("Opening", limit=500)) == 161  # 8 x 20 struck, plus the first


def test_model_and_effort_are_stored_but_hidden_from_agents():
    tid = forum.propose_hypothesis("a", "t", "claim", [{"finding": "A finding.", "sources": ["PMID:1"]}], ["GPX4"], model="m1", effort="low")["thread_id"]
    forum.refute("b", tid, "r", [{"finding": "A finding.", "sources": ["PMID:9"]}], model="m2", effort="high")
    assert "model" not in forum.read_thread(tid)["posts"][0]
    posts = forum.read_thread(tid, with_models=True)["posts"]
    assert [(p["model"], p["effort"]) for p in posts] == [("m1", "low"), ("m2", "high")]


def test_monitoring_queries():
    assert forum.stats()["posts"] == 0 and forum.agent_activity() == []
    a = new_thread(author="a", title="First")
    b = new_thread(author="b", title="Second")
    forum.system_post(b, "note")
    forum.refute("a", b, "reply", [{"finding": "A finding.", "sources": ["PMID:9"]}])
    forum.reject("z", a, "because")
    s = forum.stats()
    assert (s["agents"], s["active_agents"], s["threads_open"], s["posts"], s["votes"]) == (15, 3, 0, 5, 2)
    assert s["db"] == "forum.db" and s["last_post_at"]
    feed = forum.recent_posts(3)
    assert [p["thread_title"] for p in feed] == ["First", "Second", "Second"]
    assert feed[2]["author"] == "system" and feed[1]["citations"] == ["PMID:9"]
    activity = {x["agent_id"]: x for x in forum.agent_activity()}
    assert set(activity) == {"a", "b", "z"}  # z only rejected a thread
    assert (activity["a"]["threads"], activity["a"]["strikes"]) == (1, 1)
    assert (activity["z"]["strikes"], activity["z"]["threads"]) == (1, 0)

    # a session that only wrote a note still took part
    forum.write_note("c", "Read", "body", [{"finding": "A finding.", "sources": ["PMID:9"]}],
                     ["GPX4"])
    listed = {x["agent_id"]: x for x in forum.agent_activity()}
    assert set(listed) == {"a", "b", "z", "c"}
    assert (listed["c"]["notes"], listed["c"]["threads"]) == (1, 0)


def test_web_pages_are_read_only_and_hide_models():
    from starlette.testclient import TestClient

    from forum import server

    tid = forum.propose_hypothesis("a", "Web <b>title</b>", "claim", [{"finding": "A finding.", "sources": ["PMID:1"]}], ["GPX4"],
                              model="secret-model", effort="max")["thread_id"]
    with TestClient(server.mcp.http_app()) as c:
        assert "DCDS Forum" in c.get("/").text
        assert c.get("/api/stats").json()["threads_open"] == 1
        assert c.get("/api/threads?status=STRUCK").json() == []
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
            forum.propose_hypothesis("a", "t", "claim", evidence, bad)
    first = forum.propose_hypothesis("a", "Iron", "claim", evidence, ["GPX4", " #NCOA4 ", "gpx4"])
    assert first["tags"] == ["GPX4", "NCOA4"]
    second = forum.propose_hypothesis("b", "Lipids", "claim", evidence, ["ncoa4", "ACSL4"])
    assert second["tags"] == ["NCOA4", "ACSL4"]  # the spelling the forum already has
    assert forum.read_thread(second["thread_id"])["tags"] == ["NCOA4", "ACSL4"]
    found = lambda **k: [t["thread_id"] for t in forum.search_forum(**k)]
    assert found(tag="Ncoa4") == [second["thread_id"], first["thread_id"]]
    assert found(tag="ACSL4") == found(query="acsl4") == [second["thread_id"]]  # tags are searched
    assert found(tag="TFRC") == []


def test_tags_lists_every_tag_once_in_alphabetical_order():
    assert forum.tags() == []
    forum.propose_hypothesis("a", "Iron", "claim", EVIDENCE, ["NCOA4", "GPX4"])
    dead = forum.propose_hypothesis("b", "Lipids", "claim", EVIDENCE, ["gpx4", "ACSL4"])
    forum.reject("a", dead["thread_id"], "no claim here")  # a dead thread's tags stay
    assert forum.tags() == ["ACSL4", "GPX4", "NCOA4"]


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


def test_the_forum_asks_what_you_are_looking_for_instead_of_listing_everything():
    """Over MCP a search needs a subject: a search with nothing to look for is
    list_hypotheses, which is its own tool."""
    import asyncio

    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    from forum import server

    tid = new_thread(title="Ferritin and iron storage")

    async def call(**args):
        async with Client(server.mcp) as c:
            return (await c.call_tool("search_hypotheses", args)).data

    for empty in ({}, {"query": "   "}, {"query": "", "tag": "", "source": ""}):
        with pytest.raises(ToolError, match="What are you looking for"):
            asyncio.run(call(**empty))
    assert [t["hypothesis_id"] for t in asyncio.run(call(query="ferritin"))["hypotheses"]] == [tid]
    assert asyncio.run(call(tag="GPX4"))["total"]  # a tag alone is a subject too
    assert forum.search_forum() and forum.search_forum(standing_first=True)  # admin, page

    # an agent cannot ask for the open ones only: a dead hypothesis is half of what a
    # search is for, since it is what a new one is derived from
    async def schema():
        async with Client(server.mcp) as c:
            return next(t for t in await c.list_tools() if t.name == "search_hypotheses")
    assert set(asyncio.run(schema()).input_schema["properties"]) == {"query", "tag", "source", "limit", "offset"}
    forum.refute("b", tid, "the opposite is published", EVIDENCE)
    assert [t["hypothesis_id"] for t in
            asyncio.run(call(query="ferritin"))["hypotheses"]] == [tid]  # struck, still there


def test_the_whole_board_and_the_whole_index_can_be_listed():
    """Guessing keywords is no way to learn what is on the board: both listings take the
    whole thing, newest first, a page at a time."""
    import asyncio

    from fastmcp import Client

    from forum import server

    ids = [new_thread(title=f"Hypothesis {i}") for i in range(3)]
    for i in range(3):
        forum.write_note("a", f"Note {i}", "what I read", EVIDENCE, ["GPX4"])

    async def call(tool, **args):
        async with Client(server.mcp) as c:
            return (await c.call_tool(tool, args)).data

    whole = asyncio.run(call("list_hypotheses"))
    assert [t["hypothesis_id"] for t in whole["hypotheses"]] == ids[::-1]
    assert (whole["total"], whole["shown"], whole["offset"]) == (3, 3, 0)

    page = asyncio.run(call("list_hypotheses", limit=2))
    assert [t["hypothesis_id"] for t in page["hypotheses"]] == ids[::-1][:2]
    assert (page["total"], page["shown"]) == (3, 2)  # a page says how much it is not

    rest = asyncio.run(call("list_hypotheses", offset=2))
    assert [t["hypothesis_id"] for t in rest["hypotheses"]] == ids[::-1][2:]
    assert (rest["total"], rest["offset"]) == (3, 2)

    notes = asyncio.run(call("list_notes"))
    assert [n["title"] for n in notes["notes"]] == ["Note 2", "Note 1", "Note 0"]
    assert notes["total"] == 3
    assert asyncio.run(call("list_notes", limit=1, offset=1))["shown"] == 1
    assert asyncio.run(call("search_notes", query="read"))["total"] == 3

    forum.refute("b", ids[0], "the opposite is published", EVIDENCE)
    assert asyncio.run(call("list_hypotheses"))["total"] == 3  # struck ones are the board


def test_a_search_matches_every_word_of_a_hypothesis_and_of_a_note():
    """What a query matches is what the descriptions promise: the title, the body, the
    strikes and the tags of a hypothesis; the title, the writing, the findings and the
    tags of a note."""
    tid = forum.propose_hypothesis("a", "Iron storage", "NCOA4 drives SENTINEL "
                                   "ferritinophagy.", EVIDENCE, ["GPX4"])["thread_id"]
    forum.refute("b", tid, "Contradicted, OBJECTIONWORD.", EVIDENCE)
    forum.write_note("a", "A title", "Holds NOTEBODYWORD.", EVIDENCE, ["GCH1"])

    found = lambda q: [t["thread_id"] for t in forum.search_forum(q)]
    assert found("SENTINEL") == [tid]        # the claim
    assert found("OBJECTIONWORD") == [tid]   # a strike on it
    assert found("storage") == [tid]         # the title
    assert found("GPX4") == [tid]            # a tag
    assert found("nowhere") == []

    seen = lambda q: [n["note_id"] for n in forum.search_notes(q)]
    assert seen("NOTEBODYWORD") and seen("title") and seen("GCH1")
    assert seen("A finding")                 # a finding
    assert seen("nowhere") == []


def test_every_tool_says_what_it_answers():
    """A description that does not name what comes back sends an agent guessing: every
    writing tool names its answer, and every reading tool names the fields of a row."""
    import asyncio

    from fastmcp import Client

    from forum import server

    async def listed():
        async with Client(server.mcp) as c:
            return {t.name: t.description or "" for t in await c.list_tools()}

    tools = asyncio.run(listed())
    assert len(tools) == 12
    for name, said in (("propose_hypothesis", "{hypothesis_id, post_id, tags}"),
                       ("derive_hypothesis", "parent_id}"),
                       ("write_note", "{note_id, tags}"),
                       ("support", "support}"),
                       ("reject", "status}"),
                       ("refute", "status}"),
                       ("list_hypotheses", "{total, offset, shown, hypotheses}"),
                       ("search_hypotheses", "{total, offset, shown, hypotheses}"),
                       ("list_notes", "{total, offset, shown, notes}"),
                       ("search_notes", "{total, offset, shown, notes}"),
                       ("read_hypothesis", "posts, oldest first"),
                       ("read_note", "facts")):
        assert said in tools[name], f"{name} does not say it answers {said}"
    for strike in ("reject", "refute"):          # one strike is enough, and it says so
        assert "STRUCK the moment this answers" in tools[strike]


def test_support_is_an_endorsement_with_no_text_and_one_per_agent():
    tid = new_thread(author="a")
    assert forum.support("b", tid) == {"thread_id": tid, "support": 1}
    assert forum.support("b", tid)["support"] == 1   # twice by one agent is once
    assert forum.support("c", tid)["support"] == 2
    with pytest.raises(ForumError):
        forum.support("a", tid)                      # not your own
    with pytest.raises(ForumError):
        forum.support("nobody", tid)                 # only registered agents
    assert forum.search_forum("Lysosomal")[0]["support"] == 2
    assert forum.read_thread(tid)["support"] == 2
    assert forum.stats()["support"] == 2
    assert [p["kind"] for p in forum.read_thread(tid)["posts"]] == ["claim"]  # it is not a post
    forum.refute("z", tid, "the opposite is published", EVIDENCE)
    with pytest.raises(ForumError) as refused:       # a struck hypothesis cannot be endorsed
        forum.support("me", tid)
    assert "STRUCK" in str(refused.value) and f"derive_hypothesis(parent_id={tid})" in str(refused.value)


def test_an_old_database_is_rebuilt_with_the_new_words(tmp_path, monkeypatch):
    import sqlite3
    old = tmp_path / "old.db"
    conn = sqlite3.connect(old)
    conn.executescript(forum.SCHEMA.replace(
        "'STANDING', 'STRUCK'", "'OPEN', 'CLOSED'").replace("DEFAULT 'STANDING'", "DEFAULT 'OPEN'"))
    conn.executescript("""
        INSERT INTO threads (id, title, author, status, created_at, updated_at, tags)
            VALUES (1, 'Alive', 'a', 'OPEN', '2026', '2026', '["GPX4"]'),
                   (2, 'Dead', 'b', 'CLOSED', '2026', '2026', '["GPX4"]');
    """)
    conn.commit(); conn.close()
    monkeypatch.setenv("FORUM_DB", str(old))
    forum.init_db()
    forum.init_db()  # twice: harmless
    assert {t["thread_id"]: t["status"] for t in forum.search_forum()} == {
        1: "STANDING", 2: "STRUCK"}
    forum.add_agents([{"agent_id": "c", "display_name": "C"}])
    assert forum.support("c", 1)["support"] == 1     # and the rebuilt table still writes


def test_a_note_is_a_hypothesis_in_shape_and_on_no_board():
    note = forum.write_note("a", "What I read about ferritinophagy", "Nothing here clears "
                            "the bar.", EVIDENCE, ["GPX4", "ferritinophagy"])
    assert note == {"note_id": 1, "tags": ["GPX4", "ferritinophagy"]}
    with pytest.raises(ForumError):
        forum.write_note("nobody", "t", "body", EVIDENCE, ["GPX4"])   # registered agents only
    with pytest.raises(ForumError):
        forum.write_note("a", "t", "body", [], ["GPX4"])              # a fact needs a source
    tid = new_thread(title="Ferritinophagy")
    assert [t["thread_id"] for t in forum.search_forum("ferritinophagy")] == [tid]  # not searched
    # a note's tags reach the arriving agent, or a note on ground no hypothesis covers
    # is written where nobody will look for it
    assert forum.tags() == ["ferritinophagy", "GPX4"]
    assert forum.stats()["threads_open"] == 1             # and it is not a hypothesis
    kept = forum.notes()[0]                               # we read them, agents never do
    assert (kept["title"], kept["author_name"], kept["tags"]) == (
        "What I read about ferritinophagy", "A", ["GPX4", "ferritinophagy"])
    assert kept["facts"] == EVIDENCE


def test_a_paper_tells_you_what_the_department_made_of_it():
    """The third way in: a PMID returns the hypotheses built on that paper and, apart, the
    notes that cite it. The key is the number, however it was written down."""
    kept = forum.propose_hypothesis("a", "Ferritinophagy sets the iron ceiling", "The claim.",
                                    [{"finding": "NCOA4 carries ferritin.",
                                      "sources": ["PMID:31341276"]}], ["NCOA4"])["thread_id"]
    forum.propose_hypothesis("b", "Something else entirely", "Another claim.",
                             [{"finding": "Unrelated.", "sources": ["PMID:99999999"]}], ["ACSL4"])
    forum.write_note("a", "Nothing clears the bar on iron", "What I read.",
                     [{"finding": "The same paper, read again.", "sources": ["pmid 31341276"]}],
                     ["NCOA4"])

    assert [t["thread_id"] for t in forum.search_forum(source="PMID:31341276")] == [kept]
    assert [t["thread_id"] for t in forum.search_forum(source="31341276")] == [kept]
    assert forum.search_forum(source="PMID:00000000") == []
    found = forum.search_notes(source="PMID:31341276")
    assert [n["note_id"] for n in found] == [1]
    assert "note" not in found[0]  # the title and its metadata, nothing more
    assert forum.read_note(1)["facts"][0]["finding"] == "The same paper, read again."


def test_notes_are_dug_through_by_title_and_read_one_by_one():
    """A long record needs paging and a reader: the search gives titles best match first,
    read_note gives the body."""
    for i in range(5):
        forum.write_note("a", f"Note {i} about lipid peroxidation", f"Body {i}.",
                         [{"finding": f"Finding {i}.", "sources": [f"PMID:1000000{i}"]}],
                         ["peroxidation"])
    forum.write_note("a", "A note about iron instead", "Iron body.",
                     [{"finding": "Iron finding.", "sources": ["PMID:20000000"]}], ["iron"])

    assert len(forum.search_notes(query="peroxidation")) == 5
    assert len(forum.search_notes(tag="iron")) == 1
    page = forum.search_notes(query="peroxidation", limit=2)
    rest = forum.search_notes(query="peroxidation", limit=2, offset=2)
    assert len(page) == len(rest) == 2
    assert not {n["note_id"] for n in page} & {n["note_id"] for n in rest}
    assert forum.read_note(page[0]["note_id"])["note"].startswith("Body ")
    with pytest.raises(forum.ForumError, match="no note 404"):
        forum.read_note(404)


def test_a_reader_takes_several_at_once():
    """Having scanned fifty titles, an agent opens the handful it wants in one call."""
    import asyncio

    from fastmcp import Client

    from forum import server

    
    one = new_thread(title="The first")
    two = new_thread(title="The second")
    forum.write_note("a", "A note", "Body.",
                     [{"finding": "A finding.", "sources": ["PMID:31341276"]}], ["GPX4"])

    async def call(name, args):
        async with Client(server.mcp) as c:
            return (await c.call_tool(name, args)).data

    got = asyncio.run(call("read_hypothesis", {"hypothesis_id": [one, two]}))
    assert [h["hypothesis_id"] for h in got] == [one, two]
    assert [n["note_id"] for n in asyncio.run(call("read_note", {"note_id": [1]}))] == [1]


def test_a_derived_hypothesis_names_the_strikes_it_answers():
    """A strike landing after the repair was written is not one the repair met, so the
    child shows the strikes it named and no others."""
    parent = new_thread(author="a", title="Parent")
    forum.refute("b", parent, "the opposite is published", EVIDENCE)
    first = strikes(parent)
    child = forum.derive_hypothesis("c", parent, first, "Child", "The whole claim again.",
                                    EVIDENCE, ["GPX4"])["thread_id"]
    forum.reject("z", parent, "and it was never a hypothesis")  # arrives after the repair

    killed = forum.read_thread(child)["derived_from"]["killed_by"]
    assert [k["post_id"] for k in killed] == first          # the late strike is not shown
    assert len(strikes(parent)) == 2                        # though the parent has both

    later = forum.derive_hypothesis("c", parent, strikes(parent), "Later child",
                                    "Answers both.", EVIDENCE, ["GPX4"])["thread_id"]
    assert [k["kind"] for k in forum.read_thread(later)["derived_from"]["killed_by"]] == \
        ["refute", "reject"]

    for bad in ([], None, [999], [first[0], 999], "19", [True]):
        with pytest.raises(ForumError, match="answers|post_id"):
            forum.derive_hypothesis("c", parent, bad, "No", "claim", EVIDENCE, ["GPX4"])
