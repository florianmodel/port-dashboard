#!/usr/bin/env python3
"""port-dashboard: a local web dashboard for every listening TCP port on your machine.

Run:        python3 ports.py              (then open http://127.0.0.1:4999)
            python3 ports.py --port 5050
Autostart:  python3 ports.py --install    (starts when you log in)
            python3 ports.py --uninstall
Works on macOS, Linux and Windows with Python 3.8+ and no dependencies.
https://github.com/florianmodel/port-dashboard
"""
__version__ = "1.0.0"

import argparse, concurrent.futures, csv, ctypes, hmac, html, io, ipaddress, json, os, platform, re, secrets
import shlex, shutil, signal, socket, subprocess, sys, threading, time
import urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if sys.version_info < (3, 8):
    sys.exit("port-dashboard needs Python 3.8 or newer.")

SYSTEM = platform.system()
IS_MAC, IS_LINUX, IS_WIN = SYSTEM == "Darwin", SYSTEM == "Linux", SYSTEM == "Windows"
if not (IS_MAC or IS_LINUX or IS_WIN):
    sys.exit(f"port-dashboard supports macOS, Linux and Windows, not {SYSTEM}.")

HOME = os.path.expanduser("~")
if IS_MAC:
    APP_DIR = os.path.join(HOME, "Library", "Application Support", "port-dashboard")
elif IS_WIN:
    APP_DIR = os.path.join(os.environ.get("LOCALAPPDATA", HOME), "port-dashboard")
else:
    APP_DIR = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(HOME, ".local", "state"), "port-dashboard")
LOG_DIR = os.path.join(APP_DIR, "logs")
STATE_FILE = os.path.join(APP_DIR, "history.json")
TOKEN_FILE = os.path.join(APP_DIR, "token")
TOKEN = ""  # loaded at startup; required on every request, so other local users can't use the API
KEEP_SECONDS = 7 * 24 * 3600
PORT = 4999  # set from --port at startup; also used to check the Host header
DEV_HINTS = re.compile(r"\b(node|npm|pnpm|yarn|bun|deno|vite|next|python\d*|uvicorn|gunicorn|flask|django|"
                       r"ruby|rails|puma|php|java|go|cargo|docker|postgres|redis|mongod|mysqld|hugo|astro)\b", re.I)
NO_RESTART = {"claude"}  # Claude app sessions only work when the app starts them
PUBLIC_ADDRS = {"*", "0.0.0.0", "[::]"}


def run(cmd, timeout=10, env=None):
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout, env=env, text=True,
                              encoding="utf-8", errors="replace",
                              creationflags=0x08000000 if IS_WIN else 0).stdout  # no console window
    except (OSError, subprocess.SubprocessError):
        return ""


def private_dir(path):
    """Create a folder only this user can read (logs and history can contain tokens from command lines)."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    if not IS_WIN: os.chmod(path, 0o700)


def private_file(path, mode="w"):
    """Open a file for writing that only this user can read."""
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if "a" in mode else os.O_TRUNC)
    return open(os.open(path, flags, 0o600), mode, **({} if "b" in mode else {"encoding": "utf-8"}))


def load_token():
    private_dir(APP_DIR)
    try:
        with open(TOKEN_FILE) as f: t = f.read().strip()
    except OSError:
        t = ""
    if len(t) < 32:
        t = secrets.token_urlsafe(32)
        with private_file(TOKEN_FILE) as f: f.write(t)
    return t


def login_url(port):
    return f"http://127.0.0.1:{port}/?token={TOKEN}"


def powershell(script):
    """Run PowerShell and parse its JSON output (always a list)."""
    out = run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
               "[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + script], timeout=20)
    try:
        data = json.loads(out) if out.strip() else []
    except ValueError:
        return []
    return data if isinstance(data, list) else [data]


def login_shell():
    if IS_MAC: return "/bin/zsh"
    sh = os.environ.get("SHELL", "")
    return sh if sh and os.path.exists(sh) else "/bin/sh"


def use_login_path():
    """Autostart gives us a bare PATH; borrow the login shell's so npm, docker, etc. are found."""
    if IS_WIN: return
    path = run([login_shell(), "-lc", 'printf %s "$PATH"'], timeout=8).strip()
    if path: os.environ["PATH"] = path


def fmt_etime(seconds):
    s = max(0, int(seconds))
    d, h, m, s = s // 86400, s % 86400 // 3600, s % 3600 // 60, s % 60
    return f"{d}-{h:02}:{m:02}:{s:02}" if d else f"{h:02}:{m:02}:{s:02}" if h else f"{m:02}:{s:02}"


_cache = {}
def cached(key, ttl, fn):
    t, v = _cache.get(key, (0, None))
    if time.time() - t > ttl:
        v = fn(); _cache[key] = (time.time(), v)
    return v


