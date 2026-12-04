# -*- coding: utf-8 -*-
"""A supervisor's board save keeps an untimed row's state and declared time.

Run: python tests/test_board_untimed_shift.py   (PYTHONIOENCODING=utf-8 on Windows)

04/12/2026: BBC sent its 05/12 sheet as the PM file, 22 trucks and no times,
at 11:10. The supervisor saved the board at 14:41 and every row lost its
declared time. On an AM / PM day the save matched stored rows by shift only
when they were timed - an untimed row was keyed "" while the board sends its
shift back ("PM") - so an untimed row was never found: its declared time went,
and a row already approved would have dropped back to pending.
"""
import os
import sys
import tempfile
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

_tmp = tempfile.mkdtemp()
os.environ.update(
    DATABASE_URL="sqlite:///" + os.path.join(_tmp, "t.db").replace("\\", "/"),
    SECRET_KEY="test-only-not-a-real-key", COALAPP_ENV="")

from app import create_app                                        # noqa: E402
from app import shift_routes as sr                                # noqa: E402
from app.models import db, User, Truck, Subcontractor, DailyList, DailyListRow  # noqa: E402

FAIL = 0


def check(label, got, want):
    global FAIL
    ok = got == want
    if not ok:
        FAIL += 1
    print(("  PASS  " if ok else "  FAIL  ") + label.ljust(66)
          + ("" if ok else "got %r want %r" % (got, want)))


DAY = "2026-12-20"
DECL = datetime(2026, 12, 19, 4, 10)

app = create_app()
with app.app_context():
    sub = Subcontractor.query.filter_by(name="BBC").first() or Subcontractor(name="BBC")
    sub.short = "BBC"
    db.session.add(sub)
    db.session.flush()
    boss = User(username="boss", role="admin")
    boss.set_password("x" * 12)
    db.session.add(boss)
    for p in ("37H09305", "37H11716", "37H11725"):
        db.session.add(Truck(plate=p, status="active", subcontractor_id=sub.id))
    dl = DailyList(list_date=DAY, subcontractor_id=sub.id, state="submitted")
    db.session.add(dl)
    db.session.flush()
    for p, sh, st, hm in (("37H09305", "PM", "applied", ""),     # untimed, with the manager
                          ("37H11716", "PM", "approved", ""),    # untimed, decided
                          ("37H11725", "AM", "applied", "07:00")):
        db.session.add(DailyListRow(list_id=dl.id, plate=p, key=p, note="BH", ready=True, state=st,
                                    arrive_date=DAY if hm else "", arrive_hhmm=hm, shift=sh,
                                    declared_at=DECL))
    db.session.commit()
    sid, bid, lid = sub.id, boss.id, dl.id

c = app.test_client()
with c.session_transaction() as s:
    s["_user_id"], s["_fresh"] = str(bid), True
rows = [{"plate": "37H09305", "trip": 1, "shift": "PM", "ready": True, "activity": "BH",
         "remark": "checked", "arrive_date": "", "arrive": ""},
        {"plate": "37H11716", "trip": 1, "shift": "PM", "ready": True, "activity": "BH",
         "arrive_date": "", "arrive": ""},
        {"plate": "37H11725", "trip": 1, "shift": "AM", "ready": True, "activity": "BH",
         "arrive_date": DAY, "arrive": "07:00"}]
r = c.post("/api/shift/list", json={"date": DAY, "subcontractor_id": sid, "rows": rows})
check("the board saved", r.status_code, 200)
with app.app_context():
    got = {x.plate: x for x in DailyListRow.query.filter_by(list_id=lid).all()}
    check("untimed PM row keeps its state (with the manager)", got["37H09305"].state, "applied")
    check("untimed PM row already approved stays approved", got["37H11716"].state, "approved")
    check("...and keeps its shift", got["37H11716"].shift, "PM")
    check("untimed rows keep when the company declared them",
          (got["37H09305"].declared_at, got["37H11716"].declared_at), (DECL, DECL))
    check("the timed AM row is unchanged as before",
          (got["37H11725"].state, got["37H11725"].declared_at), ("applied", DECL))
    check("the board's own edit landed", got["37H09305"].remark, "checked")

print("\n%s" % ("ALL PASS" if not FAIL else "%d FAILED" % FAIL))
sys.exit(1 if FAIL else 0)
