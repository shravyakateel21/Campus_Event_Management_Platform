"""Administrator module: approve events, manage users, view platform reports."""

import re
from datetime import datetime

from flask import (Blueprint, Response, current_app, flash, g, redirect,
                   render_template, request, url_for)
from werkzeug.security import generate_password_hash

import db
import departments
import csv
import empty_events
import io
import results
import teams
from blueprints.organizer import _read_event_form
from security import ROLES, name_error, password_error, phone_error, role_required

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@admin_bp.route("/")
@role_required("admin")
def dashboard():
    stats = {
        "students": db.scalar("SELECT COUNT(*) FROM users WHERE role = 'student'"),
        "organizers": db.scalar("SELECT COUNT(*) FROM users WHERE role = 'organizer'"),
        "events": db.scalar("SELECT COUNT(*) FROM events"),
        "pending": db.scalar("SELECT COUNT(*) FROM events e JOIN users u ON u.id = e.organizer_id "
            "WHERE e.status = 'pending' AND u.role <> 'admin'"),
        "registrations": db.scalar("SELECT COUNT(*) FROM registrations WHERE status = 'registered'"),
        "attendance": db.scalar("SELECT COUNT(*) FROM attendance"),
        "certificates": db.scalar("SELECT COUNT(*) FROM certificates"),
    }
    pending = db.query_all(
        "SELECT e.*, u.name AS organizer_name FROM events e JOIN users u ON u.id = e.organizer_id"
        " WHERE e.status = 'pending' AND u.role <> 'admin' ORDER BY e.start_datetime")
    upcoming = db.query_all(
        "SELECT e.*, u.name AS organizer_name,"
        " (SELECT COUNT(*) FROM registrations r WHERE r.event_id = e.id AND r.status='registered') AS registered_count,"
        " " + teams.SEATS_TAKEN_SQL + " AS seats_taken"
        " FROM events e JOIN users u ON u.id = e.organizer_id"
        " WHERE e.status = 'approved' AND e.end_datetime >= NOW()"
        " ORDER BY e.start_datetime LIMIT 8")
    at_risk = empty_events.at_risk(current_app.config["EMPTY_EVENT_WARN_HOURS"])
    return render_template("admin/dashboard.html", stats=stats, pending=pending,
                           upcoming=upcoming, at_risk=at_risk)


@admin_bp.route("/alerts/<int:alert_id>/dismiss", methods=["POST"])
@role_required("admin")
def dismiss_alert(alert_id):
    """Hide an alert once the administrator has seen it."""
    db.execute("UPDATE admin_alerts SET dismissed_at = NOW() WHERE id = %s AND dismissed_at IS NULL",
               (alert_id,))
    return redirect(request.referrer or url_for("admin.dashboard"))


@admin_bp.route("/events")
@role_required("admin")
def events():
    status = request.args.get("status", "").strip()
    sql = ("SELECT e.*, u.name AS organizer_name, u.role AS organizer_role,"
           " (SELECT COUNT(*) FROM registrations r WHERE r.event_id = e.id AND r.status='registered') AS registered_count,"
           " (SELECT COUNT(*) FROM attendance a WHERE a.event_id = e.id) AS attended_count"
           " FROM events e JOIN users u ON u.id = e.organizer_id")
    params = ()
    if status in ("pending", "approved", "rejected", "cancelled"):
        sql += " WHERE e.status = %s"
        params = (status,)
    sql += " ORDER BY e.start_datetime DESC"
    return render_template("admin/events.html", events=db.query_all(sql, params),
                           status=status)

EVENT_FIELDS = ("title", "description", "category", "venue", "start_datetime", "end_datetime",
                "registration_deadline", "capacity", "wifi_ssid", "wifi_cidr", "wifi_public_ip",
                "department", "department2", "open_to_all", "team_event")


@admin_bp.route("/events/new", methods=["GET", "POST"])
@role_required("admin")
def create_event():
    """The admin can add an event directly. It is approved straight away."""
    organizers = db.query_all(
        "SELECT id, name FROM users WHERE role = 'organizer' AND is_active = 1 ORDER BY name")
    valid_owner_ids = {g.user["id"]} | {o["id"] for o in organizers}

    form = {k: "" for k in EVENT_FIELDS}
    form["capacity"] = "100"
    form["organizer_id"] = str(g.user["id"])
    form["department"] = departments.DEFAULT_DEPARTMENT
    form.update(team_min="2", team_max="4", min_teams="2")

    if request.method == "POST":
        form, errors, values = _read_event_form()
        form["organizer_id"] = request.form.get("organizer_id", str(g.user["id"]))
        try:
            owner_id = int(form["organizer_id"])
        except ValueError:
            owner_id = None
        if owner_id not in valid_owner_ids:
            errors.append("Choose who is organizing this event.")

        if errors:
            for message in errors:
                flash(message, "error")
            return render_template("admin/event_form.html", form=form, organizers=organizers)

        db.execute(
            "INSERT INTO events (title, description, category, venue, start_datetime,"
            " end_datetime, registration_deadline, capacity, wifi_ssid, wifi_cidr,"
            " wifi_public_ip, department, open_to_all, department2, team_event, team_min, team_max,"
            " min_teams, organizer_id, status)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'approved')",
            values + (owner_id,))
        flash(f"'{form['title']}' has been added and is visible to students.", "success")
        return redirect(url_for("admin.events"))

    return render_template("admin/event_form.html", form=form, organizers=organizers)


