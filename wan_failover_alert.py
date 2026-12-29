#!/usr/bin/env python3
"""Sends an email when your primary internet connection fails over to the secondary, and when it is back.

Python 3.8 or later, no packages to install.

  python3 wan_failover_alert.py setup            set up connections, email and automatic start
  python3 wan_failover_alert.py connections      change or add a connection only
  python3 wan_failover_alert.py test-email       send a test email
  python3 wan_failover_alert.py status           show which connection is in use right now
  python3 wan_failover_alert.py install-service  start automatically at login (Linux, systemd)
  python3 wan_failover_alert.py                  start monitoring (Ctrl+C to stop)

Add --dry-run to setup or connections to try the questions: nothing is saved, sent or started.

Settings: ~/.config/wan-failover-alert/
Log and outage history: ~/.local/state/wan-failover-alert/
"""

import configparser
import csv
import getpass
import io
import ipaddress
import json
import logging
import logging.handlers
import os
import re
import shutil
import smtplib
import socket
import ssl
import struct
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None


def xdg_folder(variable, default):
    """Standard folder, from the XDG Base Directory specification."""
    path = Path(os.environ.get(variable, ""))
    return path if path.is_absolute() else Path.home() / default


CONFIG_HOME = xdg_folder("XDG_CONFIG_HOME", ".config")
STATE_DIR = xdg_folder("XDG_STATE_HOME", ".local/state") / "wan-failover-alert"
CONFIG_FILE = CONFIG_HOME / "wan-failover-alert" / "config.ini"
STATE_FILE = STATE_DIR / "state.json"
LOG_FILE = STATE_DIR / "monitor.log"
OUTAGES_FILE = STATE_DIR / "outages.csv"
LOCK_FILE = STATE_DIR / "monitor.lock"
SERVICE = "wan-failover-alert.service"
ROLES = ("primary", "secondary")
# Waits after each refusal of the same email: about a day in total.
REFUSED_RETRY_DELAYS = (300, 1800, 7200, 21600, 43200)

# Services that return the public IPv4 address. Each one backs up the previous.
# If a VPN is on, exclude 1.0.0.1 (Cloudflare) from it, so it sees the real home address.
# With a VPN on, the others see the VPN's address, reported as "unknown".
IP_SERVICES = (
    "https://1.0.0.1/cdn-cgi/trace",
    "https://api.ipify.org",
    "https://ipv4.icanhazip.com",
    "https://checkip.amazonaws.com",
)

DEFAULTS = {
    "interval_seconds": "60",
    "confirmations": "2",
    # Your two connections: a name for the emails, and the provider's network numbers (AS).
    "primary_name": "Primary connection",
    "primary_as": "",
    "secondary_name": "Secondary connection",
    "secondary_as": "",
    # Hardware address of the home router, saved by setup. Empty: check on any network.
    "home_router": "",
    # Email after this long without recognizing the provider.
    "blind_minutes": "30",
    # Email about a total outage only if it lasted at least this long.
    "total_outage_minutes": "5",
}

# email domain -> (outgoing server, port)
MAIL_SERVERS = {
    "gmail.com": ("smtp.gmail.com", 587),
    "googlemail.com": ("smtp.gmail.com", 587),
    "icloud.com": ("smtp.mail.me.com", 587),
    "me.com": ("smtp.mail.me.com", 587),
    "mac.com": ("smtp.mail.me.com", 587),
    "yahoo.com": ("smtp.mail.yahoo.com", 465),
    "yahoo.fr": ("smtp.mail.yahoo.com", 465),
    "orange.fr": ("smtp.orange.fr", 465),
    "free.fr": ("smtp.free.fr", 465),
    "laposte.net": ("smtp.laposte.net", 465),
}
MICROSOFT_DOMAINS = ("outlook.com", "outlook.fr", "hotmail.com", "hotmail.fr", "live.com", "live.fr")

