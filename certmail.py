"""Releasing certificates once the organizer has published the results.

A student gets a certificate when ALL of these are true:
  1. their attendance was recorded,
  2. they submitted feedback,
  3. the organizer or admin has saved (updated) the results for the event.

Saving the results e-mails every student who already gave feedback their certificate (in the
background, so the organizer's page does not wait). A student who gives feedback after that gets
the certificate straight away (see student.feedback).
A certificate says "...and won the First Prize" whenever the organizer/admin has given the student a
prize; the separate "show the winners" tick (results_published) only decides whether students see the
winners list on their pages. If a prize is later given, changed or removed, the student is e-mailed a
corrected certificate. `certificates.emailed_at` / `emailed_prize` remember what was sent, so nobody
gets the same certificate twice.
"""

import threading

import mysql.connector
from flask import current_app

import certificates as cert
import db
import results
from mailer import send_email


def ensure_schema(app):
    """Add certificates.emailed_at / emailed_prize. Certificates issued before this existed count as
    already e-mailed (without a prize line)."""
    with app.app_context():
        has = db.scalar(
            "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = DATABASE()"
            " AND table_name = 'certificates' AND column_name = 'emailed_at'")
        if not has:
            db.execute("ALTER TABLE certificates ADD COLUMN emailed_at DATETIME DEFAULT NULL")
            db.execute("UPDATE certificates SET emailed_at = issued_at WHERE emailed_at IS NULL")
        has_prize = db.scalar(
            "SELECT COUNT(*) FROM information_schema.columns WHERE table_schema = DATABASE()"
            " AND table_name = 'certificates' AND column_name = 'emailed_prize'")
        if not has_prize:
            # which prize (if any) the e-mailed PDF mentioned; '' = none
            db.execute("ALTER TABLE certificates ADD COLUMN emailed_prize VARCHAR(10) DEFAULT NULL")
            db.execute("UPDATE certificates SET emailed_prize = '' WHERE emailed_at IS NOT NULL")


_PENDING_SQL = (
    "SELECT u.id, u.name, u.email, u.department, c.id AS cert_id, c.certificate_code,"
    "       c.emailed_at, er.prize AS prize_code"
    "  FROM attendance a"
    "  JOIN feedback f ON f.event_id = a.event_id AND f.student_id = a.student_id"
    "  JOIN users u ON u.id = a.student_id"
    "  LEFT JOIN certificates c ON c.event_id = a.event_id AND c.student_id = a.student_id"
    "  LEFT JOIN event_results er ON er.event_id = a.event_id AND er.student_id = a.student_id"
    "                            AND er.prize IS NOT NULL"
    " WHERE a.event_id = %s AND (c.id IS NULL OR c.emailed_at IS NULL"
    "       OR BINARY COALESCE(c.emailed_prize, '') <> BINARY COALESCE(er.prize, ''))"
    " ORDER BY u.name")


def pending_count(event_id):
    """Students who are waiting for a certificate e-mail: they gave feedback and either were never
    e-mailed, or the prize on their certificate has changed since it was e-mailed (given, changed
    or taken away). (BINARY keeps the comparison working whatever collation the columns have.)"""
    return len(db.query_all(_PENDING_SQL, (event_id,)))


def release_now(app, event_id):
    """Issue and e-mail the certificates of everyone who is waiting. Returns (sent, failed)."""
    sent = failed = 0
    with app.app_context():
        event = db.query_one(
            "SELECT e.*, u.name AS organizer_name, u.department AS organizer_department"
            "  FROM events e JOIN users u ON u.id = e.organizer_id WHERE e.id = %s", (event_id,))
        if not event or not event["results_saved"]:
            return 0, 0
        cfg = app.config
        for student in db.query_all(_PENDING_SQL, (event_id,)):
            try:
                record = db.query_one("SELECT * FROM certificates WHERE event_id = %s AND student_id = %s",
                                      (event_id, student["id"]))
                if record is None:
                    try:
                        db.execute("INSERT INTO certificates (event_id, student_id, certificate_code)"
                                   " VALUES (%s, %s, %s)",
                                   (event_id, student["id"], cert.new_certificate_code(event_id, student["id"])))
                    except mysql.connector.IntegrityError:
                        pass
                    record = db.query_one("SELECT * FROM certificates WHERE event_id = %s AND student_id = %s",
                                          (event_id, student["id"]))
                prize = results.prize_for_student(event, student["id"])
                pdf = cert.build_certificate_pdf(
                    student=student, event=event, certificate=record, college_name=cfg["COLLEGE_NAME"],
                    signatory=cfg["CERTIFICATE_SIGNATORY"], prize=prize)
                won = f" It also records that you won the {prize['label']}." if prize else ""
                if student["emailed_at"]:
                    intro = (f"The results of \"{event['title']}\" have been updated, so your certificate "
                             f"has been updated too. Please use this one.")
                else:
                    intro = f"The results of \"{event['title']}\" are in, so your certificate is ready."
                text = (f"Hi {student['name']},\n\n{intro}\n"
                        f"Your participation certificate is attached to this e-mail.{won}\n\n"
                        f"Certificate ID: {record['certificate_code']}\n\n{cfg['COLLEGE_NAME']}")
                filename = f"certificate-{event['title'][:30].replace(' ', '-').lower()}.pdf"
                with app.test_request_context():       # send_email reads current_app
                    ok = send_email(student["email"], f"Your certificate - {event['title']}", text,
                                    attachments=[(filename, pdf.getvalue(), "application", "pdf")])
                if ok:
                    db.execute("UPDATE certificates SET emailed_at = NOW(), emailed_prize = %s WHERE id = %s",
                               (prize["code"] if prize else "", record["id"]))
                    sent += 1
                else:
                    failed += 1
            except Exception as exc:                    # one bad student must not stop the rest
                app.logger.error("Certificate release failed for student %s: %s", student["id"], exc)
                failed += 1
    return sent, failed


def release_async(app, event_id):
    """Send the certificates in a background thread so the organizer's page returns at once."""
    def job():
        try:
            sent, failed = release_now(app, event_id)
            print(f"Certificates for event {event_id}: {sent} e-mailed, {failed} could not be e-mailed "
                  f"(those students can still download them).")
        except Exception as exc:
            app.logger.error("Certificate release crashed: %s", exc)
    threading.Thread(target=job, name=f"cert-release-{event_id}", daemon=True).start()
