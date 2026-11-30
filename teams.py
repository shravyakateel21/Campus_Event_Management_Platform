"""Team events: teams, and the rules that make a team valid.

Rules (set by the organizer or admin on the event page)
  * team size ........ every team needs at least `team_min` and at most `team_max` members
  * minimum teams .... the event only goes ahead with at least `min_teams` COMPLETE teams
A team below `team_min` members is "incomplete": it does not count towards the minimum
and its members cannot mark attendance until the team is complete.
"""

import re
import secrets

import mysql.connector

import db

# ---------------------------------------------------------------------------
# Schema (created automatically on start-up, like the other _ensure_* helpers)
# ---------------------------------------------------------------------------

EVENT_COLUMNS = {
    "team_event": "TINYINT(1) NOT NULL DEFAULT 0",
    "team_min": "INT NOT NULL DEFAULT 2",
    "team_max": "INT NOT NULL DEFAULT 4",
    "min_teams": "INT NOT NULL DEFAULT 2",
}


def _has_column(table, column):
    return bool(db.scalar(
        "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = DATABASE() "
        "AND table_name = %s AND column_name = %s", (table, column)))


def ensure_schema(app):
    with app.app_context():
        for column, definition in EVENT_COLUMNS.items():
            if not _has_column("events", column):
                db.execute(f"ALTER TABLE events ADD COLUMN {column} {definition}")
        db.execute(
            "CREATE TABLE IF NOT EXISTS teams ("
            " id INT AUTO_INCREMENT PRIMARY KEY,"
            " event_id INT NOT NULL,"
            " name VARCHAR(60) NOT NULL,"
            " leader_id INT NOT NULL,"
            " join_code CHAR(6) NOT NULL,"
            " created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,"
            " UNIQUE KEY uq_team_name (event_id, name),"
            " UNIQUE KEY uq_team_code (join_code),"
            " CONSTRAINT fk_team_event FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE,"
            " CONSTRAINT fk_team_leader FOREIGN KEY (leader_id) REFERENCES users(id) ON DELETE CASCADE"
            ") ENGINE=InnoDB")
        db.execute(
            "CREATE TABLE IF NOT EXISTS team_members ("
            " id INT AUTO_INCREMENT PRIMARY KEY,"
            " team_id INT NOT NULL,"
            " event_id INT NOT NULL,"
            " student_id INT NOT NULL,"
            " joined_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,"
            " UNIQUE KEY uq_member (event_id, student_id),"
            " CONSTRAINT fk_tm_team FOREIGN KEY (team_id) REFERENCES teams(id) ON DELETE CASCADE,"
            " CONSTRAINT fk_tm_event FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE,"
            " CONSTRAINT fk_tm_student FOREIGN KEY (student_id) REFERENCES users(id) ON DELETE CASCADE"
            ") ENGINE=InnoDB")


# ---------------------------------------------------------------------------
# Rules (pure functions, covered by tests/test_teams.py)
# ---------------------------------------------------------------------------

def make_code():
    """6-character join code without look-alike characters (no 0/O or 1/I)."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(6))


def is_complete(size, team_min):
    return size >= team_min


def event_status(complete_teams, min_teams):
    """(confirmed, message) for the whole event."""
    if complete_teams >= min_teams:
        return True, f"{complete_teams} complete teams. The event can go ahead (minimum {min_teams})."
    missing = min_teams - complete_teams
    return False, (f"Only {complete_teams} complete team{'s' if complete_teams != 1 else ''} so far. "
                   f"At least {min_teams} are needed, so {missing} more "
                   f"complete team{'s' if missing != 1 else ''} {'are' if missing != 1 else 'is'} required.")


def validate_settings(team_min, team_max, min_teams):
    """Error message for invalid team settings, or None."""
    if not 2 <= team_min <= team_max <= 15:
        return "Team size must satisfy 2 <= smallest <= largest <= 15."
    if not 1 <= min_teams <= 200:
        return "The minimum number of teams must be between 1 and 200."
    return None


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------

def team_of(event_id, student_id):
    """The student's team for this event, with its members, or None."""
    team = db.query_one(
        "SELECT t.* FROM teams t JOIN team_members m ON m.team_id = t.id"
        " WHERE m.event_id = %s AND m.student_id = %s", (event_id, student_id))
    if team is None:
        return None
    team["members"] = members_of(team["id"])
    return team


def members_of(team_id):
    return db.query_all(
        "SELECT u.id, u.name, u.department, (t.leader_id = u.id) AS is_leader"
        "  FROM team_members m JOIN users u ON u.id = m.student_id JOIN teams t ON t.id = m.team_id"
        " WHERE m.team_id = %s ORDER BY (t.leader_id = u.id) DESC, m.joined_at, u.name", (team_id,))