def lan_ip():
    """This machine's address on the local network. Connecting a UDP socket sends no packets."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))  # TEST-NET address, never routed
            ip = s.getsockname()[0]
        return None if ip.startswith("127.") else ip
    except OSError:
        return None


# ---------------------------------------------------------------- apps for "open in"

def _mac_app(names):
    for n in names:
        for base in ("/Applications", "/System/Applications/Utilities", "/Applications/Utilities"):
            if os.path.isdir(f"{base}/{n}.app"): return n
    return None

EDITORS = [("Cursor", "cursor"), ("Visual Studio Code", "code"), ("Zed", "zed"), ("Sublime Text", "subl")]
EDITOR_LABELS = {"Visual Studio Code": "VS Code", "code": "VS Code", "cursor": "Cursor", "zed": "Zed", "subl": "Sublime Text"}
if IS_MAC:
    EDITOR = _mac_app([e[0] for e in EDITORS])
    TERMINAL = _mac_app(["iTerm", "Ghostty", "Warp"]) or "Terminal"
    FILES_LABEL = "Finder"
else:
    EDITOR = next((cli for _, cli in EDITORS if shutil.which(cli)), None)
    if IS_WIN:
        TERMINAL = "Windows Terminal" if shutil.which("wt") else "Command Prompt"
        FILES_LABEL = "Explorer"
    else:
        TERMINAL = next((t for t in ("x-terminal-emulator", "gnome-terminal", "konsole", "xfce4-terminal", "xterm")
                         if shutil.which(t)), None)
        FILES_LABEL = "Files"
EDITOR_LABEL = EDITOR_LABELS.get(EDITOR, EDITOR)
TERMINAL_LABEL = {"x-terminal-emulator": "Terminal", "gnome-terminal": "Terminal"}.get(TERMINAL, TERMINAL)


# ---------------------------------------------------------------- listening ports, per platform

def _hex_addr(h):
    ip_hex, port_hex = h.split(":")
    b = bytes.fromhex(ip_hex)
    if len(b) == 4:
        ip = str(ipaddress.IPv4Address(b[::-1]))
    else:  # four little-endian 32-bit words
        ip = "[%s]" % ipaddress.IPv6Address(b"".join(b[i:i + 4][::-1] for i in range(0, 16, 4)))
    return ip, int(port_hex, 16)


def _read(path, binary=False):
    try:
        with open(path, "rb" if binary else "r") as f: return f.read()
    except (OSError, ValueError):
        return b"" if binary else ""


def listening():
    """[{port, pid, name, user, addrs}] for every listening TCP socket we can see."""
    rows = {}
    def add(port, pid, name, user, addr):
        r = rows.setdefault((port, pid), {"port": port, "pid": pid, "name": name, "user": user, "addrs": []})
        if addr not in r["addrs"]: r["addrs"].append(addr)

    if IS_MAC:
        pid = cmd = user = None
        for line in run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-FpcnL"]).splitlines():
            tag, val = line[:1], line[1:]
            if tag == "p": pid = int(val)
            elif tag == "c": cmd = val
            elif tag == "L": user = val
            elif tag == "n":
                addr, _, port = val.rpartition(":")
                add(int(port), pid, cmd, user, addr)
    elif IS_LINUX:
        import pwd
        socks = {}  # socket inode -> (addr, port, uid)
        for f in ("/proc/net/tcp", "/proc/net/tcp6"):
            for line in _read(f).splitlines()[1:]:
                p = line.split()
                if len(p) > 9 and p[3] == "0A":  # 0A = LISTEN
                    addr, port = _hex_addr(p[1])
                    socks[p[9]] = (addr, port, int(p[7]))
        owners = {}
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try: fds = os.listdir(f"/proc/{pid}/fd")
            except OSError: continue  # another user's process
            for fd in fds:
                try: link = os.readlink(f"/proc/{pid}/fd/{fd}")
                except OSError: continue
                if link.startswith("socket:[") and link[8:-1] in socks:
                    owners.setdefault(link[8:-1], int(pid))
        for ino, (addr, port, uid) in socks.items():
            pid = owners.get(ino)
            if pid is None: continue
            try: user = pwd.getpwuid(uid).pw_name
            except KeyError: user = str(uid)
            add(port, pid, _read(f"/proc/{pid}/comm").strip(), user, addr)
    else:
        names = {}
        for rec in csv.reader(io.StringIO(run(["tasklist", "/FO", "CSV", "/NH"]))):
            if len(rec) >= 2 and rec[1].isdigit():
                names[int(rec[1])] = re.sub(r"\.exe$", "", rec[0], flags=re.I)
        out = run(["netstat", "-ano", "-p", "TCP"]) + run(["netstat", "-ano", "-p", "TCPv6"])
        for line in out.splitlines():
            p = line.split()
            # listening sockets have no remote end; this check doesn't depend on the Windows language
            if len(p) == 5 and p[0].upper().startswith("TCP") and p[2] in ("0.0.0.0:0", "[::]:0") and p[4].isdigit():
                addr, _, port = p[1].rpartition(":")
                pid = int(p[4])
                if pid: add(int(port), pid, names.get(pid, "?"), "", addr)
    return list(rows.values())


_LINUX_BOOT = None
def _linux_proc(pid):
    """argv, ppid, start time, cpu seconds and rss bytes of a Linux process, from /proc."""
    global _LINUX_BOOT
    if _LINUX_BOOT is None:
        m = re.search(r"^btime (\d+)", _read("/proc/stat"), re.M)
        _LINUX_BOOT = int(m.group(1)) if m else 0
    stat = _read(f"/proc/{pid}/stat")
    if not stat: return None
    rest = stat[stat.rindex(")") + 2:].split()  # rest[i] is field i+3 of proc(5)
    clk = os.sysconf("SC_CLK_TCK")
    argv = [a.decode("utf-8", "replace") for a in _read(f"/proc/{pid}/cmdline", True).split(b"\0") if a]
    return {"argv": argv or [f"[{_read(f'/proc/{pid}/comm').strip()}]"], "ppid": int(rest[1]),
            "started": _LINUX_BOOT + int(rest[19]) / clk, "cpu_s": (int(rest[11]) + int(rest[12])) / clk,
            "rss": int(rest[21]) * os.sysconf("SC_PAGE_SIZE")}


_win_cache = {}  # pid -> process info; dropped when the pid stops listening
def _win_procs(pids):
    need = [int(p) for p in pids if p not in _win_cache]
    if need:
        flt = " OR ".join(f"ProcessId={p}" for p in need)
        for p in powershell(
                f'Get-CimInstance Win32_Process -Filter "{flt}" | Select-Object ProcessId,ParentProcessId,CommandLine,'
                "WorkingSetSize,@{n='Start';e={if($_.CreationDate){[DateTimeOffset]::new($_.CreationDate)"
                ".ToUnixTimeSeconds()}}} | ConvertTo-Json -Compress"):
            _win_cache[p["ProcessId"]] = p
    return {p: _win_cache.get(p, {}) for p in pids}


def proc_info(pids):
    """({pid: (uptime, command, started)}, {pid: cwd})"""
    if not pids: return {}, {}
    cmds, cwds, now = {}, {}, time.time()
    if IS_MAC:
        ids = ",".join(map(str, pids))
        ps = run(["ps", "-o", "pid=,lstart=,etime=,command=", "-p", ids], env={**os.environ, "LC_ALL": "C"})
        for line in ps.splitlines():
            parts = line.split(None, 7)  # pid, 5 lstart words, etime, command
            if len(parts) == 8:
                try: started = time.mktime(time.strptime(" ".join(parts[1:6]), "%a %b %d %H:%M:%S %Y"))
                except ValueError: started = None
                cmds[int(parts[0])] = (parts[6], parts[7], started)
        pid = None
        for line in run(["lsof", "-a", "-d", "cwd", "-p", ids, "-Fn"]).splitlines():
            if line.startswith("p"): pid = int(line[1:])
            elif line.startswith("n") and pid: cwds[pid] = line[1:]
    elif IS_LINUX:
        for pid in pids:
            p = _linux_proc(pid)
            if not p: continue
            cmds[pid] = (fmt_etime(now - p["started"]), " ".join(p["argv"]), p["started"])
            try: cwds[pid] = os.readlink(f"/proc/{pid}/cwd")
            except OSError: pass
    else:  # Windows doesn't expose another process's working folder
        for pid, p in _win_procs(pids).items():
            started = p.get("Start")
            cmds[pid] = (fmt_etime(now - started) if started else "", p.get("CommandLine") or "", started)
    return cmds, cwds


def parent_map():
    if IS_LINUX:
        out = {}
        for pid in filter(str.isdigit, os.listdir("/proc")):
            stat = _read(f"/proc/{pid}/stat")
            if stat: out[int(pid)] = int(stat[stat.rindex(")") + 2:].split()[1])
        return out
    if IS_WIN:
        return {p["ProcessId"]: p["ParentProcessId"] for p in
                powershell("Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId | ConvertTo-Json -Compress")}
    out = {}
    for line in run(["ps", "-axo", "pid=,ppid="]).splitlines():
        a, b = line.split()
        out[int(a)] = int(b)
    return out


def proc_args(pid):
    """(argv, env) exactly as the process was started, so it can be restarted. None if unavailable."""
    if IS_LINUX:
        argv = [a.decode("utf-8", "replace") for a in _read(f"/proc/{pid}/cmdline", True).split(b"\0") if a]
        env = dict(e.decode("utf-8", "replace").partition("=")[::2]
                   for e in _read(f"/proc/{pid}/environ", True).split(b"\0") if b"=" in e)
        return (argv, env) if argv else None
    if IS_WIN:  # a single command line string; Windows parses it itself
        cl = _win_cache.get(pid, {}).get("CommandLine")
        return ([cl], None) if cl else None
    # macOS: sysctl KERN_PROCARGS2. `ps` joins argv with spaces, which breaks paths with spaces.
    libc = ctypes.CDLL("/usr/lib/libc.dylib")
    argmax, sz = ctypes.c_int(0), ctypes.c_size_t(ctypes.sizeof(ctypes.c_int))
    libc.sysctl((ctypes.c_int * 2)(1, 8), 2, ctypes.byref(argmax), ctypes.byref(sz), None, 0)
    size, buf = ctypes.c_size_t(argmax.value), ctypes.create_string_buffer(argmax.value)
    if libc.sysctl((ctypes.c_int * 3)(1, 49, pid), 3, buf, ctypes.byref(size), None, 0) != 0:
        return None  # not our process, or already gone
    raw = buf.raw[:size.value]
    argc, rest = int.from_bytes(raw[:4], "little"), raw[4:]
    i = rest.index(b"\0")  # skip the executable path and its NUL padding
    while i < len(rest) and rest[i] == 0: i += 1
    parts = rest[i:].split(b"\0")
    argv = [p.decode("utf-8", "replace") for p in parts[:argc]]
    env = dict(p.decode("utf-8", "replace").partition("=")[::2] for p in parts[argc:] if b"=" in p)
    return argv, env


def proc_details(pid):
    """Extra facts for the Details dialog: ppid, parent, user, cpu, rss_mb, started, command."""
    d = {}
    if IS_MAC:
        line = run(["ps", "-o", "ppid=,user=,%cpu=,%mem=,rss=,lstart=", "-p", str(pid)]).split(None, 5)
        if len(line) == 6:
            ppid, d["user"], d["cpu"], _, rss, started = line
            d.update(started=" ".join(started.split()), rss_mb=round(int(rss) / 1024, 1), ppid=int(ppid))
        d["command"] = run(["ps", "-o", "command=", "-p", str(pid)]).strip()
    elif IS_LINUX:
        p = _linux_proc(pid)
        if p:
            d.update(ppid=p["ppid"], command=" ".join(p["argv"]), rss_mb=round(p["rss"] / 2**20, 1),
                     started=time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(p["started"])),
                     cpu=f'{100 * p["cpu_s"] / max(1, time.time() - p["started"]):.1f}')
            try:
                import pwd
                d["user"] = pwd.getpwuid(os.stat(f"/proc/{pid}").st_uid).pw_name
            except (KeyError, OSError): pass
    else:
        _win_cache.pop(pid, None)  # fresh memory numbers
        p = _win_procs([pid]).get(pid, {})
        if p:
            d.update(ppid=p.get("ParentProcessId"), command=p.get("CommandLine") or "",
                     rss_mb=round((p.get("WorkingSetSize") or 0) / 2**20, 1))
            if p.get("Start"): d["started"] = time.strftime("%a %b %d %H:%M:%S %Y", time.localtime(p["Start"]))
    if d.get("ppid"):
        d["parent"] = proc_info([d["ppid"]])[0].get(d["ppid"], ("", ""))[1]
    return d


def connection_count(pid):
    if IS_MAC:
        lines = run(["lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:ESTABLISHED"]).splitlines()
        return max(len(lines) - 1, 0)
    if IS_LINUX:
        inodes = set()
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                link = os.readlink(f"/proc/{pid}/fd/{fd}")
                if link.startswith("socket:["): inodes.add(link[8:-1])
        except OSError: return None
        n = 0
        for f in ("/proc/net/tcp", "/proc/net/tcp6"):
            for line in _read(f).splitlines()[1:]:
                p = line.split()
                if len(p) > 9 and p[3] == "01" and p[9] in inodes: n += 1  # 01 = ESTABLISHED
        return n
    return None  # Windows: netstat's state names are translated, so skip


def pid_alive(pid):
    if IS_WIN:
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h: return False
        code = ctypes.c_ulong()
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def kill_proc(pid, force, group_root=None):
    """Ask a process (or the group we started) to exit. Returns an error string or None."""
    if IS_WIN:
        target = group_root or pid
        args = ["taskkill", "/PID", str(target)] + (["/T"] if group_root else []) + (["/F"] if force else [])
        r = subprocess.run(args, capture_output=True, text=True, creationflags=0x08000000)
        return None if r.returncode == 0 else (r.stderr or r.stdout).strip() or "taskkill failed"
    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        if group_root:
            try: os.killpg(group_root, sig); return None
            except ProcessLookupError: pass
        os.kill(pid, sig)
    except ProcessLookupError:
        return None
    except PermissionError:
        return "Permission denied (owned by another user)."
    return None


def notify(title, text):
    text = text[:200]
    try:
        if IS_MAC:
            subprocess.Popen(["osascript", "-e", "on run a", "-e",
                              "display notification (item 2 of a) with title (item 1 of a)", "-e", "end run",
                              title, text], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif IS_LINUX and shutil.which("notify-send"):
            subprocess.Popen(["notify-send", "--", title, text], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif IS_WIN:  # texts go in through the environment, never into the script itself
            ps = ("$n=[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime];"
                  "$t=$n::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
                  "$x=$t.GetElementsByTagName('text');$x.Item(0).AppendChild($t.CreateTextNode($env:PD_TITLE))>$null;"
                  "$x.Item(1).AppendChild($t.CreateTextNode($env:PD_TEXT))>$null;"
                  "$n::CreateToastNotifier('port-dashboard').Show([Windows.UI.Notifications.ToastNotification]::new($t))")
            subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                             env={**os.environ, "PD_TITLE": title, "PD_TEXT": text},
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=0x08000000)
    except OSError:
        pass


# ---------------------------------------------------------------- snapshot

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k): return None  # report the 30x; never fetch another URL

_OPENER = urllib.request.build_opener(_NoRedirect)


def local_request(port, method="GET", limit=16384, deadline=1.5):
    """(status, headers, body) from http://127.0.0.1:port/ with a hard overall time limit.
    Never follows redirects, so a local server can't make the dashboard fetch other URLs."""
    req = urllib.request.Request(f"http://127.0.0.1:{port}/", method=method, headers={"User-Agent": "port-dashboard"})
    end = time.time() + deadline
    try:
        r = _OPENER.open(req, timeout=0.6)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers.items()), b""
    with r:
        body = b""
        while method != "HEAD" and len(body) < limit and time.time() < end:
            chunk = r.read1(4096) if hasattr(r, "read1") else r.read(4096)
            if not chunk: break
            body += chunk
        return r.status, dict(r.headers.items()), body


