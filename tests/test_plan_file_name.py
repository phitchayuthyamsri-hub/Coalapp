# -*- coding: utf-8 -*-
"""The AM / PM plan workbook is named the way the team saves it.

Run: python tests/test_plan_file_name.py   (PYTHONIOENCODING=utf-8 on Windows)

09/12/2026, "For AM/PM excel download, can you change names into the attached
files pattern?" - the team renamed every download by hand, 'revision_2026-12-09_AM.xlsx'
to 'AM Shift (0600-1800) Plan load_2026-12-09.xlsx'. The planner's download,
the export itself and the draft email's attachment now carry that name. PM
reads its own hours, (1800-0600).
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

_tmp = tempfile.mkdtemp()
os.environ.update(
    DATABASE_URL="sqlite:///" + os.path.join(_tmp, "t.db").replace("\\", "/"),
    SECRET_KEY="test-only-not-a-real-key", COALAPP_ENV="")

from app import create_app                                        # noqa: E402
from app import shift_routes as sr                                # noqa: E402
from app.models import db, User                                   # noqa: E402

FAIL = 0


def check(label, got, want):
    global FAIL
    ok = got == want
    if not ok:
        FAIL += 1
    print(("  PASS  " if ok else "  FAIL  ") + label.ljust(60)
          + ("" if ok else "got %r want %r" % (got, want)))


D = "2026-12-09"
print("the name")
check("AM, as the team saves it", sr._plan_file_name(D, "AM"),
      "AM Shift (0600-1800) Plan load_2026-12-09.xlsx")
check("PM, with the PM hours", sr._plan_file_name(D, "PM"),
      "PM Shift (1800-0600) Plan load_2026-12-09.xlsx")
check("one company's file names it last", sr._plan_file_name(D, "PM", "Hoanh Son"),
      "PM Shift (1800-0600) Plan load_2026-12-09_HoanhSon.xlsx")
check("no shift keeps the older name", sr._plan_file_name(D), "Plan Load_2026-12-09.xlsx")

print("\nthe draft email attaches the same name")
_s, fname, _t, _h = sr._draft_mail_parts(D, None, "AM")
check("AM attachment", fname, "AM Shift (0600-1800) Plan load_2026-12-09.xlsx")

print("\nthe download")
app = create_app()
with app.app_context():
    u = User(username="boss", role="admin")
    u.set_password("x" * 12)
    db.session.add(u)
    db.session.commit()
    uid = str(u.id)
sr._revision_workbook = lambda day, only, by, shift=None: b"PK-not-really"
c = app.test_client()
with c.session_transaction() as s:
    s["_user_id"], s["_fresh"] = uid, True
for sh, want in (("AM", "AM Shift (0600-1800) Plan load_2026-12-09.xlsx"),
                 ("PM", "PM Shift (1800-0600) Plan load_2026-12-09.xlsx")):
    r = c.get("/api/shift/revision.xlsx?date=%s&shift=%s" % (D, sh))
    check("%s export header" % sh, r.headers.get("Content-Disposition"),
          'attachment; filename="%s"' % want)

page = open(os.path.join(HERE, "..", "app", "templates", "dispatch_planner.html"), encoding="utf-8").read()
check("the planner's button takes the server's name",
      "filename=\"([^\"]+)\"/.exec(r.headers.get('Content-Disposition')" in page, True)

print("\n%s" % ("ALL PASS" if not FAIL else "%d FAILED" % FAIL))
sys.exit(1 if FAIL else 0)
