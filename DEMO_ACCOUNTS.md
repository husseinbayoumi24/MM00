# MOTABAA — DEMO edition (fake data, SQLite)

All accounts below are **fake** and exist only in `demo_data/motabaa_demo.db`.
Password for every account: `Demo@Pass2026`

| Role | Log in with |
|---|---|
| System admin | `AD-001` |
| Faculty admin | `FA-001` |
| Dean | `DN-001` |
| Doctors | `DR-101`, `DR-102` (both have the confirmation code **246813**), `DR-103` (no code yet: set one by hand) |
| Students (activated) | `2024001` ... `2024018` |
| Students to try "first time" | code `2024019`, e-mail `s2024019@demo.test` |

The demo GPS point is invented (30.0100, 31.2000). In a desktop browser you cannot be there, so the "present"
button will answer "outside" unless you use browser developer tools -> Sensors to override the location.

Never copy these accounts, this file or `seed_demo.py` to the production edition.

## Phase 1.3 demo data (after `python seed_demo.py --reset`)
- Doctor confirmation code (personal PIN) of DR-101 and DR-102: `246813`. DR-103 has none, so you can try "set my code".
- Registered courses: the first three courses already have their year's students registered (the fourth is empty on purpose).
- DR-101 has one **pending** exceptional attendance request (student 2024003) waiting on an open lecture: approve or reject it.
- Every course has one OPEN lecture (number 5) so you can try QR, cancel, manual requests and live attendance, and four closed lectures with attendance.
- Excel files appear in the archive page after you close a lecture (demo runs the worker as a thread; wait ~20 seconds).
- You can also create new lectures yourself as a doctor (Lecture attendance page -> new lecture).
