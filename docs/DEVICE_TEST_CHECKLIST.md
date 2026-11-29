# Device & browser test checklist (must be done by a person on real devices)

No automated tool can replace this: the geolocation prompt, precise-location switch, battery/tab suspension and real GPS accuracy only
exist on real phones. Use a TEST faculty with a hall point at the place you are standing. Record PASS/FAIL + notes per cell.

Devices: Android Chrome · Samsung Internet · iPhone Safari · iPad Safari · Windows Chrome · Windows Edge · macOS Safari · macOS Chrome

| # | Scenario | Expected | Result per device |
|---|---|---|---|
| 1 | Open the HTTPS address, log in as a student, open Attendance | page in Arabic RTL, no horizontal scroll, menu reachable | |
| 2 | Tap "present", ALLOW location, correct code, inside the hall | success; appears once in the doctor's list | |
| 3 | Same but DENY the location prompt | message "location blocked… allow it in settings" + can tap again | |
| 4 | Location services OFF in the phone settings | message "could not get your position… GPS on" | |
| 5 | Ignore the prompt for ~30 s | after the timeout a "took too long" message appears (no endless waiting) | |
| 6 | Outside the hall (≥ 100 m away) with the correct code | "outside the allowed area" | |
| 7 | Indoors, weak signal | either success or a clear "weak GPS" message (record the accuracy shown) | |
| 8 | Airplane mode on right after tapping | a clear error; no duplicate record after reconnecting and retrying | |
| 9 | Switch to another app for 1 min and back, then tap | works or shows a clear error; never "already present" for the wrong reason | |
| 10 | Refresh the page / close and reopen the tab | record: do you have to log in again? (known: yes) | |
| 11 | Wrong code 5 times | temporary lock message | |
| 12 | Rotate the phone, small/large font, dark mode | still usable | |
| 13 | Doctor page on a tablet and laptop: sidebar/top bar, tables, code panel | usable; tables scroll inside their box | |
| 14 | Desktop browser (Windows/macOS): attendance from a laptop | record the accuracy (laptops often fail `weak_gps`) → OWNER DECISION | |
| 15 | iPhone Safari: leave the site unused for 8+ days, then log in | record behaviour (Safari may clear site storage) | |

## Phase 1.3 additions (all NOT TESTED on a real device - tick each on your phone)
- [ ] Student: QR check-in with the real camera over HTTPS (iPhone Safari + Android Chrome), including a dark/bright screen.
- [ ] QR changes every 30 s; an old QR is refused; the same challenge cannot be used twice.
- [ ] Student: manual request, 4th request in a day is refused.
- [ ] Doctor: set PIN, approve and reject a request, wrong PIN x5 locks for 15 min.
- [ ] Faculty admin: Enrollments, Cancel lectures, Edit & archive pages render in Arabic RTL and dark mode.
- [ ] Close a lecture, then Attendance.xlsx / Absence.xlsx appear in the archive page and open in Excel.
- [ ] docker compose: worker service runs and writes into the shared archive volume (check folder permissions).
