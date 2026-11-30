"""Student module: browse events, register, mark attendance, feedback, certificates."""

import re
from datetime import datetime

import mysql.connector
from flask import (Blueprint, abort, current_app, flash, g, redirect,
                   render_template, request, send_file, url_for)

import certificates as cert
import clash
import results
import db
import departments
import teams
import wifi
from security import name_error, phone_error, role_required
from mailer import send_email

student_bp = Blueprint("student", __name__, url_prefix="/student")

EVENT_WITH_COUNTS = """
    SELECT e.*, u.name AS organizer_name, u.department AS organizer_department,
           (SELECT COUNT(*) FROM registrations r
             WHERE r.event_id = e.id AND r.status = 'registered') AS registered_count,
           """ + teams.SEATS_TAKEN_SQL + """ AS seats_taken
    FROM events e
    JOIN users u ON u.id = e.organizer_id
"""


def _student_event(event_id):
    """An approved event, plus this student's registration/attendance state."""
    event = db.query_one(EVENT_WITH_COUNTS + " WHERE e.id = %s", (event_id,))
    if event is None or event["status"] != "approved":
        abort(404)
    sid = g.user["id"]
    event["my_registration"] = db.query_one(
        "SELECT * FROM registrations WHERE event_id = %s AND student_id = %s",
        (event_id, sid))
    event["my_attendance"] = db.query_one(
        "SELECT * FROM attendance WHERE event_id = %s AND student_id = %s",
        (event_id, sid))
    event["my_feedback"] = db.query_one(
        "SELECT * FROM feedback WHERE event_id = %s AND student_id = %s",
        (event_id, sid))
    event["my_certificate"] = db.query_one(
        "SELECT * FROM certificates WHERE event_id = %s AND student_id = %s",
        (event_id, sid))
    # A certificate needs the organizer/admin to have updated the results first (certificates
    # issued before this rule existed stay available).
    event["certificate_ready"] = bool(event["my_certificate"]) or bool(event["results_saved"])
    return event


def _student_department():
    """The student's department as a code (for example 'MCA'), or None if it is blank or unknown."""
    return departments.code_for(g.user.get("department"))


def _registration_state(event):
    """Why a student can or cannot register right now."""
    now = datetime.now()
    reg = event.get("my_registration")
    if reg and reg["status"] == "registered":
        return False, "You are registered for this event."
    if event["end_datetime"] < now:
        return False, "This event is over."
    if not event.get("open_to_all", 1):
        event_dept, info = departments.resolve(event.get("department"))
        allowed = {event_dept}
        second = departments.code_for(event.get("department2"))
        if second:
            allowed.add(second)
        if _student_department() not in allowed:
            names = " and ".join(departments.DEPARTMENTS[c]["name"] for c in
                                 ([event_dept] + ([second] if second else [])))
            message = f"This event is only for students of the Department of {names}."
            if _student_department() is None:
                message += " Set your department on your profile page."
            return False, message
    if event["registration_deadline"] < now:
        return False, "Registration closed on " + event["registration_deadline"].strftime("%d %b, %I:%M %p") + "."
    # On a team event one TEAM uses one seat. A full event stops new teams being created
    # (checked when the team is made) but students can still join an existing team.
    if not event.get("team_event") and event["seats_taken"] >= event["capacity"]:
        return False, "All seats are taken."
    return True, ""


def _add_attendance_state(rows, sid):
    """Give each event row: attended (bool) and the attendance window (opens / closes)."""
    attended = {r["event_id"] for r in db.query_all(
        "SELECT event_id FROM attendance WHERE student_id = %s", (sid,))}
    cfg = current_app.config
    for row in rows:
        row["attended"] = row["id"] in attended
        row["attendance_opens"], row["attendance_closes"] = wifi.attendance_window(
            row, cfg["ATTENDANCE_OPENS_BEFORE_MIN"], cfg["ATTENDANCE_CLOSES_AFTER_MIN"])


