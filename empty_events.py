"""Empty events: an approved event that nobody registered for must not start.

What happens
  * When an approved event reaches its start time and has no registered student,
    it is cancelled automatically (status 'cancelled', with a note for the organizer).
  * Every administrator gets an alert (banner on every admin page until dismissed),
    and an e-mail when the MAIL_* settings are filled in. The organizer is e-mailed too.
  * Before that, the admin dashboard lists events that start soon and still have no
    registrations, so the administrator can act (call the organizer, advertise the event).

How it runs
  * A background thread checks every EMPTY_EVENT_CHECK_SECONDS seconds (started in app.py).
  * The same check also runs whenever an administrator opens any page, so the alert
    appears even if the background thread is not running.
"""

import threading
import time
from datetime import datetime

import db
from flask import current_app
from mailer import send_email

REASON = "Cancelled automatically: no student had registered when the event was due to start."

_NO_STUDENTS = ("NOT EXISTS (SELECT 1 FROM registrations r"
                " WHERE r.event_id = e.id AND r.status = 'registered')")


def ensure_schema(app):
    """Create the table that remembers admin alerts (safe to run on every start)."""
    with app.app_context():
        db.execute(
            "CREATE TABLE IF NOT EXISTS admin_alerts ("
            " id INT AUTO_INCREMENT PRIMARY KEY,"
            " event_id INT NOT NULL,"
            " kind VARCHAR(30) NOT NULL DEFAULT 'no_registrations',"
            " message VARCHAR(255) NOT NULL,"
            " created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,"
            " dismissed_at DATETIME DEFAULT NULL,"
            " UNIQUE KEY uq_alert_event_kind (event_id, kind)"
            ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")


def cancel_empty_events():
    """Cancel approved events that are due (or already running) with nobody registered.
    Returns the events cancelled by THIS call. Needs an application context."""
    rows = db.query_all(
        "SELECT e.id, e.title, e.venue, e.start_datetime, u.name AS organizer_name,"
        "       u.email AS organizer_email"
        "  FROM events e JOIN users u ON u.id = e.organizer_id"
        " WHERE e.status = 'approved' AND e.start_datetime <= NOW() AND e.end_datetime >= NOW()"
        "   AND " + _NO_STUDENTS)
    cancelled = []
    for row in rows:
        start = row["start_datetime"]
        message = (f"\"{row['title']}\" ({start.strftime('%d %b, %I:%M %p')}, {row['venue']}) was "
                   f"cancelled automatically because no student had registered. "
                   f"Organizer: {row['organizer_name']}.")[:255]
        conn = db.get_connection()
        cur = conn.cursor()
        try:
            # The condition is repeated so two processes can never both win the same event.
            cur.execute(
                "UPDATE events e SET e.status = 'cancelled', e.review_note = %s"
                " WHERE e.id = %s AND e.status = 'approved' AND " + _NO_STUDENTS,
                (REASON, row["id"]))
            won = cur.rowcount == 1
            if won:
                cur.execute(
                    "INSERT INTO admin_alerts (event_id, kind, message) VALUES (%s, 'no_registrations', %s)"
                    " ON DUPLICATE KEY UPDATE message = VALUES(message), created_at = NOW(),"
                    " dismissed_at = NULL", (row["id"], message))
            conn.commit()
        finally:
            cur.close()
        if won:
            row["message"] = message
            cancelled.append(row)
    return cancelled


def _notify(cancelled):
    """E-mail the administrators and the organizer. Never raises."""
    admins = [r["email"] for r in db.query_all(
        "SELECT email FROM users WHERE role = 'admin' AND is_active = 1")]
    for row in cancelled:
        subject = f"Event cancelled - no registrations: {row['title']}"
        for to in admins:
            try:
                send_email(to, subject,
                           f"{row['message']}\n\nThe event was due to start and nobody had registered, "
                           f"so it was stopped automatically.\n\n{current_app.config['COLLEGE_NAME']}")
            except Exception as exc:
                current_app.logger.error("Empty-event e-mail to admin failed: %s", exc)
        if row.get("organizer_email") and row["organizer_email"] not in admins:
            try:
                send_email(row["organizer_email"], subject,
                           f"Hi {row['organizer_name']},\n\n\"{row['title']}\" was due to start but no "
                           f"student had registered, so it was cancelled automatically.\n\n"
                           f"{current_app.config['COLLEGE_NAME']}")
            except Exception as exc:
                current_app.logger.error("Empty-event e-mail to organizer failed: %s", exc)


def check_and_notify():
    """Run the check and tell people. Returns how many events were cancelled."""
    cancelled = cancel_empty_events()
    if cancelled:
        _notify(cancelled)
    return len(cancelled)


def active_alerts(limit=10):
    """Alerts the administrators have not dismissed yet, newest first."""
    return db.query_all(
        "SELECT a.id, a.event_id, a.message, a.created_at, e.title"
        "  FROM admin_alerts a JOIN events e ON e.id = a.event_id"
        " WHERE a.dismissed_at IS NULL ORDER BY a.created_at DESC LIMIT %s", (limit,))


def at_risk(hours):
    """Approved events starting within `hours` hours that still have nobody registered."""
    return db.query_all(
        "SELECT e.id, e.title, e.venue, e.start_datetime, u.name AS organizer_name"
        "  FROM events e JOIN users u ON u.id = e.organizer_id"
        " WHERE e.status = 'approved' AND e.start_datetime > NOW()"
        "   AND e.start_datetime <= DATE_ADD(NOW(), INTERVAL %s HOUR)"
        "   AND " + _NO_STUDENTS + " ORDER BY e.start_datetime", (int(hours),))


def start_thread(app):
    """Start the background job (call once, from app.py)."""
    interval = max(10, app.config["EMPTY_EVENT_CHECK_SECONDS"])

    def loop():
        time.sleep(5)
        while True:
            try:
                with app.app_context():
                    count = check_and_notify()
                if count:
                    print(f"Empty events: {count} event(s) cancelled because nobody registered.")
            except Exception as exc:          # never let the thread die
                app.logger.error("Empty-event check failed: %s", exc)
            time.sleep(interval)

    threading.Thread(target=loop, name="empty-events", daemon=True).start()
    print(f"Empty-event check is ON: events with no registrations are cancelled at start time "
          f"(checked every {interval} s).")
