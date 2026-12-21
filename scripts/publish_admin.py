"""Offline, one-way migration and explicit rebinding. Never invoke v1 writers after bootstrap."""
import argparse
import json
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.publish_binding import PublishError, rebind
from api.publish_transactions import bootstrap


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("bootstrap", allow_abbrev=False)
    bind = commands.add_parser("rebind-txn-dir", allow_abbrev=False)
    for cmd in (init, bind):
        cmd.add_argument("--base-dir", required=True, type=Path)
    group = init.add_mutually_exclusive_group(required=True)
    group.add_argument("--seed-ontology", type=Path)
    group.add_argument("--seed-mode", choices=["empty"])
    bind.add_argument("--from", dest="source", required=True, type=Path)
    bind.add_argument("--to", dest="target", required=True, type=Path)
    bind.add_argument("--abort", action="store_true")
    args = parser.parse_args(argv)
    try:
        base = args.base_dir.absolute()
        if args.command == "bootstrap":
            result = bootstrap(base, seed_ontology=args.seed_ontology, seed_mode=args.seed_mode)
        else:
            rebind(base, args.source, args.target, abort=args.abort)
            result = dict(status="aborted" if args.abort else "rebound")
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        code = str(exc) if isinstance(exc, PublishError) else "publish_admin_failed"
        print(json.dumps(dict(status="blocked", code=code)))
        return 1


if __name__ == "__main__":
    sys.exit(main())