log = logging.getLogger("wan-failover-alert")


# --- Network --------------------------------------------------------------

def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=8) as response:
        return response.read(20000).decode("utf-8", "replace").strip()


def get_public_ip():
    """Public IPv4 address, or None if the internet is unreachable."""
    for url in IP_SERVICES:
        try:
            text = fetch(url)
            match = re.search(r"^ip=(.+)$", text, re.MULTILINE)
            return str(ipaddress.IPv4Address(match.group(1) if match else text))
        except (OSError, ValueError):
            continue
    return None


def get_provider(ip):
    """(AS number, name) of the provider that owns this address, or None."""
    for url, fields in (
        (f"https://ipinfo.io/{ip}/json", ("org",)),
        (f"https://ifconfig.co/json?ip={ip}", ("asn", "asn_org")),
    ):
        try:
            data = json.loads(fetch(url))
            text = " ".join(str(data.get(field) or "") for field in fields)
        except (OSError, ValueError, AttributeError):
            continue
        match = re.match(r"AS(\d+)\s*(.*)", text)
        if match:
            return int(match.group(1)), match.group(2)
    return None


def router_addresses():
    """Hardware addresses of the routers this PC is using (Linux only)."""
    try:
        routes = Path("/proc/net/route").read_text().splitlines()[1:]
        neighbors = Path("/proc/net/arp").read_text().splitlines()[1:]
    except OSError:
        return set()
    gateways = set()
    for fields in map(str.split, routes):
        if fields[1] == "00000000" and int(fields[3], 16) & 2:
            gateways.add((socket.inet_ntoa(struct.pack("=L", int(fields[2], 16))), fields[0]))
    return {f[3].lower() for f in map(str.split, neighbors)
            if (f[0], f[5]) in gateways and int(f[2], 16) & 2}


def check_connection(state, cfg, ip):
    """(connection, detail). The connection is 'primary', 'secondary', 'offline', 'away',
    'unlisted' (a provider that is neither of the two) or 'unknown' (the lookup failed)."""
    if cfg["home_router"] and cfg["home_router"] not in router_addresses():
        return "away", ""
    if ip is None:
        return "offline", ""
    # The provider is only looked up when the address has changed.
    if state.get("ip") != ip:
        found = get_provider(ip)
        if found is None:
            return "unknown", f"the provider lookup failed for {ip}"
        state["ip"], state["as"], state["provider"] = ip, found[0], found[1]
        log.info("Public address %s, provider %s (AS%s)", ip, found[1], found[0])
    if state["as"] in cfg["primary_as"]:
        return "primary", ""
    if state["as"] in cfg["secondary_as"]:
        return "secondary", ""
    return "unlisted", f"{state['provider']} (AS{state['as']})"


# --- Files ----------------------------------------------------------------

