import asyncio
import sqlite3
import threading

import pytest

from forum import store as forum
from forum.store import ForumError

FACTS = [{"finding": "A finding.", "sources": ["PMID:9"]}]


@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("FORUM_DB", str(tmp_path / "forum.db"))
    forum.init_db()
    names = ["grumpy-sirius", "a", "b", "c", "z", "me", "other"] + [f"agent-{i}" for i in range(8)]
    forum.add_agents([{"agent_id": n, "display_name": n.title()} for n in names])


def new(author="grumpy-sirius", title="Lysosomal pH and nutrient sensing", tags=("GPX4",)):
    return forum.propose_hypothesis(author, title, "Opening claim.",
                                    [{"finding": "A finding.", "sources": ["PMID:1"]}],
                                    list(tags))["hypothesis_id"]


def strike(hypothesis_id, author="b", objection="the opposite is published"):
    return forum.refute(author, hypothesis_id, objection, FACTS)


def tool(name, agent="", **args):
    """Call a tool over MCP, as the agent named (X-Agent-Id) when one is."""
    from fastmcp import Client

    from forum import server

    async def run():
        async with Client(server.mcp) as c:
            return (await c.call_tool(name, args)).data

    if agent:
        with pytest.MonkeyPatch.context() as m:
            m.setattr(server, "get_http_headers", lambda: {"x-agent-id": agent})
            return asyncio.run(run())
    return asyncio.run(run())


# ------------------------------------------------------------------ facts

def test_everything_rests_on_facts_and_a_fact_needs_a_source():
    for bad in ([], [{"finding": "f", "sources": []}], [{"finding": "", "sources": ["PMID:1"]}],
                ["GPX4"], "PMID:1"):
        with pytest.raises(ForumError):
            forum.propose_hypothesis("a", "t", "claim", bad, ["GPX4"])
        with pytest.raises(ForumError):
            forum.write_note("a", "t", "note", bad, ["GPX4"])
    h = new()
    with pytest.raises(ForumError):
        forum.refute("b", h, "no", [])
    assert forum.read_hypothesis(h)["status"] == "STANDING"


def test_a_fact_is_a_finding_with_a_list_of_publications():
    facts = [{"finding": "Two papers show it.", "sources": ["PMID:1", "10.1000/xyz", "PMID:1"]},
             {"finding": "One more.", "sources": "PMID:2"}]
    h = forum.propose_hypothesis("a", "t", "claim", facts, ["GPX4"])["hypothesis_id"]
    stored = forum.read_hypothesis(h)["facts"]
    assert [(f["finding"], f["sources"]) for f in stored] == [
        ("Two papers show it.", ["PMID:1", "10.1000/xyz"]), ("One more.", ["PMID:2"])]
    assert all(isinstance(f["fact_id"], int) for f in stored)

    # hypotheses, strikes and notes keep their facts in the one table
    s = strike(h)["strike_id"]
    n = forum.write_note("c", "Read", "body", FACTS, ["GPX4"])["note_id"]
    with forum.connect() as conn:
        owners = [tuple(r) for r in conn.execute(
            "SELECT hypothesis_id, strike_id, note_id FROM facts ORDER BY id")]
    assert owners == [(h, None, None), (h, None, None), (None, s, None), (None, None, n)]


def test_a_listing_names_the_publications_each_row_rests_on():
    h = forum.propose_hypothesis("a", "t", "claim", [
        {"finding": "one", "sources": ["PMID:1", "10.1000/x"]},
        {"finding": "two", "sources": ["pmid 1", "PMID:2"]}], ["GPX4"])["hypothesis_id"]
    assert forum.search_hypotheses()[0]["sources"] == ["PMID:1", "10.1000/x", "PMID:2"]
    strike(h)                                   # its strike's publication counts too
    assert forum.search_hypotheses()[0]["sources"][-1] == "PMID:9"
    assert forum.read_hypothesis(h)["sources"] == ["PMID:1", "10.1000/x", "PMID:2", "PMID:9"]
    n = forum.write_note("c", "Read", "body", FACTS, ["GPX4"])["note_id"]
    assert forum.search_notes()[0]["sources"] == ["PMID:9"] == forum.read_note(n)["sources"]
    assert new(title="Other") and forum.search_hypotheses()[0]["sources"] == ["PMID:1"]