def summary(event):
    """All teams of an event plus the counts the rules need."""
    rows = db.query_all(
        "SELECT t.id, t.name, t.join_code, t.leader_id,"
        " (SELECT COUNT(*) FROM team_members m WHERE m.team_id = t.id) AS size"
        "  FROM teams t WHERE t.event_id = %s ORDER BY t.name", (event["id"],))
    for row in rows:
        row["complete"] = is_complete(row["size"], event["team_min"])
    complete = sum(1 for r in rows if r["complete"])
    confirmed, message = event_status(complete, event["min_teams"])
    return {"teams": rows, "total": len(rows), "complete": complete,
            "incomplete": len(rows) - complete, "confirmed": confirmed, "message": message}


def attendance_blocker(event, student_id):
    """Why a team-event student cannot mark attendance yet, or None."""
    if not event.get("team_event"):
        return None
    team = team_of(event["id"], student_id)
    if team is None:
        return "This is a team event and you are not in a team."
    size = len(team["members"])
    if not is_complete(size, event["team_min"]):
        return (f"Your team \"{team['name']}\" has {size} of the {event['team_min']} members it needs, "
                f"so it is not valid yet. Ask more students to join with the code {team['join_code']}.")
    return None


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def _register(event_id, student_id):
    row = db.query_one(
        "SELECT id FROM registrations WHERE event_id = %s AND student_id = %s", (event_id, student_id))
    if row:
        db.execute("UPDATE registrations SET status = 'registered', registered_at = NOW() WHERE id = %s",
                   (row["id"],))
    else:
        db.execute("INSERT INTO registrations (event_id, student_id) VALUES (%s, %s)", (event_id, student_id))


# Seats used by an event: one per TEAM on a team event, one per registered student otherwise.
SEATS_TAKEN_SQL = (
    "(CASE WHEN e.team_event = 1"
    " THEN (SELECT COUNT(*) FROM teams st WHERE st.event_id = e.id)"
    " ELSE (SELECT COUNT(*) FROM registrations sr"
    "        WHERE sr.event_id = e.id AND sr.status = 'registered') END)")


def create_team(event, student_id, name):
    """Make a team with the student as leader and register them. Returns (ok, message)."""
    name = " ".join((name or "").split())
    if not 2 <= len(name) <= 60:
        return False, "Give the team a name of 2 to 60 characters."
    for _ in range(5):
        try:
            team_id = db.execute(
                "INSERT INTO teams (event_id, name, leader_id, join_code) VALUES (%s, %s, %s, %s)",
                (event["id"], name, student_id, make_code()))
            break
        except mysql.connector.IntegrityError as exc:
            if "uq_team_name" in str(exc):
                return False, "Another team in this event already uses that name."
    else:
        return False, "Could not create the team. Please try again."
    # One team takes one seat. If two teams were created at the same moment, the later one
    # that goes over the limit is undone here.
    if db.scalar("SELECT COUNT(*) FROM teams WHERE event_id = %s", (event["id"],)) > event["capacity"]:
        db.execute("DELETE FROM teams WHERE id = %s", (team_id,))
        return False, "All team seats are taken. You can still join an existing team with its code."
    try:
        db.execute("INSERT INTO team_members (team_id, event_id, student_id) VALUES (%s, %s, %s)",
                   (team_id, event["id"], student_id))
    except mysql.connector.IntegrityError:
        db.execute("DELETE FROM teams WHERE id = %s", (team_id,))
        return False, "You are already in a team for this event."
    _register(event["id"], student_id)
    return True, f"Team \"{name}\" created. Share its code so teammates can join."


def join_team(event, student_id, code):
    team = db.query_one("SELECT * FROM teams WHERE event_id = %s AND join_code = %s",
                        (event["id"], (code or "").strip().upper()))
    if team is None:
        return False, "No team in this event has that code."
    size = db.scalar("SELECT COUNT(*) FROM team_members WHERE team_id = %s", (team["id"],))
    if size >= event["team_max"]:
        return False, f"That team is full ({event['team_max']} members)."
    try:
        db.execute("INSERT INTO team_members (team_id, event_id, student_id) VALUES (%s, %s, %s)",
                   (team["id"], event["id"], student_id))
    except mysql.connector.IntegrityError:
        return False, "You are already in a team for this event."
    _register(event["id"], student_id)
    return True, f"You joined team \"{team['name']}\"."


def leave_team(event_id, student_id):
    """Remove a student from their team: the next member becomes leader, an empty team is deleted."""
    member = db.query_one("SELECT team_id FROM team_members WHERE event_id = %s AND student_id = %s",
                          (event_id, student_id))
    if member is None:
        return
    team_id = member["team_id"]
    db.execute("DELETE FROM team_members WHERE team_id = %s AND student_id = %s", (team_id, student_id))
    rest = db.query_all("SELECT student_id FROM team_members WHERE team_id = %s ORDER BY joined_at, id", (team_id,))
    if not rest:
        db.execute("DELETE FROM teams WHERE id = %s", (team_id,))
        return
    team = db.query_one("SELECT leader_id FROM teams WHERE id = %s", (team_id,))
    if team and team["leader_id"] == student_id:
        db.execute("UPDATE teams SET leader_id = %s WHERE id = %s", (rest[0]["student_id"], team_id))