def probe(port):
    try:
        status, _, body = local_request(port)
        m = re.search(r"<title[^>]*>(.*?)</title>", body.decode("utf-8", "ignore"), re.I | re.S)
        return {"http": status, "title": html.unescape(m.group(1).strip())[:120] if m else ""}
    except Exception:
        return {"http": None, "title": ""}


def docker_ports():
    """host port -> {name, image} for running containers (empty if Docker isn't running)."""
    if not shutil.which("docker"): return {}
    out = run(["docker", "ps", "--format", "{{.Names}}\t{{.Image}}\t{{.Ports}}"], timeout=4)
    ports = {}
    for line in out.splitlines():
        name, image, mapping = (line.split("\t") + ["", ""])[:3]
        for m in re.finditer(r":(\d+)->", mapping):
            ports[int(m.group(1))] = {"name": name, "image": image}
    return ports


def project_of(cwd):
    if not cwd or cwd in ("/", HOME): return ""
    return "~" + cwd[len(HOME):] if cwd.startswith(HOME + os.sep) else cwd


def is_dev(cwd, command):
    hidden = (os.path.join(HOME, "Library"), os.path.join(HOME, "AppData"), os.path.join(HOME, ".cache"))
    in_project = cwd.startswith(HOME + os.sep) and not cwd.startswith(hidden)
    return bool(in_project or DEV_HINTS.search(command))


_probe_cache, _probing = {}, {}
_PROBE_POOL = concurrent.futures.ThreadPoolExecutor(8)

def snapshot():
    rows = listening()
    containers = cached("docker", 10, docker_ports)
    seen = {r["port"] for r in rows}
    for port, c in containers.items():  # Linux: Docker's port proxy runs as root, so its socket has no visible owner
        if port not in seen:
            rows.append({"port": port, "pid": 0, "name": c["name"], "user": "", "addrs": []})
    pids = sorted({r["pid"] for r in rows if r["pid"]})
    if IS_WIN:
        for p in list(_win_cache):
            if p not in pids: del _win_cache[p]
    cmds, cwds = proc_info(pids)
    now = time.time()
    for r in rows:  # probe each port at most every 10 s; a slow one never holds up the list
        port = r["port"]
        if port not in _probing and now - _probe_cache.get(port, (0,))[0] > 10:
            _probing[port] = _PROBE_POOL.submit(probe, port)
    if _probing:
        concurrent.futures.wait(list(_probing.values()), timeout=2)
    for port, fut in list(_probing.items()):
        if fut.done():
            _probe_cache[port] = (now, fut.result()); del _probing[port]
    for r in rows:
        etime, command, started = cmds.get(r["pid"], ("", "", None))
        cwd = cwds.get(r["pid"], "")
        r.update(command=command, uptime=etime, started=started, cwd=cwd,
                 **_probe_cache.get(r["port"], (0, {}))[1])
        r["public"] = any(a in PUBLIC_ADDRS for a in r["addrs"])
        r["dev"] = is_dev(cwd, command)
        r["project"] = project_of(cwd)
        if r["port"] in containers:
            r["container"] = containers[r["port"]]; r["dev"] = True
    return sorted(rows, key=lambda r: r["port"])


# ---------------------------------------------------------------- history + saved state
# No OS keeps a log of which ports were open, so the dashboard records what it sees.
# Saved to STATE_FILE (commands and folders only; environments stay in memory) and pruned after 7 days.

HISTORY, LATEST, LOCK = {}, None, threading.RLock()
LAUNCH = {}            # history key -> (argv, env or None, cwd): how to start it again
EXTRA_PROJECTS = set() # folders added by hand in the Start dialog
LAUNCHED = {}          # pid of a process we started -> {popen, log, argv, env, cwd, label, pids, keys, stopped}
DASH_STARTED = time.time()
_state = {"dirty": False, "saved": 0, "pruned": 0}


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f: s = json.load(f)
    except (OSError, ValueError):
        return
    for h in s.get("history", []):
        if h.get("ended") is None:  # was running when we last looked
            h["ended"] = h.get("last_seen") or h["first_seen"]
        HISTORY[h["key"]] = h
    for k, (argv, cwd) in s.get("launch", {}).items():
        LAUNCH[k] = (argv, None, cwd)
    EXTRA_PROJECTS.update(s.get("projects", []))


_SAVE_LOCK = threading.Lock()

def save_state():
    with _SAVE_LOCK:  # the collector and request handlers can save at the same time
        with LOCK:
            s = {"version": __version__, "history": list(HISTORY.values()),
                 "launch": {k: [a[0], a[2]] for k, a in LAUNCH.items()},
                 "projects": sorted(EXTRA_PROJECTS)}
        private_dir(APP_DIR)
        tmp = STATE_FILE + ".tmp"
        with private_file(tmp) as f:
            json.dump(s, f)
        os.replace(tmp, STATE_FILE)
        _state.update(dirty=False, saved=time.time())


def prune(now):
    cutoff = now - KEEP_SECONDS
    with LOCK:
        for k in [k for k, h in HISTORY.items() if h["ended"] and h["ended"] < cutoff]:
            del HISTORY[k]; LAUNCH.pop(k, None); _state["dirty"] = True
    try:
        active = {r["log"] for r in LAUNCHED.values()}
        for name in os.listdir(LOG_DIR):
            p = os.path.join(LOG_DIR, name)
            if os.path.getmtime(p) < cutoff and p not in active:
                os.remove(p)
    except OSError:
        pass
    _state["pruned"] = now


def last_line(path):
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 2000))
            lines = [l for l in f.read().decode("utf-8", "replace").splitlines() if l.strip()]
            return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", lines[-1]) if lines else ""
    except OSError:
        return ""


def watch_launched():
    """Notice when a process the dashboard started exits; alert if it wasn't stopped on purpose."""
    for root, rec in list(LAUNCHED.items()):
        code = rec["popen"].poll()
        if code is None: continue
        del LAUNCHED[root]
        _state["dirty"] = True
        if not rec["stopped"] and code != 0:  # stopped on purpose isn't an error
            for k in rec["keys"]:
                if k in HISTORY: HISTORY[k]["exit"] = code
            how = f"exit code {code}" if code > 0 else f"killed by signal {-code}"
            notify(f"{rec['label']} stopped unexpectedly", f"{how}. {last_line(rec['log'])}")


def link_launched(new_rows):
    """Tie newly seen listeners to the process the dashboard started (npm -> node, etc.)."""
    if not LAUNCHED or not new_rows: return
    ppid = parent_map()
    for k, r in new_rows:
        p, chain = r["pid"], set()
        while p and p > 1 and p not in chain:
            chain.add(p)
            if p in LAUNCHED:
                rec = LAUNCHED[p]
                rec["pids"].add(r["pid"]); rec["keys"].add(k)
                HISTORY[k]["log"] = os.path.basename(rec["log"])
                LAUNCH[k] = (rec["argv"], rec["env"], rec["cwd"])  # restart the script, not the child
                break
            p = ppid.get(p)


def collect():
    global LATEST
    rows = snapshot()
    now = time.time()
    with LOCK:
        LATEST = rows
        live, new = set(), []
        for r in rows:
            if r["pid"] == os.getpid(): continue  # the dashboard itself isn't interesting history
            k = f'{r["port"]}-{r["pid"]}'
            live.add(k)
            if k not in HISTORY:
                new.append((k, r)); _state["dirty"] = True
                if r["name"] not in NO_RESTART and r["dev"] and not r.get("container"):
                    a = proc_args(r["pid"])
                    if a: LAUNCH[k] = (*a, r["cwd"])
            h = HISTORY.setdefault(k, {"first_seen": now, "key": k})
            h.update({f: r.get(f) for f in ("port", "pid", "name", "project", "cwd", "command", "dev", "started")})
            if r.get("title"): h["title"] = r["title"]
            if r.get("container"): h["container"] = r["container"]
            h["ended"], h["last_seen"] = None, now
        for k, h in HISTORY.items():
            if k not in live and h["ended"] is None:
                h["ended"] = now; _state["dirty"] = True
        link_launched(new)
        watch_launched()
        if len(HISTORY) > 500:  # hard cap, oldest finished first
            done = sorted((h["ended"], k) for k, h in HISTORY.items() if h["ended"])
            for _, k in done[:len(HISTORY) - 500]:
                del HISTORY[k]; LAUNCH.pop(k, None)
    if now - _state["pruned"] > 3600: prune(now)
    if _state["dirty"] or now - _state["saved"] > 60: save_state()


def collector():
    while True:
        try: collect()
        except Exception as e: print("collect failed:", repr(e), flush=True)
        time.sleep(3)


# ---------------------------------------------------------------- actions