def write_private(path, text):
    """Write the file atomically, readable by the user only (Linux, macOS)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    if temporary.exists():
        temporary.unlink()
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(text)
    os.replace(temporary, path)


def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state):
    write_private(STATE_FILE, json.dumps(state, ensure_ascii=False, indent=2))


def read_config():
    """(settings, email account) as text. The account is empty before setup."""
    ini = configparser.ConfigParser(interpolation=None)
    ini.read(CONFIG_FILE, encoding="utf-8")
    saved = dict(ini["monitoring"]) if ini.has_section("monitoring") else {}
    settings = {key: " ".join(saved.get(key, default).split()) for key, default in DEFAULTS.items()}
    return settings, dict(ini["email"]) if ini.has_section("email") else {}


def write_config(settings, email):
    ini = configparser.ConfigParser(interpolation=None)
    ini["monitoring"], ini["email"] = settings, email
    text = io.StringIO()
    ini.write(text)
    write_private(CONFIG_FILE, text.getvalue())


def numbers(text):
    return {int(n) for n in re.findall(r"\d+", text)}


def load_config():
    m, e = read_config()
    if not e:
        sys.exit("Not set up yet. Run this first: python3 wan_failover_alert.py setup")
    if not numbers(m["primary_as"] + " " + m["secondary_as"]):
        sys.exit("No connection is set up yet. Run this first: python3 wan_failover_alert.py connections")
    return {
        "interval": max(30, int(m["interval_seconds"])),
        "confirmations": max(1, int(m["confirmations"])),
        "primary_name": m["primary_name"] or DEFAULTS["primary_name"],
        "primary_as": numbers(m["primary_as"]),
        "secondary_name": m["secondary_name"] or DEFAULTS["secondary_name"],
        "secondary_as": numbers(m["secondary_as"]),
        "home_router": m["home_router"].lower(),
        "blind_seconds": 60 * int(m["blind_minutes"]),
        "total_outage_seconds": 60 * int(m["total_outage_minutes"]),
        "server": e["server"],
        "port": int(e["port"]),
        "username": e["username"],
        "password": e["password"],
        "recipient": e["recipient"],
    }


# --- Email ----------------------------------------------------------------

def send_email(cfg, subject, body):
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = cfg["username"]
    message["To"] = cfg["recipient"]
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain="wan-failover-alert.local")
    message.set_content(body)
    context = ssl.create_default_context()
    # Without a name given here, Python looks up this PC's own name, which can hang.
    options = {"local_hostname": "[127.0.0.1]", "timeout": 20}
    if cfg["port"] == 465:
        connection = smtplib.SMTP_SSL(cfg["server"], 465, context=context, **options)
    else:
        connection = smtplib.SMTP(cfg["server"], cfg["port"], **options)
    with connection as smtp:
        if cfg["port"] != 465:
            smtp.starttls(context=context)
        smtp.login(cfg["username"], cfg["password"])
        smtp.send_message(message)


def rejected_for_good(error):
    """True if the server refused this message itself with a permanent (5xx) error."""
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        return all(code >= 500 for code, _ in error.recipients.values())
    return isinstance(error, (smtplib.SMTPSenderRefused, smtplib.SMTPDataError)) and error.smtp_code >= 500


def postpone(state, message, error, now):
    """Retry a refused message later, then set it aside. The others are not held up."""
    refusals = message["refusals"] = message.get("refusals", 0) + 1
    if refusals <= len(REFUSED_RETRY_DELAYS):
        delay = REFUSED_RETRY_DELAYS[refusals - 1]
        message["not_before"] = now + delay
        log.warning("Email refused, next try in %s: %s (%s)", format_duration(delay), message["subject"], error)
        return
    state["emails"].remove(message)
    state["refused_emails"] = (state.get("refused_emails", []) + [message])[-20:]
    log.error("Email refused %s times, giving up: %s (%s)", refusals, message["subject"], error)


def send_pending_emails(state, cfg, now):
    """Send queued emails. Failures are retried later."""
    if now < state.get("no_email_before", 0):
        return
    for message in list(state.setdefault("emails", [])):
        if now < message.get("not_before", 0):
            continue
        try:
            send_email(cfg, message["subject"], message["body"])
        except smtplib.SMTPAuthenticationError:
            # Wait an hour, so the account does not get locked.
            state["no_email_before"] = now + 3600
            log.error("Password rejected by %s. Run the setup command again.", cfg["server"])
            return
        except (OSError, smtplib.SMTPException) as error:
            if not rejected_for_good(error):
                log.warning("Email not sent, will retry at the next check: %s", error)
                return
            postpone(state, message, error, now)
        else:
            log.info("Email sent: %s", message["subject"])
            state["emails"].remove(message)
        save_state(state)


# --- Monitoring -----------------------------------------------------------

def format_time(timestamp):
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")


def format_duration(seconds):
    minutes = max(1, round(seconds / 60))
    days, rest = divmod(minutes, 1440)
    hours, minutes = divmod(rest, 60)
    parts = [f"{days} d"] * bool(days) + [f"{hours} h"] * bool(hours)
    return " ".join(parts + [f"{minutes} min"] * bool(minutes))


def record_outage(start, end):
    is_new = not OUTAGES_FILE.exists()
    with OUTAGES_FILE.open("a", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        if is_new:
            writer.writerow(["start", "end", "duration_minutes"])
        writer.writerow([format_time(start), format_time(end), max(1, round((end - start) / 60))])


def queue_email(state, subject, body):
    state.setdefault("emails", []).append({"subject": subject, "body": body})


def note_gap(state, now, cfg):
    """After sleep or shutdown, forget half-finished observations."""
    last = state.get("last_check")
    state["last_check"] = now
    if last and now - last > max(300, 3 * cfg["interval"]):
        log.info("No checks for %s (PC off or asleep)", format_duration(now - last))
        forget_observations(state)


def forget_observations(state):
    for key in ("offline_since", "unknown_since", "unknown_emailed", "unlisted"):
        state.pop(key, None)
    state["candidate"], state["gap"] = None, True


def update_state(state, connection, detail, now, cfg):
    """Advance the state and queue an email for each confirmed event."""
    primary, secondary = cfg["primary_name"], cfg["secondary_name"]
    if connection == "away":
        if not state.get("away"):
            log.info("Not connected to the home router, monitoring paused")
        forget_observations(state)
        state["away"] = True
        return
    if state.pop("away", False):
        log.info("Connected to the home router, monitoring resumed")

    if connection == "offline":
        if not state.get("offline_since"):
            state["offline_since"] = now
            log.warning("No internet connection")
        state["candidate"] = None
        return
    offline_since = state.pop("offline_since", None)
    if offline_since:
        lasted = now - offline_since
        log.info("Connection back after %s", format_duration(lasted))
        if lasted >= cfg["total_outage_seconds"]:
            queue_email(state, f"No internet for {format_duration(lasted)}",
                        f"This PC had no internet at all, on {primary} or {secondary}.\n\n"
                        f"Start: {format_time(offline_since)}\nEnd: {format_time(now)}\n")

    if connection in ("unknown", "unlisted"):
        report_unrecognized(state, connection, detail, now, cfg)
        state["candidate"] = None
        return
    unlisted = state.pop("unlisted", None)
    unknown_since = state.pop("unknown_since", None)
    if unknown_since:
        log.info("Connection recognized again")
    state.pop("unknown_emailed", None)

    previous = state.get("connection")
    if connection == previous:
        state["candidate"], state["gap"] = None, False
        return

    candidate = state.get("candidate")
    if not candidate or candidate["connection"] != connection:
        # A short gap right before the failover is part of the outage.
        since = now
        if connection == "secondary":
            if unlisted and unlisted["as"] == state.get("as"):
                since = unlisted["since"]  # This provider was just added as the secondary.
            elif offline_since:
                since = offline_since
            elif unknown_since and now - unknown_since < 600:
                since = unknown_since
        candidate = {"connection": connection, "seen": 0, "since": since,
                     "after_gap": previous is None or state.get("gap", False)}
    candidate["seen"] += 1
    state["candidate"] = candidate
    if candidate["seen"] < cfg["confirmations"]:
        return

    state["connection"], state["candidate"], state["gap"] = connection, None, False
    note = ("\nThe monitor was not running at home just before this, "
            "so the switch may have happened earlier.\n") if candidate["after_gap"] else ""
    if connection == "secondary":
        state["outage_since"] = candidate["since"]
        log.warning("%s is down, switched to %s", primary, secondary)
        queue_email(state, f"{primary} is down: switched to {secondary}",
                    f"Your home has been on {secondary} since about {format_time(candidate['since'])}.\n{note}\n"
                    f"You will get another email when {primary} is back.\n")
    elif previous == "secondary":
        start, end = state.pop("outage_since", candidate["since"]), candidate["since"]
        log.info("%s is back after %s", primary, format_duration(end - start))
        queue_email(state, f"{primary} is back after {format_duration(end - start)}",
                    f"Outage start: {format_time(start)}\n"
                    f"{primary} back: {format_time(end)}\n"
                    f"Duration: about {format_duration(end - start)}\n{note}")
        try:
            record_outage(start, end)
        except OSError as error:
            log.error("Outage not saved to %s: %s", OUTAGES_FILE, error)
    else:
        log.info("Monitoring started, current connection: %s", primary)


def report_unrecognized(state, connection, detail, now, cfg):
    """Email once about each new provider, and whenever the monitor stays blind for long."""
    if not state.get("unknown_since"):
        state["unknown_since"] = now
        log.warning("Connection not recognized: %s", detail)
    if connection == "unlisted":
        unlisted = state.get("unlisted")
        if not unlisted or unlisted["as"] != state["as"]:
            unlisted = state["unlisted"] = {"as": state["as"], "since": now, "seen": 0}
        unlisted["seen"] += 1
        known = state.setdefault("reported_as", [])
        if unlisted["seen"] >= cfg["confirmations"] and state["as"] not in known:
            known.append(state["as"])
            state["unknown_emailed"] = True
            queue_email(state, f"Unlisted connection: {detail}",
                        f"Since {format_time(unlisted['since'])}, this PC has been on {detail}, "
                        "which is not one of your two connections.\n\n"
                        f"- If it is one of them, your router may have just switched. Add it while it is "
                        "in use: python3 wan_failover_alert.py connections\n"
                        "- If it is a VPN, exclude the address 1.0.0.1 from it. Until then, you will "
                        "not get outage alerts.\n\nYou will not get this email again for this provider.\n")
            return
    if now - state["unknown_since"] >= cfg["blind_seconds"] and not state.get("unknown_emailed"):
        state["unknown_emailed"] = True
        queue_email(state, "WAN failover alert cannot see your connection",
                    f"Since {format_time(state['unknown_since'])}, the monitor cannot tell which connection "
                    f"you are on.\n\nLast result: {detail}\n\n"
                    "You will not get outage alerts until this is fixed. If a VPN is on, check that it "
                    "still excludes 1.0.0.1.\n")


def queue_monthly_summary(state, now, cfg):
    """Once a month is over, queue its summary. Outages count in the month they ended."""
    current = datetime.fromtimestamp(now).strftime("%Y-%m")
    month = state.setdefault("summary_month", current)
    while month < current:
        minutes = []
        if OUTAGES_FILE.exists():
            with OUTAGES_FILE.open(newline="", encoding="utf-8") as file:
                minutes = [int(row["duration_minutes"]) for row in csv.DictReader(file)
                           if row["end"].startswith(month)]
        first = datetime.strptime(month, "%Y-%m")
        total = format_duration(60 * sum(minutes)) if minutes else "none"
        ongoing = f"{cfg['primary_name']} is down right now.\n" if state.get("connection") == "secondary" else ""
        queue_email(state, f"{cfg['primary_name']} summary for {first.strftime('%B %Y')}",
                    f"Outages that ended this month: {len(minutes)}\nTotal duration: {total}\n{ongoing}\n"
                    "Outages that happened entirely while this PC was off, asleep or away are not counted.\n")
        month = f"{first.year + first.month // 12}-{first.month % 12 + 1:02d}"
        state["summary_month"] = month


def run_check(state, cfg, now):
    ip = get_public_ip()
    connection, detail = check_connection(state, cfg, ip)
    note_gap(state, now, cfg)
    update_state(state, connection, detail, now, cfg)
    save_state(state)
    queue_monthly_summary(state, now, cfg)
    if ip is not None:
        send_pending_emails(state, cfg, now)
    save_state(state)


# --- Commands -------------------------------------------------------------

def ask(question, default="", check=None):
    """Ask until the answer is valid. `check` returns an error message, or None."""
    prompt = f"{question} [{default}]: " if default else question + (" " if question.endswith("?") else ": ")
    while True:
        answer = " ".join(input(prompt).split()) or default
        error = check(answer) if check else (None if answer else "Please type an answer.")
        if not error:
            return answer
        print(f"  {error}")


def ask_yes(question):
    return ask(f"{question} (y/n)", "y", lambda a: None if a.lower() in ("y", "yes", "n", "no")
               else "Please answer y or n.").lower().startswith("y")


def ask_choice(question, options, default=""):
    print(question)
    for number, option in enumerate(options, 1):
        print(f"  {number}. {option}")
    valid = [str(n) for n in range(1, len(options) + 1)]
    return int(ask("Your choice", default, lambda a: None if a in valid
                   else f"Please type a number from 1 to {len(options)}."))


def check_address(address):
    return None if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", address) else "This is not a valid email address."


def check_sender(address):
    if address.rpartition("@")[2].lower() in MICROSOFT_DOMAINS:
        return ("Outlook and Hotmail reject this kind of sending. Use another address here; "
                "you can still receive the alerts on this one.")
    return check_address(address)


def ask_password(server):
    while True:
        password = getpass.getpass("Password (nothing is displayed): ").strip()
        if password:
            return password.replace(" ", "") if server == "smtp.gmail.com" else password
        print("  Please type the password.")


def ask_email(current, dry_run=False):
    if current and ask_yes(f"Keep sending from {current['username']} to {current['recipient']}?"):
        email = dict(current)
    else:
        address = ask("Which email address should send the alerts?", "", check_sender)
        domain = address.rpartition("@")[2].lower()
        if domain in MAIL_SERVERS:
            server, port = MAIL_SERVERS[domain]
        else:
            server = ask("What is its outgoing mail server (SMTP)?")
            port = ask("Which port does it use, 465 or 587?", "587",
                       lambda a: None if a.isdigit() and 0 < int(a) < 65536 else "Please type a port number.")
        recipient = ask("Which address should receive them?", address, check_address)
        print("Gmail, iCloud and Yahoo need an app password, not your usual password.")
        if dry_run:
            print("Dry run: you can type anything here.")
        email = {"server": server, "port": str(port), "username": address,
                 "password": ask_password(server), "recipient": recipient}
    while ask_yes("Send a test email now?"):
        if dry_run:
            print(f"Dry run: a test email would be sent to {email['recipient']}.")
            break
        try:
            send_email(dict(email, port=int(email["port"])), "WAN failover alert test",
                       "If you can read this, alerts are working.\n")
            print(f"Sent to {email['recipient']}. Check your spam folder too.")
            break
        except smtplib.SMTPAuthenticationError:
            print("The password was rejected. Check that it is an app password, then type it again.")
            email["password"] = ask_password(email["server"])
        except (OSError, smtplib.SMTPException) as error:
            print(f"Could not send: {error}")
    return email


def connection_role(settings, number):
    for role in ("primary", "secondary"):
        if number in numbers(settings[f"{role}_as"]):
            return role
    return None


def ask_connections(settings):
    settings["primary_name"] = ask("What do you want to call your primary connection? For example Fiber",
                                settings["primary_name"])
    settings["secondary_name"] = ask(
        "What do you want to call your secondary connection? For example SIM", settings["secondary_name"],
        lambda a: "Please choose two different names." if a.lower() == settings["primary_name"].lower() else None)
    names = {role: settings[f"{role}_name"] for role in ROLES}

    print("\nDetecting the connection in use...")
    ip = get_public_ip()
    found = get_provider(ip) if ip else None
    if found:
        number, provider = found
        roles = ["primary", "secondary", None]
        current = connection_role(settings, number)
        choice = ask_choice(f"You are on {provider}. Which connection is this?",
                            [f"{names['primary']} (primary)", f"{names['secondary']} (secondary)",
                             "Neither, for example a VPN"],
                            str(roles.index(current) + 1) if current else "")
        for role in ROLES:
            kept = numbers(settings[f"{role}_as"]) - {number}
            if role == roles[choice - 1]:
                kept.add(number)
            settings[f"{role}_as"] = ", ".join(map(str, sorted(kept)))
        if choice == 3:
            print("If a VPN is on, exclude the address 1.0.0.1 from it, then run the connections command.")
    else:
        print("Your provider could not be detected right now.")

    def check_number(answer):
        if answer and not re.fullmatch(r"(AS)?\d+", answer, re.IGNORECASE):
            return "Please type a number such as 14593, or press Enter to skip."
        if any(connection_role(settings, n) for n in numbers(answer)):
            return "Your other connection has this number, so the monitor could not tell them apart."
        return None

    for role, name in names.items():
        if not numbers(settings[f"{role}_as"]):
            typed = ask(f"Do you know the provider number (AS) of {name}? Press Enter to skip", "", check_number)
            settings[f"{role}_as"] = ", ".join(map(str, numbers(typed)))
            if not typed:
                print(f"No problem. You will get an email the first time {name} is used, to add it then.")


def setup(dry_run=False):
    settings, current = read_config()
    if dry_run:
        print("DRY RUN: nothing will be saved, sent or started.\n")
    print("Four short steps. Press Enter to accept the answer in [brackets]. Ctrl+C stops without saving.")
    print("\n1. Your connections")
    ask_connections(settings)
    print("\n2. Email alerts")
    email = ask_email(current, dry_run)
    print("\n3. Home network")
    if ask_yes("Is this computer on your home network right now?"):
        found = sorted(router_addresses())
        if found:
            settings["home_router"] = found[0]
        else:
            print("Home router not detected.")
    print("Checks will pause away from home." if settings["home_router"]
          else "No home router saved: any network will be checked.")

    print("\n4. Summary")
    for role in ROLES:
        known = settings[f"{role}_as"]
        print(f"  {role.capitalize()} connection: {settings[f'{role}_name']} "
              f"({f'AS {known}' if known else 'provider to be added later'})")
    print(f"  Alerts: from {email['username']} to {email['recipient']}")
    if not ask_yes("Save these settings?"):
        sys.exit("Nothing was saved.")
    if dry_run:
        print(f"Dry run: the settings would be saved to {CONFIG_FILE}")
    else:
        write_config(settings, email)
        print(f"Saved to {CONFIG_FILE}")
    if not numbers(settings["primary_as"] + " " + settings["secondary_as"]):
        print("Neither connection is known yet. Next step: python3 wan_failover_alert.py connections")
    elif shutil.which("systemctl") and ask_yes("Start the monitor now, and at each login?"):
        if dry_run:
            print("Dry run: the background service would be installed and started.")
        else:
            install_service()
    else:
        print("To start monitoring: python3 wan_failover_alert.py")
    if dry_run:
        print("\nEnd of the dry run. Nothing was changed.")


def change_connections(dry_run=False):
    settings, email = read_config()
    if not email and not dry_run:
        sys.exit("Not set up yet. Run this first: python3 wan_failover_alert.py setup")
    ask_connections(settings)
    if dry_run:
        print("End of the dry run. Nothing was changed.")
        return
    write_config(settings, email)
    print("Saved. A running monitor picks this up by itself.")


def service_text():
    def quoted(path):
        text = str(path).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        return f'"{text}"'

    script = quoted(Path(__file__).resolve()).replace("$", "$$")
    return ("[Unit]\nDescription=WAN failover alert (emails when the primary connection goes down or comes back)\n\n"
            f"[Service]\nExecStart={quoted(sys.executable)} {script}\nRestart=on-failure\nRestartSec=30\n\n"
            "[Install]\nWantedBy=default.target\n")


def install_service():
    if not shutil.which("systemctl"):
        sys.exit("systemd was not found. Start the monitor at login with your system's own tools.")
    load_config()
    folder = CONFIG_HOME / "systemd" / "user"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / SERVICE).write_text(service_text(), encoding="utf-8")
    for command in (["daemon-reload"], ["enable", SERVICE], ["restart", SERVICE]):
        if subprocess.run(["systemctl", "--user"] + command).returncode:
            sys.exit(f"This command failed: systemctl --user {' '.join(command)}")
    print(f"Running in the background, and at each login. To check: systemctl --user status {SERVICE}")


def test_email():
    cfg = load_config()
    try:
        send_email(cfg, "WAN failover alert test", "If you can read this, alerts are working.\n")
    except smtplib.SMTPAuthenticationError:
        sys.exit("Password rejected. Check that it is an app password.")
    except (OSError, smtplib.SMTPException) as error:
        sys.exit(f"Could not send: {error}")
    print(f"Email sent to {cfg['recipient']}. Check your spam folder too.")


def show_status():
    ip = get_public_ip()
    if ip is None:
        sys.exit("No internet connection.")
    found = get_provider(ip)
    if found is None:
        sys.exit(f"Address {ip}, provider lookup failed for now.")
    number, name = found
    settings, _ = read_config()
    role = connection_role(settings, number)
    print(f"Address {ip}, provider {name} (AS{number})")
    if role:
        print(f"Connection: {settings[role + '_name']} (your {role} connection)")
    else:
        print("Connection: not one of your two. If it should be: python3 wan_failover_alert.py connections")
    if settings["home_router"]:
        at_home = settings["home_router"].lower() in router_addresses()
        print(f"Home network: {'yes' if at_home else 'no, monitoring is paused here'}")


def acquire_lock():
    """Refuse to start a second monitor. The lock lasts while the returned file is open."""
    file = LOCK_FILE.open("a")
    if fcntl:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            file.close()
            sys.exit("The monitor is already running, probably in the background.\n"
                     f"To check: systemctl --user status {SERVICE}")
    return file


def monitor():
    cfg = load_config()
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = acquire_lock()  # noqa: F841 - kept open until the monitor stops
    log_file = logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=500_000, backupCount=3, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[log_file, logging.StreamHandler()])
    log.info("Checking every %s seconds. Ctrl+C to stop.", cfg["interval"])
    state = load_state()
    state.pop("no_email_before", None)
    loaded = CONFIG_FILE.stat().st_mtime_ns
    while True:
        try:
            changed = CONFIG_FILE.stat().st_mtime_ns
            if changed != loaded:
                loaded = changed
                cfg = load_config()
                state.pop("no_email_before", None)
                log.info("Settings reloaded")
        except (Exception, SystemExit) as error:
            log.error("Settings not reloaded, keeping the previous ones: %r", error)
        try:
            run_check(state, cfg, time.time())
        except Exception:
            log.exception("Unexpected error, monitoring continues")
        time.sleep(cfg["interval"])


def main():
    commands = {"setup": setup, "connections": change_connections, "test-email": test_email, "status": show_status,
                "install-service": install_service, "": monitor}
    arguments = [a for a in sys.argv[1:] if a != "--dry-run"]
    dry_run = "--dry-run" in sys.argv[1:]
    choice = arguments[0] if arguments else ""
    if len(arguments) > 1 or choice not in commands:
        sys.exit(__doc__)
    if dry_run and choice not in ("setup", "connections"):
        sys.exit("--dry-run only works with setup and connections.")
    try:
        if dry_run:
            commands[choice](dry_run=True)
        else:
            commands[choice]()
    except (KeyboardInterrupt, EOFError):
        print("\nStopped.")


if __name__ == "__main__":
    main()