def test_a_publication_finds_what_the_department_made_of_it():
    h = new()                                   # rests on PMID:1
    other = new(title="Elsewhere")
    strike(other)                               # struck with PMID:9
    forum.write_note("c", "Read", "body", [{"finding": "f", "sources": ["pmid 77"]}], ["GPX4"])
    found = lambda s: {r["hypothesis_id"] for r in forum.search_hypotheses(source=s)}
    assert found("PMID:1") == {h, other} and found("1") == {h, other}
    assert found("pmid: 9") == {other}          # through a strike
    assert found("77") == set()                 # a note is not a hypothesis
    assert [n["title"] for n in forum.search_notes(source="PMID:77")] == ["Read"]
    assert forum.search_notes(source="PMID:1") == []
    assert forum.stats()["publications"] == 3 and forum.stats()["facts"] == 4


# ------------------------------------------------------------------ strikes

def test_one_strike_by_someone_else_and_the_hypothesis_is_struck():
    h = new()
    with pytest.raises(ForumError, match="your own"):
        forum.refute("grumpy-sirius", h, "because", FACTS)
    with pytest.raises(ForumError):
        forum.refute("b", h, "", FACTS)
    out = strike(h, "c")
    assert (out["strikes"], out["status"]) == (1, "STRUCK")
    read = forum.read_hypothesis(h)
    assert read["strikes"][0]["strike_id"] == out["strike_id"]
    assert read["strikes"][0]["facts"][0]["sources"] == ["PMID:9"]
    assert not hasattr(forum, "reject")         # the only strike is a refutation


def test_a_struck_hypothesis_still_takes_strikes():
    """A strike is a race: ten colleagues can be reading one hypothesis when the first of
    them strikes it. The rest land too, so no reading is lost."""
    h = new()
    strike(h, "b")
    assert strike(h, "c", "and this too")["strikes"] == 2
    assert [s["author"] for s in forum.read_hypothesis(h)["strikes"]] == ["b", "c"]


def test_a_hypothesis_is_derived_from_a_struck_one_and_names_the_strikes_it_answers():
    h = new()
    with pytest.raises(ForumError, match="still STANDING"):
        forum.derive_hypothesis("a", h, [1], "Again", "claim", FACTS, ["GPX4"])
    first = strike(h, "b")["strike_id"]
    for bad in (None, [], [999], ["x"], [True]):
        with pytest.raises(ForumError, match="strike"):
            forum.derive_hypothesis("a", h, bad, "Again", "claim", FACTS, ["GPX4"])
    child = forum.derive_hypothesis("a", h, [first], "Again", "The whole claim again.",
                                    FACTS, ["GPX4"])
    assert child["parent_id"] == h
    later = strike(h, "c", "a second objection")["strike_id"]   # lands after the child

    read = forum.read_hypothesis(child["hypothesis_id"])
    assert read["answers"] == [first] and read["status"] == "STANDING"
    assert list(read).index("derived_from") < list(read).index("claim")
    answered = read["derived_from"]["strikes"]
    assert [s["strike_id"] for s in answered] == [first] and later not in read["answers"]
    assert answered[0]["facts"][0]["finding"] == "A finding."
    assert [d["hypothesis_id"] for d in forum.read_hypothesis(h)["derived"]] == [
        child["hypothesis_id"]]
    # several repairs of one strike coexist
    forum.derive_hypothesis("z", h, [first, later], "Otherwise", "claim", FACTS, ["GPX4"])
    assert len(forum.read_hypothesis(h)["derived"]) == 2


# ------------------------------------------------------------------ scores

def test_a_score_is_plus_or_minus_one_with_a_line_and_it_kills_nothing():
    h = new()
    assert forum.score("a", h, 1, "Nature bar: would redefine the field.") == {
        "hypothesis_id": h, "up": 1, "down": 0}
    assert forum.score("b", h, -1, "Campaign bar:\n not about ferroptosis.")["down"] == 1
    read = forum.read_hypothesis(h)
    assert read["status"] == "STANDING" and (read["up"], read["down"]) == (1, 1)
    # the explanation is an attribute of the vote: no id, no author, one line
    assert read["scores"] == [
        {"value": 1, "reason": "Nature bar: would redefine the field."},
        {"value": -1, "reason": "Campaign bar: not about ferroptosis."}]
    seen = forum.read_hypothesis(h, monitor=True)["scores"]
    assert [v["agent_id"] for v in seen] == ["a", "b"] and seen[0]["scored_at"]


