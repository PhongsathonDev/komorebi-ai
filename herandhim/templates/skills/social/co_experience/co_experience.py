#!/usr/bin/env python3
"""CLI helper for Co-Experience sessions (Focus Buddy / Watch & Listen Together)."""

from __future__ import annotations

import argparse
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_focus = sub.add_parser("start-focus", help="Start a body-doubling focus round")
    p_focus.add_argument("--session-id", default="default")
    p_focus.add_argument("--title", default="Focus Session")
    p_focus.add_argument("--minutes", type=int, default=25)
    p_focus.add_argument("--notes", default="")

    p_watch = sub.add_parser("start-watch", help="Start watching something together")
    p_watch.add_argument("--session-id", default="default")
    p_watch.add_argument("--title", default="Movie Night")
    p_watch.add_argument("--minutes", type=int, default=90)
    p_watch.add_argument("--notes", default="")

    p_listen = sub.add_parser("start-listen", help="Start listening to music together")
    p_listen.add_argument("--session-id", default="default")
    p_listen.add_argument("--title", default="Shared Playlist")
    p_listen.add_argument("--minutes", type=int, default=45)
    p_listen.add_argument("--notes", default="")

    p_status = sub.add_parser("status", help="Show active co-experience session")
    p_status.add_argument("--session-id", default="default")

    p_stop = sub.add_parser("stop", help="Stop active co-experience session")
    p_stop.add_argument("--session-id", default="default")

    args = parser.parse_args()

    try:
        from herandhim.core.co_experience import CoExperienceStore
    except ImportError as exc:
        print(f"Error: herandhim not importable ({exc})", file=sys.stderr)
        return 1

    store = CoExperienceStore()
    if args.cmd == "start-focus":
        s = store.start_focus(args.session_id, title=args.title, duration_minutes=args.minutes, notes=args.notes)
        print(f"Started focus round #{s.round_num}: '{s.title}' ({s.duration_minutes}m, check-in at {s.check_in_at})")
    elif args.cmd == "start-watch":
        s = store.start_media_party(args.session_id, mode="watch_party", title=args.title, duration_minutes=args.minutes, notes=args.notes)
        print(f"Started watch party: '{s.title}' ({s.duration_minutes}m)")
    elif args.cmd == "start-listen":
        s = store.start_media_party(args.session_id, mode="listen_party", title=args.title, duration_minutes=args.minutes, notes=args.notes)
        print(f"Started listening session: '{s.title}' ({s.duration_minutes}m)")
    elif args.cmd == "status":
        s = store.get_active(args.session_id)
        if s is None:
            print("No active co-experience session.")
        else:
            print(f"Active {s.mode}: '{s.title}' (round {s.round_num}, check_in_at={s.check_in_at})")
    elif args.cmd == "stop":
        s = store.end_session(args.session_id)
        if s is None:
            print("No active co-experience session to stop.")
        else:
            print(f"Ended {s.mode}: '{s.title}'")
    return 0


if __name__ == "__main__":
    sys.exit(main())
