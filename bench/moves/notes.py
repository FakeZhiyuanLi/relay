"""A small throwaway web service with data worth losing: notes in SQLite. For trying out service moves.

POST /notes {"id": "...", "text": "..."} stores a note (answered only once it is on disk; the same id again changes
nothing). GET /notes/ID reads one, GET /notes lists the ids, GET /health says how many there are.
Settings: DATA_DIR, PORT, ADDRESS. Standard library only.
"""

import json
import os
import signal
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

lock = threading.Lock()
os.makedirs(os.environ.get("DATA_DIR", "/data"), exist_ok=True)
db = sqlite3.connect(os.path.join(os.environ.get("DATA_DIR", "/data"), "notes.sqlite3"), check_same_thread=False)
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA synchronous=FULL")
db.execute("CREATE TABLE IF NOT EXISTS notes (id TEXT PRIMARY KEY, text TEXT NOT NULL)")
db.commit()


class Notes(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def answer(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        with lock:
            if self.path == "/health":
                self.answer(200, {"ok": True, "notes": db.execute("SELECT count(*) FROM notes").fetchone()[0]})
            elif self.path == "/notes":
                self.answer(200, {"ids": [r[0] for r in db.execute("SELECT id FROM notes ORDER BY id")]})
            else:
                r = db.execute("SELECT text FROM notes WHERE id = ?", (self.path.rpartition("/")[2],)).fetchone()
                self.answer(200 if r else 404, {"text": r[0]} if r else {"error": "no such note"})

    def do_POST(self):
        try:
            raw = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            note = (str(raw["id"])[:80], str(raw["text"])[:4000])
        except (ValueError, KeyError, TypeError):
            self.answer(400, {"error": "send {id, text}"})
            return
        with lock:
            db.execute("INSERT OR IGNORE INTO notes VALUES (?, ?)", note)
            db.commit()
        self.answer(201, {"id": note[0]})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128


server = Server((os.environ.get("ADDRESS", "0.0.0.0"), int(os.environ.get("PORT", "8000"))), Notes)
signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
server.serve_forever()
with lock:
    db.close()