def spawn(argv, cwd, env, label):
    """Start a process detached from the dashboard, with its output going to a log file."""
    private_dir(LOG_DIR)
    safe = re.sub(r"[^\w.-]+", "-", label).strip("-")[:60]
    log = os.path.join(LOG_DIR, f"{time.strftime('%Y%m%d-%H%M%S')}-{safe}.log")
    cmd = argv[0] if IS_WIN and len(argv) == 1 else argv  # Windows command line string
    with private_file(log, "ab") as f:
        f.write(f"$ {cmd if isinstance(cmd, str) else shlex.join(cmd)}\n  in {cwd or HOME}\n\n".encode())
        f.flush()
        extra = ({"creationflags": 0x08000000 | 0x00000200} if IS_WIN  # no window, own process group
                 else {"start_new_session": True})                    # survives the dashboard
        p = subprocess.Popen(cmd, cwd=cwd or HOME, env=env or dict(os.environ), stdin=subprocess.DEVNULL,
                             stdout=f, stderr=subprocess.STDOUT, **extra)
    LAUNCHED[p.pid] = {"popen": p, "log": log, "argv": argv, "env": env, "cwd": cwd, "label": label,
                       "pids": {p.pid}, "keys": set(), "stopped": False}
    return p, os.path.basename(log)


def wait_for_port(p, port, seconds=6):
    for _ in range(int(seconds * 10)):
        time.sleep(0.1)
        if p.poll() is not None:
            return f"Exited right away (code {p.returncode})."
        if port and port in {r["port"] for r in listening()}:
            return None
    return None


def restart(key):
    with LOCK:
        h, launch = HISTORY.get(key), LAUNCH.get(key)
    if not h or not launch:
        return {"ok": False, "error": "Can't restart this one (original command unknown)."}
    if not h.get("ended"):
        return {"ok": False, "error": "It's still running."}
    if h["port"] in {r["port"] for r in listening()}:
        return {"ok": False, "error": f":{h['port']} is already in use."}
    argv, env, cwd = launch
    try:
        p, log = spawn(argv, cwd, env, f"{h.get('name')}-{h['port']}")
    except OSError as e:
        return {"ok": False, "error": str(e)}
    err = wait_for_port(p, h["port"])
    with LOCK: h["restarted"] = time.time()
    collect()
    return {"ok": not err, "error": err, "log": log}


def pkg_manager(cwd):
    for f, pm in (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("bun.lockb", "bun"), ("bun.lock", "bun")):
        if os.path.exists(os.path.join(cwd, f)): return pm
    return "npm"


def read_pkg(cwd):
    try:
        with open(os.path.join(cwd, "package.json"), encoding="utf-8") as f: return json.load(f)
    except (OSError, ValueError):
        return None


def known_dirs():
    with LOCK:
        dirs = {h.get("cwd") for h in HISTORY.values()} | {r["cwd"] for r in LATEST or []} | EXTRA_PROJECTS
    return {d for d in dirs if d and project_of(d)}


def trusted_dir(d):
    """Only run scripts or open folders that are yours and that other users can't write to;
    otherwise someone could plant a package.json in, say, /tmp and have it run as you."""
    if d not in known_dirs() or not os.path.isdir(d): return False
    if IS_WIN: return True
    st = os.stat(d)
    return st.st_uid == os.getuid() and not st.st_mode & 0o022


def projects():
    out = []
    for d in filter(trusted_dir, known_dirs()):
        pkg = read_pkg(d)
        if not isinstance(pkg, dict) or not isinstance(pkg.get("scripts"), dict) or not pkg["scripts"]: continue
        running = sorted(r["port"] for r in LATEST or [] if r["cwd"] == d)
        out.append({"cwd": d, "project": project_of(d), "name": pkg.get("name"),
                    "pm": pkg_manager(d), "scripts": pkg["scripts"], "running": running})
    return sorted(out, key=lambda p: (not p["running"], p["project"].lower()))


def run_script(cwd, script):
    if not trusted_dir(cwd):
        return {"ok": False, "error": "Unknown folder, or one other users can write to."}
    pkg = read_pkg(cwd)
    if not isinstance(pkg, dict) or script not in (pkg.get("scripts") or {}):
        return {"ok": False, "error": f"No script \"{script}\" in package.json."}
    if not re.fullmatch(r"[\w:.@/-]+", script):
        return {"ok": False, "error": "Unusual script name; run it from a terminal instead."}
    cmd = f"{pkg_manager(cwd)} run {script}"
    argv = ["cmd", "/c", cmd] if IS_WIN else [login_shell(), "-lc", cmd]  # login shell: nvm, pnpm, ... work
    try:
        p, log = spawn(argv, cwd, None, f"{os.path.basename(cwd)}-{script}")
    except OSError as e:
        return {"ok": False, "error": str(e)}
    err = wait_for_port(p, None, 1.5)
    return {"ok": not err, "error": err, "log": log, "command": cmd}


def add_project(path):
    d = os.path.realpath(os.path.expanduser(path.strip()))
    if not d.startswith(HOME + os.sep) or not os.path.isdir(d):
        return {"ok": False, "error": "Not a folder in your home directory."}
    if not read_pkg(d):
        return {"ok": False, "error": "No package.json in that folder."}
    with LOCK: EXTRA_PROJECTS.add(d)
    _state["dirty"] = True
    return {"ok": True}


def open_in(path, app):
    if not trusted_dir(path):
        return {"ok": False, "error": "Unknown folder, or one other users can write to."}
    if app == "editor" and not EDITOR or app == "terminal" and not TERMINAL:
        return {"ok": False, "error": "Not available."}
    if app not in ("files", "editor", "terminal"):
        return {"ok": False, "error": "Unknown app."}
    try:
        if IS_MAC:
            # always name the app: a plain `open` would launch a folder named *.app instead of showing it
            subprocess.Popen(["open", "-a", {"files": "Finder", "editor": EDITOR}.get(app, TERMINAL), path])
        elif IS_WIN:
            if app == "files": subprocess.Popen(["explorer", path])
            elif app == "editor": subprocess.Popen(["cmd", "/c", EDITOR, "."], cwd=path, creationflags=0x08000000)
            elif TERMINAL == "Windows Terminal": subprocess.Popen(["wt", "-d", path])
            else: subprocess.Popen(["cmd", "/c", "start", "cmd"], cwd=path)
        else:
            if app == "files": subprocess.Popen(["xdg-open", path])
            elif app == "editor": subprocess.Popen([EDITOR, path])
            else: subprocess.Popen([TERMINAL], cwd=path)
    except OSError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True}


def details(pid, port, key):
    if not pid:  # a container whose listening process we can't see
        d = {"pid": 0, "ports": [port]}
        try: d["headers"] = local_request(port, "HEAD")[1]
        except Exception: pass
        return d
    d = {"pid": pid, **proc_details(pid)}
    _, cwds = proc_info([pid])
    cwd = d["cwd"] = cwds.get(pid, "")
    d["ports"] = sorted(r["port"] for r in listening() if r["pid"] == pid)
    d["connections"] = connection_count(pid)
    with LOCK: d["log"] = HISTORY.get(key, {}).get("log")
    if cwd and project_of(cwd):
        branch = run(["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"]).strip()
        if branch: d["git_branch"] = branch
        pkg = read_pkg(cwd)
        if isinstance(pkg, dict):
            d["package"] = {"name": pkg.get("name"), "scripts": pkg.get("scripts") or {}}
    try:
        d["headers"] = local_request(port, "HEAD")[1]
    except Exception:
        pass
    return d


def read_log(name):
    path = os.path.join(LOG_DIR, os.path.basename(name))
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 64000))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return None


def stop_container(port, force):
    """Stop the container publishing this port (killing the listener would kill Docker itself)."""
    c = docker_ports().get(port)
    if not c: return None
    out = run(["docker", "kill" if force else "stop", "--", c["name"]], timeout=20)
    _cache.pop("docker", None)
    if out.strip() != c["name"]:
        return {"ok": False, "error": f"Docker couldn't stop {c['name']}."}
    return {"ok": True}


def stop(pid, force, port=None):
    if pid == os.getpid():
        return {"ok": False, "error": "That's this dashboard."}
    rows = listening()
    if port and (not pid or any(r["pid"] == pid and r["port"] == port for r in rows)):
        res = stop_container(port, force)
        if res: return res
    if not pid or pid not in {r["pid"] for r in rows}:
        return {"ok": False, "error": "Process is no longer listening."}
    root = next((rp for rp, rec in LAUNCHED.items() if pid in rec["pids"]), None)
    if root: LAUNCHED[root]["stopped"] = True  # we started it: stop the whole group (npm, node, ...)
    err = kill_proc(pid, force, root)
    if err and (force or not IS_WIN):
        return {"ok": False, "error": err}
    if not err:
        for _ in range(15):  # wait up to 3 s for it to let go of its ports
            time.sleep(0.2)
            if root: LAUNCHED[root]["popen"].poll()  # collect our own child so it doesn't linger as a zombie
            if not pid_alive(pid) or pid not in {r["pid"] for r in listening()}:
                return {"ok": True}
    return {"ok": False, "alive": True, "error": "Still running after asking it to stop."}


