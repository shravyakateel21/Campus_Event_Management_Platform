import db


def venue_clash(venue, start, end, exclude_id=None):
    """An approved or pending event in the same venue at an overlapping time, or None."""
    return db.query_one(
        "SELECT id, title, start_datetime, end_datetime FROM events"
        " WHERE LOWER(TRIM(venue)) = LOWER(TRIM(%s)) AND status IN ('approved', 'pending')"
        "   AND start_datetime < %s AND end_datetime > %s AND id <> %s LIMIT 1",
        (venue, end, start, exclude_id or 0))


def student_clash(student_id, event):
    """An event this student is already registered for that overlaps `event`, or None."""
    return db.query_one(
        "SELECT e.id, e.title, e.start_datetime, e.end_datetime FROM registrations r"
        "  JOIN events e ON e.id = r.event_id"
        " WHERE r.student_id = %s AND r.status = 'registered' AND e.status = 'approved'"
        "   AND e.id <> %s AND e.start_datetime < %s AND e.end_datetime > %s LIMIT 1",
        (student_id, event["id"], event["end_datetime"], event["start_datetime"]))