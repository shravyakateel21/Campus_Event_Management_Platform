"""Organizer module: create and run events, monitor registrations and attendance."""

import csv
import io
from datetime import datetime

import mysql.connector
from flask import (Blueprint, Response, abort, current_app, flash, g, redirect,
                   render_template, request, url_for)

import db
import departments
import wifi
import certmail
import clash
import results
import teams
from security import role_required


organizer_bp = Blueprint("organizer", __name__, url_prefix="/organizer")

DATETIME_INPUT = "%Y-%m-%dT%H:%M"


def _parse_dt(raw):
    try:
        return datetime.strptime(raw, DATETIME_INPUT)
    except (TypeError, ValueError):
        return None


def _owned_event(event_id):
    """Admins can open any event; an organizer only their own."""
    event = db.query_one(
        "SELECT e.*, u.name AS organizer_name FROM events e "
        "JOIN users u ON u.id = e.organizer_id WHERE e.id = %s", (event_id,))
    if event is None:
        abort(404)
    if g.user["role"] != "admin" and event["organizer_id"] != g.user["id"]:
        abort(403)
    return event


def _read_event_form(exclude_id=None):
    """Pull the event form out of the request and validate it."""
    form = {
        "title": request.form.get("title", "").strip(),
        "description": request.form.get("description", "").strip(),
        "category": request.form.get("category", "").strip() or "General",
        "venue": request.form.get("venue", "").strip(),
        "start_datetime": request.form.get("start_datetime", ""),
        "end_datetime": request.form.get("end_datetime", ""),
        "registration_deadline": request.form.get("registration_deadline", ""),
        "capacity": request.form.get("capacity", "").strip(),
        "wifi_ssid": request.form.get("wifi_ssid", "").strip(),
        "wifi_cidr": request.form.get("wifi_cidr", "").strip(),
        "wifi_public_ip": request.form.get("wifi_public_ip", "").strip(),
        "department": request.form.get("department", "").strip().upper(),
        "department2": request.form.get("department2", "").strip().upper(),
        "open_to_all": "1" if request.form.get("open_to_all") else "",
        "team_event": "1" if request.form.get("team_event") else "",
        "team_min": request.form.get("team_min", "").strip() or "2",
        "team_max": request.form.get("team_max", "").strip() or "4",
        "min_teams": request.form.get("min_teams", "").strip() or "2",
    }
    errors = []

    if not 4 <= len(form["title"]) <= 120:
        errors.append("The event title must be 4 to 120 characters.")
    if not form["venue"] or len(form["venue"]) > 120:
        errors.append("Enter the venue (up to 120 characters).")
    if len(form["category"]) > 40:
        errors.append("The category can be up to 40 characters.")
    if len(form["description"]) > 3000:
        errors.append("The description can be up to 3000 characters.")

    start = _parse_dt(form["start_datetime"])
    end = _parse_dt(form["end_datetime"])
    deadline = _parse_dt(form["registration_deadline"])
    if start is None:
        errors.append("Enter the start date and time.")
    if end is None:
        errors.append("Enter the end date and time.")
    if start and end and end <= start:
        errors.append("The end time must be after the start time.")
    if exclude_id is None:  # creating a new event
        if start and start < datetime.now():
            errors.append("The start date and time cannot be in the past.")
        if deadline and deadline < datetime.now():
            errors.append("The registration deadline cannot be in the past.")
    if deadline is None:
        errors.append("Enter the registration deadline.")
    if deadline and start and deadline > start:
        errors.append("The registration deadline must fall on or before the start time.")
    if start and end and end > start and form["venue"]:
        booked = clash.venue_clash(form["venue"], start, end, exclude_id)
        if booked:
            errors.append(
                f"The venue \"{form['venue']}\" is already booked for \"{booked['title']}\" "
                f"({booked['start_datetime'].strftime('%d %b, %I:%M %p')} to "
                f"{booked['end_datetime'].strftime('%d %b, %I:%M %p')}). Choose another venue or time.")
    try:
        capacity = int(form["capacity"])
        if not 1 <= capacity <= 100000:
            raise ValueError
    except ValueError:
        capacity = None
        errors.append("Seats must be a whole number between 1 and 100000.")

    invalid_ranges = wifi.validate_cidr_text(form["wifi_cidr"])
    if invalid_ranges:
        errors.append("These network ranges are not valid: " + ", ".join(invalid_ranges))
    if not form["wifi_cidr"] and not form["wifi_public_ip"]:
        errors.append("Add the venue network range, or the campus gateway IP, "
                      "so students can mark attendance.")

    if form["department"] not in departments.DEPARTMENTS:
        errors.append("Choose the department organizing this event.")
    if form["department2"] and form["department2"] not in departments.DEPARTMENTS:
        errors.append("Choose a valid second department.")
    if form["department2"] and form["department2"] == form["department"]:
        form["department2"] = ""   # same as the first one: ignore it

    team_values = (0, 2, 4, 2)
    if form["team_event"]:
        try:
            t_min, t_max, t_teams = (int(form["team_min"]), int(form["team_max"]), int(form["min_teams"]))
        except ValueError:
            errors.append("Team sizes and the minimum number of teams must be whole numbers.")
        else:
            problem = teams.validate_settings(t_min, t_max, t_teams)
            if problem:
                errors.append(problem)
            else:
                team_values = (1, t_min, t_max, t_teams)

    values = None
    if not errors:
                values = (form["title"], form["description"] or None, form["category"], form["venue"],
                  start, end, deadline, capacity,
                  form["wifi_ssid"] or None, form["wifi_cidr"] or None,
                  form["wifi_public_ip"] or None, form["department"],
                  1 if form["open_to_all"] else 0, form["department2"] or None) + team_values
    return form, errors, values


