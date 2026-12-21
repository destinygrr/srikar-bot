#!/usr/bin/env python3
"""SRIKAR entry point.   python main.py                -> run today's session (mode from SRIKAR_MODE, default paper)
                         python main.py --simulate     -> offline demo day, alerts printed to the console"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import sys

from srikar.runtime import build_runtime


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="SRIKAR - NIFTY option buying bot (paper by default)")
    ap.add_argument("--simulate", action="store_true", help="run an offline synthetic day; no network, no credentials")
    ap.add_argument("--scenario", choices=["rally", "fail", "quiet"], default="rally", help="simulation scenario")
    ap.add_argument("--telegram", action="store_true",
                    help="with --simulate: send the simulated day's alerts to your real Telegram chat (labelled SIMULATION)")
    args = ap.parse_args(argv)
    if args.telegram and not args.simulate:
        ap.error("--telegram is only for --simulate")

    logging.basicConfig(level=os.environ.get("SRIKAR_LOG_LEVEL", "INFO"), stream=sys.stdout,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    bot, early_exit = build_runtime(args.simulate, args.scenario, args.telegram)
    if early_exit is not None:
        return early_exit

    def _stop(signum, frame):  # GitHub Actions cancel/timeouts send SIGTERM: stop cleanly, flatten, alert
        logging.getLogger("srikar").warning("signal %s received - stopping", signum)
        bot.stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    return bot.run()


if __name__ == "__main__":
    sys.exit(main())