PAGE = r"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Localhost ports</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%231c1917'/%3E%3Cpath d='M8 11h16v12h-4v-3h-8v3H8z' fill='none' stroke='%23e7e5e4' stroke-width='2.2' stroke-linejoin='round'/%3E%3Ccircle cx='25' cy='7' r='3.2' fill='%234ade80'/%3E%3C/svg%3E">
<style>
:root{color-scheme:light dark;--bg:#fafaf9;--fg:#1c1917;--mut:#78716c;--line:#e7e5e4;--card:#fff;--acc:#2563eb;--ok:#16a34a;--warn:#d97706;--bad:#dc2626}
@media(prefers-color-scheme:dark){:root{--bg:#0c0a09;--fg:#e7e5e4;--mut:#a8a29e;--line:#292524;--card:#1c1917;--acc:#60a5fa;--ok:#4ade80;--warn:#fbbf24;--bad:#f87171}}
*{box-sizing:border-box}body{margin:0;font:14px/1.45 -apple-system,system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;gap:12px;align-items:center;flex-wrap:wrap;padding:18px 24px;border-bottom:1px solid var(--line);position:sticky;top:0;background:var(--bg);z-index:2}
h1{font-size:18px;margin:0 12px 0 0}
input[type=search],input[type=text]{padding:6px 10px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--fg);font:inherit;font-size:13px}
input[type=search]{min-width:240px}
label{color:var(--mut);display:flex;gap:6px;align-items:center}#meta{margin-left:auto;color:var(--mut);font-size:12px}
main{padding:20px 24px;display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:14px;align-items:stretch}
.c{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;display:flex;flex-direction:column;gap:6px;min-width:0}
.top{display:flex;align-items:baseline;gap:10px}.port{font:600 22px ui-monospace,Menlo,monospace;color:var(--acc)}
.name{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.title{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mut{color:var(--mut);font-size:12px}
.wrap{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.copy{cursor:copy;border-radius:4px}.copy:hover{color:var(--fg)}
.cmd{font:12px ui-monospace,Menlo,monospace;color:var(--mut)}
.tags{display:flex;gap:6px;margin-left:auto}.t{font-size:11px;padding:1px 7px;border-radius:99px;border:1px solid var(--line);color:var(--mut);white-space:nowrap}
.t.ok{color:var(--ok);border-color:currentColor}.t.warn{color:var(--warn);border-color:currentColor}.t.bad{color:var(--bad);border-color:currentColor}
.acts{display:flex;gap:8px;align-items:center;margin-top:auto;padding-top:8px}
.btn{font:inherit;font-size:12px;padding:4px 10px;border-radius:7px;border:1px solid var(--line);background:transparent;color:var(--fg);cursor:pointer;text-decoration:none;display:inline-block;white-space:nowrap}
.btn:hover{border-color:var(--mut)}.btn.stop{color:var(--bad)}.btn.stop:hover{border-color:var(--bad)}
.btn.open{color:var(--acc)}.btn.open:hover{border-color:var(--acc)}
.btn.danger{background:var(--bad);border-color:var(--bad);color:#fff}.btn.primary{background:var(--acc);border-color:var(--acc);color:#fff}
.btn[aria-disabled=true],.btn:disabled{opacity:.4;pointer-events:none}
.sp{flex:1}
.err{color:var(--bad);font-size:12px}
.empty{color:var(--mut);padding:40px;text-align:center;grid-column:1/-1}
dialog{border:1px solid var(--line);border-radius:14px;background:var(--card);color:var(--fg);padding:0;width:min(780px,92vw);max-height:86vh}
dialog::backdrop{background:rgb(0 0 0/.45)}dialog.wide{width:min(1100px,95vw)}
td.f{word-break:break-all;min-width:160px}
.mh{display:flex;align-items:center;gap:10px;padding:14px 18px;border-bottom:1px solid var(--line);position:sticky;top:0;background:var(--card);z-index:1}
.mh h2{font-size:16px;margin:0}.mh .x{margin-left:auto}
.mb{padding:14px 18px}.mf{display:flex;gap:8px;padding:12px 18px;border-top:1px solid var(--line);position:sticky;bottom:0;background:var(--card);flex-wrap:wrap}
h3{font-size:13px;margin:18px 0 8px}
.det{display:grid;grid-template-columns:140px 1fr;gap:6px 14px;font-size:12px;margin:0}
.det dt{color:var(--mut)}.det dd{margin:0;font-family:ui-monospace,Menlo,monospace;word-break:break-all}
.scripts{display:flex;flex-wrap:wrap;gap:6px}.scripts .btn{font-family:ui-monospace,Menlo,monospace;font-size:11px;padding:2px 8px}
pre.log{margin:0;font:11px/1.5 ui-monospace,Menlo,monospace;background:var(--bg);border:1px solid var(--line);border-radius:8px;
  padding:10px 12px;white-space:pre-wrap;word-break:break-all;max-height:48vh;overflow:auto}
table{width:100%;border-collapse:collapse;font-size:12px}
th{text-align:left;color:var(--mut);font-weight:500;padding:4px 8px;border-bottom:1px solid var(--line)}
td{padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}
td.p{font:600 13px ui-monospace,Menlo,monospace;white-space:nowrap}td.n{white-space:nowrap}td.a{white-space:nowrap;text-align:right}
.dot{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--mut);margin-right:6px;vertical-align:middle}.dot.on{background:var(--ok)}
.proj{padding:12px 0;border-bottom:1px solid var(--line);display:grid;gap:6px}.proj:last-of-type{border-bottom:0}
.proj .hd{display:flex;gap:8px;align-items:baseline}
.addp{display:flex;gap:8px;margin-top:14px}.addp input{flex:1}
.qr{display:flex;flex-direction:column;align-items:center;gap:10px;padding:8px 0}.qr svg{width:240px;height:240px;border-radius:10px}
.qr .url{font:600 15px ui-monospace,Menlo,monospace}
#toast{position:fixed;bottom:22px;left:50%;transform:translateX(-50%) translateY(8px);background:var(--fg);color:var(--bg);
  padding:7px 14px;border-radius:8px;font-size:12px;opacity:0;transition:.18s;pointer-events:none;z-index:10}
#toast.on{opacity:1;transform:translateX(-50%)}
#ask{width:min(440px,92vw)}#ask .mb p{margin:0 0 10px}
#ask pre{margin:0;font:11px/1.5 ui-monospace,Menlo,monospace;color:var(--mut);background:var(--bg);border:1px solid var(--line);
  border-radius:8px;padding:8px 10px;white-space:pre-wrap;word-break:break-all;max-height:140px;overflow:auto}
#ask .mf{justify-content:flex-end}
</style></head><body>
<header><h1>Localhost ports <span class="mut" id="ver" style="font-weight:400"></span></h1><input id="q" type="search" placeholder="Filter by port, process, folder…">
<label><input id="dev" type="checkbox" checked> Dev servers only</label>
<button class="btn" id="startBtn">Start…</button><button class="btn" id="histBtn">History</button><span id="meta"></span></header>
<main id="grid"></main>
<dialog id="modal"><div class="mh"><h2 id="mt"></h2><button class="btn x" id="mx">Close</button></div>
<div class="mb" id="mb"></div><div class="mf" id="mf" hidden></div></dialog>
<dialog id="ask"><div class="mh"><h2 id="at"></h2></div><div class="mb" id="ab"></div>
<div class="mf"><button class="btn" id="ano">Cancel</button><button class="btn" id="ayes"></button></div></dialog>
<div id="toast"></div>
<script>
const $=s=>document.querySelector(s), esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const key=r=>`${r.port}-${r.pid}`, msgs={}, ANSI=/\x1b\[[0-9;?]*[A-Za-z]/g;
let data=[], info={}, histItems=[];
const st=JSON.parse(localStorage.ports||"{}");if(st.dev===false)$("#dev").checked=false;

function status(r){
  if(r.http==null) return `<span class="t" title="Accepts TCP connections but doesn't answer HTTP">TCP</span>`;
  const [cls,tip]=r.http<400?["ok","Serves a page at /"]:r.http<500?["warn","Server is running, but returns "+r.http+" for / (no page at the root path)"]:["bad","Server error at /"];
  return `<span class="t ${cls}" title="${tip}">HTTP ${r.http}</span>`;
}
const openBtn=r=>`<a class="btn open" href="http://localhost:${r.port}" target="_blank" rel="noopener noreferrer" ${r.http!=null?"":'aria-disabled="true" title="Not an HTTP server"'}>Open</a>`;
const qrBtn=r=>r.public&&info.lan&&r.http!=null?`<button class="btn" data-act="qr" data-port="${r.port}" title="Open on your phone">QR</button>`:"";
function actions(r){
  const k=key(r);
  return `${openBtn(r)}<button class="btn" data-act="details" data-k="${k}">Details</button>
    <button class="btn stop" data-act="stop" data-k="${k}">Stop</button>${qrBtn(r)}
    ${msgs[k]?`<span class="err">${esc(msgs[k])}</span>`:""}`;
}
const folderBtns=dir=>dir&&dir!=="/"?`<button class="btn" data-act="reveal" data-app="files" data-path="${esc(dir)}">${esc(info.files||"Files")}</button>
  ${info.editor?`<button class="btn" data-act="reveal" data-app="editor" data-path="${esc(dir)}">${esc(info.editor)}</button>`:""}
  ${info.terminal?`<button class="btn" data-act="reveal" data-app="terminal" data-path="${esc(dir)}">${esc(info.terminal)}</button>`:""}`:"";
const base=p=>String(p||"").split(/[\\/]/).pop();

function render(){
  const q=$("#q").value.toLowerCase(),dev=$("#dev").checked;
  const rows=data.filter(r=>(!dev||r.dev)&&(!q||JSON.stringify(r).toLowerCase().includes(q)));
  $("#meta").textContent=`${rows.length} shown · ${data.length} listening · updated ${new Date().toLocaleTimeString()}`;
  $("#grid").innerHTML=rows.length?rows.map(r=>`<div class="c"><div class="top"><span class="port">:${r.port}</span>
      <span class="name">${esc(r.container?r.container.name:r.name)}</span><span class="tags">${r.container?`<span class="t" title="Docker container">Docker</span>`:""}${status(r)}
      ${r.public?`<span class="t warn" title="Bound to all interfaces: reachable from your network">LAN</span>`:""}</span></div>
      ${r.container?`<div class="mut wrap copy" title="${esc(r.container.image)}&#10;Click to copy" data-copy="${esc(r.container.image)}">🐳 ${esc(r.container.image)}</div>`:""}
      ${r.title?`<div class="title">${esc(r.title)}</div>`:""}
      ${r.project&&r.project!=="/"?`<div class="mut wrap copy" title="${esc(r.cwd)}&#10;Click to copy" data-copy="${esc(r.cwd)}">📁 ${esc(r.project)}</div>`:""}
      <div class="cmd wrap copy" title="${esc(r.command)}&#10;Click to copy" data-copy="${esc(r.command)}">${esc(r.command)}</div>
      <div class="mut">${r.pid?`PID ${r.pid} · up ${esc(r.uptime)} · ${esc(r.addrs.join(", "))}`:"Docker port (its process belongs to another user)"}</div>
      <div class="acts">${actions(r)}</div></div>`).join("")
    :`<div class="empty">Nothing matches.</div>`;
}

// ---- modal
const modal=$("#modal");
function showModal(title,body,foot,wide=false){
  clearInterval(logTimer);modal.classList.toggle("wide",wide);
  $("#mt").textContent=title;$("#mb").innerHTML=body;
  $("#mf").hidden=!foot;$("#mf").innerHTML=foot||"";
  if(!modal.open) modal.showModal();
}
$("#mx").onclick=()=>modal.close();
modal.addEventListener("click",e=>{if(e.target===modal)modal.close()});  // click on backdrop
modal.addEventListener("close",()=>clearInterval(logTimer));

const fmtTime=t=>t?new Date(t*1000).toLocaleString([], {month:"short",day:"numeric",hour:"2-digit",minute:"2-digit"}):"";
function fmtDur(s){s=Math.max(0,Math.round(s));const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);
  return d?`${d}d ${h}h`:h?`${h}h ${m}m`:m?`${m}m`:`${s}s`;}
const scriptBtns=(cwd,scripts)=>`<div class="scripts">${Object.entries(scripts||{}).map(([n,s])=>
  `<button class="btn" data-act="run" data-cwd="${esc(cwd)}" data-script="${esc(n)}" title="${esc(s)}">▶ ${esc(n)}</button>`).join("")}</div>`;

// live log, refreshed every 2 s while the box is visible
let logTimer;
function pollLog(name){
  clearInterval(logTimer);
  const tick=async()=>{
    const box=$("#logbox");if(!box||!modal.open)return clearInterval(logTimer);
    const t=await (await fetch(`/api/log?name=${encodeURIComponent(name)}`)).text();
    const atEnd=box.scrollTop+box.clientHeight>=box.scrollHeight-24;
    box.textContent=t.replace(ANSI,"")||"(no output yet)";
    if(atEnd)box.scrollTop=box.scrollHeight;
  };
  tick();logTimer=setInterval(tick,2000);
}
function openLog(name,title){
  showModal(title,`<pre class="log" id="logbox">Loading…</pre>`);pollLog(name);
}

async function openDetails(k){
  const r=data.find(x=>key(x)===k);if(!r)return;
  const foot=`${openBtn(r)}${folderBtns(r.cwd)}${qrBtn(r)}<span class="sp"></span><button class="btn stop" data-act="stop" data-k="${k}">Stop</button>`;
  showModal(`:${r.port} · ${r.container?r.container.name:r.name}`,`<p class="mut">Loading…</p>`,foot);
  const d=await (await fetch(`/api/details?pid=${r.pid}&port=${r.port}&key=${k}`)).json();
  const row=(k,v)=>v===undefined||v===""||v===null?"":`<dt>${k}</dt><dd>${v}</dd>`;
  const hdrs=d.headers?Object.entries(d.headers).map(([k,v])=>`${esc(k)}: ${esc(v)}`).join("<br>"):"";
  $("#mb").innerHTML=`${r.title?`<p style="margin:0 0 12px">${esc(r.title)}</p>`:""}<dl class="det">
    ${row("Status",status(r))}${r.container?row("Container",`${esc(r.container.name)} · ${esc(r.container.image)}`):""}
    ${row("Command",esc(d.command))}${row("Folder",d.cwd?`<span class="copy" title="Click to copy" data-copy="${esc(d.cwd)}">${esc(d.cwd)}</span>`:"")}
    ${row("Git branch",esc(d.git_branch))}${row("package.json",d.package?esc(d.package.name||"(unnamed)"):"")}
    ${d.package&&Object.keys(d.package.scripts||{}).length?row("Run script",scriptBtns(d.cwd,d.package.scripts)):""}
    ${row("Started",esc(d.started))}${row("Uptime",esc(r.uptime))}${row("CPU / memory",d.cpu!==undefined?`${esc(d.cpu)}% CPU · ${d.rss_mb} MB`:"")}
    ${row("User",esc(d.user))}${row("Parent process",d.ppid?`${d.ppid} · ${esc(d.parent)}`:"")}
    ${row("Listening on",esc(r.addrs.join(", ")))}${row("All ports",(d.ports||[]).map(p=>":"+p).join(", "))}${row("Open connections",d.connections)}
    ${row("Response headers",hdrs)}</dl>
    <h3>Output</h3>${d.log?`<pre class="log" id="logbox">Loading…</pre>`
      :`<p class="mut" style="margin:0">Only shown for servers started from this dashboard (Start…, Restart, or a script button). This one was started elsewhere, so its output goes to that terminal.</p>`}`;
  if(d.log) pollLog(d.log);
}

async function openHistory(){
  showModal("History",`<p class="mut">Loading…</p>`,"",true);
  const h=await (await fetch("/api/history")).json(), dev=$("#dev").checked;
  const items=histItems=h.items.filter(i=>!dev||i.dev), now=Date.now()/1000;
  const live=new Set(data.map(r=>r.port));
  const act=i=>(i.log?`<button class="btn" data-act="log" data-log="${esc(i.log)}" data-title=":${i.port} · ${esc(i.name)}">Output</button> `:"")+
    (!i.ended?`<button class="btn stop" data-act="hstop" data-k="${i.key}">Stop</button>`
    :i.restartable&&!live.has(i.port)?`<button class="btn" data-act="hrestart" data-k="${i.key}">Restart</button>`:"");
  const ended=i=>!i.ended?`<span style="color:var(--ok)">running</span>`
    :fmtTime(i.ended)+(i.exit?` <span class="t bad" title="Exited with an error">${i.exit>0?"exit "+i.exit:"signal "+(-i.exit)}</span>`:"");
  $("#mb").innerHTML=`<p class="mut" id="hist" style="margin:0 0 10px">Servers seen since ${fmtTime(h.since)}. Your operating system keeps no log of open ports,
    so the dashboard records them itself while it runs. Entries are kept for 7 days.</p>
    <table><tr><th>Port</th><th>Process</th><th>Folder</th><th>Started</th><th>Stopped</th><th>Ran for</th><th></th></tr>
    ${items.map(i=>`<tr><td class="p"><span class="dot ${i.ended?"":"on"}"></span>:${i.port}</td>
      <td>${esc(i.container?i.container.name:i.name)}${i.title?`<div class="mut">${esc(i.title)}</div>`:""}</td>
      <td class="mut f">${i.cwd&&i.cwd!=="/"?`<span class="copy" title="${esc(i.command)}&#10;Click to copy folder" data-copy="${esc(i.cwd)}">${esc(i.project)}</span>`:""}</td>
      <td class="n">${fmtTime(i.started)}</td><td class="n">${ended(i)}</td>
      <td class="n">${i.started?fmtDur((i.ended||now)-i.started):""}</td><td class="a">${act(i)}</td></tr>`).join("")}</table>`;
}

async function openStart(){
  showModal("Start a server",`<p class="mut">Loading…</p>`);
  const ps=await (await fetch("/api/projects")).json();
  $("#mb").innerHTML=`<p class="mut" style="margin:0 0 6px">package.json scripts from folders the dashboard has seen. Output shows up live, and in History.</p>
    ${ps.length?ps.map(p=>`<div class="proj"><div class="hd"><b>${esc(p.name||base(p.project))}</b>
      <span class="mut copy" title="${esc(p.cwd)}&#10;Click to copy" data-copy="${esc(p.cwd)}">${esc(p.project)}</span>
      <span class="sp"></span>${p.running.map(x=>`<span class="t ok">:${x} running</span>`).join(" ")}<span class="mut">${esc(p.pm)}</span></div>
      ${scriptBtns(p.cwd,p.scripts)}</div>`).join(""):`<p class="mut">No folders with a package.json yet.</p>`}
    <form class="addp" id="addp"><input type="text" id="addpath" placeholder="Add a folder, e.g. ~/Documents/Development/my-app"><button class="btn">Add</button></form>`;
  $("#addp").onsubmit=async e=>{e.preventDefault();const r=await post("/api/projects/add",{path:$("#addpath").value});
    r.ok?openStart():toast(r.error)};
}

function openQR(port){
  const url=`http://${info.lan}:${port}`, m=qr(url);
  showModal(`:${port} on your network`,`<div class="qr">${m?qrSvg(m):"URL too long"}
    <span class="url copy" title="Click to copy" data-copy="${url}">${url}</span>
    <span class="mut">Scan with your phone. It has to be on the same network as this Mac.</span></div>`);
}

$("#histBtn").onclick=openHistory;$("#startBtn").onclick=openStart;

// ---- in-app confirm: ask(title, text, detail, okLabel, kind) -> Promise<boolean>
const askDlg=$("#ask");
function ask(title,text,detail,ok,kind="danger"){
  $("#at").textContent=title;
  $("#ab").innerHTML=`<p>${esc(text)}</p>${detail?`<pre>${esc(detail)}</pre>`:""}`;
  $("#ayes").textContent=ok;$("#ayes").className="btn "+kind;
  askDlg.showModal();$("#ayes").focus();
  return new Promise(res=>{
    const done=v=>{askDlg.close();res(v)};
    $("#ayes").onclick=()=>done(true);$("#ano").onclick=()=>done(false);
    askDlg.oncancel=e=>{e.preventDefault();done(false)};   // Esc
    askDlg.onclick=e=>{if(e.target===askDlg)done(false)};  // backdrop
  });
}
let toastT;function toast(msg){const t=$("#toast");t.textContent=msg;t.classList.add("on");clearTimeout(toastT);toastT=setTimeout(()=>t.classList.remove("on"),2200)}
const post=(url,body)=>fetch(url,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)}).then(x=>x.json());

// p = {pid, port, name, command}; returns the result
async function stopProc(p,btn,k){
  const c=p.container;
  if(!await ask(`Stop :${p.port}?`,c?`This stops the Docker container ${c.name}.`:`This stops ${p.name} (PID ${p.pid}).`,c?c.image:p.command,"Stop"))return;
  if(btn){btn.disabled=true;btn.textContent="Stopping…"}
  let res=await post("/api/stop",{pid:p.pid,port:p.port,force:false});
  if(!res.ok&&res.alive&&await ask("Still running",`${c?c.name:p.name} didn't exit after a polite stop. Force it to quit? Unsaved work in it is lost.`,"","Force quit"))
    res=await post("/api/stop",{pid:p.pid,port:p.port,force:true});
  if(k) msgs[k]=res.ok?"":res.error;
  res.ok?toast(`Stopped :${p.port}`):toast(res.error||"Couldn't stop it");
  if(res.ok&&modal.open&&!$("#hist")) modal.close();
  await load();return res;
}
async function restartProc(i,btn){
  if(!await ask(`Restart :${i.port}?`,`Runs the same command again in ${i.project||"its folder"}.`,i.command,"Restart","primary"))return;
  btn.disabled=true;btn.textContent="Starting…";
  const res=await post("/api/restart",{key:i.key});
  toast(res.ok?`Restarted :${i.port}`:res.error);
  await load();
  res.log?openLog(res.log,`:${i.port} · ${i.name}`):openHistory();
}
async function runScript(cwd,script,body,btn){
  if(!await ask(`Run "${script}"?`,`Runs this package.json script in ${cwd}. Only run scripts from projects you trust.`,body,"Run","primary"))return;
  btn.disabled=true;
  const res=await post("/api/run",{cwd,script});
  btn.disabled=false;
  if(!res.log) return toast(res.error);
  if(res.error) toast(res.error);
  openLog(res.log,`${res.command} · ${base(cwd)}`);
  load();
}
document.addEventListener("click",async e=>{
  const c=e.target.closest("[data-copy]");
  if(c){await navigator.clipboard.writeText(c.dataset.copy);toast("Copied to clipboard");return}
  const b=e.target.closest("button[data-act]");if(!b)return;
  const act=b.dataset.act, k=b.dataset.k;
  if(act==="details") return openDetails(k);
  if(act==="qr") return openQR(b.dataset.port);
  if(act==="log") return openLog(b.dataset.log,b.dataset.title);
  if(act==="run") return runScript(b.dataset.cwd,b.dataset.script,b.title,b);
  if(act==="reveal"){const r=await post("/api/open",{path:b.dataset.path,app:b.dataset.app});if(!r.ok)toast(r.error);return}
  if(act==="stop"){const r=data.find(x=>key(x)===k);if(r)stopProc(r,b,k);return}
  const i=histItems.find(x=>x.key===k);if(!i)return;
  if(act==="hstop"){if((await stopProc(i,b))?.ok)openHistory()}
  if(act==="hrestart") restartProc(i,b);
});

// ---- QR code (byte mode, error correction M, versions 1-10: plenty for a LAN URL)
function qr(text){
  const ECC=[0,10,16,26,18,24,16,18,22,22,26], NB=[0,1,1,1,2,2,4,4,4,5,5];
  const bytes=[...new TextEncoder().encode(text)];
  const raw=v=>{let r=(16*v+128)*v+64;if(v>=2){const n=Math.floor(v/7)+2;r-=(25*n-10)*n-55;if(v>=7)r-=36}return r};
  const cap=v=>Math.floor(raw(v)/8)-ECC[v]*NB[v];
  let ver=1;while(ver<=10&&4+(ver<10?8:16)+bytes.length*8>cap(ver)*8)ver++;
  if(ver>10)return null;
  const bits=[],put=(v,n)=>{for(let i=n-1;i>=0;i--)bits.push((v>>>i)&1)};
  put(4,4);put(bytes.length,ver<10?8:16);bytes.forEach(b=>put(b,8));
  const capBits=cap(ver)*8;put(0,Math.min(4,capBits-bits.length));put(0,(8-bits.length%8)%8);
  for(let p=0xEC;bits.length<capBits;p^=0xEC^0x11)put(p,8);
  const data=[];for(let i=0;i<bits.length;i+=8)data.push(parseInt(bits.slice(i,i+8).join(""),2));
  const mul=(x,y)=>{let z=0;for(let i=7;i>=0;i--){z=(z<<1)^((z>>>7)*0x11D);z^=((y>>>i)&1)*x}return z};
  const deg=ECC[ver],div=new Array(deg).fill(0);div[deg-1]=1;let root=1;
  for(let i=0;i<deg;i++){for(let j=0;j<deg;j++){div[j]=mul(div[j],root);if(j+1<deg)div[j]^=div[j+1]}root=mul(root,2)}
  const rem=d=>{const r=new Array(deg).fill(0);for(const b of d){const f=b^r.shift();r.push(0);div.forEach((c,i)=>r[i]^=mul(c,f))}return r};
  const nb=NB[ver],total=Math.floor(raw(ver)/8),nShort=nb-total%nb,shortLen=Math.floor(total/nb),blocks=[];
  for(let i=0,k=0;i<nb;i++){const d=data.slice(k,k+shortLen-deg+(i<nShort?0:1));k+=d.length;const e=rem(d);if(i<nShort)d.push(0);blocks.push(d.concat(e))}
  const cw=[];for(let i=0;i<blocks[0].length;i++)blocks.forEach((b,j)=>{if(i!==shortLen-deg||j>=nShort)cw.push(b[i])});
  const size=ver*4+17,M=[...Array(size)].map(()=>Array(size).fill(false)),F=[...Array(size)].map(()=>Array(size).fill(false));
  const set=(x,y,d)=>{M[y][x]=d;F[y][x]=true};
  for(let i=0;i<size;i++){set(6,i,i%2===0);set(i,6,i%2===0)}
  for(const [cx,cy] of [[3,3],[size-4,3],[3,size-4]])for(let dy=-4;dy<=4;dy++)for(let dx=-4;dx<=4;dx++){
    const x=cx+dx,y=cy+dy;if(x>=0&&x<size&&y>=0&&y<size){const d=Math.max(Math.abs(dx),Math.abs(dy));set(x,y,d!==2&&d!==4)}}
  if(ver>1){const n=Math.floor(ver/7)+2,step=Math.ceil((ver*4+4)/(n*2-2))*2,pos=[6];for(let p=size-7;pos.length<n;p-=step)pos.splice(1,0,p);
    pos.forEach((x,i)=>pos.forEach((y,j)=>{if((i===0&&j===0)||(i===0&&j===n-1)||(i===n-1&&j===0))return;
      for(let dy=-2;dy<=2;dy++)for(let dx=-2;dx<=2;dx++)set(x+dx,y+dy,Math.max(Math.abs(dx),Math.abs(dy))!==1)}))}
  const fmt=mask=>{const d=mask;let r=d;for(let i=0;i<10;i++)r=(r<<1)^((r>>>9)*0x537);const b=((d<<10)|r)^0x5412,bit=i=>((b>>>i)&1)===1;
    for(let i=0;i<=5;i++)set(8,i,bit(i));set(8,7,bit(6));set(8,8,bit(7));set(7,8,bit(8));for(let i=9;i<15;i++)set(14-i,8,bit(i));
    for(let i=0;i<8;i++)set(size-1-i,8,bit(i));for(let i=8;i<15;i++)set(8,size-15+i,bit(i));set(8,size-8,true)};
  fmt(0);
  if(ver>=7){let r=ver;for(let i=0;i<12;i++)r=(r<<1)^((r>>>11)*0x1F25);const b=(ver<<12)|r;
    for(let i=0;i<18;i++){const c=((b>>>i)&1)===1,a=size-11+i%3,bb=Math.floor(i/3);set(a,bb,c);set(bb,a,c)}}
  let i=0;for(let right=size-1;right>=1;right-=2){if(right===6)right=5;
    for(let v=0;v<size;v++)for(let j=0;j<2;j++){const x=right-j,up=((right+1)&2)===0,y=up?size-1-v:v;
      if(!F[y][x]&&i<cw.length*8){M[y][x]=((cw[i>>>3]>>>(7-(i&7)))&1)===1;i++}}}
  for(let y=0;y<size;y++)for(let x=0;x<size;x++)if(!F[y][x]&&(x+y)%2===0)M[y][x]=!M[y][x];  // mask 0
  fmt(0);
  return M;
}
function qrSvg(M){const n=M.length;let d="";M.forEach((row,y)=>row.forEach((on,x)=>{if(on)d+=`M${x} ${y}h1v1h-1z`}));
  return `<svg viewBox="-4 -4 ${n+8} ${n+8}" shape-rendering="crispEdges"><rect x="-4" y="-4" width="${n+8}" height="${n+8}" fill="#fff"/><path d="${d}" fill="#000"/></svg>`}

let pressing=false;addEventListener("pointerdown",()=>pressing=true);addEventListener("pointerup",()=>setTimeout(()=>pressing=false,50));
async function load(){
  try{const r=await fetch("/api/ports");if(r.status===401)return location.reload();data=await r.json();if(!pressing)render()}
  catch(e){$("#meta").textContent="Dashboard server stopped"}}
$("#q").oninput=render;$("#dev").onchange=()=>{localStorage.ports=JSON.stringify({dev:$("#dev").checked});render()};
fetch("/api/info").then(r=>r.json()).then(i=>{info=i;$("#ver").textContent="v"+i.version;render()});
load();setInterval(load,3000);
</script></body></html>"""


# ---------------------------------------------------------------- HTTP server

LOCKED_PAGE = """<!DOCTYPE html><meta charset="utf-8"><title>port-dashboard</title>
<body style="font:15px/1.5 system-ui,sans-serif;max-width:560px;margin:15vh auto;padding:0 20px;color-scheme:light dark">
<h2>port-dashboard needs its login link</h2><p>For safety, the dashboard only opens with its private link. Get it with:</p>
<pre style="padding:10px;border:1px solid #8884;border-radius:8px;white-space:pre-wrap">python3 {script} --url</pre>
<p>Your browser remembers it afterwards.</p></body>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "port-dashboard"
    timeout = 15  # drop connections that stall

    def cookie_name(self): return f"pd_token_{PORT}"

    def authed(self):
        given = self.headers.get("X-Port-Dashboard-Token", "")
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == self.cookie_name(): given = given or v
        return bool(TOKEN) and hmac.compare_digest(given.encode(), TOKEN.encode())

    def send_body(self, body, ctype, code=200, extra=()):
        self.send_response(code)
        for k, v in extra: self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")  # no clickjacking via iframes
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj, code=200):
        self.send_body(json.dumps(obj).encode(), "application/json", code)

    def host_ok(self):
        # Blocks DNS rebinding: a website whose domain points at 127.0.0.1 still sends its own name as Host.
        hosts = {f"127.0.0.1:{PORT}", f"localhost:{PORT}", f"[::1]:{PORT}"}
        if PORT == 80: hosts |= {"127.0.0.1", "localhost", "[::1]"}  # browsers leave out :80
        if self.headers.get("Host", "") not in hosts:
            self.send_error(403, "Use http://127.0.0.1:%d" % PORT); return False
        # Requests started by other websites never get through, even read-only ones.
        if self.path.startswith("/api/") and self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            self.send_error(403); return False
        return True

    def api_authed(self):
        if self.authed(): return True
        self.send_json({"error": "Open the dashboard with its login link (python3 ports.py --url)."}, 401)
        return False

    def do_POST(self):
        if not self.host_ok() or not self.api_authed(): return
        # Only the dashboard page itself may change things, not other sites.
        if self.headers.get("Origin", "") != f"http://{self.headers['Host']}" \
                or self.headers.get("Content-Type") != "application/json":
            self.send_error(403); return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 <= length <= 65536: self.send_error(413); return
            req = json.loads(self.rfile.read(length))
            routes = {
                "/api/stop": lambda: stop(int(req["pid"]), bool(req.get("force")), int(req.get("port") or 0)),
                "/api/restart": lambda: restart(str(req["key"])),
                "/api/run": lambda: run_script(str(req["cwd"]), str(req["script"])),
                "/api/open": lambda: open_in(str(req["path"]), str(req["app"])),
                "/api/projects/add": lambda: add_project(str(req["path"])),
            }
            if self.path not in routes:
                self.send_error(404); return
            self.send_json(routes[self.path]())
        except (ValueError, KeyError, TypeError):
            self.send_error(400)

    def do_GET(self):
        if not self.host_ok(): return
        url = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if url.path in ("/", "/index.html"):
            token = q.get("token", "")
            if token and hmac.compare_digest(token.encode(), TOKEN.encode()):
                # login link: remember it in a cookie other sites can't use, and drop it from the address bar
                self.send_response(303)
                self.send_header("Set-Cookie", f"{self.cookie_name()}={TOKEN}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000")
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.authed():
                self.send_body(PAGE.encode(), "text/html; charset=utf-8")
            else:
                page = LOCKED_PAGE.replace("{script}", html.escape(os.path.abspath(__file__)))
                self.send_body(page.encode(), "text/html; charset=utf-8", 401)
            return
        if not self.api_authed(): return
        try:
            if url.path == "/api/ports":
                if LATEST is None: collect()
                with LOCK: rows = LATEST
                self.send_json(rows)
            elif url.path == "/api/info":
                self.send_json({"version": __version__, "platform": SYSTEM, "lan": cached("lan", 60, lan_ip),
                                "editor": EDITOR_LABEL, "terminal": TERMINAL_LABEL, "files": FILES_LABEL})
            elif url.path == "/api/details":
                self.send_json(details(int(q["pid"]), int(q["port"]), q.get("key", "")))
            elif url.path == "/api/history":
                with LOCK:
                    items = sorted(({**h, "restartable": h["key"] in LAUNCH} for h in HISTORY.values()),
                                   key=lambda h: -(h.get("started") or h["first_seen"]))
                    since = min([h["first_seen"] for h in HISTORY.values()] + [DASH_STARTED])
                self.send_json({"since": since, "items": items})
            elif url.path == "/api/projects":
                self.send_json(projects())
            elif url.path == "/api/log":
                text = read_log(q.get("name", ""))
                if text is None: self.send_error(404)
                else: self.send_body(text.encode(), "text/plain; charset=utf-8")
            else:
                self.send_error(404)
        except (ValueError, KeyError, TypeError):
            self.send_error(400)

    def log_message(self, *a): pass


