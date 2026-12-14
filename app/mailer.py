"""Sends approved emails over SMTP. Off unless SMTP_HOST is set.

MAIL_REDIRECT_TO sends every message to one test inbox instead of the supplier.
"""
import os
import smtplib
from email.message import EmailMessage

from sqlalchemy import select, update

from .db import Outbox, Session


def send_queued() -> int:
    host = os.getenv("SMTP_HOST")
    if not host:
        return 0
    sent = 0
    with Session() as s:
        ids = s.scalars(select(Outbox.id).where(Outbox.status == "queued")).all()
    for mail_id in ids:
        with Session.begin() as s:  # claim first so one email is never sent twice
            if not s.execute(update(Outbox).where(Outbox.id == mail_id, Outbox.status == "queued")
                             .values(status="sending")).rowcount:
                continue
            mail = s.get(Outbox, mail_id)
        try:
            msg = EmailMessage()
            msg["From"] = os.getenv("SMTP_FROM", "procurement@example.com")
            msg["To"] = os.getenv("MAIL_REDIRECT_TO") or mail.to
            msg["Subject"] = mail.subject
            msg.set_content(mail.body)
            with smtplib.SMTP(host, int(os.getenv("SMTP_PORT", "587")), timeout=20) as smtp:
                if os.getenv("SMTP_STARTTLS", "1") == "1":
                    smtp.starttls()
                if os.getenv("SMTP_USER"):
                    smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
                smtp.send_message(msg)
            status, error = "sent", ""
            sent += 1
        except (OSError, smtplib.SMTPException, KeyError, ValueError) as exc:
            status, error = "failed", str(exc)[:200]
        with Session.begin() as s:
            row = s.get(Outbox, mail_id)
            row.status, row.error = status, error
    return sent
