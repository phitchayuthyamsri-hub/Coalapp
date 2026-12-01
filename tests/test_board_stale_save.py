# -*- coding: utf-8 -*-
"""A board save from a table drawn for another company / day is refused (01/12/2026).

Run: python tests/test_board_stale_save.py   (PYTHONIOENCODING=utf-8 on Windows)

01/12/2026 10:15: the supervisor board opened on 02/12 Bao Binh (22 trucks),
was switched to 01/12 (Bao Binh had no sheet, so the board moved to Bac Nam),
and the slow GPS reply for 02/12 landed last and redrew Bao Binh's trucks.
Submit saved them onto Bac Nam's 01/12 sheet and its 50 PM rows were gone.
The board now sends which company + day its table was drawn for; a mismatch
is refused with nothing changed.
"""
import os
import sys
import tempfile
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
_tmp = tempfile.mkdtemp()
os.environ.update(
    DATABASE_URL="sqlite:///" + os.path.join(_tmp, "t.db").replace("\\", "/"),
    SECRET_KEY="test-only-not-a-real-key", COALAPP_ENV="")

from app import create_app                                        # noqa: E402
from app import shift_routes as sr                                # noqa: E402
from app.models import db, Truck, Subcontractor, User, DailyList, DailyListRow  # noqa: E402

FAIL = 0


def check(label, got, want):
    global FAIL
    ok = got == want
    if not ok:
        FAIL += 1
    print(("  PASS  " if ok else "  FAIL  ") + label.ljust(60)
          + ("" if ok else "got %r want %r" % (got, want)))


sr.SHIFT_MODE_FROM = "2099-01-01"
sr.FLEET_RULE_FROM = "2099-01-01"
sr.SAME_DAY_RULE_FROM = "2099-01-01"
DAY = (datetime.utcnow() + sr.LOCAL_OFFSET + timedelta(days=1)).strftime("%Y-%m-%d")
NEXT = (datetime.utcnow() + sr.LOCAL_OFFSET + timedelta(days=2)).strftime("%Y-%m-%d")

app = create_app()
with app.app_context():
    bn = Subcontractor.query.filter_by(name="Bac Nam").first() or Subcontractor(name="Bac Nam")
    bb = Subcontractor.query.filter_by(name="Bao Binh").first() or Subcontractor(name="Bao Binh")
    db.session.add_all([bn, bb])
    db.session.flush()
    for plate in ("20H01498", "20H01499"):
        db.session.add(Truck(plate=plate, status="active", subcontractor_id=bn.id)
                       if hasattr(Truck, "subcontractor_id") else Truck(plate=plate, status="active"))
    u = User(username="adm", role="admin", is_admin=True)
    u.set_password("x" * 12)
    db.session.add(u)
    db.session.commit()
    BN, BB, UID = bn.id, bb.id, str(u.id)

c = app.test_client()
with c.session_transaction() as s:
    s["_user_id"] = UID
    s["_fresh"] = True


def rows_on(sub):
    with app.app_context():
        dl = DailyList.query.filter_by(list_date=DAY, subcontractor_id=sub).first()
        return sorted(r.plate for r in DailyListRow.query.filter_by(list_id=dl.id)) if dl else []


R = lambda p: {"plate": p, "note": "Repair", "sheet_status": "Empty", "ready": True}

r = c.post("/api/shift/list", json={"date": DAY, "subcontractor_id": BN,
                                    "drawn": {"date": DAY, "sub": str(BN)},
                                    "rows": [R("20H01498"), R("20H01499")]})
check("save from the table drawn for this sheet", r.status_code, 200)
check("  rows saved", rows_on(BN), ["20H01498", "20H01499"])

r = c.post("/api/shift/list", json={"date": DAY, "subcontractor_id": BN,
                                    "drawn": {"date": NEXT, "sub": str(BB)},
                                    "rows": [R("37H09305")]})
check("table drawn for another company + day: refused", r.status_code, 409)
check("  code", (r.get_json() or {}).get("code"), "stale_board")
check("  Bac Nam rows untouched", rows_on(BN), ["20H01498", "20H01499"])

r = c.post("/api/shift/list", json={"date": DAY, "subcontractor_id": BN,
                                    "drawn": {"date": DAY, "sub": str(BB)},
                                    "rows": [R("37H09305")]})
check("same day, other company: refused", r.status_code, 409)
r = c.post("/api/shift/list", json={"date": DAY, "subcontractor_id": BN,
                                    "drawn": {"date": NEXT, "sub": str(BN)},
                                    "rows": [R("37H09305")]})
check("same company, other day: refused", r.status_code, 409)
check("  Bac Nam rows still untouched", rows_on(BN), ["20H01498", "20H01499"])

r = c.post("/api/shift/list", json={"date": DAY, "subcontractor_id": BN,
                                    "rows": [R("20H01498")]})
check("no drawn (other callers): unchanged behaviour", r.status_code, 200)

print("\n%s" % ("ALL PASS" if not FAIL else "%d FAIL" % FAIL))
sys.exit(1 if FAIL else 0)