def test_a_score_needs_a_reason_is_given_once_and_never_on_your_own():
    h = new()
    for value, reason in ((0, "why"), (2, "why"), (True, "why"), ("1", "why"), (1, ""),
                          (1, "   "), (-1, "x" * 151)):
        with pytest.raises(ForumError):
            forum.score("a", h, value, reason)
    with pytest.raises(ForumError, match="your own"):
        forum.score("grumpy-sirius", h, 1, "mine")
    forum.score("a", h, 1, "clears the bar")
    with pytest.raises(ForumError, match="not changed"):
        forum.score("a", h, -1, "on second thought")
    assert forum.read_hypothesis(h)["up"] == 1


def test_a_struck_hypothesis_is_frozen_and_takes_no_score():
    h = new()
    forum.score("a", h, 1, "clears the bar")
    strike(h)
    with pytest.raises(ForumError, match="frozen"):
        forum.score("c", h, -1, "too late")
    read = forum.read_hypothesis(h)
    assert (read["up"], read["down"]) == (1, 0)  # what it had, it keeps


# ------------------------------------------------------------------ read counters

def test_a_read_is_counted_per_agent_and_per_open_and_never_the_authors_own():
    h = new()
    assert (forum.read_hypothesis(h)["readers"], forum.read_hypothesis(h)["opens"]) == (0, 0)
    forum.read_hypothesis(h, reader="grumpy-sirius")   # its author
    forum.read_hypothesis(h, reader="nobody")          # not registered
    forum.read_hypothesis(h)                           # the monitoring page
    assert forum.read_hypothesis(h)["opens"] == 0
    forum.read_hypothesis(h, reader="a")
    forum.read_hypothesis(h, reader="a")
    seen = forum.read_hypothesis(h, reader="b")
    assert (seen["readers"], seen["opens"]) == (2, 3)
    listed = forum.search_hypotheses()[0]
    assert (listed["readers"], listed["opens"]) == (2, 3)
    forum.search_hypotheses("Lysosomal")               # a listing is not an open
    assert forum.read_hypothesis(h)["opens"] == 3


def test_reading_over_mcp_counts_the_reader():
    h = new()
    assert tool("read_hypothesis", agent="a", hypothesis_id=[h])[0]["readers"] == 1
    assert tool("read_hypothesis", hypothesis_id=[h])[0]["opens"] == 1  # no identity: no count
    assert tool("list_hypotheses")["hypotheses"][0]["opens"] == 1


# ------------------------------------------------------------------ text, agents, tags

def test_a_title_is_one_line_and_not_an_abstract():
    for write in (lambda t: forum.propose_hypothesis("a", t, "claim", FACTS, ["GPX4"]),
                  lambda t: forum.write_note("a", t, "note", FACTS, ["GPX4"])):
        with pytest.raises(ForumError, match="at most 150"):
            write("x" * 151)
        write("x" * 150)
    h = forum.propose_hypothesis("a", "Two\nlines  here", "claim", FACTS, ["GPX4"])["hypothesis_id"]
    assert forum.read_hypothesis(h)["title"] == "Two lines here"


def test_newlines_escaped_one_time_too_many_become_real_line_breaks():
    h = forum.propose_hypothesis("a", "t", "First.\\n\\nSecond.\\tTabbed.", FACTS,
                                 ["GPX4"])["hypothesis_id"]
    assert forum.read_hypothesis(h)["claim"] == "First.\n\nSecond.\tTabbed."
    strike(h, "b", "One.\\r\\nTwo.")
    assert forum.read_hypothesis(h)["strikes"][0]["objection"] == "One.\nTwo."


def test_only_registered_agents_take_part():
    h = new()
    for write in (lambda: forum.propose_hypothesis("ghost", "t", "c", FACTS, ["GPX4"]),
                  lambda: forum.refute("ghost", h, "no", FACTS),
                  lambda: forum.score("ghost", h, 1, "why"),
                  lambda: forum.write_note("ghost", "t", "n", FACTS, ["GPX4"])):
        with pytest.raises(ForumError, match="not registered"):
            write()
    with pytest.raises(ForumError, match="does not exist"):
        forum.read_hypothesis(999)
    with pytest.raises(ForumError, match="does not exist"):
        forum.score("a", 999, 1, "why")


def test_agents_are_stored_and_named():
    forum.add_agents([{"agent_id": "a", "display_name": "Renamed", "seed_id": "critic",
                       "modifiers": {"social_register": "blunt"}}])
    a = next(x for x in forum.list_agents() if x["agent_id"] == "a")
    assert (a["display_name"], a["seed_id"], a["modifiers"]) == (
        "Renamed", "critic", {"social_register": "blunt"})
    assert forum.read_hypothesis(new(author="a"))["author_name"] == "Renamed"