@organizer_bp.route("/")
@role_required("organizer", "admin")
def dashboard():
    oid = g.user["id"]
    mine = db.query_all(
        "SELECT e.*, "
        " (SELECT COUNT(*) FROM registrations r WHERE r.event_id = e.id AND r.status='registered') AS registered_count,"
        " " + teams.SEATS_TAKEN_SQL + " AS seats_taken,"
        " (SELECT COUNT(*) FROM attendance a WHERE a.event_id = e.id) AS attended_count"
        " FROM events e WHERE e.organizer_id = %s ORDER BY e.start_datetime DESC", (oid,))
    stats = {
        "events": len(mine),
        "pending": sum(1 for e in mine if e["status"] == "pending"),
        "registrations": db.scalar(
            "SELECT COUNT(*) FROM registrations r JOIN events e ON e.id = r.event_id "
            "WHERE e.organizer_id = %s AND r.status = 'registered'", (oid,)) or 0,
        "attendance": db.scalar(
            "SELECT COUNT(*) FROM attendance a JOIN events e ON e.id = a.event_id "
            "WHERE e.organizer_id = %s", (oid,)) or 0,
    }
    return render_template("organizer/dashboard.html", events=mine, stats=stats,
                           now=datetime.now())


@organizer_bp.route("/events/new", methods=["GET", "POST"])
@role_required("organizer", "admin")
def create_event():
    form = {k: "" for k in ("title", "description", "category", "venue", "start_datetime",
                            "end_datetime", "registration_deadline", "capacity",
                            "wifi_ssid", "wifi_cidr", "wifi_public_ip", "department", "department2",
                            "open_to_all", "team_event")}
    form.update(team_min="2", team_max="4", min_teams="2")
    form["capacity"] = "100"
    form["department"], _ = departments.resolve(None, g.user.get("department"))

    if request.method == "POST":
        form, errors, values = _read_event_form()
        if errors:
            for message in errors:
                flash(message, "error")
            return render_template("organizer/event_form.html", form=form, event=None)

        # Events an administrator creates need no approval; organizers' events do.
        status = "approved" if g.user["role"] == "admin" else "pending"
        event_id = db.execute(
            "INSERT INTO events (title, description, category, venue, start_datetime,"
            " end_datetime, registration_deadline, capacity, wifi_ssid, wifi_cidr,"
            " wifi_public_ip, department, open_to_all, department2, team_event, team_min, team_max,"
            " min_teams, organizer_id, status)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            values + (g.user["id"], status))
        if status == "approved":
            flash("Event saved and visible to students.", "success")
        else:
            flash("Event saved and sent to the administrator for approval.", "success")
        return redirect(url_for("organizer.event_detail", event_id=event_id))

    return render_template("organizer/event_form.html", form=form, event=None)

@organizer_bp.route("/events/<int:event_id>/edit", methods=["GET", "POST"])
@role_required("organizer", "admin")
def edit_event(event_id):
    event = _owned_event(event_id)

    # An event can be edited until it is over (a running event can still be corrected).
    if event["end_datetime"] < datetime.now():
        flash("This event is over and can no longer be edited.", "error")
        return redirect(url_for("organizer.event_detail", event_id=event_id))

    # Organizers can only edit events that are still waiting for approval.
    if g.user["role"] != "admin" and event["status"] != "pending":
        flash("This event can no longer be edited.", "error")
        return redirect(url_for("organizer.dashboard"))
    if request.method == "POST":
        form, errors, values = _read_event_form(exclude_id=event_id)
        if errors:
            for message in errors:
                flash(message, "error")
            return render_template("organizer/event_form.html", form=form, event=event)

                # An organizer's edit sends the event back for approval; an administrator
        # is the approver, so an admin's edit keeps the status as it is.
        if g.user["role"] != "admin" and event["status"] in ("approved", "rejected"):
            new_status = "pending"
        else:
            new_status = event["status"]
        db.execute(
            "UPDATE events SET title=%s, description=%s, category=%s, venue=%s,"
            " start_datetime=%s, end_datetime=%s, registration_deadline=%s, capacity=%s,"
            " wifi_ssid=%s, wifi_cidr=%s, wifi_public_ip=%s, department=%s, open_to_all=%s, department2=%s,"
            " status=%s, review_note=NULL"
            " WHERE id=%s", values[:14] + (new_status, event_id))
        flash("Event updated." + (" It needs approval again." if new_status == "pending" else ""),
              "success")
        return redirect(url_for("organizer.event_detail", event_id=event_id))

    form = {
        "title": event["title"], "description": event["description"] or "",
        "category": event["category"], "venue": event["venue"],
        "start_datetime": event["start_datetime"].strftime(DATETIME_INPUT),
        "end_datetime": event["end_datetime"].strftime(DATETIME_INPUT),
        "registration_deadline": event["registration_deadline"].strftime(DATETIME_INPUT),
        "capacity": str(event["capacity"]),
        "wifi_ssid": event["wifi_ssid"] or "", "wifi_cidr": event["wifi_cidr"] or "",
        "wifi_public_ip": event["wifi_public_ip"] or "",
        "department": departments.resolve(event.get("department"), None)[0],
        "department2": event.get("department2") or "",
        "open_to_all": "1" if event.get("open_to_all") else "",
    }
    return render_template("organizer/event_form.html", form=form, event=event)


@organizer_bp.route("/events/<int:event_id>")
@role_required("organizer", "admin")
def event_detail(event_id):
    event = _owned_event(event_id)
    participants = db.query_all(
        "SELECT u.id, u.name, u.email, u.department, r.registered_at,"
        "       a.marked_at, a.method, a.ip_address,"
        "       f.rating, c.certificate_code,"
        "       (SELECT t.name FROM team_members m JOIN teams t ON t.id = m.team_id"
        "         WHERE m.event_id = r.event_id AND m.student_id = u.id) AS team_name"
        "  FROM registrations r"
        "  JOIN users u ON u.id = r.student_id"
        "  LEFT JOIN attendance a ON a.event_id = r.event_id AND a.student_id = r.student_id"
        "  LEFT JOIN feedback f ON f.event_id = r.event_id AND f.student_id = r.student_id"
        "  LEFT JOIN certificates c ON c.event_id = r.event_id AND c.student_id = r.student_id"
        " WHERE r.event_id = %s AND r.status = 'registered'"
        " ORDER BY u.name", (event_id,))
    summary = {
        "registered": len(participants),
        "present": sum(1 for p in participants if p["marked_at"]),
        "feedback": sum(1 for p in participants if p["rating"]),
        "certificates": sum(1 for p in participants if p["certificate_code"]),
    }
    summary["absent"] = summary["registered"] - summary["present"]
    team_info = teams.summary(event) if event["team_event"] else None
    # The administrator sees only team names on a team event; student details open from each team.
    hide_participants = bool(event["team_event"]) and g.user["role"] == "admin"
    return render_template("organizer/event_detail.html", event=event, team_info=team_info,
                           hide_participants=hide_participants,
                           winners=results.winners(event_id, include_scores=True),
                           csv_cols=[(k, CSV_COLUMNS[k][0], k in CSV_DEFAULT) for k in CSV_COLUMNS if k != "name"],
                           participants=participants, summary=summary, now=datetime.now())


def _phase(event, now):
    """Where an event is in time: upcoming, live (running now) or ended."""
    if event["start_datetime"] > now:
        return "upcoming"
    if event["end_datetime"] >= now:
        return "live"
    return "ended"


@organizer_bp.route("/attendance")
@role_required("organizer", "admin")
def attendance_overview():
    """Attendance tracking: one row per approved event with how many registered students turned up.
    Organizers see their own events; administrators see every event."""
    now = datetime.now()
    where, params = "e.status = 'approved'", []
    if g.user["role"] != "admin":
        where += " AND e.organizer_id = %s"
        params.append(g.user["id"])
    rows = db.query_all(
        "SELECT e.id, e.title, e.venue, e.start_datetime, e.end_datetime, e.team_event,"
        "       u.name AS organizer_name,"
        "       (SELECT COUNT(*) FROM registrations r"
        "         WHERE r.event_id = e.id AND r.status = 'registered') AS registered,"
        "       (SELECT COUNT(*) FROM attendance a"
        "         JOIN registrations r ON r.event_id = a.event_id AND r.student_id = a.student_id"
        "          AND r.status = 'registered'"
        "         WHERE a.event_id = e.id) AS present"
        "  FROM events e JOIN users u ON u.id = e.organizer_id"
        " WHERE " + where + " ORDER BY e.start_datetime DESC", tuple(params))

    for row in rows:
        row["phase"] = _phase(row, now)
        row["pct"] = round(100 * row["present"] / row["registered"]) if row["registered"] else 0

    show = request.args.get("show", "all")
    if show not in ("all", "live", "upcoming", "ended"):
        show = "all"
    totals = {
        "events": len(rows),
        "live": sum(1 for r in rows if r["phase"] == "live"),
        "registered": sum(r["registered"] for r in rows if r["phase"] != "upcoming"),
        "present": sum(r["present"] for r in rows if r["phase"] != "upcoming"),
    }
    totals["pct"] = round(100 * totals["present"] / totals["registered"]) if totals["registered"] else 0
    visible = [r for r in rows if show == "all" or r["phase"] == show]
    return render_template("organizer/attendance_overview.html", events=visible, totals=totals,
                           show=show, now=now)


def _team_attendance_view(event_id):
    """Team events: only teams that have marked attendance are listed, with who is present.
    Teams that have not marked yet are only counted."""
    rows = db.query_all(
        "SELECT t.id AS team_id, t.name AS team_name, u.name, a.marked_at, mb.name AS marked_by_name"
        "  FROM teams t"
        "  JOIN team_members m ON m.team_id = t.id"
        "  JOIN users u ON u.id = m.student_id"
        "  LEFT JOIN attendance a ON a.event_id = t.event_id AND a.student_id = u.id"
        "  LEFT JOIN users mb ON mb.id = a.marked_by"
        " WHERE t.event_id = %s ORDER BY t.name, u.name", (event_id,))
    grouped = {}
    for r in rows:
        t = grouped.setdefault(r["team_id"], {"id": r["team_id"], "name": r["team_name"],
                                              "size": 0, "present": [], "marked_at": None,
                                              "marked_by": set()})
        t["size"] += 1
        if r["marked_at"]:
            t["present"].append(r["name"])
            if t["marked_at"] is None or r["marked_at"] < t["marked_at"]:
                t["marked_at"] = r["marked_at"]
            if r["marked_by_name"]:
                t["marked_by"].add(r["marked_by_name"])
    teams_all = list(grouped.values())
    marked = sorted((t for t in teams_all if t["present"]), key=lambda t: t["marked_at"])
    for t in marked:
        t["marked_by"] = ", ".join(sorted(t["marked_by"]))
    return {"teams": marked, "total": len(teams_all), "marked": len(marked),
            "pending": len(teams_all) - len(marked)}


@organizer_bp.route("/events/<int:event_id>/attendance")
@role_required("organizer", "admin")
def event_attendance(event_id):
    """Live attendance tracker for one event: who is present, who has not marked yet."""
    event = _owned_event(event_id)
    now = datetime.now()
    if event["start_datetime"] > now:
        flash("Attendance tracking opens when the event starts.", "error")
        return redirect(url_for("organizer.attendance_overview"))
    roster = db.query_all(
        "SELECT u.id, u.name, u.email, a.marked_at, a.method,"
        "       (SELECT t.name FROM team_members m JOIN teams t ON t.id = m.team_id"
        "         WHERE m.event_id = r.event_id AND m.student_id = u.id) AS team_name"
        "  FROM registrations r"
        "  JOIN users u ON u.id = r.student_id"
        "  LEFT JOIN attendance a ON a.event_id = r.event_id AND a.student_id = r.student_id"
        " WHERE r.event_id = %s AND r.status = 'registered'"
        " ORDER BY a.marked_at IS NULL, a.marked_at, u.name", (event_id,))
    present = sum(1 for p in roster if p["marked_at"])
    summary = {
        "registered": len(roster),
        "present": present,
        "absent": len(roster) - present,
        "manual": sum(1 for p in roster if p["marked_at"] and p["method"] == "manual"),
        "pct": round(100 * present / len(roster)) if roster else 0,
    }
    # Same rule as the event page: the administrator sees only totals on a team event.
    hide_names = bool(event["team_event"]) and g.user["role"] == "admin"

    team_view = None
    if event["team_event"]:
        team_view = _team_attendance_view(event_id)
    return render_template("organizer/event_attendance.html", event=event, roster=roster,
                           team_view=team_view,
                           csv_cols=[(k, CSV_COLUMNS[k][0], k in CSV_DEFAULT) for k in CSV_COLUMNS if k != "name"],
                           summary=summary, phase=_phase(event, now), hide_names=hide_names, now=now)


def _after_manual_mark(event_id):
    if request.form.get("back") == "tracker":
        return redirect(url_for("organizer.event_attendance", event_id=event_id))
    return redirect(url_for("organizer.event_detail", event_id=event_id))


@organizer_bp.route("/events/<int:event_id>/attendance/<int:student_id>", methods=["POST"])
@role_required("organizer", "admin")
def mark_attendance_manually(event_id, student_id):
    """Fallback for a student whose phone is out of battery or off the network."""
    event = _owned_event(event_id)
    registered = db.query_one(
        "SELECT id FROM registrations WHERE event_id=%s AND student_id=%s AND status='registered'",
        (event_id, student_id))
    if not registered:
        flash("That student is not registered for this event.", "error")
        return _after_manual_mark(event_id)
    try:
        db.execute(
            "INSERT INTO attendance (event_id, student_id, ip_address, method, marked_by) "
            "VALUES (%s, %s, %s, 'manual', %s)",
            (event_id, student_id, request.remote_addr or "-", g.user["id"]))
        flash("Attendance recorded by hand and marked as manual in the report.", "success")
    except mysql.connector.IntegrityError:
        flash("Attendance is already recorded for that student.", "error")
    return _after_manual_mark(event_id)


# Columns the attendance report can contain. Only the first group is in the file by default;
# the organizer ticks the extra ones on the "Download CSV" menu. IP addresses and the way
# attendance was marked are never exported.
CSV_COLUMNS = {
    "name": ("Name", lambda r: r["name"]),
    "team": ("Team", lambda r: r["team_name"] or ""),
    "department": ("Department", lambda r: r["department"] or ""),
    "attendance": ("Attendance", lambda r: "Present" if r["marked_at"] else "Absent"),
    "score": ("Score", lambda r: "" if r["score"] is None else int(r["score"])),
    "prize": ("Prize", lambda r: results.PRIZE_LABEL.get(r["prize"], "")),
    "email": ("Email", lambda r: r["email"]),
    "registered": ("Registered on", lambda r: r["registered_at"].strftime("%Y-%m-%d %H:%M")),
    "marked_at": ("Attendance time",
                  lambda r: r["marked_at"].strftime("%Y-%m-%d %H:%M") if r["marked_at"] else ""),
    "rating": ("Feedback rating", lambda r: r["rating"] or ""),
    "comments": ("Feedback comments", lambda r: (r["comments"] or "").replace("\n", " ")),
    "certificate": ("Certificate ID", lambda r: r["certificate_code"] or ""),
}
CSV_DEFAULT = ["name", "team", "department", "attendance", "score", "prize"]


@organizer_bp.route("/events/<int:event_id>/report.csv")
@role_required("organizer", "admin")
def attendance_csv(event_id):
    event = _owned_event(event_id)
    if event["end_datetime"] > datetime.now():
        flash("The report is available once the event has ended.", "error")
        return redirect(url_for("organizer.event_detail", event_id=event_id))

    asked = [c for c in request.args.getlist("cols") if c in CSV_COLUMNS]
    columns = [c for c in CSV_COLUMNS if c in asked] or list(CSV_DEFAULT)
    if "name" not in columns:
        columns.insert(0, "name")
    if not event["team_event"] and "team" in columns:
        columns.remove("team")

    rows = db.query_all(
        "SELECT u.name, u.email, u.department, r.registered_at,"
        "       a.marked_at, f.rating, f.comments, c.certificate_code,"
        "       er.score, er.prize,"
        "       (SELECT t.name FROM team_members m JOIN teams t ON t.id = m.team_id"
        "         WHERE m.event_id = r.event_id AND m.student_id = u.id) AS team_name"
        "  FROM registrations r"
        "  JOIN users u ON u.id = r.student_id"
        "  LEFT JOIN attendance a ON a.event_id = r.event_id AND a.student_id = r.student_id"
        "  LEFT JOIN feedback f ON f.event_id = r.event_id AND f.student_id = r.student_id"
        "  LEFT JOIN certificates c ON c.event_id = r.event_id AND c.student_id = r.student_id"
        "  LEFT JOIN event_results er ON er.event_id = r.event_id AND er.student_id = r.student_id"
        " WHERE r.event_id = %s AND r.status = 'registered' ORDER BY u.name", (event_id,))

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([CSV_COLUMNS[c][0] for c in columns])
    for row in rows:
        writer.writerow([CSV_COLUMNS[c][1](row) for c in columns])

    filename = f"{event['title'][:40].replace(' ', '-').lower()}-report.csv"
    return Response(buffer.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={filename}"})


@organizer_bp.route("/events/<int:event_id>/results", methods=["GET", "POST"])
@role_required("organizer", "admin")
def event_results(event_id):
    """Enter scores and choose the prize winners. Scores stay with organizers and admins."""
    event = _owned_event(event_id)
    if event["start_datetime"] > datetime.now():
        flash("Results can be entered once the event has started.", "error")
        return redirect(url_for("organizer.event_detail", event_id=event_id))

    posted = None
    if request.method == "POST":
        errors = results.save(event_id, bool(event["team_event"]), request.form)
        if not errors:
            shown = bool(request.form.get("publish"))
            message = ("Results saved. Winners are shown to students. Certificates are released and mention the prizes."
                       if shown else
                       "Results saved. Certificates are released and mention the prizes. Winners stay hidden "
                       "from students until you tick \"Show the winners to students\".")
            waiting = certmail.pending_count(event_id)
            if waiting and current_app.config["MAIL_SERVER"]:
                certmail.release_async(current_app._get_current_object(), event_id)
                message += f" Certificates are being e-mailed to {waiting} student{'s' if waiting != 1 else ''}."
            elif waiting:
                message += " E-mail is not set up, so students can download their certificates from the Certificates page."
            flash(message, "success")
            return redirect(url_for("organizer.event_results", event_id=event_id))
        for message in errors:
            flash(message, "error")
        posted = request.form
        event["results_published"] = 1 if request.form.get("publish") else 0

    people = results.entries(event_id, bool(event["team_event"]))
    return render_template("organizer/event_results.html", event=event, people=people,
                           prizes=results.PRIZES, posted=posted, now=datetime.now())


@organizer_bp.route("/events/<int:event_id>/feedback")
@role_required("organizer", "admin")
def event_feedback(event_id):
    event = _owned_event(event_id)
    if event["end_datetime"] > datetime.now():
        flash("Feedback can be viewed once the event has ended.", "error")
        return redirect(url_for("organizer.event_detail", event_id=event_id))
    rows = db.query_all(
        "SELECT f.rating, f.comments, f.submitted_at, u.name"
        "  FROM feedback f JOIN users u ON u.id = f.student_id"
        " WHERE f.event_id = %s ORDER BY f.submitted_at DESC", (event_id,))
    average = round(sum(r["rating"] for r in rows) / len(rows), 2) if rows else None
    spread = {star: sum(1 for r in rows if r["rating"] == star) for star in range(5, 0, -1)}
    return render_template("organizer/feedback.html", event=event, rows=rows,
                           average=average, spread=spread, total=len(rows))


@organizer_bp.route("/events/<int:event_id>/cancel", methods=["POST"])
@role_required("organizer", "admin")
def cancel_event(event_id):
    event = _owned_event(event_id)
    if event["start_datetime"] <= datetime.now():
        flash("This event has already started and can no longer be cancelled.", "error")
        return redirect(url_for("organizer.event_detail", event_id=event_id))
    db.execute("UPDATE events SET status = 'cancelled' WHERE id = %s", (event_id,))
    flash(f"'{event['title']}' is cancelled and no longer listed for students.", "success")
    return redirect(url_for("organizer.dashboard"))