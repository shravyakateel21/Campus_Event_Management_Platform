"""Routes for team events: student team actions and the team views
that the organizer and administrator use."""

from datetime import datetime

import mysql.connector
from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

import clash
import db
import teams
from blueprints.organizer import _owned_event
from blueprints.student import _registration_state, _student_event
from security import role_required

teams_bp = Blueprint("teams", __name__)


# --------------------------------------------------------------------------
# Student: create or join a team
# --------------------------------------------------------------------------

def _gate(event_id):
    """Checks shared by 'create team' and 'join team'. Returns (event, error_or_None)."""
    event = _student_event(event_id)
    if not event.get("team_event"):
        return event, "This is not a team event."
    can_register, reason = _registration_state(event)
    if not can_register:
        return event, reason
    conflict = clash.student_clash(g.user["id"], event)
    if conflict:
        return event, f"This overlaps with \"{conflict['title']}\", which you are already registered for."
    return event, None


@teams_bp.route("/student/events/<int:event_id>/team/create", methods=["POST"])
@role_required("student")
def create_team(event_id):
    event, error = _gate(event_id)
    if not error and event["seats_taken"] >= event["capacity"]:
        error = "All team seats are taken. You can still join an existing team with its code."
    if error:
        flash(error, "error")
    else:
        ok, message = teams.create_team(event, g.user["id"], request.form.get("name"))
        flash(message, "success" if ok else "error")
    return redirect(url_for("student.event_detail", event_id=event_id))


@teams_bp.route("/student/events/<int:event_id>/team/join", methods=["POST"])
@role_required("student")
def join_team(event_id):
    event, error = _gate(event_id)
    if error:
        flash(error, "error")
    else:
        ok, message = teams.join_team(event, g.user["id"], request.form.get("code"))
        flash(message, "success" if ok else "error")
    return redirect(url_for("student.event_detail", event_id=event_id))


# --------------------------------------------------------------------------
# Organizer / admin: settings, team names, team members
# --------------------------------------------------------------------------

@teams_bp.route("/manage/events/<int:event_id>/team-settings", methods=["POST"])
@role_required("organizer", "admin")
def team_settings(event_id):
    event = _owned_event(event_id)
    back = redirect(url_for("organizer.event_detail", event_id=event_id))
    if event["end_datetime"] < datetime.now():
        flash("This event is over, so its team settings can no longer change.", "error")
        return back
    team_event = 1 if request.form.get("team_event") else 0
    try:
        team_min = int(request.form.get("team_min", 2))
        team_max = int(request.form.get("team_max", 4))
        min_teams = int(request.form.get("min_teams", 2))
    except ValueError:
        flash("Team sizes and the minimum number of teams must be whole numbers.", "error")
        return back

    if team_event and (problem := teams.validate_settings(team_min, team_max, min_teams)):
        flash(problem, "error")
        return back
    if team_event != event["team_event"]:
        registered = db.scalar("SELECT COUNT(*) FROM registrations WHERE event_id = %s AND status = 'registered'",
                               (event_id,))
        if registered:
            flash("Team mode can only be switched while the event has no registrations.", "error")
            return back
    if team_event:
        biggest = db.scalar("SELECT COALESCE(MAX(c), 0) FROM (SELECT COUNT(*) AS c FROM team_members"
                            " WHERE event_id = %s GROUP BY team_id) t", (event_id,))
        if biggest > team_max:
            flash(f"A team already has {biggest} members, so the largest team size cannot be lower than that.", "error")
            return back

    db.execute("UPDATE events SET team_event = %s, team_min = %s, team_max = %s, min_teams = %s WHERE id = %s",
               (team_event, team_min if team_event else 2, team_max if team_event else 4,
                min_teams if team_event else 2, event_id))
    flash("Team settings saved.", "success")
    return back


@teams_bp.route("/manage/events/<int:event_id>/teams")
@role_required("organizer", "admin")
def team_list(event_id):
    event = _owned_event(event_id)
    if not event["team_event"]:
        abort(404)
    return render_template("manage/teams.html", event=event, info=teams.summary(event))


@teams_bp.route("/manage/events/<int:event_id>/teams/<int:team_id>")
@role_required("organizer", "admin")
def team_detail(event_id, team_id):
    event = _owned_event(event_id)
    team = db.query_one("SELECT * FROM teams WHERE id = %s AND event_id = %s", (team_id, event_id))
    if team is None:
        abort(404)
    members = teams.members_of(team_id)
    return render_template("manage/team_detail.html", event=event, team=team, members=members,
                           complete=teams.is_complete(len(members), event["team_min"]))