@admin_bp.route("/events/<int:event_id>/review", methods=["POST"])
@role_required("admin")
def review_event(event_id):
    decision = request.form.get("decision")
    note = request.form.get("review_note", "").strip()[:255] or None
    if decision not in ("approved", "rejected", "cancelled"):
        flash("Choose approve or reject.", "error")
        return redirect(url_for("admin.events"))

    event = db.query_one(
        "SELECT e.title, e.start_datetime, u.role AS organizer_role FROM events e "
        "JOIN users u ON u.id = e.organizer_id WHERE e.id = %s", (event_id,))
    if event is None:
        flash("That event no longer exists.", "error")
        return redirect(url_for("admin.events"))
    if event["organizer_role"] == "admin" and decision != "cancelled":
        flash("Events created by an administrator don't need approval.", "error")
        return redirect(request.referrer or url_for("admin.events"))
    if decision == "cancelled" and event["start_datetime"] <= datetime.now():
        flash("This event has already started and can no longer be cancelled.", "error")
        return redirect(request.referrer or url_for("admin.events"))

    db.execute("UPDATE events SET status = %s, review_note = %s WHERE id = %s",
               (decision, note, event_id))
    wording = {"approved": "approved and visible to students",
               "rejected": "rejected", "cancelled": "cancelled"}[decision]
    flash(f"'{event['title']}' is {wording}.", "success")
    return redirect(request.referrer or url_for("admin.events"))

@admin_bp.route("/events/<int:event_id>/extend-registration", methods=["POST"])
@role_required("admin")
def extend_registration(event_id):
    """Push the registration deadline later, but only for an event nobody has joined."""
    event = db.query_one(
        "SELECT e.title, e.status, e.end_datetime, e.registration_deadline,"
        " (SELECT COUNT(*) FROM registrations r"
        "   WHERE r.event_id = e.id AND r.status = 'registered') AS registered_count"
        " FROM events e WHERE e.id = %s", (event_id,))
    back = redirect(request.referrer or url_for("admin.events"))
    if event is None:
        flash("That event no longer exists.", "error")
        return back
    if event["status"] != "approved":
        flash("Only approved events can have their registration extended.", "error")
        return back
    if event["registered_count"] > 0:
        flash("Students have already registered for this event, so its deadline can't be extended.", "error")
        return back

    now = datetime.now()
    if event["end_datetime"] < now:
        flash("This event is over.", "error")
        return back
    try:
        new_deadline = datetime.strptime(request.form.get("registration_deadline", ""),
                                         "%Y-%m-%dT%H:%M")
    except ValueError:
        flash("Enter a valid new registration date and time.", "error")
        return back
    if new_deadline <= now:
        flash("The new deadline must be in the future.", "error")
        return back
    if new_deadline <= event["registration_deadline"]:
        flash("The new deadline must be later than the current one.", "error")
        return back
    if new_deadline > event["end_datetime"]:
        flash("Registration can't stay open past the end of the event.", "error")
        return back

    db.execute("UPDATE events SET registration_deadline = %s WHERE id = %s",
               (new_deadline, event_id))
    flash(f"Registration for '{event['title']}' now closes on "
          f"{new_deadline.strftime('%d %b %Y, %I:%M %p')}.", "success")
    return back


@admin_bp.route("/users")
@role_required("admin")
def users():
    """Students who have actually signed in. Organizers/admins are managed
    through 'Add organizer or admin' rather than listed on this page."""
    keyword = request.args.get("q", "").strip()
    sql = "SELECT * FROM users WHERE role = 'student' AND last_login IS NOT NULL"
    params = []
    if keyword:
        sql += " AND (name LIKE %s OR email LIKE %s)"
        params += [f"%{keyword}%"] * 2
    sql += " ORDER BY last_login DESC"
    return render_template("admin/users.html", users=db.query_all(sql, tuple(params)),
                           keyword=keyword)


