"""LocalIssue backend: a small Flask server that stores reports in SQLite.

Run it with:  python app.py
Then open:    http://127.0.0.1:5000/api/reports
"""
import math
import os
import re
import sqlite3
import time

from flask import Flask, g, jsonify, request, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "localissue.db")  # created automatically on first run
MOD_TOKEN = os.environ.get("LOCALISSUE_MOD_TOKEN", "change-me-now")
CATEGORIES = {"pothole", "streetlight", "leak"}
STOP_WORDS = {"the", "and", "for", "near", "there", "this", "that", "with", "its",
              "is", "at", "on", "of", "in", "to", "it", "by"}
DEMO_CENTRE = (40.0, -75.0)  # demo neighborhood; replace with your real area later

app = Flask(__name__, static_folder=None)


class InputError(Exception):
    """Raised when a request is missing something or breaks a rule."""
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


@app.errorhandler(InputError)
def handle_input_error(e):
    return jsonify(error=str(e)), e.status


# ---------- Database setup ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
    id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    area TEXT NOT NULL,
    lat REAL NOT NULL,
    lng REAL NOT NULL,
    urgent INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open',
    show_name INTEGER NOT NULL DEFAULT 0,
    reporter_name TEXT NOT NULL DEFAULT '',
    photo TEXT NOT NULL DEFAULT '',
    hidden INTEGER NOT NULL DEFAULT 0,
    confirms INTEGER NOT NULL DEFAULT 0,
    joins INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id TEXT NOT NULL REFERENCES reports(id),
    created_at INTEGER NOT NULL,
    text TEXT NOT NULL
);
"""

# id, category, title, description, north-south offset, east-west offset, days ago, urgent, confirms, joins
SEED = [
    ("r1", "pothole", "Large pothole on Oak Street", "Deep hole in the right lane. Cars bounce hard.", 0.001, 0.001, 6, 1, 4, 1),
    ("r2", "pothole", "Pothole near the bus stop", "Hole by bus stop 12. Water collects in it.", 0.0015, 0.0012, 2, 0, 1, 0),
    ("r3", "leak", "Water leaking on Elm Avenue", "Water running from the curb near the hydrant.", -0.002, 0.0, 1, 1, 2, 0),
]


def now_ms():
    return int(time.time() * 1000)


def get_db():
    """One database connection per web request."""
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_error):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def add_event(con, report_id, text):
    con.execute("INSERT INTO events (report_id, created_at, text) VALUES (?, ?, ?)",
                (report_id, now_ms(), text))


def init_db():
    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    if con.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 0:
        for rid, cat, title, desc, dy, dx, days, urgent, confirms, joins in SEED:
            lat, lng = round(DEMO_CENTRE[0] + dy, 3), round(DEMO_CENTRE[1] + dx, 3)
            con.execute(
                "INSERT INTO reports (id, category, title, description, area, lat, lng, urgent, "
                "confirms, joins, created_at) VALUES (?, ?, ?, ?, 'Demo Neighborhood', ?, ?, ?, ?, ?, ?)",
                (rid, cat, title, desc, lat, lng, urgent, confirms, joins, now_ms() - days * 86400000))
            add_event(con, rid, "Reported by a resident")
    con.commit()
    con.close()


# ---------- Helpers ----------

def clean(value, limit):
    return str(value or "").strip()[:limit]


def parse_location(data):
    try:
        lat, lng = float(data["lat"]), float(data["lng"])
    except (KeyError, TypeError, ValueError):
        raise InputError("A location is needed.")
    # Round to about 100 m so exact locations are never stored.
    return round(lat, 3), round(lng, 3)


def distance_m(lat1, lng1, lat2, lng2):
    x = (lng2 - lng1) * 111320 * math.cos(math.radians(lat1))
    y = (lat2 - lat1) * 110574
    return math.hypot(x, y)


def words(text):
    return {w for w in re.split(r"\W+", text.lower()) if len(w) > 2 and w not in STOP_WORDS}


def similarity(a, b):
    A, B = words(a), words(b)
    union = len(A | B)
    return len(A & B) / union if union else 0.0


def report_json(con, row):
    r = dict(row)
    events = [{"t": e["created_at"], "text": e["text"]} for e in
              con.execute("SELECT created_at, text FROM events WHERE report_id = ? ORDER BY id", (r["id"],))]
    return {
        "id": r["id"], "cat": r["category"], "title": r["title"], "desc": r["description"],
        "area": r["area"], "lat": r["lat"], "lng": r["lng"], "urgent": bool(r["urgent"]),
        "status": r["status"], "showName": bool(r["show_name"]),
        # The name is only sent out when the reporter chose to show it.
        "name": r["reporter_name"] if r["show_name"] else "",
        "photo": r["photo"], "hidden": bool(r["hidden"]),
        "confirms": r["confirms"], "joins": r["joins"], "created": r["created_at"],
        "events": events,
    }


def check_moderator():
    if request.headers.get("X-Mod-Token") != MOD_TOKEN:
        raise InputError("Wrong moderator token.", 403)


# ---------- Routes ----------

@app.get("/")
def home():
    return send_from_directory(os.path.join(BASE_DIR, "static"), "index.html")


@app.get("/api/reports")
def list_reports():
    con = get_db()
    rows = con.execute("SELECT * FROM reports WHERE hidden = 0 ORDER BY created_at DESC").fetchall()
    return jsonify([report_json(con, row) for row in rows])


@app.post("/api/similar")
def find_similar():
    data = request.get_json(silent=True) or {}
    cat, desc = data.get("cat"), clean(data.get("desc"), 500)
    lat, lng = parse_location(data)
    matches = []
    for row in get_db().execute("SELECT * FROM reports WHERE hidden = 0 AND category = ?", (cat,)):
        d = distance_m(lat, lng, row["lat"], row["lng"])
        s = similarity(desc, row["title"] + " " + row["description"])
        if d < 150 and (s >= 0.15 or d < 40):
            matches.append({"id": row["id"], "title": row["title"], "d": round(d), "s": round(s, 2)})
    matches.sort(key=lambda m: m["s"], reverse=True)
    return jsonify(matches[:3])


@app.post("/api/reports")
def create_report():
    data = request.get_json(silent=True) or {}
    desc, area = clean(data.get("desc"), 500), clean(data.get("area"), 120)
    cat = data.get("cat")
    if not desc or not area or cat not in CATEGORIES:
        raise InputError("Please add a description, a street or landmark, and a valid problem type.")
    lat, lng = parse_location(data)
    photo = data.get("photo") or ""
    if photo and not photo.startswith("data:image/jpeg;base64,"):
        raise InputError("The photo must be a JPEG image.")
    if len(photo) > 300_000:
        raise InputError("That photo is too large. Try a smaller one.")
    report_id = "r" + str(now_ms())
    title = desc if len(desc) <= 60 else desc[:57] + "..."
    con = get_db()
    con.execute(
        "INSERT INTO reports (id, category, title, description, area, lat, lng, urgent, show_name, "
        "reporter_name, photo, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (report_id, cat, title, desc, area, lat, lng, int(bool(data.get("urgent"))),
         int(bool(data.get("showName"))), clean(data.get("name"), 40), photo, now_ms()))
    add_event(con, report_id, "Reported by a resident")
    con.commit()
    row = con.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    return jsonify(report_json(con, row)), 201


@app.post("/api/reports/<report_id>/actions")
def report_action(report_id):
    data = request.get_json(silent=True) or {}
    con = get_db()
    row = con.execute("SELECT * FROM reports WHERE id = ? AND hidden = 0", (report_id,)).fetchone()
    if row is None:
        return jsonify(error="Report not found."), 404
    action = data.get("action")
    if action == "still":
        con.execute("UPDATE reports SET confirms = confirms + 1 WHERE id = ?", (report_id,))
        add_event(con, report_id, "Another resident confirmed it is still there")
    elif action == "join":
        con.execute("UPDATE reports SET joins = joins + 1 WHERE id = ?", (report_id,))
        add_event(con, report_id, "Another resident joined this report")
    elif action == "fixed":
        con.execute("UPDATE reports SET status = 'fixed' WHERE id = ?", (report_id,))
        add_event(con, report_id, "A resident says it looks fixed. The city has not confirmed this.")
    elif action == "update":
        text = clean(data.get("text"), 300)
        if not text:
            raise InputError("Write an update first.")
        add_event(con, report_id, text)
    else:
        raise InputError("Unknown action.")
    con.commit()
    row = con.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
    return jsonify(report_json(con, row))


@app.get("/api/mod/reports")
def mod_list():
    check_moderator()
    con = get_db()
    rows = con.execute("SELECT * FROM reports ORDER BY created_at DESC").fetchall()
    return jsonify([report_json(con, row) for row in rows])


@app.post("/api/mod/reports/<report_id>/hidden")
def mod_set_hidden(report_id):
    check_moderator()
    hidden = 1 if (request.get_json(silent=True) or {}).get("hidden") else 0
    con = get_db()
    con.execute("UPDATE reports SET hidden = ? WHERE id = ?", (hidden, report_id))
    con.commit()
    return jsonify(ok=True, hidden=bool(hidden))


init_db()  # create the database file and tables when the app starts

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    # 0.0.0.0 lets phones on the same Wi-Fi reach the app. Debug mode stays off unless DEBUG=1.
    app.run(host="0.0.0.0", port=port, debug=os.environ.get("DEBUG") == "1")
