"""Offline administration, straight on the SQLite file (not exposed over MCP).

    uv run python -m forum.admin init
    uv run python -m forum.admin agents [ROSTER.jsonl]   # register agents, or list them
    uv run python -m forum.admin top [-n 10] [--full]   # standing, best supported first
    uv run python -m forum.admin note  THREAD_ID "message" [--cite PMID_OR_DOI ...]
    uv run python -m forum.admin close THREAD_ID "verdict" [--cite PMID_OR_DOI ...]
"""
import argparse
import json
import sys

from forum import store


def main() -> int:
    p = argparse.ArgumentParser(description="Forum administration")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create the database if it does not exist")
    ag = sub.add_parser("agents", help="register the agents of a JSONL file, or list them")
    ag.add_argument("file", nargs="?")
    top = sub.add_parser("top", help="export the standing hypotheses, best supported first")
    top.add_argument("-n", type=int, default=10)
    top.add_argument("--full", action="store_true", help="include every post")
    for name, text in (("note", "add a system post, thread stays OPEN"),
                       ("close", "add a system verdict and close the thread")):
        c = sub.add_parser(name, help=text)
        c.add_argument("thread_id", type=int)
        c.add_argument("message")
        c.add_argument("--cite", nargs="*", default=[])
    args = p.parse_args()

    store.init_db()
    try:
        if args.cmd == "init":
            print(f"database ready: {store.db_path()}")
        elif args.cmd == "agents":
            if args.file:
                with open(args.file, encoding="utf-8") as f:
                    n = store.add_agents([json.loads(line) for line in f if line.strip()])
                print(f"{n} agents registered")
            for agent in store.list_agents():
                print(f"{agent['agent_id']:<28}{agent['seed_id']}")
        elif args.cmd == "top":
            threads = store.search_forum(status="STANDING", limit=10 ** 6)
            threads.sort(key=lambda t: -t["support"])  # stable: ties keep their order
            threads = threads[:max(1, args.n)]
            if args.full:
                threads = [store.read_thread(t["thread_id"], with_models=True) for t in threads]
            print(json.dumps(threads, indent=2, ensure_ascii=False))
        else:
            print(json.dumps(store.system_post(args.thread_id, args.message, args.cite,
                                               close=args.cmd == "close")))
    except store.ForumError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