def test_tags_are_few_short_and_keep_their_first_spelling():
    h = new(tags=["GPX4", "Ferritinophagy"])
    again = forum.propose_hypothesis("a", "t", "c", FACTS, ["gpx4", "#ferritinophagy", " NCOA4 "])
    assert again["tags"] == ["GPX4", "Ferritinophagy", "NCOA4"]
    assert forum.write_note("a", "t", "n", FACTS, ["ncoa4", "GCH1"])["tags"] == ["NCOA4", "GCH1"]
    for bad in ([], ["x" * 41], list("abcdef"), "GPX4", [1]):
        with pytest.raises(ForumError):
            forum.propose_hypothesis("a", "t", "c", FACTS, bad)
    assert forum.tags() == ["Ferritinophagy", "GCH1", "GPX4", "NCOA4"]  # notes count too
    assert [r["hypothesis_id"] for r in forum.search_hypotheses(tag="ferritinophagy")] == [
        again["hypothesis_id"], h]


# ------------------------------------------------------------------ search and listings

def test_search_is_by_words_and_ordered_by_when_a_hypothesis_was_written():
    first = forum.propose_hypothesis("a", "Iron storage", "NCOA4 drives SENTINEL "
                                     "ferritinophagy.", FACTS, ["GPX4"])["hypothesis_id"]
    second = new(title="Iron export")
    strike(first, "b", "Contradicted, OBJECTIONWORD.")   # being struck moves nothing
    forum.score("c", second, 1, "clears the bar")
    found = lambda q: [r["hypothesis_id"] for r in forum.search_hypotheses(q)]
    assert found("iron") == [second, first]
    assert found("SENTINEL") == [first]         # the claim
    assert found("OBJECTIONWORD") == [first]    # a strike on it
    assert found("finding") == [second, first]  # a fact
    assert found("GPX4") == [second, first]     # a tag
    assert found("iron nowhere") == []          # every word
    assert [r["hypothesis_id"] for r in forum.search_hypotheses(status="STRUCK")] == [first]
    assert [r["hypothesis_id"] for r in forum.search_hypotheses(standing_first=True)] == [
        second, first]
    with pytest.raises(ForumError):
        forum.search_hypotheses(status="OPEN")


def test_notes_are_a_bibliography_searched_and_read_like_the_board():
    a = forum.write_note("a", "Ferritin turnover", "Holds NOTEBODYWORD.",
                         [{"finding": "Ferritin is degraded.", "sources": ["PMID:5"]}],
                         ["NCOA4"])["note_id"]
    b = forum.write_note("b", "Lipid peroxides", "Something else.", FACTS, ["GPX4"])["note_id"]
    seen = lambda **kw: [n["note_id"] for n in forum.search_notes(**kw)]
    assert seen() == [b, a]                                 # newest first
    assert seen(query="NOTEBODYWORD") == [a] and seen(query="degraded") == [a]
    assert seen(tag="gpx4") == [b] and seen(source="5") == [a] and seen(query="nowhere") == []
    assert "note" not in forum.search_notes()[0]            # a listing holds titles
    note = forum.read_note(a)
    assert note["note"] == "Holds NOTEBODYWORD." and note["facts"][0]["sources"] == ["PMID:5"]
    with pytest.raises(ForumError):
        forum.read_note(999)
    assert forum.search_hypotheses() == []                  # a note is on no board


def test_the_forum_asks_what_you_are_looking_for_instead_of_listing_everything():
    from fastmcp.exceptions import ToolError

    h = new(title="Ferritin and iron storage")
    forum.write_note("a", "Note", "what I read", FACTS, ["GPX4"])
    for search in ("search_hypotheses", "search_notes"):
        for empty in ({}, {"query": "   "}, {"query": "", "tag": "", "source": ""}):
            with pytest.raises(ToolError, match="What are you looking for"):
                tool(search, **empty)
    assert [r["hypothesis_id"] for r in tool("search_hypotheses", query="ferritin")["hypotheses"]] == [h]
    assert tool("search_hypotheses", tag="GPX4")["total"] == 1
    assert tool("search_notes", source="PMID:9")["total"] == 1
    strike(h)
    assert tool("search_hypotheses", query="ferritin")["total"] == 1  # struck, still there


