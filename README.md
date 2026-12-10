# port-dashboard

A small local web page that shows every server listening on your machine: what it is, which project it belongs to, and buttons to open, stop or restart it.

One Python file, no dependencies. Works on macOS, Linux and Windows with Python 3.8 or newer.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/screenshot-dark.png">
  <img alt="port-dashboard showing six local servers as cards, including two Docker containers" src="docs/screenshot-light.png">
</picture>

## Features

- **Every listening TCP port** as a card: process, command, project folder, uptime, HTTP status and page title.
- **Docker containers** show by container name and image. Stop stops the container, not Docker.
- **Open, Details, Stop** for each server, plus a QR code to open it from your phone on the same network.
- **History** of servers seen in the last 7 days, with Restart for ones that ended.
- **Start scripts** from a project's `package.json` (npm, pnpm, yarn or bun), with a log you can follow.
- **Open the folder** in Finder/Explorer, your editor (VS Code, Cursor, Zed, …) or a terminal.
- **Crash alerts:** a desktop notification when a server the dashboard started exits with an error.
- **Starts at login** if you want (launchd on macOS, a systemd user service on Linux, the Startup folder on Windows).
- Light and dark mode.

## Install

```bash
git clone https://github.com/florianmodel/port-dashboard.git
cd port-dashboard
python3 ports.py
```

The first line it prints is a login link. Open it once in your browser; a cookie remembers you after that. You can print the link again at any time:

```bash
python3 ports.py --url
```

To start the dashboard when you log in (this also opens the login link):

```bash
python3 ports.py --install
```

Remove it again with `python3 ports.py --uninstall`. Use `--port 5050` with any of these to pick another port (default 4999). On Windows, use `py` instead of `python3`.

## Security

The dashboard can stop processes and run scripts, so it is locked down:

- It only listens on `127.0.0.1`.
- Every request needs the login token (cookie or `X-Port-Dashboard-Token` header). The token is in a file only you can read.
- Requests with a foreign `Host` header (DNS rebinding) or from other websites are rejected; changes need a same-origin JSON `POST`.
- Scripts only run from folders you own that other users can't write to, and the page asks before running them.
- Logs and history are stored in a private folder:
  - macOS: `~/Library/Application Support/port-dashboard`
  - Linux: `$XDG_STATE_HOME/port-dashboard` (usually `~/.local/state/port-dashboard`)
  - Windows: `%LOCALAPPDATA%\port-dashboard`

Logs and history older than 7 days are deleted automatically.

Found a security problem? Please open a private security advisory on GitHub instead of a public issue.

## Platform notes

| | macOS | Linux | Windows |
|---|---|---|---|
| Port list | `lsof` | `/proc` | `netstat` |
| Project folder | yes | yes | no (Windows doesn't expose a process's working folder) |
| Start at login | LaunchAgent | systemd user service | Startup folder |
| Notifications | Notification Center | `notify-send` | toast |

On Linux you only see other users' processes if you run it as that user (or root). Crash alerts are only for servers the dashboard started itself.

## Tests

```bash
python3 tests/smoke_test.py
```

Starts an isolated dashboard and a test server, then checks listing, the security checks, stop, history and restart. If Docker is running it also checks containers. CI runs it on macOS, Linux and Windows.

## License

MIT
