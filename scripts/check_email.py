"""Probe the SMTP configuration by sending one real email.

    uv run python scripts/check_email.py you@example.com

Unlike the app's send path — which deliberately swallows mail failures so a
mail outage cannot break registration — this reports the exact SMTP error.
That's the whole point: we want the failure code, not a clean exit.

Never prints the password. Prints the server's reply verbatim, because
"535 Authentication failed" and "550 Sender not allowed" need different fixes.
"""

from __future__ import annotations

import smtplib
import ssl
import sys
import traceback
from email.message import EmailMessage
from email.utils import formataddr

from paysplit.config import get_settings


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: uv run python scripts/check_email.py you@example.com")
        return 2

    to = sys.argv[1]
    s = get_settings()

    print(f"host:     {s.smtp_host}")
    print(f"port:     {s.smtp_port}  ({'SMTP_SSL' if s.smtp_port == 465 else 'SMTP + STARTTLS'})")
    print(f"user:     {s.smtp_user}")
    print(f"password: {'set (%d chars)' % len(s.smtp_password) if s.smtp_password else 'NOT SET'}")
    print(f"from:     {s.mail_from}")
    print(f"to:       {to}")
    print()

    if not s.smtp_password:
        print("FAIL: SMTP_PASSWORD is empty in .env")
        return 1

    msg = EmailMessage()
    msg["Subject"] = "PaySplit SMTP check"
    msg["From"] = formataddr(("PaySplit", s.mail_from))
    msg["To"] = to
    msg.set_content("If you can read this, PaySplit's SMTP configuration works.\n")

    try:
        if s.smtp_port == 465:
            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, context=ctx, timeout=20) as srv:
                srv.set_debuglevel(0)
                code, resp = srv.login(s.smtp_user, s.smtp_password)
                print(f"login:    {code} {resp.decode(errors='replace') if isinstance(resp, bytes) else resp}")
                srv.send_message(msg)
        else:
            with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20) as srv:
                code, resp = srv.ehlo()
                print(f"ehlo:     {code}")
                srv.starttls(context=ssl.create_default_context())
                print("starttls: ok")
                code, resp = srv.login(s.smtp_user, s.smtp_password)
                print(f"login:    {code} {resp.decode(errors='replace') if isinstance(resp, bytes) else resp}")
                srv.send_message(msg)
    except smtplib.SMTPAuthenticationError as exc:
        print(f"\nFAIL: authentication rejected ({exc.smtp_code})")
        print(f"  server said: {exc.smtp_error!r}")
        print("  fix: check SMTP_USER / SMTP_PASSWORD; ZeptoMail uses 'emailapikey' as the user")
        return 1
    except smtplib.SMTPSenderRefused as exc:
        print(f"\nFAIL: sender refused ({exc.smtp_code})")
        print(f"  server said: {exc.smtp_error!r}")
        print("  fix: MAIL_FROM must be on a domain verified in ZeptoMail")
        return 1
    except Exception as exc:  # connection refused, DNS, timeout, TLS
        print(f"\nFAIL: {type(exc).__name__}: {exc}")
        traceback.print_exc(limit=3)
        return 1

    print("\nOK: server accepted the message.")
    print("Check the inbox (and spam) for 'PaySplit SMTP check'.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