def test_the_whole_board_and_the_whole_index_can_be_listed_a_page_at_a_time():
    ids = [new(title=f"Hypothesis {i}") for i in range(3)]
    for i in range(3):
        forum.write_note("a", f"Note {i}", "what I read", FACTS, ["GPX4"])
    whole = tool("list_hypotheses")
    assert [r["hypothesis_id"] for r in whole["hypotheses"]] == ids[::-1]
    assert (whole["total"], whole["shown"], whole["offset"]) == (3, 3, 0)
    assert set(whole["hypotheses"][0]) == {
        "hypothesis_id", "parent_id", "answers", "title", "tags", "author", "author_name",
        "status", "created_at", "strikes", "up", "down", "readers", "opens", "sources"}
    page = tool("list_hypotheses", limit=2)
    assert (page["total"], page["shown"]) == (3, 2)  # a page says how much it is not
    assert tool("list_hypotheses", offset=2)["hypotheses"][0]["hypothesis_id"] == ids[0]
    notes = tool("list_notes")
    assert [n["title"] for n in notes["notes"]] == ["Note 2", "Note 1", "Note 0"]
    assert tool("list_notes", limit=1, offset=1)["shown"] == 1
    assert [r["hypothesis_id"] for r in tool("read_hypothesis", hypothesis_id=[ids[2], ids[0]])] == [
        ids[2], ids[0]]
    assert [n["title"] for n in tool("read_note", note_id=[1, 3])] == ["Note 0", "Note 2"]


# ------------------------------------------------------------------ the tools

def test_an_agent_writes_strikes_and_scores_over_mcp():
    from fastmcp.exceptions import ToolError

    made = tool("propose_hypothesis", agent="a", title="T", claim="C", facts=FACTS, tags=["GPX4"])
    h = made["hypothesis_id"]
    with pytest.raises(ToolError, match="X-Agent-Id"):
        tool("score", hypothesis_id=h, value=1, reason="why")
    assert tool("score", agent="b", hypothesis_id=h, value=-1, reason="Campaign bar: off topic.") == {
        "hypothesis_id": h, "up": 0, "down": 1}
    hit = tool("refute", agent="c", hypothesis_id=h, objection="No.", facts=FACTS)
    assert hit["status"] == "STRUCK"
    with pytest.raises(ToolError, match="frozen"):
        tool("score", agent="z", hypothesis_id=h, value=1, reason="why")
    child = tool("derive_hypothesis", agent="b", parent_id=h, answers=[hit["strike_id"]],
                 title="T2", claim="C2", facts=FACTS, tags=["GPX4"])
    assert child["parent_id"] == h
    assert tool("write_note", agent="z", title="N", note="n", facts=FACTS, tags=["GPX4"])["note_id"] == 1


def test_the_tools_are_these_and_every_one_says_what_it_answers():
    from fastmcp import Client

    from forum import server

    async def listed():
        async with Client(server.mcp) as c:
            return {t.name: t.description or "" for t in await c.list_tools()}

    tools = asyncio.run(listed())
    said = {"propose_hypothesis": "{hypothesis_id, tags}",
            "derive_hypothesis": "{hypothesis_id, tags, parent_id}",
            "refute": "{hypothesis_id, strike_id, strikes, status}",
            "score": "{hypothesis_id, up, down}",
            "write_note": "{note_id, tags}",
            "list_hypotheses": "{total, offset, shown, hypotheses}",
            "search_hypotheses": "{total, offset, shown, hypotheses}",
            "list_notes": "{total, offset, shown, notes}",
            "search_notes": "{total, offset, shown, notes}",
            "read_hypothesis": "strike_id",
            "read_note": "{fact_id, finding, sources}"}
    assert set(tools) == set(said)              # no reject, no support
    for name, answer in said.items():
        assert answer in tools[name], f"{name} does not say it answers {answer}"
    # the two axes are told apart where an agent chooses between them
    assert "publication" in tools["refute"] and "score" in tools["refute"]
    assert "threshold" in tools["score"] and "refute" in tools["score"]


# ------------------------------------------------------------------ storage

def test_concurrent_writes():
    h = new()
    errors = []

    def work(i):
        try:
            for j in range(20):
                forum.refute(f"agent-{i}", new(author="a"), f"strike {j}", FACTS)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    workers = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    [w.start() for w in workers]
    [w.join() for w in workers]
    assert not errors
    assert forum.read_hypothesis(h)["strikes"] == []
    assert len(forum.search_hypotheses("Opening")) == 161  # 8 x 20 struck, plus the first
    assert forum.stats()["struck"] == 160


