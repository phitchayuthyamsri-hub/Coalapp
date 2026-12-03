# -*- coding: utf-8 -*-
"""The Process page draws an AM / PM day as two chains, AM first, then PM.

Run: python tests/test_flow_lanes.py   (PYTHONIOENCODING=utf-8 on Windows)

03/12/2026, "In process page, please help me split the view between AM and PM.
Two lines next to each other as AM first then PM". From SHIFT_MODE_FROM each
shift has its own file, its own timetable and its own plan, so one chain per
company hid half the day: the PM file's submit overwrote the AM file's time.
Each shift's submit / approve is now stamped (ListStep) and each lane reads
its own rows, its own deadlines and its own issued plan.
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
from app.models import (db, User, Truck, Subcontractor, DailyList,  # noqa: E402
                        DailyListRow, ActivityEvent, PlanSnapshot, ListStep)

FAIL = 0


def check(label, got, want):
    global FAIL
    ok = got == want
    if not ok:
        FAIL += 1
    print(("  PASS  " if ok else "  FAIL  ") + label.ljust(66)
          + ("" if ok else "got %r want %r" % (got, want)))


DAY = "2026-12-03"
U = lambda d, h, m: datetime(2026, 12, d, h, m)       # stored UTC; local is +7
L = lambda d, h, m: datetime(2026, 12, d, h, m)       # a local moment
by_key = lambda lane: {s["key"]: s for s in lane["stages"]}

app = create_app()
with app.app_context():
    def company(n):
        s = Subcontractor.query.filter_by(name=n).first() or Subcontractor(name=n)
        s.short = n
        db.session.add(s)
        return s
    pts, bbc = company("PTS"), company("BBC")
    db.session.flush()
    for name, role, sid in (("co@pts", "subcontractor", pts.id), ("anh@nt", "supervisor", None),
                            ("tuan@nt", "manager", None), ("boss", "admin", None)):
        u = User(username=name, role=role)
        u.set_password("x" * 12)
        u.subcontractor_id = sid
        db.session.add(u)
    for p, sid in (("99H00001", pts.id), ("99H00002", pts.id), ("20C00001", bbc.id)):
        db.session.add(Truck(plate=p, status="active", subcontractor_id=sid))
    subs = {pts.id: "PTS", bbc.id: "BBC"}

    dl = DailyList(list_date=DAY, subcontractor_id=pts.id, state="confirmed",
                   submitted_by="anh@nt", submitted_at=U(3, 2, 40),
                   confirmed_by="tuan@nt", confirmed_at=U(3, 3, 20))
    db.session.add(dl)
    db.session.flush()
    row = lambda plate, sh, ad, hm, decl: DailyListRow(
        list_id=dl.id, plate=plate, key=plate, note="BH", ready=True, state="approved",
        arrive_date=ad, arrive_hhmm=hm, shift=sh, declared_at=decl)
    db.session.add_all([
        row("99H00001", "AM", DAY, "07:00", U(2, 7, 38)),            # 14:38: 38 min late
        row("99H00002", "AM", DAY, "09:00", U(2, 6, 50)),
        row("99H00001", "PM", DAY, "20:00", U(3, 1, 50)),            # 08:50, in time
        row("99H00002", "PM", "2026-12-04", "02:00", U(3, 1, 50)),   # after midnight: still PM
    ])
    db.session.add(ActivityEvent(username="co@pts", action="upload", ts=U(2, 7, 38),
                                 detail="Readiness sheet for 03/12/2026 — 2 truck(s) filled, 0 replaced"))
    db.session.add(ActivityEvent(username="co@pts", action="upload", ts=U(3, 1, 50),
                                 detail="Readiness sheet for 03/12/2026 — 2 truck(s) filled, 0 replaced"))
    for sh, step, at, who in (("AM", "submit", U(2, 8, 0), "anh@nt"),
                              ("AM", "approve", U(2, 8, 50), "tuan@nt"),
                              ("PM", "submit", U(3, 2, 40), "anh@nt"),
                              ("PM", "approve", U(3, 3, 20), "tuan@nt")):
        db.session.add(ListStep(list_id=dl.id, shift=sh, step=step, at=at, by=who, n=2))
    db.session.add(PlanSnapshot(week_start="2026-11-30", day=DAY, subcontractor_id=None, shift="AM",
                                issued_by="plan", issued_at=U(2, 9, 20), rows=[], figures=[]))
    db.session.add(PlanSnapshot(week_start="2026-11-30", day=DAY, subcontractor_id=None, shift="PM",
                                issued_by="plan", issued_at=U(3, 3, 35), rows=[], figures=[]))
    db.session.commit()

    with app.test_request_context():
        e = sr._flow_lanes(DAY, dl, subs, today=DAY, now_l=L(3, 19, 0))
    print("one company, two lanes")
    check("company named once", e["company"], "PTS")
    check("AM first, then PM", [x["shift"] for x in e["shifts"]], ["AM", "PM"])
    am, pm = by_key(e["shifts"][0]), by_key(e["shifts"][1])

    print("\nAM: its own rows, times and deadlines (the day before)")
    check("declared 2 trucks", am["declare"]["note"], "2 trucks declared")
    check("declared 14:38 by the company, 38 min late",
          (am["declare"].get("at"), am["declare"].get("by"), am["declare"].get("late_min")),
          ("2026-12-02 14:38", "co@pts", 38))
    check("window: by 14:00 the day before", am["declare"]["window"], "by 14:00 · 02/12/2026")
    check("submitted 15:00 by the supervisor, on time",
          (am["submit"].get("at"), am["submit"].get("by"), am["submit"].get("late_min")),
          ("2026-12-02 15:00", "anh@nt", 0))
    check("approved 15:50 by the manager inside 15:00-16:00",
          (am["approve"].get("at"), am["approve"].get("window"), am["approve"].get("late_min")),
          ("2026-12-02 15:50", "15:00–16:00 · 02/12/2026", 0))
    check("...a real approval, not a revise", am["approve"]["note"], "2 approved, 0 denied by tuan@nt")
    check("plan: the AM issue 16:20, not the PM one",
          (am["plan"].get("at"), "again_at" in am["plan"]), ("2026-12-02 16:20", False))
    check("run hours on the monitor step", am["watch"]["window"], "run 06:00–18:00 · 03/12/2026")
    check("complete", e["shifts"][0]["now"]["note"], "the whole chain has run")

    print("\nPM: the same day, its own timetable")
    check("2 trucks, one after midnight", pm["declare"]["note"], "2 trucks declared")
    check("declared 08:50, in time", (pm["declare"].get("at"), pm["declare"].get("late_min")),
          ("2026-12-03 08:50", 0))
    check("submitted 09:40, approved 10:20",
          (pm["submit"].get("at"), pm["approve"].get("at")), ("2026-12-03 09:40", "2026-12-03 10:20"))
    check("manager window 09:45-10:30", pm["approve"]["window"], "09:45–10:30 · 03/12/2026")
    check("plan: the PM issue 10:35", pm["plan"].get("at"), "2026-12-03 10:35")
    check("the after-midnight truck is plannable (no 'no coal load')",
          e["shifts"][1]["no_load"], False)

    print("\na company that sent only the AM file")
    dl2 = DailyList(list_date=DAY, subcontractor_id=bbc.id, state="confirmed")
    db.session.add(dl2)
    db.session.flush()
    db.session.add(DailyListRow(list_id=dl2.id, plate="20C00001", key="20C00001", note="BH",
                                ready=True, state="approved", arrive_date=DAY,
                                arrive_hhmm="08:00", shift="AM"))
    db.session.commit()
    with app.test_request_context():
        early = sr._flow_lanes(DAY, dl2, subs, today=DAY, now_l=L(3, 8, 0))
        late = sr._flow_lanes(DAY, dl2, subs, today=DAY, now_l=L(3, 9, 30))
        gone = sr._flow_lanes(DAY, dl2, subs, today=DAY, now_l=L(3, 18, 5))
    p_early = early["shifts"][1]
    check("08:00: PM still to come, waiting", (p_early["missed"] if "missed" in p_early else False,
          by_key(p_early)["declare"]["state"], by_key(p_early)["declare"].get("overdue")),
          (False, "waiting", False))
    check("...'no PM sheet declared yet'", by_key(p_early)["declare"]["note"], "no PM sheet declared yet")
    check("...the AM plan is not counted for the PM lane", by_key(p_early)["plan"]["state"], "idle")
    check("09:30: past the 09:00 company deadline", by_key(late["shifts"][1])["declare"].get("overdue"), True)
    check("18:05, the PM shift has begun: missed", gone["shifts"][1].get("missed"), True)
    check("...the card is marked missed", gone["missed"], True)
    check("...the AM lane is untouched", gone["shifts"][0].get("missed", False), False)
    check("...says which file", gone["shifts"][1]["now"]["note"].startswith("no PM sheet was declared"), True)

    print("\na PM file still with the supervisor when the PM plan went out")
    pm_rows = [r for r in DailyListRow.query.filter_by(list_id=dl.id).all() if r.shift == "PM"]
    for r in pm_rows:
        r.state = "pending"
    db.session.commit()
    with app.test_request_context():
        w = sr._flow_lanes(DAY, dl, subs, today=DAY, now_l=L(3, 11, 0))
    wp = by_key(w["shifts"][1])
    check("the issued PM plan is not theirs: planner not ticked",
          (wp["plan"]["state"], wp["watch"]["state"]), ("idle", "idle"))
    check("...the day sits with the supervisor", w["shifts"][1]["now"]["who"], "Supervisor")
    for r in pm_rows:
        r.state = "approved"
    db.session.commit()

    print("\na sheet sent before the stamps existed")
    ListStep.query.filter_by(list_id=dl.id).delete()
    db.session.commit()
    with app.test_request_context():
        old = sr._flow_lanes(DAY, dl, subs, today=DAY, now_l=L(3, 19, 0))
    o_am, o_pm = by_key(old["shifts"][0]), by_key(old["shifts"][1])
    check("the day's one stamp (09:40, on the day) goes to PM",
          (o_pm["submit"].get("at"), o_pm["approve"].get("at")), ("2026-12-03 09:40", "2026-12-03 10:20"))
    check("...AM keeps its tick, no time", (o_am["submit"]["state"], "at" in o_am["submit"]), ("done", False))
    dl.submitted_at, dl.confirmed_at = U(2, 8, 0), U(2, 8, 50)
    db.session.commit()
    with app.test_request_context():
        old = sr._flow_lanes(DAY, dl, subs, today=DAY, now_l=L(3, 19, 0))
    check("a stamp the day before goes to AM",
          by_key(old["shifts"][0])["submit"].get("at"), "2026-12-02 15:00")

    print("\nsubmit and approve write each shift's stamp")
    D2 = "2026-12-20"
    dl3 = DailyList(list_date=D2, subcontractor_id=pts.id, state="draft")
    db.session.add(dl3)
    db.session.flush()
    for p, sh, hm in (("99H00001", "AM", "07:00"), ("99H00002", "AM", "08:00"), ("99H00001", "PM", "19:00")):
        db.session.add(DailyListRow(list_id=dl3.id, plate=p, key=p, note="BH", ready=True,
                                    state="pending", arrive_date=D2, arrive_hhmm=hm, shift=sh))
    boss = User.query.filter_by(username="boss").first()
    db.session.commit()
    c = app.test_client()
    with c.session_transaction() as s:
        s["_user_id"], s["_fresh"] = str(boss.id), True
    r1 = c.post("/api/shift/list/submit", json={"date": D2, "subcontractor_id": pts.id})
    r2 = c.post("/api/shift/list/confirm", json={"date": D2, "subcontractor_id": pts.id})
    check("submit and confirm went through", (r1.status_code, r2.status_code), (200, 200))
    got = sorted((x.shift, x.step, x.n) for x in ListStep.query.filter_by(list_id=dl3.id).all())
    check("one stamp per shift per step, with its rows",
          got, [("AM", "approve", 2), ("AM", "submit", 2), ("PM", "approve", 1), ("PM", "submit", 1)])
    line = ActivityEvent.query.filter(ActivityEvent.detail.like("Submitted%20/12/2026%")).first()
    check("the activity line names company and shifts",
          line.detail if line else None, "Submitted 3 truck(s) for 20/12/2026 to the manager · PTS AM+PM")

    print("\na day before AM / PM keeps one chain")
    with app.test_request_context():
        one = sr._flow_entry("2026-11-20", None, subs, sub_id=pts.id, today=DAY)
    check("no lanes, no shift", ("shifts" in one, one.get("shift")), (False, ""))

print("\n%s" % ("ALL PASS" if not FAIL else "%d FAILED" % FAIL))
sys.exit(1 if FAIL else 0)
