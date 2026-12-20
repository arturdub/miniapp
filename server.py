import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "leaderboard.db")
DB_LOCK = threading.Lock()


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db():
    with DB_LOCK:
        conn = get_db()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS leaderboard (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    score INTEGER NOT NULL DEFAULT 0,
                    kids INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_leaderboard_score ON leaderboard(score DESC, kids DESC, updated_at ASC)"
            )
            conn.commit()
        finally:
            conn.close()


def normalize_name(raw):
    name = str(raw or "").strip()
    # collapse whitespace
    name = " ".join(name.split())
    if len(name) < 2:
        return None, "Имя слишком короткое (минимум 2 символа)"
    if len(name) > 24:
        return None, "Имя слишком длинное (максимум 24 символа)"
    return name, None


def normalize_int(raw, field, min_value=0, max_value=10**12):
    try:
        value = int(raw)
    except Exception:
        return None, f"Поле {field} должно быть числом"
    if value < min_value or value > max_value:
        return None, f"Поле {field} вне допустимого диапазона"
    return value, None


def fetch_leaderboard(limit=20):
    limit = max(1, min(int(limit), 100))
    with DB_LOCK:
        conn = get_db()
        try:
            rows = conn.execute(
                """
                SELECT name, score, kids, updated_at
                FROM leaderboard
                ORDER BY score DESC, kids DESC, updated_at ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) | {"rank": i + 1} for i, r in enumerate(rows)]
        finally:
            conn.close()


def upsert_score(name, score, kids):
    with DB_LOCK:
        conn = get_db()
        try:
            existing = conn.execute(
                "SELECT name, score, kids, updated_at FROM leaderboard WHERE name = ? COLLATE NOCASE",
                (name,),
            ).fetchone()
            now = utc_now()
            if existing:
                best_score = max(int(existing["score"]), score)
                best_kids = max(int(existing["kids"]), kids)
                # keep original casing if same, but prefer latest non-empty display name
                display_name = name
                conn.execute(
                    "UPDATE leaderboard SET name = ?, score = ?, kids = ?, updated_at = ? WHERE name = ? COLLATE NOCASE",
                    (display_name, best_score, best_kids, now, name),
                )
            else:
                conn.execute(
                    "INSERT INTO leaderboard(name, score, kids, updated_at) VALUES (?, ?, ?, ?)",
                    (name, score, kids, now),
                )
            conn.commit()
            row = conn.execute(
                """
                SELECT name, score, kids, updated_at,
                       (SELECT COUNT(*) + 1 FROM leaderboard b WHERE b.score > a.score OR (b.score = a.score AND b.kids > a.kids)) AS rank
                FROM leaderboard a
                WHERE name = ? COLLATE NOCASE
                """,
                (name,),
            ).fetchone()
            return dict(row)
        finally:
            conn.close()


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=BASE_DIR, **kwargs)

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def do_OPTIONS(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/leaderboard":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_error(HTTPStatus.METHOD_NOT_ALLOWED)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/leaderboard":
            try:
                qs = parse_qs(parsed.query)
                limit = int((qs.get("limit") or ["20"])[0])
            except Exception:
                limit = 20
            items = fetch_leaderboard(limit=limit)
            self._send_json(HTTPStatus.OK, {"ok": True, "items": items})
            return
        if parsed.path == "/api/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "time": utc_now()})
            return
        return super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/api/leaderboard":
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
            return
        try:
            data = self._read_json()
        except Exception:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Некорректный JSON"})
            return

        name, err = normalize_name(data.get("name"))
        if err:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": err})
            return
        score, err = normalize_int(data.get("score"), "score", 0, 10**9)
        if err:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": err})
            return
        kids, err = normalize_int(data.get("kids", 0), "kids", 0, 10**9)
        if err:
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": err})
            return

        me = upsert_score(name, score, kids)
        items = fetch_leaderboard(limit=20)
        self._send_json(HTTPStatus.OK, {"ok": True, "me": me, "items": items})

    def log_message(self, format, *args):
        # keep console readable
        print("%s - %s" % (self.address_string(), format % args))


def main():
    init_db()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Sachok server running on http://{HOST}:{PORT}")
    print(f"DB: {DB_PATH}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