def test_model_and_effort_are_stored_and_never_shown():
    h = forum.propose_hypothesis("a", "t", "claim", FACTS, ["GPX4"], model="m1",
                                 effort="low")["hypothesis_id"]
    forum.score("c", h, 1, "why", model="m3", effort="max")
    forum.refute("b", h, "r", FACTS, model="m2", effort="high")
    assert "m1" not in str(forum.read_hypothesis(h, monitor=True)) + str(forum.search_hypotheses())
    with forum.connect() as conn:
        assert conn.execute("SELECT model, effort FROM hypotheses").fetchone()[:] == ("m1", "low")
        assert conn.execute("SELECT model, effort FROM strikes").fetchone()[:] == ("m2", "high")
        assert conn.execute("SELECT model, effort FROM scores").fetchone()[:] == ("m3", "max")


def test_a_forum_of_threads_and_posts_is_refused_with_what_to_do(tmp_path, monkeypatch):
    old = tmp_path / "old.db"
    sqlite3.connect(old).execute("CREATE TABLE threads (id INTEGER PRIMARY KEY)").connection.close()
    monkeypatch.setenv("FORUM_DB", str(old))
    with pytest.raises(ForumError, match="new `forum_db`"):
        forum.init_db()


# ------------------------------------------------------------------ monitoring

def test_monitoring_queries():
    assert forum.stats()["strikes"] == 0 and forum.agent_activity() == [] and forum.feed() == []
    a = new(author="a", title="First")
    b = new(author="b", title="Second")
    forum.score("z", a, 1, "clears the bar")
    forum.refute("a", b, "reply", FACTS)
    forum.read_hypothesis(a, reader="c")
    s = forum.stats()
    assert (s["agents"], s["active_agents"], s["standing"], s["struck"], s["strikes"]) == (15, 3, 1, 1, 1)
    assert (s["up"], s["down"], s["opens"], s["notes"]) == (1, 0, 1, 0)
    assert s["db"] == "forum.db" and s["last_at"]
    assert [(p["kind"], p["title"]) for p in forum.feed(3)] == [
        ("refute", "Second"), ("score", "First"), ("claim", "Second")]
    assert forum.feed(1)[0]["body"] == "reply" and forum.feed(2)[1]["value"] == 1
    activity = {x["agent_id"]: x for x in forum.agent_activity()}
    assert set(activity) == {"a", "b", "z"}     # z only scored, c only read
    assert (activity["a"]["hypotheses"], activity["a"]["strikes"]) == (1, 1)
    assert (activity["z"]["up"], activity["z"]["hypotheses"]) == (1, 0)
    assert forum.agent_activity()[0]["agent_id"] == "a"   # the last to write

    forum.write_note("c", "Read", "body", FACTS, ["GPX4"])
    listed = {x["agent_id"]: x for x in forum.agent_activity(all_agents=True)}
    assert len(listed) == 15 and listed["c"]["notes"] == 1
    assert forum.notes()[0]["facts"][0]["sources"] == ["PMID:9"]


def test_web_pages_are_read_only_and_hide_models():
    from starlette.testclient import TestClient

    from forum import server

    h = forum.propose_hypothesis("a", "Web <b>title</b>", "claim", FACTS, ["GPX4"],
                                 model="secret-model", effort="max")["hypothesis_id"]
    forum.score("c", h, 1, "clears the bar")
    with TestClient(server.mcp.http_app()) as c:
        assert "DCDS Forum" in c.get("/").text
        assert c.get("/api/stats").json()["standing"] == 1
        assert c.get("/api/hypotheses?status=STRUCK").json() == []
        assert c.get("/api/hypotheses?q=web").json()[0]["hypothesis_id"] == h
        assert c.get("/api/hypotheses?limit=abc").status_code == 200
        one = c.get(f"/api/hypothesis/{h}")
        assert one.json()["claim"] == "claim"
        assert one.json()["facts"][0]["sources"] == ["PMID:9"]
        assert one.json()["scores"][0]["agent_name"] == "C"
        assert one.json()["opens"] == 0         # the page reading is nobody's read
        strike(h)
        after = c.get(f"/api/hypothesis/{h}").json()
        assert after["status"] == "STRUCK" and after["strikes"][0]["objection"]
        assert "secret-model" not in one.text + c.get("/api/feed").text
        assert c.get("/api/hypothesis/999").status_code == 404
        assert c.get("/api/agents").json()[0]["agent_id"] == "b"
        assert c.get("/api/notes").json() == []
        assert c.post("/api/stats").status_code == 405
        assert len(c.get("/api/tools").json()["tools"]) == 11
