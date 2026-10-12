"""E-mail for the service (lsv_service.py --mail): SMTP over TLS, the settings and the password in a file outside
the repository, readable by its owner alone.

    ~/.config/lsv/mail.env (chmod 600), KEY=VALUE lines:
        LSV_MAIL_TO=you@example.com
        LSV_SMTP_HOST=smtp.gmail.com
        LSV_SMTP_PORT=465
        LSV_SMTP_USER=you@gmail.com
        LSV_SMTP_PASSWORD=...       # for Gmail an app password (Google account: Security, 2-Step Verification,
                                    # App passwords); the account's own password does not work over SMTP
    python3 -s lsv/host/lsv_mail.py --init you@example.com     # writes the file without the password
    python3 -s lsv/host/lsv_mail.py --test                     # one test message

send() raises MailError when the settings are missing or the server refuses; the service logs that and goes on.
LSV_MAIL_DIR=<directory> in the file (or the environment) writes each message there as a .eml file instead of
sending it (tests).
"""
from __future__ import annotations

import datetime as dt
import os
import smtplib
import socket
import ssl
import stat
from email.message import EmailMessage
from typing import Dict, Optional

CONFIG = os.path.expanduser("~/.config/lsv/mail.env")
KEYS = ("LSV_MAIL_TO", "LSV_SMTP_HOST", "LSV_SMTP_PORT", "LSV_SMTP_USER", "LSV_SMTP_PASSWORD", "LSV_MAIL_FROM",
        "LSV_MAIL_DIR")


class MailError(RuntimeError):
    pass


def load(path: str = CONFIG) -> Dict[str, str]:
    """The settings: the file's KEY=VALUE lines (# comments), then the environment's LSV_* over them."""
    cfg: Dict[str, str] = {}
    if os.path.exists(path):
        mode = os.stat(path).st_mode
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise MailError(f"{path} can be read by others: chmod 600 {path}")
        with open(path) as f:
            for line in f:
                line = line.split("#", 1)[0].strip() if not line.lstrip().startswith("LSV_SMTP_PASSWORD") else \
                    line.strip()
                if "=" in line:
                    k, v = line.split("=", 1)
                    k, v = k.strip(), v.strip()
                    if k == "LSV_SMTP_PASSWORD":
                        v = v.replace(" ", "")      # Google shows app passwords in groups of four
                    cfg[k] = v
    for k in KEYS:
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    return cfg


def init(to: str, path: str = CONFIG, host: str = "smtp.gmail.com", port: int = 465, user: Optional[str] = None):
    """Write the settings file (owner-only) with an empty password line for its owner to fill in."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        raise MailError(f"{path} exists; edit it instead")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("# lsv/host/lsvfpga/mail.py: where the LSV service's alerts go.  Owner-only (chmod 600).\n"
                f"LSV_MAIL_TO={to}\nLSV_SMTP_HOST={host}\nLSV_SMTP_PORT={port}\nLSV_SMTP_USER={user or to}\n"
                "# for Gmail: an app password (Google account > Security > 2-Step Verification > App passwords)\n"
                "LSV_SMTP_PASSWORD=\n")
    return path


def ready(cfg: Optional[Dict[str, str]] = None) -> Optional[str]:
    """None if messages can go out, else what is missing."""
    try:
        cfg = load() if cfg is None else cfg
    except MailError as e:
        return str(e)
    if cfg.get("LSV_MAIL_DIR"):
        return None if cfg.get("LSV_MAIL_TO") else "LSV_MAIL_TO is not set"
    missing = [k for k in ("LSV_MAIL_TO", "LSV_SMTP_HOST", "LSV_SMTP_USER", "LSV_SMTP_PASSWORD") if not cfg.get(k)]
    return f"{CONFIG}: {', '.join(missing)} not set" if missing else None


def send(subject: str, body: str, cfg: Optional[Dict[str, str]] = None, timeout: float = 30.0) -> str:
    """Send one plain-text message; returns where it went."""
    cfg = load() if cfg is None else cfg
    why = ready(cfg)
    if why:
        raise MailError(why)
    msg = EmailMessage()
    msg["To"] = cfg["LSV_MAIL_TO"]
    msg["From"] = cfg.get("LSV_MAIL_FROM") or cfg.get("LSV_SMTP_USER") or cfg["LSV_MAIL_TO"]
    msg["Subject"] = subject
    msg["Date"] = dt.datetime.now(dt.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    msg.set_content(body)
    if cfg.get("LSV_MAIL_DIR"):
        d = cfg["LSV_MAIL_DIR"]
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%S.%f}.eml")
        with open(path, "wb") as f:
            f.write(bytes(msg))
        return path
    host, port = cfg["LSV_SMTP_HOST"], int(cfg.get("LSV_SMTP_PORT") or 465)
    try:
        ctx = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=timeout, context=ctx) as s:
                s.login(cfg["LSV_SMTP_USER"], cfg["LSV_SMTP_PASSWORD"])
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=timeout) as s:
                s.starttls(context=ctx)
                s.login(cfg["LSV_SMTP_USER"], cfg["LSV_SMTP_PASSWORD"])
                s.send_message(msg)
    except (smtplib.SMTPException, OSError, socket.timeout) as e:
        raise MailError(f"{host}:{port}: {e}") from e
    return cfg["LSV_MAIL_TO"]
