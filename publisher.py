"""Publish only voting CSV snapshots, with a durable retry queue."""
import json
import os
import re
import socketserver
import sqlite3
import stat
import subprocess
import tempfile
import time
from pathlib import Path

STATE = Path("/var/lib/torrino-publisher")
DATA = Path("/var/www/torrino-voting/data")
SOCKET = "/run/torrino-publisher/publish.sock"
CSV = re.compile(r"(?:[A-Za-z0-9_-]{1,20}_\d{4}-\d{2}-\d{2}|proposal_\d+)\.csv")
SSH = ("ssh -F /dev/null -i /var/lib/torrino-publisher/deploy -o IdentitiesOnly=yes "
       "-o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=8 "
       "-o UserKnownHostsFile=/opt/torrino-voting/known_hosts")
GIT_ENV = dict(os.environ, GIT_SSH_COMMAND=SSH, GIT_TERMINAL_PROMPT="0",
               GIT_AUTHOR_NAME="Torrino Voting", GIT_COMMITTER_NAME="Torrino Voting",
               GIT_AUTHOR_EMAIL="torrino-voting@localhost", GIT_COMMITTER_EMAIL="torrino-voting@localhost")
db = sqlite3.connect(STATE / "pending.sqlite")
db.execute("CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, message TEXT, paths TEXT)")
db.execute("CREATE TABLE IF NOT EXISTS snapshots (job INTEGER, path TEXT, content BLOB)")
next_retry = 0

def git(*args, data=None, env=GIT_ENV):
    result = subprocess.run(["git", "--git-dir", str(STATE / "repo.git"), *args],
                            input=data, stdout=subprocess.PIPE, timeout=30, check=True, env=env)
    return result.stdout.strip().decode("ascii")

def capture(request):
    paths = request["paths"]
    message = request["message"]
    if not isinstance(paths, list) or not 1 <= len(paths) <= 2:
        raise ValueError("Invalid number of CSV files")
    if not all(isinstance(p, str) and p.startswith("data/") and CSV.fullmatch(p[5:]) for p in paths):
        raise ValueError("Invalid CSV path")
    if len(set(paths)) != len(paths) or not isinstance(message, str) or len(message)>300 or not re.fullmatch(
            r"voting (?:in progress|completed successfully|stopped by admin [1-9A-HJ-NP-Za-km-z]{32,44}) [A-Za-z0-9_. -]+", message):
        raise ValueError("Invalid publication")
    with db:
        job = db.execute("INSERT INTO jobs(message,paths) VALUES (?,?)", (message,json.dumps(paths))).lastrowid
        for p in paths:
            fd = os.open(DATA / p[5:], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as f:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 32*1024**2:
                    raise ValueError("Invalid CSV source")
                content = f.read(info.st_size)
                if len(content) != info.st_size or b"wallet," not in content:
                    raise ValueError("Incomplete CSV")
            db.execute("INSERT INTO snapshots VALUES (?,?,?)", (job,p,content))
    return job

def publish(job, message):
    git("fetch","--quiet","--no-tags","origin","refs/heads/main")
    parent = git("rev-parse","FETCH_HEAD")
    with tempfile.TemporaryDirectory(dir=STATE) as tmp:
        env = dict(GIT_ENV, GIT_INDEX_FILE=tmp+"/index")
        git("read-tree",parent,env=env)
        for path, content in db.execute("SELECT path,content FROM snapshots WHERE job=?", (job,)):
            blob = git("hash-object","-w","--stdin",data=content)
            git("update-index","--add","--cacheinfo","100644",blob,path,env=env)
        tree = git("write-tree",env=env)
    if tree != git("rev-parse",parent+"^{tree}"):
        commit = git("commit-tree",tree,"-p",parent,"-m",message)
        git("push","origin",commit+":refs/heads/main")
    with db:
        db.execute("DELETE FROM snapshots WHERE job=?", (job,))
        db.execute("DELETE FROM jobs WHERE id=?", (job,))
    print("GitHub publication confirmed:", message, flush=True)

def drain():
    global next_retry
    while time.monotonic() >= next_retry:
        row = db.execute("SELECT id,message FROM jobs ORDER BY id LIMIT 1").fetchone()
        if not row:
            return
        try:
            publish(*row)
        except Exception as err:
            print("Publication pending; retry in 30s:", err, flush=True)
            next_retry = time.monotonic()+30
            return

class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        try:
            raw = self.rfile.readline(2049)
            if len(raw)>2048 or not raw.endswith(b"\n"):
                raise ValueError("Invalid request")
            job = capture(json.loads(raw))
            drain()
            pending = db.execute("SELECT 1 FROM jobs WHERE id=?", (job,)).fetchone()
            self.wfile.write(b"queued\n" if pending else b"published\n")
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as err:
            print("Publication request failed:", err, flush=True)

Path(SOCKET).unlink(missing_ok=True)
with socketserver.UnixStreamServer(SOCKET,Handler) as server:
    os.chmod(SOCKET,0o660)
    server.timeout=5
    while True:
        server.handle_request()
        drain()