@admin_bp.route("/users/new", methods=["GET", "POST"])
@role_required("admin")
def create_user():
    """Used to add organizers and other administrators."""
    form = {"name": "", "email": "", "role": "organizer", "department": "", "phone": ""}

    if request.method == "POST":
        form = {k: request.form.get(k, "").strip() for k in form}
        form["email"] = form["email"].lower()
        password = request.form.get("password", "")

        errors = []
        problem = name_error(form["name"], "full name")
        if problem:
            errors.append(problem)
        if not EMAIL_RE.match(form["email"]) or len(form["email"]) > 120:
            errors.append("Enter a valid email address.")
        problem = phone_error(form["phone"], required=True)
        if problem:
            errors.append(problem)
        if not form["department"] or len(form["department"]) > 60:
            errors.append("Enter the department (up to 60 characters).")
        if form["role"] not in ROLES:
            errors.append("Choose a role.")
        problem = password_error(password)
        if problem:
            errors.append(problem)
        if db.query_one("SELECT id FROM users WHERE email = %s", (form["email"],)):
            errors.append("An account already exists with this email.")

        if errors:
            for message in errors:
                flash(message, "error")
            return render_template("admin/user_form.html", form=form)

        db.execute(
            "INSERT INTO users (name, email, password_hash, role, department, phone) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (form["name"], form["email"], generate_password_hash(password), form["role"],
             form["department"] or None, form["phone"] or None))
        flash(f"{form['name']} can now log in as {form['role']}.", "success")
        return redirect(url_for("admin.users"))

    return render_template("admin/user_form.html", form=form)


@admin_bp.route("/users/<int:user_id>/toggle", methods=["POST"])
@role_required("admin")
def toggle_user(user_id):
    if user_id == g.user["id"]:
        flash("You cannot deactivate your own account.", "error")
        return redirect(url_for("admin.users"))

    user = db.query_one("SELECT name, is_active FROM users WHERE id = %s", (user_id,))
    if user is None:
        flash("That account no longer exists.", "error")
        return redirect(url_for("admin.users"))

    new_state = 0 if user["is_active"] else 1
    db.execute("UPDATE users SET is_active = %s WHERE id = %s", (new_state, user_id))
    flash(f"{user['name']} is now {'active' if new_state else 'deactivated'}.", "success")
    return redirect(request.referrer or url_for("admin.users"))


@admin_bp.route("/reports")
@role_required("admin")
def reports():
    per_event = db.query_all(
        "SELECT e.id, e.title, e.category, e.start_datetime, e.end_datetime, e.status, u.name AS organizer_name,"
        " (SELECT COUNT(*) FROM registrations r WHERE r.event_id = e.id AND r.status='registered') AS registered_count,"
        " (SELECT COUNT(*) FROM attendance a WHERE a.event_id = e.id) AS attended_count,"
        " (SELECT ROUND(AVG(f.rating),2) FROM feedback f WHERE f.event_id = e.id) AS avg_rating,"
        " (SELECT COUNT(*) FROM certificates c WHERE c.event_id = e.id) AS certificate_count"
        " FROM events e JOIN users u ON u.id = e.organizer_id"
        " WHERE e.status IN ('approved','cancelled') ORDER BY e.start_datetime DESC")
    for row in per_event:
        row["turnout"] = (round(row["attended_count"] * 100 / row["registered_count"])
                          if row["registered_count"] else 0)

    by_category = db.query_all(
        "SELECT e.category, COUNT(*) AS event_count,"
        " (SELECT COUNT(*) FROM registrations r JOIN events e2 ON e2.id = r.event_id"
        "   WHERE e2.category = e.category AND r.status='registered') AS registrations"
        " FROM events e WHERE e.status = 'approved' GROUP BY e.category ORDER BY registrations DESC")

    top_students = db.query_all(
        "SELECT u.name, COUNT(a.id) AS events_attended"
        " FROM attendance a JOIN users u ON u.id = a.student_id"
        " GROUP BY u.id, u.name ORDER BY events_attended DESC, u.name LIMIT 10")

    winners = results.all_winners()
    first_prize = {}
    for w in winners:
        if w["prize"] == "1st":
            first_prize[w["event_id"]] = w["name"]
    for row in per_event:
        row["first_prize"] = first_prize.get(row["id"])

    return render_template("admin/reports.html", per_event=per_event,
                           by_category=by_category, top_students=top_students,
                           winners=winners)


@admin_bp.route("/reports/winners.csv")
@role_required("admin")
def winners_csv():
    """Prize winners of every event, with scores (administrators only)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["Event", "Date", "Prize", "Winner / Team", "Team members", "Department", "Score"])
    for w in results.all_winners():
        writer.writerow([w["event_title"], w["event_date"].strftime("%Y-%m-%d"), w["prize_label"],
                         w["name"], ", ".join(w["members"]), w["department"] or "",
                         "" if w["score"] is None else int(w["score"])])
    return Response(buffer.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=prize-winners.csv"})