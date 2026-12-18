# vexyline-tools

Small programs that run on YOUR machines for Vexyline: https://github.com/vexyline/vexyline-tools

| Folder | What it is |
|---|---|
| `vexyline-runner/` | The **command runner**: assistants run commands on this computer, each one approved by you (Help → Running commands on your computer). One Python 3 file, no packages. |

```sh
git clone https://github.com/vexyline/vexyline-tools
cd vexyline-tools/vexyline-runner
python3 runner.py --token "$(openssl rand -hex 24)" --cwd ~/projects --port 8765
```

Licence: AGPL-3.0 (as the Vexyline app, github.com/vexyline/vexyline-app). Security reports: SECURITY.md.
