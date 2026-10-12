#!/usr/bin/env python3
"""The LSV service's e-mail (lsvfpga/mail.py): set it up and try it.

    python3 -s lsv/host/lsv_mail.py --init you@example.com    # ~/.config/lsv/mail.env, owner-only, no password yet
    (put the SMTP password in that file yourself: for Gmail an app password, Google account > Security >
     2-Step Verification > App passwords)
    python3 -s lsv/host/lsv_mail.py --status                  # what is set, what is missing (no password shown)
    python3 -s lsv/host/lsv_mail.py --test                    # one message to LSV_MAIL_TO
"""
from __future__ import annotations

import argparse
import os
import socket
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lsvfpga import mail  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--init", metavar="ADDRESS", help="write the settings file for this address (Gmail by default)")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--test", action="store_true")
    a = ap.parse_args()
    if a.init:
        try:
            print(f"wrote {mail.init(a.init)}: put the SMTP password in its LSV_SMTP_PASSWORD line (owner-only file)")
        except mail.MailError as e:
            sys.exit(str(e))
    if a.status or not (a.init or a.test):
        try:
            cfg = mail.load()
        except mail.MailError as e:
            sys.exit(str(e))
        for k in mail.KEYS:
            if k in cfg:
                v = "(set)" if k == "LSV_SMTP_PASSWORD" and cfg[k] else (cfg[k] or "(empty)")
                print(f"  {k} = {v}")
        why = mail.ready(cfg)
        print("ready" if why is None else f"not ready: {why}")
    if a.test:
        try:
            where = mail.send(f"LSV: a test message from {socket.gethostname()}",
                              "The LSV service's e-mail works: its alerts, notices and daily summaries will arrive "
                              "like this one.\n")
        except mail.MailError as e:
            sys.exit(f"not sent: {e}")
        print(f"sent to {where}")


if __name__ == "__main__":
    main()
