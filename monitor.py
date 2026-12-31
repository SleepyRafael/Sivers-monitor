"""Run Sivers monitor modules. --test sends one Telegram summary."""

from __future__ import annotations

import argparse

import fi_insiders
import fi_shorts
import pr_wire
import sec_edgar
import tape_gate
from common import log, send_telegram, telegram_configured


def run_test() -> int:
    sections = []
    for name, fn in (
        ("FI shorts", lambda: fi_shorts.run(test=True)),
        ("FI insiders", lambda: fi_insiders.run(test=True)),
        ("SEC EDGAR", lambda: sec_edgar.run(test=True)),
        ("Tape", lambda: tape_gate.run(test=True, force=True)),
        ("News wire", lambda: pr_wire.run(test=True, force=True)),
    ):
        try:
            sections.append(fn())
        except Exception as exc:
            msg = f"{name}: error {exc}"
            log(msg)
            sections.append(msg)
    summary = "Sivers monitor test\n\n" + "\n\n".join(sections)
    print(summary)
    if telegram_configured():
        send_telegram(summary)
    else:
        log("Telegram secrets not set; test summary printed only")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Sivers Semiconductors monitor")
    parser.add_argument(
        "--test",
        action="store_true",
        help="Fetch all five modules and send one Telegram summary without live alerts",
    )
    args = parser.parse_args()
    if args.test:
        return run_test()
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
