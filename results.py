"""Results, scores and prizes for events.

Rules
  * Only students whose attendance was recorded can get a score or a prize
    (for a team event: only teams that have at least one present member).
  * Scores are for organizers and administrators ONLY. `winners()` never returns a score
    unless the caller asks for it with include_scores=True, and the student pages never do.
  * Students see the winners list (prize and name) only when the organizer ticks "show the winners"
    (results_published).
  * Saving the results at all (results_saved) releases the certificates, and a certificate mentions
    the prize the student was given whether or not the winners are shown.
  * 1st, 2nd and 3rd prize can each be given once; "Special mention" any number of times.
"""

import re

import db

PRIZES = [("1st", "1st Prize"), ("2nd", "2nd Prize"), ("3rd", "3rd Prize")]
PRIZE_LABEL = dict(PRIZES)
RANKED = ("1st", "2nd", "3rd")
MAX_SCORE = 100


def ensure_schema(app):
    """Create the results table and the 'published' flag (safe to run on every start)."""
    with app.app_context():
        db.execute(
            "CREATE TABLE IF NOT EXISTS event_results ("
            " id INT AUTO_INCREMENT PRIMARY KEY,"
            " event_id INT NOT NULL,"
            " student_id INT NOT NULL,"
            " team_id INT DEFAULT NULL,"
            " score DECIMAL(6,2) DEFAULT NULL,"
            " prize VARCHAR(10) DEFAULT NULL,"
            " updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,"
            " UNIQUE KEY uq_result (event_id, student_id),"
            " CONSTRAINT fk_res_event FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE,"
            " CONSTRAINT fk_res_student FOREIGN KEY (student_id) REFERENCES users(id) ON DELETE CASCADE"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
        has = db.scalar(
            "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = DATABASE()"
            " AND table_name = 'events' AND column_name = 'results_published'")
        if not has:
            db.execute("ALTER TABLE events ADD COLUMN results_published TINYINT(1) NOT NULL DEFAULT 0")
        # results_saved: the organizer/admin has updated the scores and prizes (this releases the
        # certificates). results_published: the winners are shown to students (and certificates
        # then mention the prize). The two are separate.
        has_saved = db.scalar(
            "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = DATABASE()"
            " AND table_name = 'events' AND column_name = 'results_saved'")
        if not has_saved:
            db.execute("ALTER TABLE events ADD COLUMN results_saved TINYINT(1) NOT NULL DEFAULT 0")
            db.execute("UPDATE events SET results_saved = 1 WHERE results_published = 1"
                       " OR id IN (SELECT DISTINCT event_id FROM event_results)")


# ---------------------------------------------------------------------------
# Who can be judged
# ---------------------------------------------------------------------------

def entries(event_id, team_event):
    """The people (or teams) who can receive a score/prize, with their current result.
    Each entry: key, name, members (list of names), department, score, prize."""
    rows = db.query_all(
        "SELECT u.id AS student_id, u.name, u.department, er.score, er.prize,"
        "       tm.team_id, t.name AS team_name"
        "  FROM registrations r"
        "  JOIN users u ON u.id = r.student_id"
        "  JOIN attendance a ON a.event_id = r.event_id AND a.student_id = r.student_id"
        "  LEFT JOIN event_results er ON er.event_id = r.event_id AND er.student_id = r.student_id"
        "  LEFT JOIN team_members tm ON tm.event_id = r.event_id AND tm.student_id = r.student_id"
        "  LEFT JOIN teams t ON t.id = tm.team_id"
        " WHERE r.event_id = %s AND r.status = 'registered' ORDER BY u.name", (event_id,))

    if not team_event:
        out = [{"key": str(r["student_id"]), "name": r["name"], "members": [],
                "department": r["department"], "score": r["score"], "prize": r["prize"],
                "student_ids": [r["student_id"]], "team_id": None} for r in rows]
    else:
        grouped = {}
        for r in rows:
            if not r["team_id"]:
                continue                      # a team event result belongs to a team
            g = grouped.setdefault(r["team_id"], {
                "key": str(r["team_id"]), "name": r["team_name"], "members": [],
                "department": r["department"], "score": r["score"], "prize": r["prize"],
                "student_ids": [], "team_id": r["team_id"]})
            g["members"].append(r["name"])
            g["student_ids"].append(r["student_id"])
        out = sorted(grouped.values(), key=lambda g: g["name"].lower())

    # Judging order: highest score first, unscored last.
    out.sort(key=lambda e: (e["score"] is None, -(e["score"] or 0), e["name"].lower()))
    return out


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------

def parse_score(text):
    """Return (whole number 0..100 or None, error or None)."""
    text = (text or "").strip()
    if not text:
        return None, None
    if not re.fullmatch(r"[0-9]{1,3}", text) or int(text) > MAX_SCORE:
        return None, f"Scores must be whole numbers from 0 to {MAX_SCORE}."
    return int(text), None


def save(event_id, team_event, form):
    """Validate and store the results form. Returns a list of error messages (empty = saved)."""
    people = entries(event_id, team_event)
    errors, chosen, taken = [], [], {}
    for p in people:
        score, problem = parse_score(form.get("score_" + p["key"]))
        if problem:
            errors.append(f"{p['name']}: {problem}")
        prize = (form.get("prize_" + p["key"]) or "").strip()
        if prize and prize not in PRIZE_LABEL:
            errors.append(f"{p['name']}: choose a valid prize.")
            prize = ""
        if prize in RANKED:
            if prize in taken:
                errors.append(f"{PRIZE_LABEL[prize]} is given to both {taken[prize]} and {p['name']}. "
                              "Each of 1st, 2nd and 3rd can go to one entry only.")
            taken[prize] = p["name"]
        chosen.append((p, score, prize or None))
    if errors:
        return errors

    conn = db.get_connection()
    cur = conn.cursor()
    try:
        cur.execute("DELETE FROM event_results WHERE event_id = %s", (event_id,))
        for p, score, prize in chosen:
            if score is None and prize is None:
                continue
            for sid in p["student_ids"]:
                cur.execute(
                    "INSERT INTO event_results (event_id, student_id, team_id, score, prize)"
                    " VALUES (%s, %s, %s, %s, %s)", (event_id, sid, p["team_id"], score, prize))
        cur.execute("UPDATE events SET results_saved = 1, results_published = %s WHERE id = %s",
                    (1 if form.get("publish") else 0, event_id))
        conn.commit()
    finally:
        cur.close()
    return []


# ---------------------------------------------------------------------------
# Reading winners
# ---------------------------------------------------------------------------

def _group(rows, include_scores):
    out, seen = [], {}
    for r in rows:
        key = (r["event_id"], r["prize"], r["team_id"] or ("s", r["student_id"]))
        item = seen.get(key)
        if item is None:
            item = {"event_id": r["event_id"], "prize": r["prize"],
                    "prize_label": PRIZE_LABEL.get(r["prize"], r["prize"]),
                    "name": r["team_name"] or r["name"], "is_team": bool(r["team_id"]),
                    "members": [], "student_ids": [], "department": r["department"]}
            if include_scores:
                item["score"] = r["score"]
            seen[key] = item
            out.append(item)
        item["student_ids"].append(r["student_id"])
        if r["team_id"]:
            item["members"].append(r["name"])
    return out


_WINNER_SQL = (
    "SELECT er.event_id, er.prize, er.score, er.team_id, er.student_id, u.name, u.department,"
    "       t.name AS team_name"
    "  FROM event_results er"
    "  JOIN users u ON u.id = er.student_id"
    "  LEFT JOIN teams t ON t.id = er.team_id"
    " WHERE er.prize IS NOT NULL")
_ORDER = " ORDER BY FIELD(er.prize, '1st', '2nd', '3rd', 'special'), er.team_id, u.name"


def winners(event_id, include_scores=False):
    """Prize winners of one event. Scores are included only when asked for."""
    rows = db.query_all(_WINNER_SQL + " AND er.event_id = %s" + _ORDER, (event_id,))
    return _group(rows, include_scores)


def all_winners():
    """Prize winners of every event, with scores (administrator reports only)."""
    rows = db.query_all(
        _WINNER_SQL.replace("SELECT er.event_id,", "SELECT e.title AS event_title, e.start_datetime, er.event_id,")
        .replace("  FROM event_results er", "  FROM event_results er JOIN events e ON e.id = er.event_id")
        + " ORDER BY e.start_datetime DESC, er.event_id, FIELD(er.prize, '1st', '2nd', '3rd', 'special'),"
          " er.team_id, u.name")
    grouped = _group(rows, True)
    info = {}
    for r in rows:
        info[r["event_id"]] = (r["event_title"], r["start_datetime"])
    for item in grouped:
        item["event_title"], item["event_date"] = info[item["event_id"]]
    return grouped


def prize_for_student(event, student_id):
    """The prize a student was given in an event, for printing on their certificate.
    It is printed as soon as the organizer/admin has assigned it. (The "show the winners" tick only
    decides whether students see the winners list on their pages, not what the certificate says.)"""
    row = db.query_one(
        "SELECT er.prize, t.name AS team_name FROM event_results er"
        "  LEFT JOIN teams t ON t.id = er.team_id"
        " WHERE er.event_id = %s AND er.student_id = %s AND er.prize IS NOT NULL",
        (event["id"], student_id))
    if not row or row["prize"] not in PRIZE_LABEL:
        return None
    return {"code": row["prize"], "label": PRIZE_LABEL[row["prize"]], "team": row["team_name"]}
