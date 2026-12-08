"""End-to-end smoke test: starts an isolated dashboard and a test web server, then checks
listing, the security checks, stop, history and restart. Runs on macOS, Linux and Windows.

    python tests/smoke_test.py
"""
import http.server, json, os, re, socket, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "ports.py")
IS_WIN = sys.platform == "win32"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


DASH, WEB, REDIR = free_port(), free_port(), free_port()
BASE = f"http://127.0.0.1:{DASH}"
TOKEN = ""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k): return None

OPENER = urllib.request.build_opener(NoRedirect)


def req(path, body=None, headers=None):
    h = {"Host": f"127.0.0.1:{DASH}", "X-Port-Dashboard-Token": TOKEN, **(headers or {})}
    h = {k: v for k, v in h.items() if v is not None}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h.setdefault("Content-Type", "application/json")
        h.setdefault("Origin", BASE)
    r = urllib.request.Request(BASE + path, data=data, headers=h, method="POST" if body is not None else "GET")
    try:
        with OPENER.open(r, timeout=30) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if resp.headers.get_content_type() == "application/json" else raw)
    except urllib.error.HTTPError as e:
        return e.code, e.headers


def wait(what, fn, timeout=45):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v: return v
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {what}")


def row_for(port):
    _, rows = req("/api/ports")
    return next((r for r in rows if r["port"] == port), None)


def stop(pid):
    code, res = req("/api/stop", {"pid": pid})
    if res and not res["ok"] and res.get("alive"):  # Windows console apps can't be closed politely
        code, res = req("/api/stop", {"pid": pid, "force": True})
    assert code == 200 and res["ok"], res


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + (f"  ({detail})" if detail and not cond else ""), flush=True)
    if not cond: raise SystemExit(1)


