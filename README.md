
## Events with no registrations
An approved event that has no registered student when its start time arrives is cancelled automatically.
Administrators see a red alert on every admin page (until dismissed) and get an e-mail if MAIL_* is set;
the organizer is e-mailed too. The admin dashboard also lists events starting within
`EMPTY_EVENT_WARN_HOURS` (default 24) that still have no registrations.
The check runs every `EMPTY_EVENT_CHECK_SECONDS` (default 60) and whenever an admin opens a page.
The `admin_alerts` table is created automatically at start-up.

## Results, scores and prizes
Organizers (and administrators) open **Results** on an event once it has started, give each present student
(or team) a score (a whole number from 0 to 100) and a prize: 1st, 2nd, 3rd (each once) or Special Mention. Tick *Show the winners to students*
to publish. Students see the prize and the winner's name only after that, and never see scores.
The admin **Reports** page lists all winners with scores and has a *Download winners CSV* button.
The `event_results` table and `events.results_published` column are created automatically at start-up.

## CSV report
The event report is lean by default (Name, Department, Attendance, Score, Prize, plus Team on team events).
The **Download CSV** menu lets you tick exactly the columns you need (email, feedback, certificate ID ...).
IP addresses and the attendance method are never exported.

## Validation rules
Phone: required, exactly 10 digits. Name: 3 to 60 letters (spaces . ' - allowed). Required fields are marked with a red *.

## Certificates and prizes
Every certificate is the normal participation certificate. If the student (or their team) won a prize and the
organizer has published the results, the certificate also says so, for example "... and won the First Prize."
Scores are never printed. The PDF is built when it is downloaded.

## Team event attendance
On a team event the student opens *Mark attendance* and sees every member of their team with a **Mark present**
button each (and *Mark all present*). The team leader does this; if the leader cannot, any other member of the same
team can. Students outside the team cannot mark anyone. Organizers and admins see only the teams that have marked
attendance (admins see team names and counts, organizers also see the member names).

## Seats on team events
On a team event **one team uses one seat**, however many members it has. Creating a team needs a free seat;
joining an existing team with its code never needs one. Individual events still use one seat per student.

## When a certificate becomes available
A student gets a certificate only when (1) attendance was recorded, (2) feedback was submitted and
(3) the organizer or admin has **saved the results** (Results page; it can be saved with no scores or prizes at all).
Saving releases the certificates: students who already gave feedback are e-mailed theirs in the background (nobody is
e-mailed twice), and students who give feedback later get theirs straight away.
A certificate says "...and won the First Prize" as soon as the organizer/admin has given the student (or team) a prize,
whether or not the winners are shown. The separate tick **Show the winners to students** only decides whether students
see the winners list on their dashboard and event page (never the scores). If a prize is later given, changed or removed,
the student is e-mailed a corrected certificate. Certificates issued before this rule stay downloadable.
`events.results_saved` and `certificates.emailed_at/emailed_prize` are added automatically.