# ---------------------------------------------------------------- start at login

MAC_LABEL = "local.port-dashboard"
MAC_PLIST = os.path.join(HOME, "Library", "LaunchAgents", MAC_LABEL + ".plist")
LINUX_UNIT = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"),
                          "systemd", "user", "port-dashboard.service")
WIN_STARTUP = os.path.join(os.environ.get("APPDATA", HOME), "Microsoft", "Windows", "Start Menu", "Programs",
                           "Startup", "port-dashboard.vbs")


def systemd_quote(s):
    """Quote a path for an ExecStart line (systemd expands % and $ itself)."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def install(port):
    script = os.path.abspath(__file__)
    private_dir(APP_DIR)
    if IS_MAC:
        import plistlib
        os.makedirs(os.path.dirname(MAC_PLIST), exist_ok=True)
        with open(MAC_PLIST, "wb") as f:
            plistlib.dump({
                "Label": MAC_LABEL,
                "ProgramArguments": [sys.executable, script, "--port", str(port)],
                "RunAtLoad": True,
                "KeepAlive": True,            # start again if it crashes
                "AbandonProcessGroup": True,  # servers it started keep running if it restarts
                "WorkingDirectory": APP_DIR,
                "Umask": 0o077,               # its log files are private
                "StandardOutPath": os.path.join(APP_DIR, "dashboard.log"),
                "StandardErrorPath": os.path.join(APP_DIR, "dashboard.log"),
            }, f)
        domain = f"gui/{os.getuid()}"
        subprocess.run(["launchctl", "bootout", f"{domain}/{MAC_LABEL}"], capture_output=True)
        for _ in range(20):  # bootout returns before launchd has removed the old agent
            r = subprocess.run(["launchctl", "bootstrap", domain, MAC_PLIST], capture_output=True, text=True)
            if not r.returncode: break
            time.sleep(0.5)
        else:
            sys.exit(f"launchctl failed: {r.stderr.strip()}")
        where = MAC_PLIST
    elif IS_LINUX:
        if not shutil.which("systemctl"):
            sys.exit("No systemd found. Start `python3 ports.py` from your desktop's autostart settings instead.")
        os.makedirs(os.path.dirname(LINUX_UNIT), exist_ok=True)
        with open(LINUX_UNIT, "w") as f:
            f.write("[Unit]\nDescription=port-dashboard: localhost port dashboard\n\n[Service]\n"
                    f"ExecStart={systemd_quote(sys.executable)} {systemd_quote(script)} --port {port}\n"
                    "Restart=on-failure\n"
                    "UMask=0077\n"
                    "KillMode=process\n"  # servers it started keep running if it restarts
                    "\n[Install]\nWantedBy=default.target\n")
        for args in (["daemon-reload"], ["enable", "--now", "port-dashboard.service"],
                     ["restart", "port-dashboard.service"]):
            r = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)
            if r.returncode: sys.exit(f"systemctl {' '.join(args)} failed: {r.stderr.strip()}")
        where = LINUX_UNIT
    else:
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        exe = pyw if os.path.exists(pyw) else sys.executable
        q = lambda s: '""' + s.replace('"', '') + '""'
        with open(WIN_STARTUP, "w") as f:  # a .vbs starts it without a console window
            f.write(f'CreateObject("WScript.Shell").Run "{q(exe)} {q(script)} --port {port}", 0, False\n')
        subprocess.Popen(["wscript", WIN_STARTUP])
        where = WIN_STARTUP
    global TOKEN
    TOKEN = load_token()
    print(f"Installed. port-dashboard now starts when you log in.\n  {where}\n\nOpen it once with this link"
          f" (your browser remembers it):\n  {login_url(port)}")
    time.sleep(1.5)
    import webbrowser
    webbrowser.open(login_url(port))


def uninstall(port):
    if IS_MAC:
        subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{MAC_LABEL}"], capture_output=True)
        path = MAC_PLIST
    elif IS_LINUX:
        subprocess.run(["systemctl", "--user", "disable", "--now", "port-dashboard.service"], capture_output=True)
        path = LINUX_UNIT
    else:
        path = WIN_STARTUP
        for r in listening():  # stop the running copy, and only if it really is the dashboard
            if r["port"] == port and "ports.py" in proc_info([r["pid"]])[0].get(r["pid"], ("", ""))[1]:
                kill_proc(r["pid"], True)
    if os.path.exists(path): os.remove(path)
    if IS_LINUX: subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
    print("Removed. port-dashboard no longer starts when you log in.\n"
          f"History and logs are still in {APP_DIR}; delete that folder to remove them too.")


def main():
    global PORT, TOKEN
    ap = argparse.ArgumentParser(description="A local web dashboard for every listening TCP port.")
    ap.add_argument("--port", type=int, default=4999, help="port for the dashboard (default 4999)")
    ap.add_argument("--install", action="store_true", help="start when you log in")
    ap.add_argument("--uninstall", action="store_true", help="stop starting when you log in")
    ap.add_argument("--url", action="store_true", help="print the login link and exit")
    ap.add_argument("--version", action="version", version=f"port-dashboard {__version__}")
    args = ap.parse_args()
    PORT = args.port
    if args.url:
        TOKEN = load_token(); print(login_url(args.port)); return
    if args.install: install(args.port); return
    if args.uninstall: uninstall(args.port); return

    use_login_path()
    TOKEN = load_token()
    load_state()
    def shutdown(*_):
        try: save_state()
        finally: os._exit(0)
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    threading.Thread(target=collector, daemon=True).start()
    print(f"port-dashboard {__version__} on {login_url(args.port)}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