def main():
    home = tempfile.mkdtemp()
    site = os.path.join(home, "site")
    os.makedirs(site)
    with open(os.path.join(site, "index.html"), "w") as f:
        f.write("<title>smoke test site</title>")
    env = {**os.environ, "HOME": home, "USERPROFILE": home, "LOCALAPPDATA": home, "APPDATA": home,
           "XDG_STATE_HOME": os.path.join(home, "state")}
    procs = []
    try:
        global TOKEN
        dash = subprocess.Popen([sys.executable, SCRIPT, "--port", str(DASH)], env=env,
                                stdout=subprocess.PIPE, text=True)
        procs.append(dash)
        first = dash.stdout.readline()
        print(first.strip().split("?")[0], flush=True)
        TOKEN = re.search(r"token=([\w-]+)", first).group(1)
        threading.Thread(target=dash.stdout.read, daemon=True).start()  # keep the pipe drained
        _, info = wait("dashboard", lambda: _safe(lambda: req("/api/info")))
        sys.path.insert(0, ROOT)
        import ports
        check("version", info["version"] == ports.__version__, info)

        web = subprocess.Popen([sys.executable, "-m", "http.server", str(WEB), "--bind", "127.0.0.1"], cwd=site, env=env)
        procs.append(web)
        r = wait("test server in the list", lambda: row_for(WEB))
        check("lists the test server", r["pid"] == web.pid, r)
        check("finds its command", "http.server" in r["command"], r["command"])
        r = wait("page title", lambda: (row_for(WEB) or {}).get("title") and row_for(WEB))
        check("reads the page title", r["title"] == "smoke test site", r.get("title"))
        if not IS_WIN:
            check("finds its folder", os.path.realpath(r["cwd"]) == os.path.realpath(site), r["cwd"])

        # security checks
        code, _ = req("/api/ports", headers={"X-Port-Dashboard-Token": None})
        check("API needs the login token", code == 401, code)
        code, _ = req("/", headers={"X-Port-Dashboard-Token": None})
        check("page needs the login token", code == 401, code)
        code, hdrs = req("/?token=" + TOKEN, headers={"X-Port-Dashboard-Token": None})
        check("login link sets a cookie", code == 303 and "HttpOnly" in hdrs.get("Set-Cookie", ""), code)
        cookie = hdrs["Set-Cookie"].split(";")[0]
        code, _ = req("/api/ports", headers={"X-Port-Dashboard-Token": None, "Cookie": cookie})
        check("cookie works", code == 200, code)
        code, _ = req("/api/ports", headers={"Sec-Fetch-Site": "cross-site"})
        check("rejects requests from other sites", code == 403, code)
        code, _ = req("/api/ports", headers={"Host": f"evil.example:{DASH}"})
        check("rejects a foreign Host (DNS rebinding)", code == 403, code)
        code, _ = req("/api/stop", {"pid": web.pid}, headers={"Origin": "http://evil.example"})
        check("rejects a foreign Origin", code == 403, code)
        code, _ = req("/api/stop", {"pid": web.pid}, headers={"Content-Type": "text/plain"})
        check("rejects non-JSON posts", code == 403, code)
        code, _ = req("/api/log?name=../history.json")
        check("log path can't escape", code == 404, code)
        check("still running after rejected requests", row_for(WEB) is not None)

        # a local server that redirects must not make the dashboard fetch the redirect target
        class Redirect(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302); self.send_header("Location", f"http://127.0.0.1:{WEB}/"); self.end_headers()
            do_HEAD = do_GET
            def log_message(self, *a): pass
        rs = http.server.HTTPServer(("127.0.0.1", REDIR), Redirect)
        threading.Thread(target=rs.serve_forever, daemon=True).start()
        r2 = wait("redirecting server", lambda: (row_for(REDIR) or {}).get("http") and row_for(REDIR))
        check("doesn't follow redirects", r2["http"] == 302 and r2["title"] == "", r2)
        rs.shutdown()

        stop(web.pid)
        wait("server to stop", lambda: row_for(WEB) is None)
        check("stops a server", True)

        _, h = req("/api/history")
        item = next((i for i in h["items"] if i["port"] == WEB), None)
        check("history has it, ended", item and item["ended"], item)
        check("history can restart it", item["restartable"], item)

        code, res = req("/api/restart", {"key": item["key"]})
        check("restart", code == 200 and res["ok"], res)
        r = wait("restarted server", lambda: row_for(WEB))
        check("restarted server listens", r["pid"] != web.pid, r)
        _, log = req("/api/log?name=" + res["log"])
        check("restart has a log", b"http.server" in log, log[:200])
        stop(r["pid"])
        wait("restarted server to stop", lambda: row_for(WEB) is None)
        check("stops the restarted server", True)
        docker_checks()
        print("all smoke tests passed")
    finally:
        for p in procs:
            if p.poll() is None: p.kill()


def docker_checks():
    """Only where Docker runs: a container shows by name, and Stop stops the container, not Docker."""
    ostype = subprocess.run(["docker", "info", "--format", "{{.OSType}}"], capture_output=True, text=True
                            ).stdout.strip() if _which("docker") else ""
    if ostype != "linux":  # not running, or Windows containers (GitHub's Windows runners)
        print(f"skip Docker checks (Docker {'runs ' + ostype + ' containers' if ostype else 'is not running'})"); return
    port, name = free_port(), f"pd-smoke-{os.getpid()}"
    image = os.environ.get("NGINX_IMAGE", "nginx:alpine")
    r = subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1:{port}:80", image],
                       capture_output=True, text=True)
    check("starts a test container", r.returncode == 0, r.stderr.strip())
    try:
        r = wait("container port", lambda: (row_for(port) or {}).get("container") and row_for(port))
        check("shows the Docker container", r["container"]["name"] == name, r)
        code, res = req("/api/stop", {"pid": r["pid"], "port": port})
        check("Stop stops the container", code == 200 and res["ok"], res)
        gone = subprocess.run(["docker", "ps", "-q", "--filter", f"name={name}"], capture_output=True, text=True)
        check("container is gone", not gone.stdout.strip())
        check("Docker itself still runs", subprocess.run(["docker", "info"], capture_output=True).returncode == 0)
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def _which(cmd):
    import shutil
    return shutil.which(cmd)


def _safe(fn):
    try: return fn()
    except OSError: return None


if __name__ == "__main__":
    main()
