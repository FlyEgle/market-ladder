"""Command line for the local A-share review and monitoring workbench."""

import argparse
import sys


REVIEW = ("refresh", "backfill", "rotation-backfill", "render", "details", "push", "watch", "watch-export", "seats-rebuild")
SPRITE = ("prepare", "run", "serve", "replay", "cards")


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(prog="market_ladder", description=__doc__)
    parser.add_argument("command", choices=(*REVIEW, *SPRITE, "catalyst", "stock-detail","limit-radar","maintain","qualification-collect","reasons-collect"))
    front = args[:1] if args else ["--help"]
    command = parser.parse_args(front).command
    if command in REVIEW:
        from market_ladder.review import commands
        from market_ladder.review.collector import ArchiveDeferred, NonTradingDay

        try:
            commands.main(args)
        except ArchiveDeferred as error:
            commands.LOG.warning("%s", error)
            raise SystemExit(75) from None
        except NonTradingDay as error:
            commands.LOG.info("%s", error)
            raise SystemExit(76) from None
    elif command in SPRITE:
        from market_ladder.sprite import commands

        try:
            commands.main(args)
        except (RuntimeError, ValueError, OSError) as error:
            raise SystemExit(str(error)) from None
    elif command == "reasons-collect":
        from market_ladder.workbench.reason_jobs import main as collect_reasons
        collect_reasons(args[1:])
    elif command == "qualification-collect":
        from market_ladder.workbench.qualification_jobs import main as collect_qualification
        collect_qualification(args[1:])
    elif command == "maintain":
        from market_ladder.core.retention import main as maintain
        maintain(args[1:])
    elif command == "limit-radar":
        from market_ladder.limit.runner import main as run_radar
        run_radar(args[1:])
    elif command == "catalyst":
        from market_ladder.catalyst.commands import main as run_catalyst

        run_catalyst(args[1:])
    else:
        from market_ladder.review.details import detail_cli

        detail_cli(args[1:])


if __name__ == "__main__":
    main()
