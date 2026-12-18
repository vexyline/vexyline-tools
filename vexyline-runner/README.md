# Vexyline command runner

Lets assistants in the [Vexyline](https://vexyline.com) app run commands on a computer of yours — with
**your approval in the app for every command**. One Python file, standard library only (Python 3.9+).
Works on Linux, macOS and Windows.

## Start it

Use a separate user with only the rights it needs (recommended):

```bash
sudo useradd -m vexy-agent                # Linux; macOS: System Settings → Users
sudo -u vexy-agent -i
curl -fsSLO https://raw.githubusercontent.com/vexyline/vexyline-tools/main/vexyline-runner/runner.py
python3 runner.py --token "$(openssl rand -hex 24)" --cwd ~ --port 8765
```

Then in the app: **Settings → Providers and keys → Add a provider → Command runner** — the address
`http://<this computer's address>:8765` and the token as the key.

## Safety

- It refuses to start without a token; every request must carry it.
- The app asks you before each command is sent.
- It runs as the user that starts it — give that user only what it needs.
- `--allow FILE`: one regular expression per line; only matching commands run.
- `--readonly`: a small built-in list of read-only commands.
- Output is capped, every command times out, and every command is logged.

Plain HTTP is meant for your own network (or a VPN such as Tailscale). Over the internet, put it
behind HTTPS (a reverse proxy) or use a machine from your Vexyline Cloud plan instead.

## Options

```
python3 runner.py --help
```

The full manual: https://help.vexyline.com/help/docs/commands-on-your-machine
