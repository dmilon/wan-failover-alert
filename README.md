# WAN failover alert

Get an email when your primary internet connection fails over to the secondary, and another
when it comes back. It works even behind a VPN.

If your router switches smoothly to a secondary connection, such as a 4G/5G SIM, you
may never notice that your primary one is down. This small script runs on a computer at
home and tells you.

- One Python file, no packages to install, no Docker.
- Works with any router: it only looks at which provider owns your public address.
- Waits for two matching checks before alerting, to avoid false alarms.
- Keeps unsent emails and retries them. An email the mail server refuses for about
  a day is set aside, without holding up the others.
- Pauses when a laptop leaves your home network (Linux).
- Keeps an outage history in a CSV file and emails a monthly summary.

## How it works

Every 60 seconds, the script reads your public IPv4 address. When the address
changes, it looks up the provider's network number (AS number) and compares it
with the ones you listed for your primary and secondary connections.

| Email | When |
|---|---|
| Primary connection down | The secondary connection is in use |
| Primary connection back | The primary connection is in use again, with the outage's duration |
| Unlisted connection | A provider that is neither of your connections appears for the first time |
| No internet | After a total outage of 5 minutes or more, once it is over |
| Cannot see your connection | The provider has not been recognized for 30 minutes |
| Monthly summary | When a month is over |

You choose the names: "Fiber is down: switched to SIM".

If both connections use the same provider, this method cannot tell them apart.

## Requirements

- Python 3.8 or later. Developed on Linux; home network detection and the
  background service are Linux only.
- A router that switches connections by itself. This script only watches.
- An email account that accepts SMTP with a password. Gmail, iCloud and Yahoo
  need an app password. Outlook and Hotmail cannot be used to send.

## Installation

```bash
git clone https://github.com/dmilon/wan-failover-alert.git
cd wan-failover-alert
```

Keep the folder where it is after setup: the background service runs from it.

## Setup

Run this from the project folder, while connected to your home network:

```bash
python3 wan_failover_alert.py setup
```

It asks simple questions, one at a time:

1. What to call your primary and secondary connections, and which one you are on
   now. The provider is detected for you.
2. Which email account to use. It can send a test email right away.
3. Whether you are at home, so that checks pause elsewhere.
4. Whether everything is correct, before saving.

To try the questions first, without saving, sending or starting anything:

```bash
python3 wan_failover_alert.py setup --dry-run
```

You do not need to know your secondary connection's provider yet: you get an email
the first time it is used. Then run `connections` while it is in use to add it.

On Linux with systemd, setup can also start the monitor in the background, now and
at each login. If you move the project folder, run `install-service` again.

| Command | Use |
|---|---|
| `setup` | Set up connections, email and automatic start |
| `connections` | Change or add a connection only |
| `test-email` | Send a test email |
| `status` | Show which connection is in use right now |
| `install-service` | Start automatically at login (Linux, systemd) |
| none | Monitor in this terminal, if the service is not running |

### Always-on devices (Raspberry Pi, home server)

A device that stays on at home misses fewer outages than a laptop. Run `setup` on it
over SSH, with your normal user. By default, the service only runs while that user is
logged in. To run it from boot without a login:

```bash
sudo loginctl enable-linger "$USER"
```

### Check, update, remove

```bash
systemctl --user status wan-failover-alert
tail -f ~/.local/state/wan-failover-alert/monitor.log
```

To update, from the project folder:

```bash
git pull
systemctl --user restart wan-failover-alert
```

To remove the service:

```bash
systemctl --user disable --now wan-failover-alert
rm ~/.config/systemd/user/wan-failover-alert.service
```

Your settings and history stay in `~/.config/wan-failover-alert/` and
`~/.local/state/wan-failover-alert/` until you delete them.

### Limits

Only one monitor can run at a time for each user (Linux and macOS). The computer must be on and awake: an outage that starts and ends while it is off,
asleep or away is missed.

## With a VPN

A VPN hides which connection you are on. If yours can exclude an address (often called
split tunneling, bypass or allowlist), exclude `1.0.0.1/32`. The script asks this
address first, and everything else stays on the VPN. Then run `status` to check that it
shows your own provider.

Anything else on the computer that contacts `1.0.0.1` (a public Cloudflare DNS
server) then bypasses the VPN too. Without a VPN, there is nothing to do.

## Files and privacy

Nothing is stored in this folder. The monitor uses the standard XDG locations:

| File | Content |
|---|---|
| `~/.config/wan-failover-alert/config.ini` | Settings, **including the email password in plain text** |
| `~/.local/state/wan-failover-alert/state.json` | Current state and unsent emails |
| `~/.local/state/wan-failover-alert/monitor.log` | Log, including your public IP address |
| `~/.local/state/wan-failover-alert/outages.csv` | Outage history |

If `XDG_CONFIG_HOME` or `XDG_STATE_HOME` is set, it replaces `~/.config` or
`~/.local/state`.

Do not post these files in an issue without checking them first.

Your public address is visible to the services that report it: Cloudflare, or
ipify, icanhazip and Amazon if it does not answer. The address is then looked up
on ipinfo.io, or ifconfig.co as a backup.

## Troubleshooting

| Problem | What to check |
|---|---|
| Password rejected | Gmail, iCloud and Yahoo need an app password. After a rejection, the monitor waits an hour, or until you run `setup` again |
| No email received | Your spam folder, then `monitor.log` for "not sent" or "refused" |
| `status` shows your VPN's provider | The VPN does not exclude `1.0.0.1` |
| `status` says monitoring is paused at home | The router was replaced: run `setup` again |

## Contributing

Run the tests with `python3 -m unittest discover tests`. They need no network, and
send nothing.

A commit check refuses personal data and credentials. It needs
[gitleaks](https://github.com/gitleaks/gitleaks). Turn it on once per clone:

```bash
git config core.hooksPath .githooks
```

## License

[MIT](LICENSE)
