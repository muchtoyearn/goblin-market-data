"""Delivery: Slack and Discord webhooks, optional SMTP email, always a log line."""
import json, os, smtplib, ssl, sys, urllib.request
from email.message import EmailMessage


def render(alert, bold="*"):
    return f"{bold}{alert['title']}{bold}\n" + "\n".join(alert["lines"])


def _post(url, payload):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "trader-tracker/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.status


def send(alert, dry=False):
    """Returns the list of channels that accepted the alert."""
    ok = []
    if dry:
        print("\n" + render(alert, bold="") + "\n", flush=True)
        return ["stdout"]
    slack, discord = os.environ.get("TRACKER_SLACK_WEBHOOK", "").strip(), os.environ.get("TRACKER_DISCORD_WEBHOOK", "").strip()
    host, to = os.environ.get("TRACKER_SMTP_HOST", "").strip(), os.environ.get("TRACKER_EMAIL_TO", "").strip()
    for name, fn in (("slack", lambda: slack and _post(slack, {"text": render(alert)})),
                     ("discord", lambda: discord and _post(discord, {"content": render(alert, bold="**")[:1990]})),
                     ("email", lambda: host and to and _email(alert, host, to))):
        try:
            if fn(): ok.append(name)
        except Exception as e:  # one dead channel must not block the others
            print(f"notify {name} failed: {type(e).__name__}", file=sys.stderr, flush=True)
    # CI logs are public: record that an alert went out, never its content or the webhook
    print(f"alert [{alert['kind']}] -> {','.join(ok) or 'NO CHANNEL CONFIGURED'}", flush=True)
    return ok


def _email(alert, host, to):
    m = EmailMessage()
    m["Subject"] = alert["title"]
    m["From"] = os.environ.get("TRACKER_EMAIL_FROM") or os.environ["TRACKER_SMTP_USER"]
    m["To"] = to
    m.set_content(render(alert, bold=""))
    with smtplib.SMTP_SSL(host, int(os.environ.get("TRACKER_SMTP_PORT", "465")), context=ssl.create_default_context(), timeout=20) as s:
        s.login(os.environ["TRACKER_SMTP_USER"], os.environ["TRACKER_SMTP_PASS"])
        s.send_message(m)
    return True