def _initials(title):
    """Two letters for an event's round avatar: 'Blockchain Technology Workshop' -> 'BT'."""
    words = re.findall(r"[A-Za-z0-9]+", title or "")
    if len(words) >= 2:
        return (words[0][0] + words[1][0]).upper()
    return (title or "?")[:2].upper()


def _color_index(category):
    """A stable colour (0 to 5) for each category so the avatars are consistent."""
    return sum(ord(c) for c in (category or "")) % 6


def _countdown(start, end, now):
    """'5d 12h', '3h 20m', 'Live now' or 'Ended'."""
    if now >= end:
        return "Ended"
    if now >= start:
        return "Live now"
    days, rest = divmod(int((start - now).total_seconds()), 86400)
    hours, rest = divmod(rest, 3600)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {rest // 60}m"
    return f"{max(rest // 60, 1)}m"


@student_bp.route("/")
@role_required("student")
def dashboard():
    sid = g.user["id"]
    dept = _student_department()
    now = datetime.now()
    visible = "(e.open_to_all = 1 OR e.department = %s OR e.department2 = %s)"

    # --- stat cards -------------------------------------------------------
    minutes = db.scalar(
        "SELECT COALESCE(SUM(TIMESTAMPDIFF(MINUTE, e.start_datetime, e.end_datetime)), 0)"
        "  FROM attendance a JOIN events e ON e.id = a.event_id WHERE a.student_id = %s", (sid,))
    stats = {
        "registered": db.scalar(
            "SELECT COUNT(*) FROM registrations r JOIN events e ON e.id = r.event_id"
            " WHERE r.student_id = %s AND r.status = 'registered' AND e.end_datetime >= NOW()", (sid,)),
        "attended": db.scalar("SELECT COUNT(*) FROM attendance WHERE student_id = %s", (sid,)),
        "hours": round(float(minutes) / 60, 1),
        "certificates": db.scalar("SELECT COUNT(*) FROM certificates WHERE student_id = %s", (sid,)),
    }
    stats["hours_label"] = f"{stats['hours']:g}h"

    # --- featured events (upcoming, open to this student) -----------------
    upcoming = db.query_all(
        EVENT_WITH_COUNTS +
        " WHERE e.status = 'approved' AND e.end_datetime >= NOW() AND " + visible +
        " ORDER BY e.start_datetime LIMIT 8", (dept, dept))
    mine = {r["event_id"]: r for r in db.query_all(
        "SELECT * FROM registrations WHERE student_id = %s", (sid,))}
    ratings = {row["category"]: round(float(row["avg_rating"]), 1) for row in db.query_all(
        "SELECT e.category, AVG(f.rating) AS avg_rating FROM feedback f"
        "  JOIN events e ON e.id = f.event_id GROUP BY e.category HAVING COUNT(*) >= 3")}
    for e in upcoming:
        e["my_registration"] = mine.get(e["id"])
        e["registered"] = bool(e["my_registration"] and e["my_registration"]["status"] == "registered")
        e["can_register"], e["reason"] = _registration_state(e)
        e["initials"] = _initials(e["title"])
        e["color"] = _color_index(e["category"])
        e["rating"] = ratings.get(e["category"])
        e["countdown"] = _countdown(e["start_datetime"], e["end_datetime"], now)
        e["fill_pct"] = min(100, round(e["seats_taken"] * 100 / e["capacity"])) if e["capacity"] else 0
        text = " ".join((e["description"] or "").split())
        e["blurb"] = text if len(text) <= 120 else text[:117].rstrip() + "..."

    # --- the student's own upcoming events and attendance -------------------
    my_next = db.query_all(
        EVENT_WITH_COUNTS +
        " JOIN registrations r ON r.event_id = e.id AND r.student_id = %s"
        " WHERE r.status = 'registered' AND e.end_datetime >= NOW()"
        " ORDER BY e.start_datetime LIMIT 5", (sid,))
    _add_attendance_state(my_next, sid)
    for e in my_next:
        e["countdown"] = _countdown(e["start_datetime"], e["end_datetime"], now)
    open_now = [e for e in my_next
                if not e["attended"] and e["attendance_opens"] <= now <= e["attendance_closes"]]

    # --- hero banner chips -------------------------------------------------
    this_week = db.scalar(
        "SELECT COUNT(*) FROM events e WHERE e.status = 'approved' AND " + visible +
        " AND e.start_datetime BETWEEN NOW() AND DATE_ADD(NOW(), INTERVAL 7 DAY)", (dept, dept))
    trending = db.query_one(
        "SELECT e.title, COUNT(r.id) AS signups FROM events e"
        "  JOIN registrations r ON r.event_id = e.id AND r.status = 'registered'"
        "   AND r.registered_at >= DATE_SUB(NOW(), INTERVAL 7 DAY)"
        " WHERE e.status = 'approved' AND e.end_datetime >= NOW() AND " + visible +
        " GROUP BY e.id, e.title ORDER BY signups DESC, e.start_datetime LIMIT 1", (dept, dept))

    return render_template("student/dashboard.html", featured=upcoming, my_next=my_next,
                           open_now=open_now, stats=stats, now=now,
                           this_week=this_week, trending=trending)


@student_bp.route("/events")
@role_required("student")
def events():
    keyword = request.args.get("q", "").strip()
    category = request.args.get("category", "").strip()
    show_past = request.args.get("past") == "1"

    # Department-only events are shown just to students of that department.
    dept = _student_department()
    sql = (EVENT_WITH_COUNTS + " WHERE e.status = 'approved'"
           " AND (e.open_to_all = 1 OR e.department = %s OR e.department2 = %s)")
    params = [dept, dept]
    if not show_past:
        sql += " AND e.end_datetime >= NOW()"
    if keyword:
        sql += " AND (e.title LIKE %s OR e.description LIKE %s OR e.venue LIKE %s)"
        params += [f"%{keyword}%"] * 3
    if category:
        sql += " AND e.category = %s"
        params.append(category)
    sql += " ORDER BY e.start_datetime" + (" DESC" if show_past else "")

    rows = db.query_all(sql, tuple(params))
    my_ids = {r["event_id"] for r in db.query_all(
        "SELECT event_id FROM registrations WHERE student_id = %s AND status = 'registered'",
        (g.user["id"],))}
    for row in rows:
        row["is_registered"] = row["id"] in my_ids

    categories = [r["category"] for r in db.query_all(
        "SELECT DISTINCT category FROM events WHERE status = 'approved'"
        " AND (open_to_all = 1 OR department = %s OR department2 = %s) ORDER BY category", (dept, dept))]
    return render_template("student/events.html", events=rows, categories=categories,
                           keyword=keyword, category=category, show_past=show_past)


@student_bp.route("/events/<int:event_id>")
@role_required("student")
def event_detail(event_id):
    event = _student_event(event_id)
    can_register, reason = _registration_state(event)
    opens_at, closes_at = wifi.attendance_window(
        event, current_app.config["ATTENDANCE_OPENS_BEFORE_MIN"],
        current_app.config["ATTENDANCE_CLOSES_AFTER_MIN"])
    conflict = None
    if not (event["my_registration"] and event["my_registration"]["status"] == "registered"):
        conflict = clash.student_clash(g.user["id"], event)
    team = teams.team_of(event_id, g.user["id"]) if event.get("team_event") else None
    # Winners are shown only after the organizer publishes them, and never with scores.
    winners = results.winners(event_id) if event.get("results_published") else []
    my_prizes = [w for w in winners if g.user["id"] in w["student_ids"]]
    return render_template("student/event_detail.html", event=event, conflict=conflict, team=team,
                           winners=winners, my_prizes=my_prizes,
                           can_register=can_register, reason=reason,
                           attendance_opens=opens_at, attendance_closes=closes_at,
                           now=datetime.now())


@student_bp.route("/events/<int:event_id>/register", methods=["POST"])
@role_required("student")
def register_for_event(event_id):
    event = _student_event(event_id)
    can_register, reason = _registration_state(event)

    if not can_register:
        flash(reason, "error")
        return redirect(url_for("student.event_detail", event_id=event_id))

    if event.get("team_event"):
        flash("This is a team event. Create a team or join one with a code.", "error")
        return redirect(url_for("student.event_detail", event_id=event_id))

    conflict = clash.student_clash(g.user["id"], event)
    if conflict:
        flash(f"This overlaps with \"{conflict['title']}\", which you are already registered for.", "error")
        return redirect(url_for("student.event_detail", event_id=event_id))

    try:
        if event["my_registration"]:  # previously cancelled: reopen the same row
            db.execute(
                "UPDATE registrations SET status = 'registered', registered_at = NOW() "
                "WHERE id = %s", (event["my_registration"]["id"],))
        else:
            db.execute(
                "INSERT INTO registrations (event_id, student_id) VALUES (%s, %s)",
                (event_id, g.user["id"]))
    except mysql.connector.IntegrityError:
        # the unique key caught a double submit
        flash("You are already registered for this event.", "error")
        return redirect(url_for("student.event_detail", event_id=event_id))

    flash("Registered. Bring your phone on the day and join the venue Wi-Fi to mark attendance.",
          "success")
    return redirect(url_for("student.event_detail", event_id=event_id))


@student_bp.route("/events/<int:event_id>/cancel", methods=["POST"])
@role_required("student")
def cancel_registration(event_id):
    event = _student_event(event_id)
    if event["my_attendance"]:
        flash("Attendance is already recorded, so this registration cannot be cancelled.", "error")
    elif event["start_datetime"] < datetime.now():
        flash("The event has started, so registration cannot be cancelled.", "error")
    else:
        teams.leave_team(event_id, g.user["id"])
        db.execute(
            "UPDATE registrations SET status = 'cancelled' "
            "WHERE event_id = %s AND student_id = %s", (event_id, g.user["id"]))
        flash("Registration cancelled.", "success")
    return redirect(url_for("student.event_detail", event_id=event_id))


@student_bp.route("/my-events")
@role_required("student")
def my_events():
    rows = db.query_all(
        EVENT_WITH_COUNTS +
        " JOIN registrations r ON r.event_id = e.id AND r.student_id = %s"
        " WHERE r.status = 'registered' ORDER BY e.start_datetime DESC", (g.user["id"],))
    _add_attendance_state(rows, g.user["id"])
    given = {r["event_id"] for r in db.query_all(
        "SELECT event_id FROM feedback WHERE student_id = %s", (g.user["id"],))}
    has_certificate = {r["event_id"] for r in db.query_all(
        "SELECT event_id FROM certificates WHERE student_id = %s", (g.user["id"],))}
    for row in rows:
        row["feedback_given"] = row["id"] in given
        row["certificate_ready"] = bool(row["results_saved"]) or row["id"] in has_certificate
    return render_template("student/my_events.html", events=rows, now=datetime.now())


# --------------------------------------------------------------------------
# Wi-Fi attendance
# --------------------------------------------------------------------------

def _team_attendance(event, *, now, opens_at, closes_at, client_ip, verified, method,
                     network_message, blockers, in_window):
    """Attendance for a team event. The team leader opens this page and marks every teammate
    who is present; any other member of the team can do the same if the leader cannot."""
    event_id = event["id"]
    team = teams.team_of(event_id, g.user["id"])
    back = url_for("student.attendance", event_id=event_id)

    if request.method == "POST":
        if blockers:
            flash(blockers[0], "error")
            return redirect(back)
        if not verified:
            flash(network_message, "error")
            return redirect(back)
        member_ids = {m["id"] for m in team["members"]}
        if request.form.get("all"):
            wanted = sorted(member_ids)
        else:
            try:
                wanted = [int(request.form.get("member_id", ""))]
            except ValueError:
                wanted = []
            if not wanted or wanted[0] not in member_ids:
                flash("That student is not in your team.", "error")
                return redirect(back)

        marked = 0
        for student_id in wanted:
            try:
                db.execute(
                    "INSERT INTO attendance (event_id, student_id, ip_address, method, marked_by)"
                    " VALUES (%s, %s, %s, %s, %s)",
                    (event_id, student_id, client_ip, method,
                     None if student_id == g.user["id"] else g.user["id"]))
                marked += 1
            except mysql.connector.IntegrityError:
                pass                                   # already marked
        flash(f"Attendance recorded for {marked} team member{'s' if marked != 1 else ''}."
              if marked else "That attendance was already recorded.", "success" if marked else "error")
        return redirect(back)

    if team:
        marks = {r["student_id"]: r for r in db.query_all(
            "SELECT a.student_id, a.marked_at, a.marked_by, mb.name AS marked_by_name"
            "  FROM attendance a LEFT JOIN users mb ON mb.id = a.marked_by"
            " WHERE a.event_id = %s", (event_id,))}
        for member in team["members"]:
            member["mark"] = marks.get(member["id"])
    return render_template("student/team_attendance.html", event=event, team=team,
                           client_ip=client_ip, verified=verified, network_message=network_message,
                           blockers=blockers, opens_at=opens_at, closes_at=closes_at, now=now)


@student_bp.route("/events/<int:event_id>/attendance", methods=["GET", "POST"])
@role_required("student")
def attendance(event_id):
    event = _student_event(event_id)
    now = datetime.now()
    opens_at, closes_at = wifi.attendance_window(
        event, current_app.config["ATTENDANCE_OPENS_BEFORE_MIN"],
        current_app.config["ATTENDANCE_CLOSES_AFTER_MIN"])

    client_ip = wifi.get_client_ip(request, current_app.config["TRUSTED_PROXY_COUNT"])
    verified, method, network_message = wifi.verify_network(event, client_ip)

    # Step 1 of the flowchart: is this student registered for the event?
    registered = bool(event["my_registration"] and
                      event["my_registration"]["status"] == "registered")
    # Step 2: is the attendance page open right now?
    in_window = opens_at <= now <= closes_at

    blockers = []
    if not registered:
        blockers.append("You are not registered for this event.")
    if now < opens_at:
        blockers.append("Attendance opens at " + opens_at.strftime("%d %b, %I:%M %p") + ".")
    elif now > closes_at:
        blockers.append("Attendance closed at " + closes_at.strftime("%d %b, %I:%M %p") + ".")
    team_problem = teams.attendance_blocker(event, g.user["id"])
    if team_problem:
        blockers.append(team_problem)

    if event["team_event"]:
        return _team_attendance(event, now=now, opens_at=opens_at, closes_at=closes_at,
                                client_ip=client_ip, verified=verified, method=method,
                                network_message=network_message, blockers=blockers,
                                in_window=in_window)

    if request.method == "POST":
        if event["my_attendance"]:
            flash("Your attendance was already recorded.", "error")
            return redirect(url_for("student.attendance", event_id=event_id))
        if blockers:
            flash(blockers[0], "error")
            return redirect(url_for("student.attendance", event_id=event_id))
        if not verified:
            flash(network_message, "error")
            return redirect(url_for("student.attendance", event_id=event_id))

        ssid_reported = request.form.get("ssid", "").strip()[:64] or None
        try:
            db.execute(
                "INSERT INTO attendance (event_id, student_id, ip_address, method, ssid_reported) "
                "VALUES (%s, %s, %s, %s, %s)",
                (event_id, g.user["id"], client_ip, method, ssid_reported))
        except mysql.connector.IntegrityError:
            flash("Your attendance was already recorded.", "error")
            return redirect(url_for("student.attendance", event_id=event_id))

        flash("Attendance recorded.", "success")
        return redirect(url_for("student.attendance", event_id=event_id))

    return render_template("student/attendance.html", event=event, client_ip=client_ip,
                           verified=verified, network_message=network_message,
                           blockers=blockers, in_window=in_window,
                           opens_at=opens_at, closes_at=closes_at, now=now)


# --------------------------------------------------------------------------
# Feedback
# --------------------------------------------------------------------------

@student_bp.route("/events/<int:event_id>/feedback", methods=["GET", "POST"])
@role_required("student")
def feedback(event_id):
    event = _student_event(event_id)

    if event["end_datetime"] > datetime.now():
        flash("Feedback opens once the event is over.", "error")
        return redirect(url_for("student.event_detail", event_id=event_id))
    if not event["my_attendance"]:
        flash("Feedback is open to students whose attendance was recorded.", "error")
        return redirect(url_for("student.event_detail", event_id=event_id))

    if event["my_feedback"]:
        flash("Your feedback has already been submitted and can't be edited.", "error")
        return redirect(url_for("student.event_detail", event_id=event_id))

    if request.method == "POST":
        try:
            rating = int(request.form.get("rating", 0))
        except ValueError:
            rating = 0
        comments = request.form.get("comments", "").strip()

        if rating < 1 or rating > 5:
            flash("Choose a rating between 1 and 5.", "error")
            return render_template("student/feedback.html", event=event, comments=comments)

        if event["my_feedback"]:
            db.execute("UPDATE feedback SET rating = %s, comments = %s, submitted_at = NOW() "
                       "WHERE id = %s", (rating, comments or None, event["my_feedback"]["id"]))
        else:
            db.execute("INSERT INTO feedback (event_id, student_id, rating, comments) "
                       "VALUES (%s, %s, %s, %s)",
                       (event_id, g.user["id"], rating, comments or None))
        if not event["certificate_ready"]:
            flash("Thanks for the feedback. Your certificate will be available, and e-mailed to you, "
                  "once the organizer updates the results.", "success")
        elif _email_certificate(event):
            flash("Thanks for the feedback. Your certificate has been e-mailed to "
                  + g.user["email"] + ".", "success")
        else:
            flash("Thanks for the feedback. We couldn't e-mail your certificate right now - "
                  "you can download it from the Certificates page.", "success")
        return redirect(url_for("student.event_detail", event_id=event_id))

    return render_template("student/feedback.html", event=event,
                           comments=(event["my_feedback"] or {}).get("comments", ""))


# --------------------------------------------------------------------------
# Certificates
# --------------------------------------------------------------------------

def _issue_certificate(event, sid):
    """Return this student's certificate record, creating it on first use."""
    record = event["my_certificate"]
    if record is None:
        code = cert.new_certificate_code(event["id"], sid)
        try:
            db.execute("INSERT INTO certificates (event_id, student_id, certificate_code) "
                       "VALUES (%s, %s, %s)", (event["id"], sid, code))
        except mysql.connector.IntegrityError:
            pass  # another tab issued it a moment ago
        record = db.query_one(
            "SELECT * FROM certificates WHERE event_id = %s AND student_id = %s",
            (event["id"], sid))
    return record


def _certificate_pdf(event, record):
    # A student who won a prize (and whose results are published) gets a WINNER certificate.
    return cert.build_certificate_pdf(
        student=g.user, event=event, certificate=record,
        college_name=current_app.config["COLLEGE_NAME"],
        signatory=current_app.config["CERTIFICATE_SIGNATORY"],
        prize=results.prize_for_student(event, g.user["id"]))


def _certificate_filename(event):
    return f"certificate-{event['title'][:30].replace(' ', '-').lower()}.pdf"


def _email_certificate(event):
    """Issue the certificate and e-mail it. Returns True if sent.
    A mail problem never blocks the feedback from being saved."""
    try:
        record = _issue_certificate(event, g.user["id"])
        pdf = _certificate_pdf(event, record)
        prize = results.prize_for_student(event, g.user["id"])
        won = f" It also records that you won the {prize['label']}." if prize else ""
        text = (f"Hi {g.user['name']},\n\n"
                f"Thank you for your feedback on \"{event['title']}\".\n"
                f"Your participation certificate is attached to this e-mail.{won}\n\n"
                f"Certificate ID: {record['certificate_code']}\n\n"
                f"{current_app.config['COLLEGE_NAME']}")
        sent = send_email(
            g.user["email"], f"Your certificate - {event['title']}", text,
            attachments=[(_certificate_filename(event), pdf.getvalue(),
                          "application", "pdf")])
        if sent:
            db.execute("UPDATE certificates SET emailed_at = NOW(), emailed_prize = %s WHERE id = %s",
                       (prize["code"] if prize else "", record["id"]))
        return sent
    except Exception as exc:
        current_app.logger.error("Certificate e-mail failed: %s", exc)
        return False


@student_bp.route("/certificates")
@role_required("student")
def certificate_list():
    rows = db.query_all(
        "SELECT e.id, e.title, e.start_datetime, e.venue, e.end_datetime, e.results_published, e.results_saved,"
        "       a.marked_at, c.certificate_code, c.issued_at, f.id AS feedback_id,"
        "       (SELECT er.prize FROM event_results er WHERE er.event_id = e.id"
        "           AND er.student_id = a.student_id AND er.prize IS NOT NULL LIMIT 1) AS prize"
        "  FROM attendance a"
        "  JOIN events e ON e.id = a.event_id"
        "  LEFT JOIN certificates c ON c.event_id = e.id AND c.student_id = a.student_id"
        "  LEFT JOIN feedback f ON f.event_id = e.id AND f.student_id = a.student_id"
        " WHERE a.student_id = %s ORDER BY e.start_datetime DESC", (g.user["id"],))
    for row in rows:   # the prize is shown only after the organizer publishes the results
        row["prize_label"] = results.PRIZE_LABEL.get(row["prize"]) if row["results_published"] else None
        row["ready"] = bool(row["certificate_code"]) or bool(row["results_saved"])
    return render_template("student/certificates.html", rows=rows, now=datetime.now())


@student_bp.route("/events/<int:event_id>/certificate")
@role_required("student")
def certificate_download(event_id):
    """Issue the certificate on first download, then serve the same record."""
    event = _student_event(event_id)
    sid = g.user["id"]

    if event["end_datetime"] > datetime.now():
        flash("Certificates are issued after the event ends.", "error")
        return redirect(url_for("student.event_detail", event_id=event_id))
    if not event["my_attendance"]:
        flash("A certificate needs a recorded attendance for this event.", "error")
        return redirect(url_for("student.event_detail", event_id=event_id))

    if not event["my_feedback"]:
        flash("Please submit your feedback before downloading the certificate.", "error")
        return redirect(url_for("student.feedback", event_id=event_id))

    if not event["certificate_ready"]:
        flash("Your certificate will be available once the organizer updates the results. "
              "We will e-mail it to you then.", "error")
        return redirect(url_for("student.event_detail", event_id=event_id))

    record = _issue_certificate(event, sid)
    pdf = _certificate_pdf(event, record)
    return send_file(pdf, mimetype="application/pdf",
                     as_attachment=True, download_name=_certificate_filename(event))


@student_bp.route("/profile")
@role_required("student")
def profile():
    return render_template("student/profile.html", user=g.user,
                           dept_code=_student_department())


@student_bp.route("/profile/edit", methods=["POST"])
@role_required("student")
def edit_profile():
    """Students can edit their name and phone number. Email, department and role stay fixed."""
    name = " ".join(request.form.get("name", "").split())
    phone = request.form.get("phone", "").strip()

    problem = name_error(name, "full name") or phone_error(phone, required=True)
    if problem:
        flash(problem, "error")
        return redirect(url_for("student.profile") + "#edit-profile")

    db.execute("UPDATE users SET name = %s, phone = %s WHERE id = %s",
               (name, phone, g.user["id"]))
    flash("Profile updated.", "success")
    return redirect(url_for("student.profile"))


@student_bp.route("/profile/department", methods=["POST"])
@role_required("student")
def set_department():
    """A student whose department is blank or unrecognised can set it once."""
    if _student_department():
        flash("Your department is already set. Ask the administrator to change it.", "error")
        return redirect(url_for("student.profile"))
    code = request.form.get("department", "").strip().upper()
    if code not in departments.DEPARTMENTS:
        flash("Choose your department.", "error")
        return redirect(url_for("student.profile"))
    db.execute("UPDATE users SET department = %s WHERE id = %s", (code, g.user["id"]))
    flash("Department saved.", "success")
    return redirect(url_for("student.profile"))