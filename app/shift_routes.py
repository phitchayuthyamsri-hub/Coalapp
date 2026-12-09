"""Shift Board — answers each shift's agenda from geofence visits.

A check is not a new kind of detection: recompute_sequences already timestamps
every corridor event, so a check is a lookup on one sequence field. Shifts and
their checks are rows in the database, so NT can retime or drop a shift without
a code change.
"""
import json as _json
import os
import re
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, request, Response, abort
from flask_login import login_required, current_user

from . import engine
from .models import (db, Anchor, GpsPing, Truck, Shift, ShiftCheck, User,
                     MonitorRemark, ActivityEvent,
                     DailyList, DailyListRow, Subcontractor, FleetCommitment,
                     PlanSetting, RouteLeg, PlanSnapshot, Notice,
                     MineArrival, GpsSnapshot, KVStore, ListStep)
from . import readiness_import
from . import geofence
from . import actuals
from .models import Route as _Route
from collections import namedtuple

# The four columns of a ping the Monitor's on-the-road estimate reads.
_Ping = namedtuple("_Ping", "plate dt lat lng")
from . import planner

bp = Blueprint("shift", __name__, url_prefix="/api/shift")

# The page itself sits outside the /api prefix, same as /gps-capture.
page_bp = Blueprint("shift_page", __name__)


def _no_store(resp):
    """Every response here depends on WHO is asking. A cached copy served after
    someone logs in as a different user shows them the previous user's role and
    permissions, so none of it may be stored."""
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


bp.after_request(_no_store)
page_bp.after_request(_no_store)


@page_bp.route("/shift-board")
@login_required
def shift_board_page():
    from flask import render_template
    if "readiness" not in _views():
        abort(403)
    return render_template("shift_board.html")


@page_bp.route("/subcontractor")
@login_required
def subcontractor_page():
    """Where a company declares its own day - by typing it or by sending the
    template. Open to the whole chain, because a supervisor chasing a company
    that has not sent anything needs to see what is there."""
    from flask import render_template
    if "subcontractor" not in _views():
        abort(403)
    return render_template("subcontractor.html")


@bp.get("/views")
@login_required
def views():
    """Which operations views this login may open, in order.

    Served rather than decided in the page, so the tab bar and the pages agree:
    a tab nobody can open should not be drawn, and a page nobody may see should
    not answer just because the URL was typed.
    """
    vs = _views()
    # Sent so a page can render itself read-only rather than offer a button that
    # will be refused anyway. The server refuses it either way; this is so
    # nobody is invited to press it.
    return jsonify(views=vs, role=_role(), tier=_tier(),
                   can=dict((v, _may(v)) for v in vs),
                   owner=dict((v, VIEW_OWNER.get(v)) for v in vs))


@page_bp.route("/map")
@login_required
def map_page():
    """The corridor map: every truck's last position inside the one window."""
    from flask import render_template, current_app
    if "map" not in _views():
        abort(403)
    return render_template("corridor_map.html",
                           maps_key=current_app.config.get("GOOGLE_MAPS_KEY", ""))


@page_bp.route("/flow")
@login_required
def flow_page():
    """Where each day stands in the chain, and whose desk it is on."""
    from flask import render_template
    if "flow" not in _views():
        abort(403)
    return render_template("flow.html")


@page_bp.route("/approvals")
@login_required
def approvals_page():
    """The manager's decision, on its own, with the evidence."""
    from flask import render_template
    if "approvals" not in _views():
        abort(403)
    return render_template("approvals.html")


@page_bp.route("/planner")
@login_required
def planner_page():
    from flask import render_template
    if "planner" not in _views():
        abort(403)
    return render_template("dispatch_planner.html")


@page_bp.route("/ops")
@login_required
def ops_page():
    """Readiness, the plan and the monitor on one page.

    They are one job seen from three sides, and sending people to three URLs to
    do it made the day harder than it is. Each view is kept exactly as it is and
    embedded here, so nothing about how they work changes - only where they sit.
    """
    from flask import render_template
    return render_template("ops.html")


@page_bp.route("/monitor")
@login_required
def monitor_page():
    from flask import render_template
    if "monitor" not in _views():
        abort(403)
    return render_template("monitor.html")


@page_bp.route("/route")
@login_required
def route_page():
    """Kept as a doorway, not a page (20/09/2026).

    Routes are edited on the tool page now, beside Locations, and a route has
    two legs there. This template only ever knew about one flat sequence, so
    leaving it reachable would mean a second editor showing half the truth.
    Old links and bookmarks land on the real one instead.
    """
    from flask import redirect
    return redirect("/tool#route")


@page_bp.route("/readiness")
@login_required
def readiness_page():
    """The readiness page's own name. /shift-board still answers, because it is
    bookmarked and linked to, but the monitoring name belongs to /monitor."""
    from flask import render_template
    return render_template("shift_board.html")


# check code -> (anchor role, which edge of the visit, human phrase)
# Evidence comes from visits directly, not from cycles: a cycle used to require a
# mine visit to exist at all, which meant a truck that never arrived produced no
# row and no alarm. The plan opens the cycle now; GPS only confirms it.
CHECK_SPEC = {
    "arrive_mine":   ("xppl",    "enter", "arrived at XPPL Mine"),
    "load_done":     ("loading", "exit",  "finished loading"),
    "depart_border": ("border",  "exit",  "departed Lalay border"),
    "arrive_port":   ("port",    "enter", "arrived at Chan May Port"),
    "unload_done":   ("port",    "exit",  "finished unloading at port"),
    "depart_ql49":   ("ql49",    "exit",  "departed QL49"),
}

# The stamped event each shift check reads (22/09/2026). The checks used to
# find their own evidence - the first visit at the place in the window - while
# the table beside them walked the loop mine-first, so the counters and the
# table could disagree about the same truck. Both read the same stamps now.
CHECK_EVENTS = {
    "arrive_mine":   ("fh", "xppl",    "enter"),
    "load_done":     ("fh", "loading", "exit"),
    "depart_border": ("fh", "border",  "exit"),
    "arrive_port":   ("fh", "port",    "enter"),
    "unload_done":   ("bh", "port",    "exit"),
    "depart_ql49":   ("fh", "ql49",    "exit"),
}

CYCLE_SPAN = timedelta(days=3)   # a loop runs 48h, 72h if the QL49 window is used

GPS_MAX_AGE = timedelta(hours=24)   # a ping older than this is not a position

LOCAL_OFFSET = timedelta(hours=7)   # times are shown UTC+7, as elsewhere

# A truck is declared the day BEFORE it arrives (user 22/09/2026, "from
# tomorrow onward"). A row timed for the day it is filed on - or earlier -
# is refused: it cannot be planned, approved and issued in time, and the
# sheet filed at midday for trucks due that morning was the pattern. Dated
# so the lists already filed before the rule are not broken by it.
SAME_DAY_RULE_FROM = "2026-09-23"


def _same_day_rows(rows, today=None):
    """Plates on `rows` (dicts with plate + arrive_date) timed for today or
    earlier, or [] while the rule is not in force yet."""
    today = today or (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    if today < SAME_DAY_RULE_FROM:
        return []
    out = []
    for r in rows:
        d = (r.get("arrive_date") or "").strip()
        if d and d <= today:
            out.append((r.get("plate") or "").strip())
    return sorted(set(p for p in out if p))


# ── more than one trip for a truck on one sheet (21/11/2026) ────────────────
# A truck on Mine : A Ngo is back at the mine within the day. With one row per
# truck per sheet its next run could only go on the next day's sheet, so it sat
# waiting for that plan. A sheet may now name a truck again at a later time.
# Trips are numbered by their time at the mine, earliest first.

def _trip_no(r):
    """A row's trip number - 1 when it has none (every row before 21/11/2026)."""
    v = r.get("trip") if isinstance(r, dict) else getattr(r, "trip", None)
    try:
        return max(1, int(v or 1))
    except (TypeError, ValueError):
        return 1


def _run_day(row, list_date):
    """The day whose plan a declared row belongs to.

    From the AM / PM sheets on (SHIFT_MODE_FROM) every timed row on a sheet is
    that sheet's day: the day runs 06:00 to 06:00, and 00:00-06:00 is the
    previous day's PM (user 21/11/2026).

    A first trip is planned on the day it reaches the mine, as always. An extra
    trip belongs to the plan of the sheet it is declared on, even when it
    reaches the mine after midnight: the 21/11 sheet's second run at 22/11
    03:00 is in the 21/11 plan (user 21/11/2026)."""
    if _shift_mode(list_date):
        return list_date if (row.arrive_date and row.arrive_hhmm) else ""
    if _trip_no(row) >= 2 and list_date:
        return list_date
    return row.arrive_date or ""


def _row_hhmm(r):
    """The time on an incoming row, whichever name the page or file used."""
    for k in ("arrive_time", "arrive_hhmm", "arrive"):
        if k in r:
            return (r.get(k) or "").strip()[:5]
    return ""


def _number_trips(rows, day):
    """Number each truck's trips on one sheet, in place, and list what is wrong.

    A truck named once is trip 1 whatever it says. A truck named more than once
    must be running on every row and timed on every row, at different times;
    its trips are numbered by time at the mine. A trip after the first has to
    reach the mine on the sheet's day or the morning after - it is part of that
    day's plan."""
    by = {}
    for r in rows:
        by.setdefault(engine.norm_plate((r.get("plate") or "").strip()), []).append(r)
    try:
        nxt = (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        nxt = ""
    bad = []
    for key, rs in by.items():
        if len(rs) == 1:
            rs[0]["trip"] = 1
            continue
        plate = (rs[0].get("plate") or "").strip()
        status = [(r.get("activity") if "activity" in r else r.get("note")) or "" for r in rs]
        if any(st.strip() and not readiness_import.is_running(st) for st in status):
            bad.append("%s is on the sheet %d times, but not every row is running. "
                       "Only a running truck (FH / BH) can have a second trip."
                       % (plate, len(rs)))
            continue
        whens = [((r.get("arrive_date") or "").strip(), _row_hhmm(r)) for r in rs]
        if any(not d or not t for d, t in whens):
            bad.append("%s is on the sheet %d times: give every trip a date and a "
                       "time at the mine." % (plate, len(rs)))
            continue
        if len(set(whens)) < len(whens):
            bad.append("%s has two trips at the same time." % plate)
            continue
        order = sorted(range(len(rs)), key=lambda i: whens[i])
        for n, i in enumerate(order):
            rs[i]["trip"] = n + 1
            if n and whens[i][0] not in (day, nxt):
                bad.append("%s trip %d reaches the mine on %s. A second trip has to "
                           "reach the mine on %s or the morning after - it belongs "
                           "to this day's plan." % (plate, n + 1, _dmy(whens[i][0]),
                                                    _dmy(day)))
    return bad


# ── AM / PM files (21/11/2026) ───────────────────────────────────────────────
# The team splits the day into two files: AM for arrivals 06:00-18:00, PM for
# 18:00 to 06:00 the next morning. A truck has at most one trip per shift, so
# its second trip is always 18:00 or later. A file only touches its own shift:
# the PM file adds to the day, never replaces the AM one, and a truck sent
# again in the same shift at another time has its time moved. Each shift runs
# its own timetable; a file after the company deadline is taken, marked late.
# Sheets for days before SHIFT_MODE_FROM keep the old one-file rules.
SHIFT_MODE_FROM = "2026-11-24"
SHIFT_HOURS = {"AM": (6, 18), "PM": (18, 30)}
SHIFT_STEPS = {
    "AM": [("company", "Company sends", -1, "14:00"),
           ("supervisor", "Supervisor checks", -1, "15:00"),
           ("manager", "Manager approves", -1, "16:00"),
           ("la", "L.A checks and sends to the mine", -1, "16:30")],
    "PM": [("company", "Company sends", 0, "09:00"),
           ("supervisor", "Supervisor checks", 0, "09:45"),
           ("manager", "Manager approves", 0, "10:30"),
           ("la", "L.A checks and sends to the mine", 0, "10:40")],
}
SHIFT_CUTOFF = {"AM": (-1, "16:30"), "PM": (0, "10:45")}


def _shift_mode(day):
    return bool(day) and day >= SHIFT_MODE_FROM


def _shift_window(day, shift):
    d0 = datetime.strptime(day, "%Y-%m-%d")
    a, b = SHIFT_HOURS[shift]
    return d0 + timedelta(hours=a), d0 + timedelta(hours=b)


def _at(adate, hhmm):
    try:
        return datetime.strptime("%s %s" % (adate, hhmm), "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return None


def _shift_of(day, adate, hhmm):
    """AM, PM, or None when the time is outside the day's 06:00-06:00."""
    t = _at(adate, hhmm)
    if t is None:
        return None
    for s in ("AM", "PM"):
        lo, hi = _shift_window(day, s)
        if lo <= t < hi:
            return s
    return None


def _due(day, off, hm):
    return (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=off)
            + timedelta(hours=int(hm[:2]), minutes=int(hm[3:5])))


def _step_due(day, shift, key):
    for k, _label, off, hm in SHIFT_STEPS[shift]:
        if k == key:
            return _due(day, off, hm)
    return None


def _row_shift(r, day):
    """A row's shift: the file it came in, else read from its time."""
    s = getattr(r, "shift", "") or ""
    return s or _shift_of(day, r.arrive_date, r.arrive_hhmm) or ""


def _is_late(r, day):
    """Declared by the company after its shift's deadline."""
    sh = getattr(r, "shift", "") or ""
    at = getattr(r, "declared_at", None)
    if sh not in SHIFT_STEPS or at is None or not _shift_mode(day):
        return False
    return (at + LOCAL_OFFSET) > _step_due(day, sh, "company")


def _shift_day_refusal(day, shift, today=None):
    """Which sheet a company may send a shift for: the AM file the day before,
    the PM file on the day itself (or the day before, early). Admins fix things."""
    if _role() == "admin":
        return None
    today = today or (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    tomorrow = (datetime.strptime(today, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    ok = (day == tomorrow) if shift == "AM" else (day in (today, tomorrow))
    if ok:
        return None
    want = ("tomorrow, %s" % _dmy(tomorrow)) if shift == "AM" else \
        ("today, %s (or tomorrow)" % _dmy(today))
    return jsonify(error="The %s file is sent for %s. You picked %s." % (shift, want, _dmy(day)),
                   code="not_tomorrow", tomorrow=tomorrow), 400


def _check_shift_rows(rows, day):
    """A whole sheet saved on the board, on an AM / PM day: every time inside
    the day's 06:00-06:00, at most one trip per truck per shift, every row of
    a truck on the sheet more than once timed. Sets trip and shift in place."""
    by, bad = {}, []
    for r in rows:
        by.setdefault(engine.norm_plate((r.get("plate") or "").strip()), []).append(r)
    lo, _x = _shift_window(day, "AM")
    _y, hi = _shift_window(day, "PM")
    for key, rs in by.items():
        plate = (rs[0].get("plate") or "").strip()
        timed = []
        for r in rs:
            d, t = (r.get("arrive_date") or "").strip(), _row_hhmm(r)
            if d and t:
                sh = _shift_of(day, d, t)
                if not sh:
                    bad.append("%s at %s %s is outside the day of %s (%s to %s)."
                               % (plate, _dmy(d), t, _dmy(day), lo.strftime("%d/%m %H:%M"),
                                  hi.strftime("%d/%m %H:%M")))
                    continue
                r["shift"] = sh
                timed.append(r)
            elif len(rs) > 1:
                bad.append("%s is on the sheet %d times: give every trip a date and a "
                           "time at the mine." % (plate, len(rs)))
            else:
                r["trip"] = 1
        shifts = [r["shift"] for r in timed]
        dup = [x for x in ("AM", "PM") if shifts.count(x) > 1]
        if dup:
            bad.append("%s has two trips in the %s shift - one trip per truck per shift; "
                       "a second trip is 18:00 or later." % (plate, dup[0]))
        for n, r in enumerate(sorted(timed, key=lambda x: ((x.get("arrive_date") or ""), _row_hhmm(x)))):
            r["trip"] = n + 1
    return bad


def _same_answer(x, r):
    """Does the incoming row say what the stored row says about the run?"""
    st = ((r.get("activity") if "activity" in r else r.get("note")) or "").strip()
    return ((x.note or "").strip() == st
            and (x.arrive_date or "") == (r.get("arrive_date") or "").strip()
            and (x.arrive_hhmm or "") == _row_hhmm(r)
            and ("route_id" not in r or (r.get("route_id") or None) == x.route_id))


def _merge_shift(dl, day, shift, incoming, company):
    """Merge one AM or PM file into the day's sheet. -> list of problems
    (nothing is written when there are any).

    Only the trucks the file names are touched, and only in its own shift:
    - a time in the shift: the truck's trip in this shift, added or moved;
    - no time: the truck is not coming in this shift - its trip in this shift
      is withdrawn, and the status is kept when it has no other trip;
    - a trip already sent to the manager or decided is not changed from a file
      - that goes through Request to amend.
    """
    now_l = datetime.utcnow() + LOCAL_OFFSET
    lo, hi = _shift_window(day, shift)
    bad, seen = [], {}
    for r in incoming:
        key = engine.norm_plate((r.get("plate") or "").strip())
        plate = (r.get("plate") or "").strip()
        if key in seen:
            bad.append("%s is in the %s file twice - one trip per truck per shift." % (plate, shift))
            continue
        seen[key] = r
        d, t = (r.get("arrive_date") or "").strip(), _row_hhmm(r)
        if d and t:
            sh = _shift_of(day, d, t)
            if sh != shift:
                bad.append("%s at %s %s is not in the %s shift (%s to %s)%s."
                           % (plate, _dmy(d), t, shift, lo.strftime("%d/%m %H:%M"),
                              hi.strftime("%d/%m %H:%M"),
                              (" - it belongs in the %s file" % sh) if sh else
                              " - it is outside this day"))
        elif d or t:
            bad.append("%s has a date or a time at the mine, but not both." % plate)
    existing = DailyListRow.query.filter_by(list_id=dl.id).all()
    by = {}
    for x in existing:
        by.setdefault(x.key or engine.norm_plate(x.plate), []).append(x)
    plan = []
    for key, r in seen.items():
        plate = (r.get("plate") or "").strip()
        ex = by.get(key, [])
        mine = [x for x in ex if x.arrive_date and x.arrive_hhmm and _row_shift(x, day) == shift]
        status = [x for x in ex if not (x.arrive_date and x.arrive_hhmm)]
        other = [x for x in ex if x.arrive_date and x.arrive_hhmm and _row_shift(x, day) != shift]
        timed = bool((r.get("arrive_date") or "").strip() and _row_hhmm(r))
        prev = mine[0] if mine else (status[0] if status and not other else None)
        if prev is not None and _same_answer(prev, r):
            plan.append(("touch", key, r, prev, []))
            continue
        locked = [x for x in mine if (x.state or "pending") != "pending" and not _fleet_denied_row(x)]
        if locked:
            bad.append("%s %s is already %s - a change now goes through Request to amend."
                       % (plate, shift, {"applied": "with the manager"}.get(
                           locked[0].state, locked[0].state)))
            continue
        if timed and company and _at(r["arrive_date"].strip(), _row_hhmm(r)) < now_l:
            bad.append("%s: %s %s has already passed." % (plate, _dmy(r["arrive_date"]), _row_hhmm(r)))
            continue
        if timed:
            plan.append(("put", key, r, prev, mine + status))
        elif other:
            plan.append(("drop", key, r, prev, mine))      # runs in the other shift
        else:
            plan.append(("put", key, r, prev, mine + status))
    if bad:
        return bad
    stamp = datetime.utcnow()
    touched = set()
    for kind, key, r, prev, gone in plan:
        if kind == "touch":
            # Same run: only the details are refreshed. The state and the time
            # it was declared stay, so sending the file again changes nothing.
            for fld, attr in (("location", "location"), ("status", "sheet_status"),
                              ("sheet_status", "sheet_status"), ("remark", "remark"),
                              ("back_in_service", "back_in_service")):
                if fld in r:
                    setattr(prev, attr, (r.get(fld) or "")[:300 if attr == "remark" else 60])
            if not prev.shift and prev.arrive_hhmm:
                prev.shift = shift
            continue
        for x in gone:
            db.session.delete(x)
        touched.add(key)
        if kind == "drop":
            continue
        row, _runs = _declared_row(r, dl.id, "pending", prev)
        row.shift = shift
        row.declared_at = stamp
        if "ready" in r:
            row.ready = bool(r.get("ready"))
        db.session.add(row)
    db.session.flush()
    for key in touched:
        rows = [x for x in DailyListRow.query.filter_by(list_id=dl.id).all()
                if (x.key or engine.norm_plate(x.plate)) == key]
        timed = sorted([x for x in rows if x.arrive_date and x.arrive_hhmm],
                       key=lambda x: (x.arrive_date, x.arrive_hhmm))
        for n, x in enumerate(timed):
            x.trip = n + 1
        for x in rows:
            if not (x.arrive_date and x.arrive_hhmm):
                x.trip = 1
    return []


def _shift_board(dl, day, now_l=None):
    """Each shift's timetable with where it stands, for the pages."""
    if not _shift_mode(day):
        return []
    now_l = now_l or (datetime.utcnow() + LOCAL_OFFSET)
    rows = DailyListRow.query.filter_by(list_id=dl.id).all() if dl else []
    out = []
    for sh in ("AM", "PM"):
        mine = [x for x in rows if _row_shift(x, day) == sh]
        lo, hi = _shift_window(day, sh)
        timed = [x for x in mine if x.arrive_hhmm]
        st = lambda s: sum(1 for x in timed if (x.state or "pending") == s)
        outstanding = {
            "company": not mine,
            "supervisor": any((x.state or "pending") == "pending" and x.ready for x in timed),
            "manager": st("applied") > 0,
            "la": False,
        }
        steps = []
        for k, label, off, hm in SHIFT_STEPS[sh]:
            due = _due(day, off, hm)
            steps.append({"key": k, "label": label, "due": due.strftime("%d/%m %H:%M"),
                          "past": now_l > due,
                          "overdue": bool(now_l > due and outstanding.get(k))})
        late = [x.plate for x in mine if _is_late(x, day)]
        cut = _due(day, *SHIFT_CUTOFF[sh])
        out.append({"shift": sh, "from": lo.strftime("%d/%m %H:%M"), "to": hi.strftime("%d/%m %H:%M"),
                    "trucks": len(timed), "pending": st("pending"), "applied": st("applied"),
                    "approved": st("approved"), "denied": st("denied"),
                    "late": sorted(set(late)), "cutoff": cut.strftime("%d/%m %H:%M"),
                    "past_cutoff": now_l > cut, "steps": steps})
    return out


# ── only the company's own fleet can be declared (26/11/2026) ───────────────
# Bac Nam declared 55 trucks a day against a fleet of 50: three deactivated
# after 18/11 and two removed on 19/11 kept going through the sheet, the
# supervisor, the manager and into the issued plan, where the Daily page then
# could not score them. From FLEET_RULE_FROM every declared row of a truck
# that is not active in that company's fleet on the sheet's day is marked
# Denied - kept on the sheet, never planned - and the person saving is told,
# in English and Vietnamese. A truck put back into the fleet is reopened on
# the next save.
FLEET_RULE_FROM = "2026-11-27"
FLEET_DENY = "Not in the fleet / Không có trong danh sách xe"


def _fleet_denied_row(r):
    return (r.state or "") == "denied" and (r.reason or "").startswith(FLEET_DENY[:17])


def _fleet_active_keys(sub_id, day):
    """The company's trucks active on `day`: its own (or no company), not
    deactivated, inside their fleet dates."""
    out = set()
    for t in Truck.query.all():
        if t.subcontractor_id and t.subcontractor_id != sub_id:
            continue
        if (t.status or "") == "deactivated":
            continue
        if (t.eff_from and t.eff_from > day) or (t.eff_to and t.eff_to < day):
            continue
        out.add(engine.norm_plate(t.plate))
    return out


def _apply_fleet_rule(dl):
    """Deny the declared rows of trucks not in the company's fleet, reopen the
    ones whose truck is back. -> the plates denied (sorted)."""
    day = dl.list_date or ""
    if not dl.subcontractor_id or day < FLEET_RULE_FROM:
        return []
    ok = _fleet_active_keys(dl.subcontractor_id, day)
    denied = set()
    for r in DailyListRow.query.filter_by(list_id=dl.id).all():
        k = r.key or engine.norm_plate(r.plate)
        if k in ok:
            if _fleet_denied_row(r):
                r.state, r.reason = "pending", ""
                r.ready = bool(readiness_import.is_running(r.note))
            continue
        if not _fleet_denied_row(r):
            r.state, r.ready, r.reason = "denied", False, FLEET_DENY
        denied.add(r.plate)
    return sorted(denied)


def _refused(detail):
    """A declaration the system turned away, written down with the reason the
    company was given (24/11/2026) - a refused upload used to leave no trace,
    so "we cannot upload" could only be answered by guessing."""
    try:
        _act("refused", detail)
        db.session.commit()
    except Exception:
        db.session.rollback()


def _trips_refusal(bad):
    return jsonify(error="Trips could not be saved: " + " ".join(bad[:6])
                   + (" …" if len(bad) > 6 else ""), code="trips", problems=bad), 400


def _not_tomorrow(day, today=None):
    """The sheet a company declares is TOMORROW's, and only tomorrow's (user
    24/09/2026): a sheet for today is too late to plan, and one for the day
    after is guesswork. Returns the refusal, or None when `day` is tomorrow.
    Admins are not held to it - they fix things."""
    if _role() == "admin":
        return None
    today = today or (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    tomorrow = (datetime.strptime(today, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    if day == tomorrow:
        return None
    return jsonify(
        error="The truck list is declared for tomorrow only - %s. You picked %s. "
              "Chỉ khai báo được cho ngày mai (%s)."
              % (_dmy(tomorrow), _dmy(day), _dmy(tomorrow)),
        code="not_tomorrow", tomorrow=tomorrow), 400


def _same_day_refusal(plates, today=None):
    today = today or (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    return jsonify(
        error="%d truck(s) are timed to reach the mine today, %s, or earlier: %s. "
              "A truck is declared the day before it arrives, so give them "
              "tomorrow's date or later - or mark them not running."
              % (len(plates), _dmy(today), ", ".join(plates[:12])
                 + ("…" if len(plates) > 12 else "")),
        code="same_day", plates=plates), 400


def _role():
    return (getattr(current_user, "role", "") or "monitor").lower()


# The chain of command, in order. A position sees its own step and every step
# below it, because a manager cannot approve what a supervisor sent without
# seeing what the subcontractor declared. Monitor is deliberately NOT on this
# ladder: it watches the day rather than approving it, so it gets its own page
# and nothing else. The mine is the same.
TIERS = ["subcontractor", "supervisor", "manager", "planner"]
OFF_LADDER = {"monitor": ["monitor"], "mine": ["monitor"], "spectator": ["monitor"]}

VIEW_ORDER = ["subcontractor", "readiness", "approvals", "planner", "monitor",
              "map", "flow"]
VIEW_TIER = {"subcontractor": 0, "readiness": 1, "approvals": 2, "planner": 3}

# Seeing a step below yours is how the chain is checked; changing it is not.
# A manager reads what the company declared and what the supervisor sent, and
# acts on neither - the value of a chain is that each link is answered for by
# the person whose name is on it.
VIEW_OWNER = {"subcontractor": "subcontractor", "readiness": "supervisor",
              "approvals": "manager", "planner": "planner"}


def _may(view, role=None):
    """May this role ACT on that view, as opposed to look at it."""
    r = (role or _role()).lower()
    if r == "admin":
        return True
    return VIEW_OWNER.get(view) == r


def _tier(role=None):
    """How far up the chain this role sits. -1 for anyone not on it."""
    r = (role or _role()).lower()
    if r == "admin":
        return len(TIERS) - 1
    return TIERS.index(r) if r in TIERS else -1


def _views(role=None):
    """Which operations views a role may open, in the order they are shown.

    An admin can hand a login its own list (User.allowed_views); when set it
    REPLACES the role's ladder for that person. An admin login always sees
    everything - the page that grants access must stay reachable."""
    r = (role or _role()).lower()
    if r == "admin":
        return list(VIEW_ORDER)
    if role is None:
        raw = getattr(current_user, "allowed_views", None)
        if raw:
            try:
                want = set(_json.loads(raw))
                return [v for v in VIEW_ORDER if v in want]
            except ValueError:
                pass
    if r in OFF_LADDER:
        # Everyone in or around the chain may see WHERE the day stands - the
        # flow page acts on nothing, it only says whose desk the day is on.
        # The map travels with the monitor view: same audience, same evidence.
        out = list(OFF_LADDER[r])
        if "monitor" in out:
            out.append("map")
        return out + ["flow"]
    t = _tier(r)
    if t < 0:
        return []
    out = [v for v in VIEW_ORDER if v in VIEW_TIER and VIEW_TIER[v] <= t]
    # The planner also watches: whoever issues a day has to see how it went.
    if r == "planner":
        out += ["monitor", "map"]
    # A company watches its own trucks run (user 16/11/2026): the Monitor and the
    # map, read-only, every row and every position narrowed to its own fleet.
    if r == "subcontractor":
        out += ["monitor", "map"]
    out.append("flow")
    return out


def _can(action, state):
    """Who may do what, given the list's current state.

    A confirmed list is locked: only a manager or an admin may reopen or edit it.
    A supervisor may build and submit, but may not approve their own submission.
    """
    r = _role()
    # An admin stands in for any role, but the state machine still applies:
    # confirming a list that was never submitted would leave no record of who
    # sent it, which is the whole point of the chain.
    adm = (r == "admin")
    if action == "edit":
        # Two positions write these rows, each from its own page: the company
        # declares them, and the supervisor works them into the day's list.
        # Nobody above that edits them - they read them and decide.
        if r == "subcontractor":
            return state in ("none", "draft", "rejected")   # until it is sent
        return adm or r == "supervisor"
    if action == "submit":
        # Always available: more trucks can be sent after an earlier batch.
        return (adm or r == "supervisor") and state != "none"
    if action in ("confirm", "reject"):
        # The manager's, and only the manager's. The planner sits above them and
        # reads the decision, but taking it would leave an approval carrying a
        # name that never made it.
        return (adm or r == "manager") and state == "submitted"
    if action == "edit_time":
        # The company states when its truck will be there and the supervisor
        # corrects it. The manager reviews and confirms; letting the reviewer
        # edit the number means nobody owns it.
        return (adm or r in ("supervisor", "subcontractor")) \
            and state in ("draft", "rejected", "none")
    if action == "reopen":
        # Withdrawn by design: a list is confirmed or it is not. Changes after
        # confirmation go through the per-row pending/reject flow instead.
        return False
    return False


def _req_sub_id(d=None):
    """Which company's list is being asked for.

    A subcontractor login is pinned to its own company whatever the request
    says - the caller never chooses. Everyone else picks, and None means the
    legacy pre-per-company list.
    """
    if _role() == "subcontractor":
        return getattr(current_user, "subcontractor_id", None)
    if d is not None and "subcontractor_id" in d:
        v = d.get("subcontractor_id")
        return int(v) if str(v or "").strip().isdigit() else None
    v = request.args.get("subcontractor_id")
    return int(v) if str(v or "").strip().isdigit() else None


def _asked_all(d=None):
    """True when the caller asked for every company at once.

    Never for a subcontractor login: that account is pinned to its own company
    and must not be handed the whole corridor's day. Kept separate from
    _req_sub_id because a missing id already means the legacy pre-per-company
    list - if "all" fell through to that, a write would edit the wrong list
    instead of being refused.
    """
    if _role() == "subcontractor":
        return False
    if d is not None and "subcontractor_id" in d:
        v = d.get("subcontractor_id")
    else:
        v = request.args.get("subcontractor_id")
    return str(v or "").strip().lower() == "all"


def _one_company_only():
    return jsonify(error="Pick one company. A list is uploaded, submitted and "
                         "confirmed for a single company, so there is no list "
                         "for “all” to act on."), 400


def _list_for_run_day(day, sub_id):
    """The single list due on `day` - the plural version, first match.

    Kept because most callers want one company's sheet; the monitor wants
    every company's, and both must agree on what "due that day" means."""
    got = _lists_for_run_day(day, sub_id)
    return got[0] if got else None


def _plannable_rows():
    """The rows the PLANNER works from: every truck a company has declared,
    whether or not the chain has approved it yet (07/10/2026).

    The planner used to see only approved rows, so a sheet in by noon sat
    invisible to planning until the supervisor and the manager had both
    acted - on 05/10 and 06/10 that was hours. The chain still runs exactly as
    before, and the Process page still reads it as before; it no longer holds
    the planner up. A truck the manager DENIED is the one answer that still
    keeps it out of the plan."""
    return DailyListRow.query.filter(db.or_(DailyListRow.state.is_(None),
                                            DailyListRow.state != "denied"))


def _lists_for_run_day(day, sub_id):
    """EVERY list whose approved trucks are due at the mine on `day`.

    The single-list version answers "whose sheet is this", which is the right
    question for one company. The monitor asks a different one - what is coming
    to the mine today - and the corridor does not belong to one haulier. With
    two companies running, taking the first list found would report one of them
    and quietly lose the other.
    """
    q = (db.session.query(DailyList)
         .join(DailyListRow, DailyListRow.list_id == DailyList.id)
         .filter(DailyListRow.state == "approved",
                 DailyListRow.arrive_date == day))
    if sub_id is not None:
        q = q.filter(DailyList.subcontractor_id == sub_id)
    out, seen = [], set()
    for dl in q.order_by(DailyList.list_date.desc()).all():
        if dl.id not in seen:
            seen.add(dl.id)
            out.append(dl)
    if out:
        return out
    one = _find_list(day, sub_id)
    return [one] if one else []


def _find_list(day, sub_id):
    return DailyList.query.filter_by(list_date=day, subcontractor_id=sub_id).first()


def _all_payload(day):
    """Every company's list for one day, merged into one read-only view.

    The day is worked one company at a time, but it is READ whole: who is going
    tomorrow is a question about the corridor, not about Bao Binh. So this
    merges the rows and reports each company's own state alongside them.

    `can` is false throughout on purpose. Upload, Submit and Confirm each act on
    one company's list, and a button here would have to invent which list it
    meant - so the view carries none of them and says so instead.
    """
    subs = {s.id: (s.short or s.name) for s in Subcontractor.query.all()}
    lists = DailyList.query.filter_by(list_date=day).all()
    rows, parties, applied = [], [], 0
    for dl in sorted(lists, key=lambda d: subs.get(d.subcontractor_id, "")):
        p = _list_payload(dl, day)
        rows.extend(p["rows"])
        applied += p["applied_count"]
        # Trucks ON the sheet: the absent ones ride along as rows so they can be
        # seen, but counting them here would say a company sent more than it did.
        parties.append({"id": dl.subcontractor_id,
                        "short": subs.get(dl.subcontractor_id, "(no company)"),
                        "state": dl.state,
                        "trucks": sum(1 for r in p["rows"] if not r.get("absent"))})
    # Merged rows sort the way a single list does: by when the truck is due at
    # the mine, with the untimed ones - the trucks not going - at the bottom.
    rows.sort(key=lambda r: (0 if r["arrive_date"] else 1, r["arrive_date"],
                             0 if r["arrive"] else 1, r["arrive"], r["plate"]))
    states = {p["state"] for p in parties}
    state = "none" if not states else (states.pop() if len(states) == 1 else "mixed")
    return {
        "date": day, "all": True, "state": state, "rows": rows,
        "parties": parties, "applied_count": applied,
        "submitted_by": None, "submitted_at": None,
        "confirmed_by": None, "confirmed_at": None, "reject_reason": "",
        "role": _role(),
        "can": {a: False for a in ("edit", "submit", "confirm", "reject",
                                   "edit_time", "reopen")},
    }


def _restate(dl):
    """The list's state follows its rows, because trucks move in batches.

    A supervisor can send five trucks now and eight more an hour later, so
    "submitted" is not a property of the whole list - it means "some rows are
    sitting with the manager". Derived, never set by hand.
    """
    # A row the fleet rule denied is not a decision anyone took: it does not
    # make a new sheet read "confirmed" (26/11/2026).
    rows = [r for r in DailyListRow.query.filter_by(list_id=dl.id).all() if not _fleet_denied_row(r)]
    st = {r.state or "pending" for r in rows}
    # AM / PM days (24/11/2026): the PM file arrives after the AM shift was
    # approved. A shift whose rows are all still pending has not been looked at
    # yet, so the sheet is back with the supervisor - it used to stay
    # "confirmed" and nobody was asked to check the PM trucks.
    fresh = False
    if _shift_mode(dl.list_date):
        by = {}
        for r in rows:
            sh = _row_shift(r, dl.list_date)
            if sh:
                by.setdefault(sh, []).append(r)
        fresh = any(rs and all((r.state or "pending") == "pending" for r in rs)
                    for rs in by.values())
    if "applied" in st:
        dl.state = "submitted"          # something is waiting on the manager
    elif fresh:
        dl.state = "draft"              # a shift not yet checked by the supervisor
    elif "approved" in st or "denied" in st:
        dl.state = "confirmed"          # decided, nothing outstanding
    else:
        dl.state = "draft"
    return dl.state


def _local(dt):
    """Stored UTC, shown UTC+7. Every time a person reads goes through here."""
    return (dt + LOCAL_OFFSET) if dt else None


def _fmt(dt):
    return _local(dt).strftime("%Y-%m-%d %H:%M") if dt else None


def _dmy(iso):
    """YYYY-MM-DD, the stored form, as DD/MM/YYYY, the form people read.

    For words the server writes itself - messages and exports. Data the pages
    receive stays YYYY-MM-DD, because it is sorted and compared as text."""
    s = str(iso or "")
    return "%s/%s/%s" % (s[8:10], s[5:7], s[0:4]) if len(s) >= 10 and s[4] == "-" else s


def _day_bounds(day):
    """The UTC window covering one LOCAL day. Raises ValueError on a bad date."""
    lo = datetime.strptime(day, "%Y-%m-%d") - LOCAL_OFFSET
    return lo, lo + timedelta(days=1)


def _shift_deadline(day, shift):
    """When the shift is over, in UTC.

    A night shift that ends before it starts rolls over to the next day.
    """
    start = datetime.strptime(day + " " + (shift.start_hhmm or "00:00"),
                              "%Y-%m-%d %H:%M")
    end = datetime.strptime(day + " " + (shift.end_hhmm or "23:59"),
                            "%Y-%m-%d %H:%M")
    if end <= start:
        end += timedelta(days=1)
    return end - LOCAL_OFFSET


def _own_pings(q):
    """Narrow a GpsPing query to each truck's own provider (22/09/2026).

    Rows stored before the ingest learned to refuse another provider's
    position for a registered plate are still in the table, and they are
    another vehicle's. Grouped by provider so the filter is two NOT clauses,
    not one per truck: "not (a Viettel truck reported by TCT) and not (a TCT
    truck reported by Viettel)"."""
    from .gps_ingest import registered_providers
    reg = registered_providers()
    by = {}
    for plate, key in reg.items():
        by.setdefault(key, []).append(plate)
    for key, plates in by.items():
        q = q.filter(db.not_(db.and_(GpsPing.plate.in_(plates),
                                     db.not_(GpsPing.source.like("api:" + key + "%")))))
    return q


# How far before `since` the pings are read (21/09/2026). A visit already
# running when the window opens is then built from inside it, so its enter
# lands before `since` and the caller drops it, exactly as it would have from
# the whole history - rather than appearing to START at the window's edge.
VISIT_LEAD = timedelta(days=1)

# One result per (window, state of the ping table, zones, deactivated trucks).
# The GPS cron adds pings every five minutes; between runs every page asking
# gets the same visits, so building them again only made each page wait.
_VISIT_MEMO = {}


def _visits_and_roles(since=None):
    """Every geofence visit the GPS supports, and which anchor plays which role.

    Built the same way /api/visits builds them, so a check answered here and a
    visit listed there can never disagree.

    `since` is for callers that only look at visits entered from then on: the
    pings are read from VISIT_LEAD before it instead of from the beginning of
    time. Visits entered before `since` are NOT reliable in that answer and a
    caller passing it must not use them. Without it, the whole history.
    """
    # Through geofence, so a zone is the versioned zone: a ping is judged by
    # the shape in force when it was captured, and a change never rewrites
    # what Monitor already showed.
    anchors = geofence.for_engine()
    roles = geofence.roles()
    deactivated = frozenset(engine.norm_plate(t.plate) for t in
                            Truck.query.filter_by(status="deactivated").all())
    q = _own_pings(db.session.query(GpsPing.plate, GpsPing.dt, GpsPing.lat, GpsPing.lng,
                                    GpsPing.speed, GpsPing.status))
    cut = (since - VISIT_LEAD) if since is not None else None
    if cut is not None:
        q = q.filter(GpsPing.dt >= cut)
    stamp = db.session.query(db.func.max(GpsPing.id), db.func.count(GpsPing.id))
    if cut is not None:
        stamp = stamp.filter(GpsPing.dt >= cut)
    key = (cut, tuple(stamp.one()), repr(anchors), deactivated)
    hit = _VISIT_MEMO.get(key)
    if hit is None:
        # Columns, not ORM objects: building tens of thousands of GpsPing
        # instances cost more than the geofence work itself.
        pings = [{"plate": r[0], "dt": r[1], "lat": r[2], "lng": r[3],
                  "speed": r[4], "status": r[5]}
                 for r in q.order_by(GpsPing.dt).all()]
        hit = engine.build_visits(pings, anchors, deactivated,
                                  now=datetime.utcnow() + LOCAL_OFFSET)
        if len(_VISIT_MEMO) > 8:
            _VISIT_MEMO.clear()
        _VISIT_MEMO[key] = hit
    # Copies, so a caller annotating a visit cannot change the next caller's.
    return [dict(v) for v in hit], roles


# ── the route is declared per truck, per day (30/09/2026) ───────────────────
# A truck used to have one standing route, set on the fleet, and every page
# read that. Trucks now change route from day to day, so the declaration says
# which one - a Route cell on the sheet, a Route column on the page - and the
# fleet's route is only what a declaration that does not say falls back to.

DECLARED_ROUTE_DAYS = 7     # how far back a truck's last declared route holds


def _route_key(name):
    """A route name as people type it: case, spaces and colons forgiven."""
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def _resolve_routes(rows):
    """Turn each row's `route` - a name, as the sheet and the page give it -
    into `route_id`. -> [(plate, name)] for names that are no route.

    A row that does not mention a route is left alone, so whatever the row
    already says survives. A blank one says "the fleet's route"."""
    by_name, unknown = None, []
    for r in rows:
        if "route" not in r or "route_id" in r:
            continue
        name = str(r.get("route") or "").strip()
        if not name:
            r["route_id"] = None
            continue
        if by_name is None:
            by_name = {_route_key(x.name): x.id for x in _Route.query.all()}
        rid = by_name.get(_route_key(name))
        if rid is None:
            unknown.append(((r.get("plate") or "").strip(), name))
        else:
            r["route_id"] = rid
    return unknown


def _declared_routes(day):
    """{plate key: route_id} - the route each truck was last declared onto, on
    this run day or in the week before it.

    The week, not the day alone: a run started yesterday is still on the road
    today, and the plan rolls a truck's later loops along the route it was
    declared onto. Older than that and the declaration describes a run long
    finished - the fleet's route is the better answer."""
    try:
        d = datetime.strptime(day, "%Y-%m-%d")
    except (TypeError, ValueError):
        return {}
    lo = (d - timedelta(days=DECLARED_ROUTE_DAYS)).strftime("%Y-%m-%d")
    best = {}
    q = (db.session.query(DailyListRow.key, DailyListRow.plate, DailyListRow.route_id,
                          DailyListRow.arrive_date, DailyList.list_date, DailyListRow.id)
         .join(DailyList, DailyList.id == DailyListRow.list_id)
         .filter(DailyListRow.route_id.isnot(None)))
    for key, plate, rid, adate, ldate, row_id in q.all():
        on = adate or ldate or ""
        if not (lo <= on <= day):
            continue
        k = key or engine.norm_plate(plate)
        if k not in best or (on, row_id) > best[k][0]:
            best[k] = ((on, row_id), rid)
    return {k: v[1] for k, v in best.items()}


def _day_route_ids(day=None):
    """{plate key: route_id} for a run day: what was declared, laid over the
    fleet's standing routes. With no day, the standing routes alone."""
    out = {engine.norm_plate(t.plate): t.route_id
           for t in Truck.query.all() if t.route_id}
    if day:
        out.update(_declared_routes(day))
    return out


def _content_hash(list_id):
    """What this list SAYS, independent of when it was filed or who touched it.

    Plate and the answers about it, sorted, so row order and the day it was sent
    make no difference. Two lists agreeing on this are the same declaration.
    """
    import hashlib
    import json as _json
    rows = []
    for r in DailyListRow.query.filter_by(list_id=list_id).all():
        rows.append([r.key or "", (r.note or "").strip(), (r.sheet_status or "").strip(),
                     (r.location or "").strip(), (r.arrive_date or "").strip(),
                     (r.arrive_hhmm or "").strip(), (r.back_in_service or "").strip(),
                     (r.remark or "").strip()]
                    # Yesterday's sheet with only the routes changed is a new
                    # declaration. Added only when a route is said, so a list
                    # filed before routes were declared keeps its fingerprint.
                    + (["route:%d" % r.route_id] if r.route_id else []))
    rows.sort()
    if not rows:
        return ""
    blob = _json.dumps(rows, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def _duplicate_of(dl):
    """Another list by the same company saying exactly the same thing.

    Only a DIFFERENT day counts: re-saving the day you are working on is
    ordinary. The same sheet on two days is not - it is yesterday's file sent
    again, and the second one would quietly replace a real day's plan.
    """
    h = _content_hash(dl.id)
    if not h:
        return None
    q = DailyList.query.filter(DailyList.content_hash == h,
                               DailyList.id != dl.id,
                               DailyList.subcontractor_id == dl.subcontractor_id)
    return q.order_by(DailyList.list_date.desc()).first()


def _declared_row(r, list_id, prior_state, prior=None):
    """A declaration - however it arrived - as one row.

    There are two ways in: the subcontractor types it on their page, or they
    send the template and it is parsed. They must produce identical rows, or the
    same truck declared the same way reads differently depending on which route
    it took. So both go through here.

    Keys are the parser's, because that is the shape the template defines.
    Status carries the leg while a truck is working and the reason when it is
    not, so it is what decides `ready`.

    `prior` is the row as it stands. A caller that does not MENTION a field
    keeps whatever is there - it is not saying "make it blank". The supervisor's
    board sends ticks and timings and nothing else, and without this every save
    from it erased the company's own answers: fifty-eight declared statuses
    wiped by somebody ticking a box.
    """
    def keep(key, attr, *aliases):
        for k in (key,) + aliases:
            if k in r:
                return (r.get(k) or "")
        return (getattr(prior, attr, "") or "") if prior is not None else ""

    plate = (r.get("plate") or "").strip()
    status = (keep("activity", "note", "status_text") or "").strip()
    runs = readiness_import.is_running(status)
    # The day's route, already turned from a name into an id by
    # _resolve_routes. Not mentioned -> the row keeps the one it has.
    if "route_id" in r:
        route_id = r.get("route_id") or None
    else:
        route_id = getattr(prior, "route_id", None) if prior is not None else None
    st = prior_state if prior_state in ("pending", "applied", "approved", "denied") \
        else "pending"
    return DailyListRow(
        list_id=list_id, plate=plate, key=engine.norm_plate(plate),
        ready=bool(runs), state=st,
        location=keep("location", "location")[:60],
        # The load state, which is what this column was always documented as.
        sheet_status=keep("status", "sheet_status", "load", "sheet_status")[:30],
        # Their own words for why it is not running, kept verbatim: "Maintenace"
        # is what they wrote and what they will ask about.
        reason=("" if runs else (status or "not running")[:300]),
        arrive_date=keep("arrive_date", "arrive_date")[:10],
        arrive_hhmm=keep("arrive_time", "arrive_hhmm", "arrive_hhmm", "arrive")[:5],
        back_in_service=keep("back_in_service", "back_in_service")[:10],
        remark=keep("remark", "remark")[:300],
        # The declared status, and only that. It used to fall back to the
        # remark when Status was blank, which put the company's sentence in
        # four places that all mean "what this truck is doing": the Status
        # column on the supervisor's board, the manager's approval card, the
        # leg the GPS check compares against, and the fleet-gap test that
        # decides whether a truck has been answered for at all. A truck with
        # no status then looked answered everywhere, and the one place that
        # would have caught it was reading the same fallback. Blank is blank.
        note=status[:300], route_id=route_id), runs


def _list_payload(dl, day):
    state = dl.state if dl else "none"
    rows = []
    if dl:
        recs = DailyListRow.query.filter_by(list_id=dl.id).all()
        # Sort by arrival date then time, A-Z. Rows with no timing sort last -
        # they are the ones not running, and they belong at the bottom.
        def _k(r):
            d, t = (r.arrive_date or ""), (r.arrive_hhmm or "")
            return (0 if d else 1, d, 0 if t else 1, t, r.plate or "", _trip_no(r))
        recs.sort(key=_k)
        s = db.session.get(Subcontractor, dl.subcontractor_id) \
            if dl.subcontractor_id else None
        short = (s.short or s.name) if s else ""
        roster = {}
        if dl.subcontractor_id:
            roster = {c.key: c.plate for c in FleetCommitment.query.filter_by(
                subcontractor_id=dl.subcontractor_id, released_on="").all()}
        # The route for the Route column: the one declared on this row, else
        # the truck's standing route. Looked up by normalised plate, the way
        # trucks are matched everywhere else here.
        _trucks = {engine.norm_plate(t.plate): t for t in Truck.query.all()}
        _rnames = {x.id: x.name for x in _Route.query.all()}
        for r in recs:
            _t = _trucks.get(r.key or engine.norm_plate(r.plate))
            _rid = r.route_id or (_t.route_id if _t else None)
            rows.append({
                "route": _rnames.get(_rid, "") if _rid else "",
                "route_id": _rid,
                # Said on the sheet, or filled in from the fleet.
                "route_declared": bool(r.route_id),
                "plate": r.plate, "sub": short,
                "trip": _trip_no(r),
                # AM / PM (21/11/2026): the file it came in, and whether the
                # company sent it after that file's deadline.
                "shift": _row_shift(r, day) if _shift_mode(day) else "",
                "late": _is_late(r, day),
                "ready": bool(r.ready),
                "state": r.state or "pending",
                "reason": r.reason or "",
                "note": r.note or "",
                "arrive_date": r.arrive_date or "",
                "arrive": r.arrive_hhmm or "",
                "location": r.location or "",
                # sheet_status is the LOAD state - Loaded or Empty. The status
                # itself (FH, BH, or the reason it is not running) is in note.
                "sheet_status": r.sheet_status or "",
                "back_in_service": r.back_in_service or "",
                "remark": r.remark or "",
                # A plate nobody committed. Shown on its row rather than only in
                # the import report, which is gone the moment the page reloads.
                "uncommitted": bool(roster) and r.key not in roster,
            })
        # The trucks the counter calls "not accounted": committed for the
        # project and absent from the sheet entirely. They have no row of their
        # own, so without this they are a number with no way to reach the
        # plates - and chasing each one is the job the WI gives the supervisor.
        # Carried as rows so they appear on the board, flagged so that saving
        # the list cannot mistake them for trucks somebody put on it.
        if roster and recs:
            on_sheet = {r.key for r in recs}
            idle = _not_launched()
            for key, plate in sorted(roster.items()):
                if key in on_sheet or key in idle:
                    continue
                rows.append({
                    "plate": plate, "sub": short, "ready": False,
                    "state": "absent", "reason": "", "note": "",
                    "arrive_date": "", "arrive": "", "location": "",
                    "sheet_status": "", "back_in_service": "", "remark": "",
                    "uncommitted": False,
                    "absent": True,
                })
    out = {
        "date": day,
        "state": state,
        "rows": rows,
        "shift_mode": _shift_mode(day),
        "shift_mode_from": SHIFT_MODE_FROM,
        "shifts": _shift_board(dl, day) if dl else _shift_board(None, day),
        # Named for what it is: rows sitting with the manager, undecided.
        "applied_count": sum(1 for r in rows if r["state"] == "applied"),
        "submitted_by": dl.submitted_by if dl else None,
        "amend_state": (dl.amend_state or "") if dl else "",
        "amend_by": (dl.amend_by or "") if dl else "",
        "amend_note": (dl.amend_note or "") if dl else "",
        "amend_at": _fmt(dl.amend_at) if dl and dl.amend_at else None,
        "amend_decided_by": (dl.amend_decided_by or "") if dl else "",
        "amend_reason": (dl.amend_reason or "") if dl else "",
        "may_edit": _can("edit", dl.state if dl else "none"),
        "submitted_at": _fmt(dl.submitted_at) if dl else None,
        "confirmed_by": dl.confirmed_by if dl else None,
        "confirmed_at": _fmt(dl.confirmed_at) if dl else None,
        "reject_reason": (dl.reject_reason or "") if dl else "",
        "role": _role(),
        # The page shows only the buttons whose action is actually available,
        # so every action is asked about here rather than guessed in JavaScript.
        "can": {a: _can(a, state) for a in
                ("edit", "submit", "confirm", "reject", "edit_time", "reopen")},
    }
    if dl:
        s = db.session.get(Subcontractor, dl.subcontractor_id) \
            if dl.subcontractor_id else None
        out["subcontractor_id"] = dl.subcontractor_id
        out["subcontractor"] = s.name if s else None
    return out


# -- Planner settings --------------------------------------------------------
@bp.get("/settings")
@login_required
def get_settings():
    """Everything the planner uses, including the per-leg speeds, in one place."""
    from .planner import LOCATION_DERIVED
    out = []
    for p in PlanSetting.query.order_by(PlanSetting.ordering).all():
        # Where the planner actually reads it from since 20/09/2026. A figure
        # the Location answers for is still stored - it is the fallback for a
        # Location that has not been filled in - but editing it here would be
        # editing the thing that is not consulted.
        out.append({"key": p.key, "value": p.value, "label": p.label,
                    "unit": p.unit, "group": p.group, "kind": "setting",
                    "from_location": LOCATION_DERIVED.get(p.key)})
    for r in RouteLeg.query.order_by(RouteLeg.id).all():
        # Same rule as the planner: a snapshot that measured the leg
        # differently from the plan it freezes would make every variance wrong
        # by exactly that gap.
        km = float(r.road_km or 0.0)
        if not km and r.points:
            km = sum(engine.haversine_km(r.points[i][0], r.points[i][1],
                                         r.points[i + 1][0], r.points[i + 1][1])
                     for i in range(len(r.points) - 1))
        out.append({"key": "leg:" + r.leg_key, "value": str(r.speed),
                    "label": r.label or r.leg_key.replace("_", " → "),
                    "unit": "km/h", "group": "speed", "kind": "leg",
                    "km": round(km, 1),
                    # NULL means nobody has said; the km above may have been
                    # summed off a drawn line, which is not the same thing.
                    "km_stored": (None if r.road_km is None else float(r.road_km)),
                    "hours": round(km / r.speed, 2) if r.speed else None})
    return jsonify(settings=out, can_edit=(_role() in ("planner", "admin")))


@bp.post("/settings")
@login_required
def save_settings():
    # The figures are the model the plan is computed from, so they belong to
    # whoever answers for the plan. That is Logistics Asia.
    if _role() not in ("planner", "admin"):
        return jsonify(error="Only a planner or an admin may change planning figures"), 403
    d = request.get_json(force=True, silent=True) or {}
    now, who = datetime.utcnow(), current_user.username
    changed = []
    for key, val in (d.get("values") or {}).items():
        val = str(val).strip()
        if key.startswith("legkm:"):
            # The distance belongs beside the speed: the plan uses the two as
            # one number (hours), so editing them in different places is how
            # they drift apart.
            r = RouteLeg.query.filter_by(leg_key=key[6:]).first()
            if not r:
                continue
            if val == "":
                if r.road_km is not None:
                    changed.append("%s km cleared" % key[6:])
                    r.road_km = None
                continue
            try:
                km = float(val)
            except ValueError:
                return jsonify(error="Distance for %s must be a number" % key[6:]), 400
            if km < 0:
                return jsonify(error="Distance for %s cannot be negative" % key[6:]), 400
            if r.road_km != km:
                changed.append("%s %s -> %s km" % (key[6:], r.road_km, km))
                r.road_km = km
        elif key.startswith("leg:"):
            r = RouteLeg.query.filter_by(leg_key=key[4:]).first()
            if not r:
                continue
            try:
                spd = float(val)
            except ValueError:
                return jsonify(error="%s must be a number" % key[4:]), 400
            if spd <= 0:
                return jsonify(error="Speed for %s must be above zero" % key[4:]), 400
            if r.speed != spd:
                changed.append("%s %s -> %s km/h" % (key[4:], r.speed, spd))
                r.speed = spd
        else:
            p = db.session.get(PlanSetting, key)
            if not p:
                continue
            if p.unit == "hours":
                try:
                    if float(val) < 0:
                        raise ValueError
                except ValueError:
                    return jsonify(error="%s must be a number of hours" % p.label), 400
            if p.unit == "time" and not re.match(r"^\d{1,2}:\d{2}$", val):
                return jsonify(error="%s must look like 15:00" % p.label), 400
            if p.value != val:
                changed.append("%s %s -> %s" % (p.label, p.value, val))
                p.value = val
                p.updated_by, p.updated_at = who, now
    db.session.commit()
    return jsonify(ok=True, changed=changed)


@bp.get("/subcontractors")
@login_required
def subcontractors():
    """Companies, with how many trucks each has committed. A subcontractor login
    sees only its own company."""
    mine = getattr(current_user, "subcontractor_id", None)
    q = Subcontractor.query.filter_by(active=True).order_by(Subcontractor.name)
    if _role() == "subcontractor" and mine:
        q = q.filter(Subcontractor.id == mine)
    out = []
    for s in q.all():
        out.append({
            "id": s.id, "name": s.name, "short": s.short or s.name,
            "committed": FleetCommitment.query.filter_by(
                subcontractor_id=s.id, released_on="").count(),
        })
    return jsonify(subcontractors=out, mine=mine, role=_role())


def _roster(sub_id):
    return {c.key: c for c in FleetCommitment.query.filter_by(
        subcontractor_id=sub_id, released_on="").all()}


# The readiness template, made from the system itself (06/11/2026): one file
# per company, its own active trucks and drivers already on it, and the
# drop-downs holding exactly what the upload accepts - so a company never has
# to ask for "the template", and never sends one that has drifted.
TEMPLATE_HEADERS = ("No", "Plate", "Driver", "Route", "Status", "Loaded / Empty",
                    "Location", "Date arrive Mine", "Time arrive Mine",
                    "Back in service", "Remark")
TEMPLATE_PLACES = ("XPPL Mine", "Lalay border", "A Ngo Warehouse", "QL49",
                   "Chan May port", "On the road", "Workshop", "Garage")


def readiness_template(sub_id, day=""):
    """-> (bytes, filename) for an .xlsx the upload reads as it is."""
    import io as _io
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.worksheet.datavalidation import DataValidation
    from .readiness_import import STATUS_CHOICES

    sub = db.session.get(Subcontractor, sub_id) if sub_id else None
    name = (sub.short or sub.name) if sub else "Company"
    trucks = (Truck.query.filter(Truck.subcontractor_id == sub_id,
                                 db.func.coalesce(Truck.status, "") != "deactivated")
              .order_by(Truck.plate).all() if sub_id else [])
    routes = [r.name for r in _Route.query.order_by(_Route.name).all()]

    wb = Workbook()
    ws = wb.active
    ws.title = "Readiness"
    lines = [
        "%s - DAILY TRUCK READINESS / KHAI B\u00c1O XE H\u00c0NG NG\u00c0Y%s"
        % (name.upper(), (" - " + _dmy(day)) if day else ""),
        "One row per truck. Status = FH, BH, or the reason it is not running. "
        "Loaded / Empty is its own column.",
        "A BH truck needs Date arrive Mine + Time arrive Mine (dd/mm/yyyy, HH:MM 24h). "
        "Upload the sheet for TOMORROW only.",
        "Every listed truck needs a Status - delete the rows of trucks you are not "
        "declaring; a blank row makes the whole file refused. Do not rename or reorder "
        "the header row (row 6); keep the sheet named Readiness.",
        "Route = the route this truck runs on THAT day - pick from the list; it can "
        "change every day.",
    ]
    for i, t in enumerate(lines, 1):
        ws.cell(row=i, column=1, value=t)
        ws.merge_cells(start_row=i, start_column=1, end_row=i, end_column=len(TEMPLATE_HEADERS))
        ws.cell(row=i, column=1).alignment = Alignment(wrap_text=True, vertical="top")
    ws.cell(row=1, column=1).font = Font(bold=True, size=13)
    for i in range(2, 6):
        ws.row_dimensions[i].height = 30
    head = PatternFill("solid", fgColor="1F4E78")
    for c, h in enumerate(TEMPLATE_HEADERS, 1):
        cell = ws.cell(row=6, column=c, value=h)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = head
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for n, t in enumerate(trucks, 1):
        ws.cell(row=6 + n, column=1, value=n)
        ws.cell(row=6 + n, column=2, value=t.plate)
        ws.cell(row=6 + n, column=3, value=t.driver or "")
    last = 6 + max(len(trucks), 1) + 40          # room for trucks added on the day
    for r in range(7, last + 1):
        ws.cell(row=r, column=8).number_format = "dd/mm/yyyy"
        ws.cell(row=r, column=9).number_format = "hh:mm"
        ws.cell(row=r, column=10).number_format = "dd/mm/yyyy"

    # The lists live on their own sheet: an inline list is capped at 255
    # characters, and the route names alone can pass that.
    ls = wb.create_sheet("Lists")
    cols = (("Route", routes), ("Status", list(STATUS_CHOICES)),
            ("Loaded / Empty", ["Loaded", "Empty"]), ("Location", list(TEMPLATE_PLACES)))
    for c, (title, vals) in enumerate(cols, 1):
        ls.cell(row=1, column=c, value=title)
        for i, v in enumerate(vals, 2):
            ls.cell(row=i, column=c, value=v)
    ls.sheet_state = "hidden"

    def dv(col_letter, list_col, n, strict):
        v = DataValidation(type="list",
                           formula1="=Lists!$%s$2:$%s$%d" % (list_col, list_col, n + 1),
                           allow_blank=True, showErrorMessage=strict)
        if strict:
            v.errorTitle = "Pick from the list"
            v.error = "Choose one of the values in the drop-down."
        ws.add_data_validation(v)
        v.add("%s7:%s%d" % (col_letter, col_letter, last))
    dv("D", "A", max(len(routes), 1), True)
    dv("E", "B", len(STATUS_CHOICES), True)
    dv("F", "C", 2, True)
    dv("G", "D", len(TEMPLATE_PLACES), False)     # a place not on the list is still a place

    for c, w in enumerate((5, 13, 24, 24, 15, 14, 18, 15, 14, 15, 30), 1):
        ws.column_dimensions[chr(64 + c)].width = w
    ws.freeze_panes = "C7"

    buf = _io.BytesIO()
    wb.save(buf)
    fname = "%s - Daily readiness template%s.xlsx" % (
        name, (" " + datetime.strptime(day, "%Y-%m-%d").strftime("%d%m")) if day else "")
    return buf.getvalue(), fname


@bp.get("/template")
@login_required
def template_download():
    from flask import send_file
    import io as _io
    # Whoever may open the Subcontractor page - the company, and the chain
    # above it that reads it (a supervisor sends it on to a company that has
    # lost theirs). It lists a company's trucks and drivers, so not wider.
    if "subcontractor" not in _views():
        return jsonify(error="Not your view"), 403
    sub_id = _req_sub_id()
    if not sub_id:
        return jsonify(error="Pick a company first."), 400
    day = (request.args.get("date") or "").strip()[:10]
    try:
        datetime.strptime(day, "%Y-%m-%d")
    except ValueError:
        day = ""
    data, fname = readiness_template(sub_id, day)
    return send_file(_io.BytesIO(data), as_attachment=True, download_name=fname,
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@bp.post("/upload")
@login_required
def upload():
    """Import a subcontractor's readiness sheet into that day's list.

    Checked against the committed roster BOTH ways: a committed truck absent
    from the sheet is named, and a plate on the sheet that was never committed
    is flagged. Absence is not release - a truck leaves the roster only by an
    explicit, recorded release, never by being left off a sheet.
    """
    import os
    import tempfile

    if _role() not in ("subcontractor", "supervisor", "admin"):
        return jsonify(error="Your role may not upload a readiness sheet"), 403
    f = request.files.get("file")
    if not f:
        return jsonify(error="No file was attached"), 400

    day = (request.form.get("date") or "").strip() \
        or (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    if _asked_all(request.form):
        return _one_company_only()
    sub_id = _req_sub_id(request.form)
    # AM / PM files (21/11/2026): every file says which shift it is.
    shift = (request.form.get("shift") or "").strip().upper()
    smode = _shift_mode(day)
    if smode and shift not in SHIFT_HOURS:
        _refused("Upload for %s refused: no AM / PM chosen" % _dmy(day))
        return jsonify(error="From %s the trucks come in two files. Say whether this "
                             "is the AM file (arrivals 06:00-18:00) or the PM file "
                             "(18:00 to 06:00)." % _dmy(SHIFT_MODE_FROM),
                       code="need_shift"), 400
    bad_day = _shift_day_refusal(day, shift) if smode else _not_tomorrow(day)
    if bad_day:
        _refused("Upload for %s%s refused: %s" % (_dmy(day), (" " + shift) if shift else "",
                                                  (bad_day[0].get_json() or {}).get("error", "")))
        return bad_day
    dl = _find_list(day, sub_id)

    # A confirmed list is the document the manager signed. Replacing it from a
    # sheet would rewrite what was approved without anyone deciding to. On an
    # AM / PM day a file only adds to its own shift and cannot change a row
    # already sent on, so the PM file still goes in after the AM is approved.
    if dl and dl.state == "confirmed" and not smode:
        s = db.session.get(Subcontractor, sub_id) if sub_id else None
        return jsonify(error="The list for %s on %s is already confirmed. It "
                             "cannot be replaced by an upload."
                             % ((s.name if s else "this company"), _dmy(day))), 409

    fd, tmp = tempfile.mkstemp(suffix=".xlsx")
    os.close(fd)
    try:
        f.save(tmp)
        # Tried on the sandbox, live everywhere since 18/09/2026. The companies
        # have the template with the Status drop-down in it, so the rule is one
        # they can meet before they press Upload.
        try:
            parsed = readiness_import.parse(tmp, strict=True)
        except Exception as e:  # noqa: BLE001 - a file that is not a workbook
            return jsonify(error="That file could not be opened as an Excel workbook "
                                 "(.xlsx). Save the readiness template as .xlsx and "
                                 "upload it again. File không phải là Excel (.xlsx). "
                                 "(%s)" % type(e).__name__), 400
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass

    rows = parsed.get("rows") or []
    if not rows:
        # A refused layout carries its own reason - which template to use -
        # and that is what the person uploading needs to read.
        return jsonify(error=parsed.get("error") or "No truck rows were found in that sheet.",
                       warnings=parsed.get("warnings", [])), 400

    # The whole sheet or none of it. A part-imported file leaves a day that is
    # half one version and half another, and nobody can see which rows are
    # which - and these faults are the kind that put a truck into the plan
    # without anyone declaring it, so they are refused rather than warned about.
    bad = list(parsed.get("problems") or [])
    # A Route that is not one of the routes is refused like a Status that is
    # not one of the statuses: guessing which run was meant plans the truck
    # down the wrong road.
    unknown = _resolve_routes(rows)
    if unknown:
        row_of = {r["plate"]: r.get("row") for r in rows}
        names = ", ".join(sorted(x.name for x in _Route.query.all()))
        for plate, name in unknown:
            bad.append({"row": row_of.get(plate), "plate": plate, "column": "Route",
                        "why": 'Route says "%s" - pick one of: %s' % (name[:40], names)})
    if bad:
        plates = sorted({p["plate"] for p in bad if p.get("plate")})
        return jsonify(
            error="%d row(s) in this file cannot be read as an answer, so none "
                  "of it was imported. Fix them in the sheet and upload it "
                  "again." % len(bad),
            code="invalid", problems=bad, plates=plates,
            warnings=parsed.get("warnings", [])), 400

    if smode:
        return _upload_shift(dl, day, sub_id, shift, rows, parsed)
    late = _same_day_rows(rows)
    if late:
        return _same_day_refusal(late)
    trip_bad = _number_trips(rows, day)
    if trip_bad:
        return _trips_refusal(trip_bad)

    roster = _roster(sub_id) if sub_id else {}
    on_sheet = {r["key"] for r in rows}
    missing = sorted(c.plate for k, c in roster.items() if k not in on_sheet)
    uncommitted = sorted(r["plate"] for r in rows
                         if roster and r["key"] not in roster)

    if not dl:
        dl = DailyList(list_date=day, subcontractor_id=sub_id, state="draft")
        db.session.add(dl)
        db.session.flush()

    # MERGE, not replace: only the trucks named in the file are touched. A
    # 50-truck fleet fed by a 30-truck file fills those 30 and leaves the rest
    # of the sheet exactly as it stands - so a second file with the other 20
    # completes the day instead of wiping the first.
    # Keyed per trip (21/11/2026). A truck the file names is replaced whole -
    # every trip it had - by what the file says about it.
    existing = {(x.key, _trip_no(x)): x
                for x in DailyListRow.query.filter_by(list_id=dl.id).all()}
    overlap = sorted({x.plate for (k, _t), x in existing.items() if k in on_sheet})
    if overlap and not (request.form.get("replace") or "").strip():
        # Overwriting somebody's earlier answers is a decision, so it is asked
        # for by name - the plates - not implied by pressing Upload.
        return jsonify(error="%d truck(s) in this file are already on the sheet "
                             "for %s. Uploading will REPLACE their rows with "
                             "the file's values."
                             % (len(overlap), _dmy(day)),
                       code="overlap", overlap=overlap), 409

    # A truck already sent, or already decided, keeps where it is. Re-uploading a
    # corrected sheet must not drag a decided row back to the start.
    running, fleet_route = 0, []
    for (k, _t), x in list(existing.items()):
        if k in on_sheet and not any(r["key"] == k and _trip_no(r) == _t for r in rows):
            db.session.delete(x)        # a trip the file no longer has
    for r in rows:
        old = existing.get((r["key"], _trip_no(r)))
        if old is None and _trip_no(r) > 1:
            first = existing.get((r["key"], 1))
            if first is not None:
                # A new trip for a truck already through the chain: its state.
                old_state = first.state or "pending"
                if "route_id" not in r:
                    r["route_id"] = first.route_id
                row, runs = _declared_row(r, dl.id, old_state)
                row.trip = _trip_no(r)
                if runs:
                    running += 1
                db.session.add(row)
                continue
        # A sheet with no Route column says nothing about routes, so a route
        # already declared for the truck on this day stands.
        if "route_id" not in r and old is not None:
            r["route_id"] = old.route_id
        row, runs = _declared_row(
            r, dl.id, (old.state or "pending") if old is not None else "pending")
        row.trip = _trip_no(r)
        if old is not None:
            db.session.delete(old)
        if runs:
            running += 1
            if "route" in r and not row.route_id:
                fleet_route.append(row.plate)
        db.session.add(row)
    if fleet_route:
        parsed.setdefault("warnings", []).append(
            "%d running truck(s) have no Route on the sheet (%s%s). Each was put on "
            "its fleet route." % (len(fleet_route), ", ".join(sorted(fleet_route)[:5]),
                                  "..." if len(fleet_route) > 5 else ""))

    db.session.flush()
    denied = _apply_fleet_rule(dl)
    dl.content_hash = _content_hash(dl.id)
    twin = None if (request.form.get("force") or "").strip() else _duplicate_of(dl)
    if twin is not None:
        db.session.rollback()
        return jsonify(error="This file is word for word the sheet already declared for "
                             "%s. Nothing in it has changed, so it has not been "
                             "imported." % _dmy(twin.list_date),
                       duplicate_of=twin.list_date, code="duplicate"), 409

    _act("upload", "Readiness sheet for %s — %d truck(s) filled, %d replaced"
         % (_dmy(day), len(rows), len(overlap)))
    _restate(dl)
    db.session.commit()
    _stamp_hint(dl, day, sub_id)
    # The supervisor pulling the declaration pulls the GPS with it.
    if _role() in GPS_PULLERS:
        _take_gps_snapshot(day, retake=True)

    s = db.session.get(Subcontractor, sub_id) if sub_id else None
    return jsonify(
        ok=True, date=day,
        subcontractor=(s.name if s else "(no company)"),
        subcontractor_id=sub_id,
        imported=len(rows), running=running, committed=len(roster),
        added=len(rows) - len(overlap), replaced=len(overlap),
        kept=len(existing) - len(overlap),
        missing=missing, uncommitted=uncommitted, fleet_denied=denied,
        warnings=parsed.get("warnings", []),
        sheet=parsed.get("sheet"), header_row=parsed.get("header_row"),
        columns=parsed.get("columns"), state=dl.state)


def _upload_shift(dl, day, sub_id, shift, rows, parsed):
    """An AM or PM file into the day's sheet (21/11/2026): merged into its own
    shift, the whole file or none of it."""
    if not dl:
        dl = DailyList(list_date=day, subcontractor_id=sub_id, state="draft")
        db.session.add(dl)
        db.session.flush()
    before = DailyListRow.query.filter_by(list_id=dl.id).count()
    bad = _merge_shift(dl, day, shift, rows, _role() == "subcontractor")
    if bad:
        db.session.rollback()
        _refused("%s file for %s refused: %s" % (shift, _dmy(day), " ".join(bad)))
        return jsonify(error="%d problem(s) in the %s file, so none of it was imported: %s"
                             % (len(bad), shift, " ".join(bad[:6]) + (" …" if len(bad) > 6 else "")),
                       code="shift", problems=[{"row": None, "plate": "", "column": shift,
                                                "why": b} for b in bad],
                       warnings=parsed.get("warnings", [])), 400
    db.session.flush()
    denied = _apply_fleet_rule(dl)
    dl.content_hash = _content_hash(dl.id)
    _restate(dl)
    _act("upload", "%s file for %s — %d truck(s)" % (shift, _dmy(day), len(rows)))
    if denied:
        _act("refused", "Not in the fleet, denied on the %s sheet: %s" % (_dmy(day), ", ".join(denied)))
    db.session.commit()
    _stamp_hint(dl, day, sub_id)
    if _role() in GPS_PULLERS:
        _take_gps_snapshot(day, retake=True)
    now = DailyListRow.query.filter_by(list_id=dl.id).all()
    roster = _roster(sub_id) if sub_id else {}
    on_sheet = {x.key for x in now}
    s = db.session.get(Subcontractor, sub_id) if sub_id else None
    mine = [x for x in now if x.arrive_hhmm and _row_shift(x, day) == shift]
    return jsonify(
        ok=True, date=day, shift=shift,
        subcontractor=(s.name if s else "(no company)"), subcontractor_id=sub_id,
        imported=len(rows), running=len(mine), committed=len(roster),
        added=max(0, len(now) - before), replaced=0, kept=before,
        missing=sorted(c.plate for k, c in roster.items() if k not in on_sheet),
        uncommitted=sorted(r["plate"] for r in rows if roster and r["key"] not in roster),
        late=sorted({x.plate for x in mine if _is_late(x, day)}),
        fleet_denied=denied,
        warnings=parsed.get("warnings", []),
        sheet=parsed.get("sheet"), header_row=parsed.get("header_row"),
        columns=parsed.get("columns"), state=dl.state)


# One stage back, never two. The step back is an undo, not a reset.
BACK_ONE = {"approved": "applied", "denied": "applied", "applied": "pending"}


@bp.post("/rows/revert")
@login_required
def rows_revert():
    """Step named trucks back one stage.

    Whoever made the move is the one who can take it back: a manager undoes an
    approval or a denial, a supervisor withdraws something not yet decided. A
    supervisor cannot quietly undo a manager's decision.
    """
    d = request.get_json(force=True, silent=True) or {}
    day = d.get("date") or (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    if _asked_all(d):
        return _one_company_only()
    sub_id = _req_sub_id(d)
    dl = _find_list(day, sub_id)
    if not dl:
        return jsonify(error="There is no list for this date"), 404

    plates = [str(p).strip() for p in (d.get("plates") or []) if str(p).strip()]
    if not plates:
        return jsonify(error="No trucks were given"), 400
    keys = {engine.norm_plate(p) for p in plates}

    r = _role()
    moved, refused = [], []
    for row in DailyListRow.query.filter_by(list_id=dl.id).all():
        if row.key not in keys:
            continue
        cur = row.state or "pending"
        nxt = BACK_ONE.get(cur)
        if not nxt:
            refused.append("%s is already pending" % row.plate)
            continue
        if cur in ("approved", "denied") and r not in ("supervisor", "manager",
                                                       "admin"):
            refused.append("%s was already decided; only the supervisor or a "
                           "manager may step it back" % row.plate)
            continue
        if cur == "applied" and r not in ("supervisor", "manager", "admin"):
            refused.append("%s may only be withdrawn by the supervisor"
                           % row.plate)
            continue
        row.state = nxt
        moved.append({"plate": row.plate, "from": cur, "to": nxt})
    if moved:
        _act("edit", "Stepped %d row(s) back for %s: %s"
             % (len(moved), _dmy(day),
                ", ".join(m["plate"] for m in moved[:8])))
    db.session.commit()
    _restate(dl)
    db.session.commit()
    return jsonify(ok=True, moved=moved, refused=refused,
                   state=dl.state, count=len(moved))


def _plan_route_name(plate):
    """A truck's standing route, by plate.

    Built once per REQUEST and hung on flask.g: a plan walks dozens of loops
    and would otherwise ask the database per row - but a cache that outlived
    the request would keep showing a route after someone changed it.
    """
    from flask import g
    cache = getattr(g, "_plan_routes", None)
    if cache is None:
        names = {x.id: x.name for x in _Route.query.all()}
        cache = {engine.norm_plate(t.plate): names.get(t.route_id, "")
                 for t in Truck.query.all() if t.route_id}
        g._plan_routes = cache
    return cache.get(engine.norm_plate(plate), "")


def _plan_row(r, label, sub_id, loop, from_plan):
    """One planned loop, in the shape both the week and the revision return.

    The two are compared against each other, so they must be the same object
    with the same field names - a comparison between two slightly different row
    shapes is where a missed factor hides.
    """
    iso = lambda d: d.strftime("%Y-%m-%dT%H:%M") if d else None
    if "t" in r:
        # A loop planned along the truck's own route (22/09/2026): its times
        # are already named. `arrive_mine` is where the run STARTS - the
        # route's first stop, whatever that is - because every reader of a
        # plan row anchors on it; `start_role` says what the place really is.
        return {
            "plate": r["plate"], "sub": label, "sub_id": sub_id,
            "day": r["arrive_mine"].strftime("%Y-%m-%d"),
            "loop": loop, "from_plan": from_plan,
            "route": r["route"], "cycle_hours": r["cycle_hours"],
            "route_name": r.get("route_name") or _plan_route_name(r["plate"]),
            "start_role": r.get("start_role", ""), "start_name": r.get("start_name", ""),
            "home_name": r.get("home_name", ""), "path": r.get("path", []),
            "notes": r.get("notes", []), "complete": r.get("complete", True),
            "total_wait": r["total_wait"], "waits": r["waits"],
            "t": {k: iso(v) for k, v in r["t"].items()},
        }
    # The QL49 gate wait is the only stop the planner reports as a duration
    # rather than a pair of timestamps; back out when the truck got there.
    ql_wait = r["waits"].get("ql49_gate", 0.0)
    return {
        "plate": r["plate"], "sub": label, "sub_id": sub_id,
        "day": r["arrive_mine"].strftime("%Y-%m-%d"),
        "loop": loop, "from_plan": from_plan,
        "route": r["route"], "cycle_hours": r["cycle_hours"],
        # The run this truck is declared onto. NOT "route" above, which is the
        # way home this loop takes - hue or ql49.
        "route_name": (r["route_name"] if "route_name" in r
                       else _plan_route_name(r["plate"])),
        "start_role": "xppl", "start_name": "XPPL Mine", "home_name": "XPPL Mine",
        "total_wait": r["total_wait"], "waits": r["waits"],
        "t": {
            "arrive_mine": iso(r["arrive_mine"]),
            "load_start": iso(r["load_start"]), "load_end": iso(r["load_end"]),
            "arrive_border": iso(r["arrive_border"]),
            "cross_border": iso(r["cross_border"]),
            "ql49_arrive": iso(r["ql49_in"] - timedelta(hours=ql_wait)),
            "ql49_in": iso(r["ql49_in"]),
            "arrive_port": iso(r["arrive_port"]),
            "unload_start": iso(r["unload_start"]),
            "unload_end": iso(r["unload_end"]),
            "depart_port": iso(r["depart_port"]),
            "back": iso(r["arrive_mine_back"]),
        },
    }


# ── each truck planned along its own route (22/09/2026) ─────────────────────
# The corridor planner knows one loop: mine, border, QL49, port, home. A truck
# on another route is handed to the route planner, which walks the route's
# own stops out and back. Corridor trucks - no route, or a route that IS the
# corridor - still go through the corridor planner unchanged, so nothing about
# their plan moves.

def _route_defs():
    """{route_id: {name, stops, roles}} for routes with two or more stops the
    GPS can recognise; and {plate key: route_id}."""
    live = {a.id: (a.role or "") for a in Anchor.query.filter(Anchor.retired_at.is_(None)).all()}
    names = {a.id: a.name for a in Anchor.query.all()}
    defs = {}
    for r in _Route.query.all():
        stops = [i for i in (r.sequence or []) if i in live]
        if len(stops) >= 2:
            defs[r.id] = {"name": r.name, "stops": stops,
                          "roles": [live[i] for i in stops],
                          "names": [names[i] for i in stops]}
    by_plate = {engine.norm_plate(t.plate): t.route_id
                for t in Truck.query.all() if t.route_id in defs}
    return defs, by_plate


def _is_corridor(d):
    return tuple(x for x in d["roles"] if x) == DEFAULT_PATH


def _route_loop_row(lp, d):
    """A route-planned loop in the corridor planner's row shape: the same
    keys, the times named by the ROLE of the stop they happened at."""
    t = {k: None for k in ("arrive_mine", "load_start", "load_end", "arrive_border",
                           "cross_border", "ql49_arrive", "ql49_in", "arrive_port",
                           "unload_start", "unload_end", "depart_port", "back",
                           "arrive_ango", "ango_start", "ango_end", "back_ango",
                           "depart_home")}
    for st in lp["out"]:
        role = st.get("role")
        if role == "xppl":
            t["arrive_mine"] = st["arrive"]
        elif role == "loading":
            t["load_start"], t["load_end"] = st["work_start"], st["work_end"]
        elif role == "border":
            t["arrive_border"], t["cross_border"] = st["arrive"], st["work_end"]
        elif role == "ql49":
            t["ql49_arrive"], t["ql49_in"] = st["arrive"], st["work_end"]
        elif role == "port":
            t["arrive_port"] = st["arrive"]
            t["unload_start"], t["unload_end"] = st["work_start"], st["work_end"]
            t["depart_port"] = st["work_end"]
        elif role == "ango":
            t["arrive_ango"] = st["arrive"]
            t["ango_start"], t["ango_end"] = st["work_start"], st["work_end"]
    # The mine's own loading area sits inside its stay: leaving the mine is
    # leaving the loading area, as the corridor planner has it.
    if t["arrive_mine"] is not None and t["load_end"] is None:
        t["load_start"] = t["load_end"] = t["arrive_mine"]
    t["depart_home"] = lp["finish"]
    t["back"] = lp["back"]
    if d["roles"] and d["roles"][0] == "ango":
        t["back_ango"] = lp["back"]
    # Where the run starts anchors every reader of a plan row.
    if t["arrive_mine"] is None:
        t["arrive_mine"] = lp["start"]
    return {
        "plate": lp["plate"], "arrive_mine": lp["start"],
        "arrive_mine_back": lp["back"], "route": "",
        "route_name": d["name"], "start_role": d["roles"][0],
        "start_name": d["names"][0], "home_name": d["names"][0],
        "path": d["names"], "notes": lp["notes"], "complete": lp["complete"],
        "cycle_hours": lp["cycle_hours"], "total_wait": lp["total_wait"],
        "waits": lp["waits"], "t": t,
    }


def _plan_all(arrivals, cfg, routes=None):
    """Every truck planned, each along its own route. Returns rows in the
    corridor planner's shape (route loops carry a prebuilt `t`).

    `routes` is {plate key: route_id} as DECLARED for these arrivals
    (30/09/2026). A truck it does not name runs its fleet route."""
    defs, _standing_in_defs = _route_defs()
    ids = _day_route_ids()
    ids.update({k: v for k, v in (routes or {}).items() if v})
    names = {x.id: x.name for x in _Route.query.all()}
    corridor, by_route = [], {}
    for plate, at in arrivals:
        rid = ids.get(engine.norm_plate(plate))
        if rid not in defs or _is_corridor(defs[rid]):
            corridor.append((plate, at))
        else:
            by_route.setdefault(rid, []).append((plate, at))
    out = planner.plan_trucks(corridor, cfg) if corridor else []
    for r in out:
        r["route_name"] = names.get(ids.get(engine.norm_plate(r["plate"])), "")
    for rid, arr in by_route.items():
        d = defs[rid]
        for lp in planner.plan_route_loops(arr, d["stops"], cfg):
            out.append(_route_loop_row(lp, d))
    return out


def _week_start(s):
    """Monday of the ISO week containing s, or of today if s is unusable."""
    try:
        d = datetime.strptime(s, "%Y-%m-%d")
    except (TypeError, ValueError):
        d = datetime.utcnow() + LOCAL_OFFSET
    return (d - timedelta(days=d.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0)


def _week_data(start_arg, only, roll):
    """Seven days of the plan in one pass.

    The whole window is planned in a SINGLE call, across every company, because
    the bays are shared. Planning one company at a time against two port bays
    describes an operation that does not exist - the queue that decides the
    cycle is formed by whoever is at the gate, not by whoever happens to be on
    one company's list. Planning day by day loses the same way: a truck that
    starts loading at 23:40 holds the bay into the next morning.

    Filtering by company narrows what is SHOWN, never what is queued, so a
    company's times here are the times it will really get.

    Returns a plain dict. The screen and the Excel export both read it, so the
    file a subcontractor is sent cannot drift from the plan on the page.
    """
    start = _week_start(start_arg)
    days = [(start + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)]

    # The week is the week trucks REACH THE MINE, not the week the sheets were
    # filed: a list uploaded on Friday routinely carries Saturday's arrivals,
    # and it is the arrival that the plan is built on.
    subs = {s.id: (s.short or s.name) for s in Subcontractor.query.all()}
    owner = {dl.id: (dl.subcontractor_id,
                     subs.get(dl.subcontractor_id, "(no company)"))
             for dl in DailyList.query.all()}

    approved = _plannable_rows().all()
    arrivals, who, no_time, touched = [], {}, [], set()
    said = {}       # (plate, arrival) -> the route declared with it
    elsewhere = {}
    for r in approved:
        sub_id, label = owner.get(r.list_id, (None, ""))
        if r.arrive_date and r.arrive_hhmm:
            if r.arrive_date < days[0] or r.arrive_date > days[-1]:
                # Timed, but not this week. Counted so an empty week can say
                # where the trucks actually are instead of just showing nothing.
                if only is None or sub_id == only:
                    elsewhere[r.arrive_date] = elsewhere.get(r.arrive_date, 0) + 1
                continue
            try:
                h, m = r.arrive_hhmm.split(":")
                arrivals.append((r.plate,
                                 datetime.strptime(r.arrive_date, "%Y-%m-%d")
                                 + timedelta(hours=int(h), minutes=int(m))))
                said[arrivals[-1]] = r.route_id
                who[r.plate] = (sub_id, label)
                touched.add(r.list_id)
                continue
            except ValueError:
                pass
        # No timing at all: it belongs to whichever week its list was filed for,
        # otherwise it would be invisible in every week.
        dl = db.session.get(DailyList, r.list_id)
        if dl and days[0] <= (dl.list_date or "") <= days[-1] \
                and (only is None or sub_id == only):
            no_time.append(r.plate)
            touched.add(r.list_id)

    # A readiness sheet gets a truck INTO the cycle. After that the plan is what
    # dictates when it goes and when it comes back, and the subcontractor works
    # to the plan rather than the plan being rebuilt from a new sheet every day.
    # So a truck's FIRST arrival is taken from readiness and every later arrival
    # on a sheet is ignored - counted, never silently dropped - while the loops
    # after the first are issued by the plan itself.
    #
    # Only outside events move these times. That correction is the revise pass,
    # a later phase; nothing here pretends to do it.
    first_only, superseded = [], 0
    for plate, dt in sorted(arrivals, key=lambda x: x[1]):
        if any(p == plate for p, _ in first_only):
            superseded += 1
            continue
        first_only.append((plate, dt))
    arrivals = first_only
    # The route that came with the arrival the plan is built on; the loops
    # the plan rolls after it stay on that route.
    routes = {engine.norm_plate(p): said.get((p, dt)) for p, dt in arrivals}

    cfg = planner.load_config()
    horizon = datetime.strptime(days[-1], "%Y-%m-%d") + timedelta(days=1)
    gap = timedelta(hours=cfg.get("turn_gap_h", 0.0))

    out = _plan_all(arrivals, cfg, routes) if arrivals else []
    if roll and arrivals:
        extra = []
        for _ in range(8):        # a 45 h cycle fits four loops in a week
            nxt = [(r["plate"], r["arrive_mine_back"] + gap) for r in out
                   if r["arrive_mine_back"] + gap < horizon]
            if len(nxt) == len(extra):
                break
            extra = nxt
            out = _plan_all(arrivals + extra, cfg, routes)
    committed = set((p, t) for p, t in arrivals)

    rows = []
    per_day = {d: {"cyc": [], "hue": 0, "ql49": 0, "wait": 0.0, "queues": {},
                   "from_plan": 0} for d in days}
    seen = {}
    for r in sorted(out, key=lambda x: x["arrive_mine"]):
        sub_id, label = who.get(r["plate"], (None, ""))
        if only is not None and sub_id != only:
            continue
        seen[r["plate"]] = seen.get(r["plate"], 0) + 1
        from_plan = (r["plate"], r["arrive_mine"]) not in committed
        rows.append(_plan_row(r, label, sub_id, seen[r["plate"]], from_plan))
        b = per_day.get(r["arrive_mine"].strftime("%Y-%m-%d"))
        if b is None:
            continue
        b["cyc"].append(r["cycle_hours"])
        b["hue" if r["route"] == "hue" else "ql49"] += 1
        b["wait"] += r["total_wait"]
        if from_plan:
            b["from_plan"] += 1
        for k, v in r["waits"].items():
            b["queues"][k] = b["queues"].get(k, 0.0) + v

    summary = []
    for d in days:
        b = per_day[d]
        cyc = b["cyc"]
        worst = max(b["queues"].items(), key=lambda kv: kv[1]) if b["queues"] else (None, 0)
        summary.append({
            "date": d, "trucks": len(cyc), "from_plan": b["from_plan"],
            "entering": len(cyc) - b["from_plan"],
            "hue": b["hue"], "ql49": b["ql49"],
            "mean_cycle": round(sum(cyc) / len(cyc), 1) if cyc else None,
            "worst_cycle": round(max(cyc), 1) if cyc else None,
            "over_48": sum(1 for c in cyc if c > 48),
            "wait_hours": round(b["wait"], 1),
            "biggest_queue": worst[0], "biggest_queue_hours": round(worst[1], 1),
        })

    return dict(start=days[0], end=days[-1], days=days, rows=rows,
                summary=summary, no_time=sorted(set(no_time)),
                planned_all=len(out), subcontractor_id=only,
                lists=len(touched), rolled=roll, superseded=superseded,
                turn_gap_hours=cfg.get("turn_gap_h", 0.0),
                elsewhere=[{"date": d, "trucks": n}
                           for d, n in sorted(elsewhere.items())][:6])


@bp.get("/week")
@login_required
def week():
    return jsonify(**_week_data(request.args.get("start"), _req_sub_id(),
                                request.args.get("roll", "1") != "0"))


def _revision_data(day, only, shift=None):
    """One day, rebuilt from readiness. The revised plan.

    This is the other half of the model. The week is issued in advance and the
    subcontractor works to it; the revision is where readiness takes effect
    again, because by then the operation knows which trucks are actually there
    and when. So it reads the sheet for the day, not the plan.

    It is computed EXACTLY as the week is - same planner, same figures, same
    shared bays across every company - and differs only in what seeds it and in
    stopping after one cycle. Anything else and the difference between the two
    would be an artefact of the arithmetic rather than a fact about the day.
    """
    subs = {s.id: (s.short or s.name) for s in Subcontractor.query.all()}
    owner = {dl.id: (dl.subcontractor_id,
                     subs.get(dl.subcontractor_id, "(no company)"))
             for dl in DailyList.query.all()}
    sheet_day = {dl.id: dl.list_date for dl in DailyList.query.all()}

    arrivals, who, no_time = [], {}, []
    elsewhere = {}
    routes = {}     # the route each truck is declared onto for this day
    trips = {}      # (plate, arrival) -> trip number, for a truck run more than once
    for r in _plannable_rows().all():
        sub_id, label = owner.get(r.list_id, (None, ""))
        # The plan a row belongs to: a first trip by the day it reaches the
        # mine, an extra trip by its sheet's day (21/11/2026).
        run_day = _run_day(r, sheet_day.get(r.list_id))
        if run_day != day:
            # Not this day, but worth knowing about: a revision opened on a
            # quiet day should say where the trucks are, not just draw a blank.
            if run_day and r.arrive_hhmm and (only is None or sub_id == only):
                elsewhere[run_day] = elsewhere.get(run_day, 0) + 1
            continue
        if r.arrive_hhmm:
            try:
                h, m = r.arrive_hhmm.split(":")
                # Its own date: an extra trip can reach the mine after midnight.
                at = (datetime.strptime(r.arrive_date or day, "%Y-%m-%d")
                      + timedelta(hours=int(h), minutes=int(m)))
                arrivals.append((r.plate, at))
                trips[(engine.norm_plate(r.plate), at)] = (
                    _trip_no(r), _row_shift(r, day) if _shift_mode(day) else "")
                routes[engine.norm_plate(r.plate)] = r.route_id
                who[r.plate] = (sub_id, label)
                continue
            except ValueError:
                pass
        if only is None or sub_id == only:
            no_time.append(r.plate)

    cfg = planner.load_config()
    out = _plan_all(arrivals, cfg, routes) if arrivals else []

    # A truck's planned runs come out in the order its arrivals went in, so
    # its trip numbers are handed out in arrival order. Matching on the time
    # itself would miss a run whose first stop made it wait.
    seq = {}
    for (k, at), n in sorted(trips.items(), key=lambda kv: kv[0][1]):
        seq.setdefault(k, []).append(n)
    rows, agg = [], {}
    for r in sorted(out, key=lambda x: x["arrive_mine"]):
        sub_id, label = who.get(r["plate"], (None, ""))
        k = engine.norm_plate(r["plate"])
        trip, sh = seq[k].pop(0) if seq.get(k) else (1, "")
        if only is not None and sub_id != only:
            continue
        if shift and sh != shift:
            continue        # the other shift's run: planned with it, shown with it
        row = _plan_row(r, label, sub_id, trip, False)
        if trip > 1 or sh:
            # Planned with this day, whatever the date it reaches the mine.
            row["day"], row["trip"] = day, trip
        if sh:
            row["shift"] = sh
        rows.append(row)
        for k, v in r["waits"].items():
            agg[k] = agg.get(k, 0.0) + v

    cyc = [x["cycle_hours"] for x in rows]
    worst = max(agg.items(), key=lambda kv: kv[1]) if agg else (None, 0)
    return dict(
        date=day, subcontractor_id=only, rows=rows,
        no_time=sorted(set(no_time)), planned_all=len(out),
        dormant=not rows,
        reason=("No approved truck is due at the mine on this day."
                if not arrivals else
                "No truck from this company is due at the mine on this day."),
        elsewhere=[{"date": d, "trucks": n}
                   for d, n in sorted(elsewhere.items())][:6],
        summary={
            "trucks": len(rows),
            "hue": sum(1 for x in rows if x["route"] == "hue"),
            "ql49": sum(1 for x in rows if x["route"] == "ql49"),
            "mean_cycle": round(sum(cyc) / len(cyc), 1) if cyc else None,
            "worst_cycle": round(max(cyc), 1) if cyc else None,
            "over_48": sum(1 for c in cyc if c > 48),
            "wait_hours": round(sum(x["total_wait"] for x in rows), 1),
            "biggest_queue": worst[0],
            "biggest_queue_hours": round(worst[1], 1),
        })


@bp.get("/revision")
@login_required
def revision():
    day = request.args.get("date") or         (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    sh = (request.args.get("shift") or "").strip().upper()
    out = _revision_data(day, _req_sub_id(), sh if sh in SHIFT_HOURS else None)
    out["shift_mode"] = _shift_mode(day)
    out["shift"] = sh if sh in SHIFT_HOURS else ""
    return jsonify(**out)


def _figures_now():
    """Every planning figure in force, in one flat list, for freezing with a plan."""
    out = [{"key": p.key, "label": p.label, "value": p.value, "unit": p.unit,
            "group": p.group}
           for p in PlanSetting.query.order_by(PlanSetting.ordering).all()]
    for r in RouteLeg.query.order_by(RouteLeg.id).all():
        km = 0.0
        if r.points:
            km = sum(engine.haversine_km(r.points[i][0], r.points[i][1],
                                         r.points[i + 1][0], r.points[i + 1][1])
                     for i in range(len(r.points) - 1))
        out.append({"key": "leg:" + r.leg_key, "label": r.label or r.leg_key,
                    "value": str(r.speed), "unit": "km/h", "group": "speed",
                    "km": round(km, 1)})
    return out


@bp.post("/week/issue")
@login_required
def week_issue():
    """Freeze this week's plan as issued. The planner, or an admin.

    Issuing is a decision, not a save: from here the subcontractor works to
    these times and the revision is measured against them.

    It is deliberately NOT the manager's. The manager is a Vietnam-team
    position and approves the readiness list; the plan is issued by the control
    tower at Logistics Asia. Letting both issue would move that decision across
    a company boundary without anyone noticing it had moved.
    """
    if _role() not in ("planner", "admin"):
        return jsonify(error="Issuing the plan is the planner's. A manager approves "
                             "the readiness list; the plan is issued by Logistics Asia."), 403
    d = request.get_json(force=True, silent=True) or {}
    only = _req_sub_id(d)
    data = _week_data(d.get("start"), only, True)
    if not data["rows"]:
        return jsonify(error="There is nothing to issue for this week."), 400

    snap = PlanSnapshot(week_start=data["start"], subcontractor_id=only,
                        issued_by=current_user.username,
                        issued_at=datetime.utcnow(),
                        note=(d.get("note") or "").strip()[:300],
                        rows=data["rows"], figures=_figures_now())
    db.session.add(snap)
    db.session.commit()
    return jsonify(ok=True, id=snap.id, week_start=snap.week_start,
                   issued_by=snap.issued_by, issued_at=_fmt(snap.issued_at),
                   loops=len(data["rows"]))


def _issued_for(day, only):
    """The plan in force for a day: the newest snapshot whose week contains it.

    A company's own issued plan wins over the all-companies one; without either
    there is no promise to compare against, and this says so rather than
    inventing a baseline.
    """
    # A revision issued for this day is the newer promise and replaces the week
    # for it: that is what revising means. Company first, then all-companies.
    dq = PlanSnapshot.query.filter_by(day=day)
    for scope in ((only,) if only is not None else ()) + (None,):
        got = dq.filter_by(subcontractor_id=scope).order_by(
            PlanSnapshot.issued_at.desc()).first()
        if got:
            return got

    week = _week_start(day).strftime("%Y-%m-%d")
    q = PlanSnapshot.query.filter_by(week_start=week, day=None)
    mine = q.filter_by(subcontractor_id=only).order_by(
        PlanSnapshot.issued_at.desc()).first() if only is not None else None
    return mine or q.filter_by(subcontractor_id=None).order_by(
        PlanSnapshot.issued_at.desc()).first()


@bp.get("/week/issued")
@login_required
def week_issued():
    """What has been issued for a week, newest first."""
    start = _week_start(request.args.get("start")).strftime("%Y-%m-%d")
    out = []
    for s in PlanSnapshot.query.filter_by(week_start=start).order_by(
            PlanSnapshot.issued_at.desc()).all():
        sub = db.session.get(Subcontractor, s.subcontractor_id)             if s.subcontractor_id else None
        out.append({"id": s.id, "week_start": s.week_start,
                    "subcontractor_id": s.subcontractor_id,
                    "subcontractor": (sub.short or sub.name) if sub else "All companies",
                    "issued_by": s.issued_by, "issued_at": _fmt(s.issued_at),
                    "loops": len(s.rows or []), "note": s.note or ""})
    return jsonify(week_start=start, issued=out)


# The stops worth comparing. A shift at the mine that the corridor absorbs is
# noise; a shift still there at the port is the day costing you a cycle.
VARIANCE_POINTS = [
    ("arrive_mine", "at the mine"),
    ("cross_border", "crossing the border"),
    ("arrive_port", "at the port"),
    ("back", "back at the mine"),
]


def _mins(a, b):
    """b - a in whole minutes, or None if either side is missing."""
    if not a or not b:
        return None
    return int(round((datetime.strptime(b, "%Y-%m-%dT%H:%M")
                      - datetime.strptime(a, "%Y-%m-%dT%H:%M")).total_seconds() / 60))


@bp.get("/variance")
@login_required
def variance():
    """The revised day against the week that was issued.

    The week is the promise; the revision is the day as readiness now describes
    it. The difference between them is the list of factors the plan did not know
    about - which is the only reason to keep the two apart.

    The baseline is the ISSUED plan, read back from the snapshot. It cannot be
    recomputed here: the week is built from the same readiness rows the revision
    reads, so recomputing it would move the promise by exactly the amount the day
    moved and every difference would cancel to zero - a comparison that reports
    "as planned" however badly the day went. Measured against a frozen plan, a
    truck that moved, moved.
    """
    day = request.args.get("date") or         (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    only = _req_sub_id()

    rev = _revision_data(day, only)
    snap = _issued_for(day, only)
    if snap is None:
        return jsonify(
            date=day, subcontractor_id=only, rows=[], baseline=None,
            reason="No plan has been issued for this week, so there is nothing to "
                   "measure the day against. Issue the week first, on the Week tab.",
            summary={})

    sub = db.session.get(Subcontractor, snap.subcontractor_id)         if snap.subcontractor_id else None
    baseline = {"id": snap.id, "week_start": snap.week_start,
                "issued_by": snap.issued_by, "issued_at": _fmt(snap.issued_at),
                "scope": (sub.short or sub.name) if sub else "All companies",
                "loops": len(snap.rows or [])}

    # The baseline loop for a truck is the one it was to start THAT day.
    planned = {}
    for r in (snap.rows or []):
        if r.get("day") == day and (only is None or r.get("sub_id") == only):
            planned.setdefault(r["plate"], r)

    rows, agg = [], {}
    for r in rev["rows"]:
        p = planned.pop(r["plate"], None)
        if not p:
            rows.append({"plate": r["plate"], "sub": r["sub"], "status": "unplanned",
                         "revised": r["t"], "planned": None, "delta": {},
                         "cycle_delta": None, "cycle_hours": r["cycle_hours"],
                         "waits": {}})
            continue
        delta = {k: _mins(p["t"].get(k), r["t"].get(k)) for k, _ in VARIANCE_POINTS}
        waits = {}
        for k in set(list(p["waits"].keys()) + list(r["waits"].keys())):
            d = round(r["waits"].get(k, 0.0) - p["waits"].get(k, 0.0), 2)
            if d:
                waits[k] = d
                agg[k] = agg.get(k, 0.0) + d
        rows.append({
            "plate": r["plate"], "sub": r["sub"],
            "status": "moved" if any(delta.values()) else "as planned",
            "planned": p["t"], "revised": r["t"], "delta": delta,
            "cycle_hours": r["cycle_hours"],
            "cycle_delta": round(r["cycle_hours"] - p["cycle_hours"], 1),
            "waits": waits,
        })

    # Whatever is left was in the plan and is not on the day's sheet.
    for plate, p in planned.items():
        rows.append({"plate": plate, "sub": p["sub"], "status": "missing",
                     "planned": p["t"], "revised": None, "delta": {},
                     "cycle_delta": None, "cycle_hours": None, "waits": {}})

    back = [r["delta"].get("back") for r in rows
            if r["status"] == "moved" and r["delta"].get("back") is not None]
    worst = max(agg.items(), key=lambda kv: abs(kv[1])) if agg else (None, 0)
    moved = [r for r in rows if r["status"] == "moved"]
    return jsonify(
        date=day, subcontractor_id=only, rows=rows, baseline=baseline,
        summary={
            "compared": sum(1 for r in rows if r["status"] in ("moved", "as planned")),
            "moved": len(moved),
            "as_planned": sum(1 for r in rows if r["status"] == "as planned"),
            "unplanned": sum(1 for r in rows if r["status"] == "unplanned"),
            "missing": sum(1 for r in rows if r["status"] == "missing"),
            "mean_back": int(round(sum(back) / len(back))) if back else 0,
            "worst_back": (max(back, key=abs) if back else 0),
            # Named rather than left to be inferred: this is the answer to
            # "what did we miss", and it should not need arithmetic to read.
            "factor": (worst[0] or "").replace("_", " "),
            "factor_hours": round(worst[1], 1),
        })


# Until the real driver numbers are loaded against each truck (Truck.phone, set
# on the fleet page), every row falls back to this one. Marked as a placeholder
# in the payload so the screen can say so rather than implying it reached a driver.
DEFAULT_DRIVER_PHONE = "+66817916147"

# A corridor timed in gates and queues does not run to the minute. Inside an hour
# either side of the plan a truck is running to plan; outside it, it is early or
# it is late, and somebody should know which.
ON_TIME_MINUTES = 60


# The corridor as four places, seen twice: loaded on the way out, empty on the
# way home. Each entry is (key, label, the plan field that promises it, the
# geofence role that proves it, which edge of the visit counts).
# Every event the planner times on the loaded run (user 2026-09-19), in journey
# order: (key, label, plan field, zone role, which edge of the visit). The
# Monitor used to show the four arrivals - a tenth of what the plan says. An
# exit edge reads the same matched visit as its arrival, so "Leaves mine" is
# the mine visit's exit and "Crosses" is the border visit's exit. Load is its
# own zone (XPPL Loading area). Unload has no zone that marks it, so its
# actual is never GPS-confirmed: it shows the plan and an estimate, honestly
# grey, rather than a time nobody measured.
LOC_FH = [
    ("mine",   "At mine",     "arrive_mine",   "xppl",    "enter"),
    ("load",   "Load",        "load_start",    "loading", "enter"),
    ("leave",  "Leaves mine", "load_end",      "xppl",    "exit"),
    ("border", "At border",   "arrive_border", "border",  "enter"),
    ("cross",  "Crosses",     "cross_border",  "border",  "exit"),
    # A Ngo Warehouse, 8 km past the border (22/09/2026): where Mine : A Ngo
    # ends and A Ngo : Chan May begins. Not planned by the corridor planner,
    # so an actual with no promise; a truck whose route skips it shows "not
    # on route" here.
    ("ango",     "At A Ngo",     "arrive_ango", "ango",   "enter"),
    ("ango_out", "Leaves A Ngo", "ango_end",    "ango",   "exit"),
    ("ql49",   "Enters QL49", "ql49_in",       "ql49",    "enter"),
    ("port",   "At port",     "arrive_port",   "port",    "enter"),
    ("unload", "Unloads",     "unload_start",  None,      None),
]
# Going home the plan times only the two ends. The middle two are real places a
# truck passes and GPS sees, so they are shown with an actual and no promise
# rather than left off the board.
LOC_BH = [
    ("port",   "Leaves port",  "depart_port", "port",   "exit"),
    ("ql49",   "QL49",         None,          "ql49",   "enter"),
    ("ango",   "A Ngo",        "back_ango",   "ango",   "enter"),
    ("border", "Border",       None,          "border", "enter"),
    ("mine",   "Back at mine", "back",        "xppl",   "enter"),
]


# The path a truck runs when nothing says otherwise: the corridor, mine to port.
DEFAULT_PATH = ("xppl", "loading", "border", "ql49", "port")


def _match_cycle(vs, roles):
    """Which visit is this cycle's actual at each place - anchored at the mine
    and walked forward in the order the truck runs.

    vs: one truck's visits in the day's window, any order.
    -> {("fh"|"bh", role): visit}

    The old matcher took, for each place, the first visit in the window. On
    18/09/2026 that read a truck's QL49 at 03:45 and port at 14:07 - the loop
    it had just finished - as this cycle's actuals, 39 hours "early", while
    its mine arrival for this cycle had not happened yet. A place cannot be
    reached before the place before it.

    So: the loaded run starts at the first MINE visit in the window. No mine
    visit, no actuals - everything downstream stays an estimate, because
    whatever visits there are belong to the previous loop. From the mine, the
    port is the first port visit after it; border and QL49 are the first
    visits at those places after the previous matched stop and before that
    port (a blind or missing stop is skipped, not guessed). The run home
    starts at that port visit's exit and walks the same way back to the mine.
    """
    return _match_route(vs, roles, DEFAULT_PATH)


def _match_route(vs, roles, path):
    """_match_cycle for any route (22/09/2026): the same walk, along the
    truck's own stops. `path` is the route's roles in order - its first stop
    starts the run the way the mine does, its last ends it the way the port
    does, and the run home walks the stops between back to the first. The
    loading area sits inside the mine's stay, so it never moves the cursor
    and is not walked on the way home. For DEFAULT_PATH this is exactly the
    corridor walk above.
    """
    vs = sorted(vs, key=lambda v: v["enter"])

    def first_at(role, after=None, before=None, strict=False):
        aid = roles.get(role)
        if aid is None:
            return None
        for v in vs:
            if v["anchor_id"] != aid:
                continue
            if after is not None and (v["enter"] <= after if strict else v["enter"] < after):
                continue
            if before is not None and v["enter"] >= before:
                continue
            return v
        return None

    out = {}
    path = list(path or ())
    if len(path) < 2:
        return out
    start_role, end_role = path[0], path[-1]
    start = first_at(start_role)
    if start is None:
        return out
    out[("fh", start_role)] = start
    end = first_at(end_role, start["enter"], strict=True)
    limit = end["enter"] if end else None
    cursor = start["enter"]
    for role in path[1:-1]:
        # The loading area lies INSIDE the mine, so the ping that opens the
        # mine's visit can open the loading area's at the same instant; a
        # strictly-later start would miss it (20H01397, 22/09/2026).
        v = first_at(role, cursor, limit, strict=(role != "loading"))
        if v:
            out[("fh", role)] = v
            if role != "loading":
                cursor = v["enter"]
    if end is None:
        return out
    out[("fh", end_role)] = end
    out[("bh", end_role)] = end
    cursor = end.get("exit") or end["enter"]
    for role in [r for r in reversed(path[:-1]) if r != "loading"]:
        v = first_at(role, cursor, strict=True)
        if v:
            out[("bh", role)] = v
            cursor = v["enter"]
    return out


def _applies(leg, role, edge, path):
    """Whether this event is on this route at all.

    Loaded run: a place on the route. Unloads (no role) belongs to the port.
    Run home: it leaves from the route's last stop - only its exit is on the
    way home, and only when that stop is the port, the one column that says
    so - then passes the stops before it, the loading area aside."""
    path = list(path or DEFAULT_PATH)
    if leg == "fh":
        return (role in path) if role else ("port" in path)
    if role == path[-1]:
        return role == "port" and edge == "exit"
    return role in path[:-1] and role != "loading"


def _route_paths(day=None):
    """{normalised plate: its route's roles in order} for trucks whose route
    names at least two places the GPS can recognise. Anything else runs the
    corridor.

    With a run day, the route is the one declared for that day
    (_day_route_ids); without, the fleet's standing route."""
    by_id = {a.id: a.role for a in Anchor.query.all() if a.role and a.retired_at is None}
    seqs = {}
    for r in _Route.query.all():
        path = [by_id[i] for i in (r.sequence or []) if i in by_id]
        if len(path) >= 2:
            seqs[r.id] = tuple(path)
    return {k: seqs[rid] for k, rid in _day_route_ids(day).items() if rid in seqs}


IDLE_RADIUS_M = 150      # still "here" while the fixes scatter within this
IDLE_SPEED_KMH = 3.0     # a fix below this is standing; GPS drifts a little


def _idle_since(pings):
    """When a truck stopped moving, from its recent pings, or None if the
    latest ping shows it moving.

    `pings` are (dt, lat, lng, speed) in time order. The run is walked back
    from the last ping while each earlier one is also standing and within
    IDLE_RADIUS_M of where the truck is now; the earliest of those is when it
    stopped. Positions arrive every 5-30 minutes, so "since" is that coarse -
    a truck that stopped between two pulls is idle from the first pull that
    saw it still.
    """
    if not pings:
        return None
    last = pings[-1]
    if (last[3] or 0.0) > IDLE_SPEED_KMH:
        return None
    since = last[0]
    for dt, lat, lng, spd in reversed(pings[:-1]):
        if (spd or 0.0) > IDLE_SPEED_KMH:
            break
        if engine.haversine_km(lat, lng, last[1], last[2]) * 1000.0 > IDLE_RADIUS_M:
            break
        since = dt
    return since



@bp.get("/map")
@login_required
def map_data():
    """Every truck's last position, for the corridor map.

    The map opens on the corridor - geofences and route legs with a margin,
    the `box` - and a truck beyond it is marked as outside and drawn where
    it is; the map is free to pan there. Green is a truck whose plan has started
    (seen at a checkpoint since its planned mine arrival), red is planned
    but pending start, and off-plan trucks carry their own colour.
    """
    if "monitor" not in _views():
        return jsonify(error="Not your view"), 403
    day = request.args.get("date") or (
        datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    try:
        _day_bounds(day)
    except ValueError:
        return jsonify(error="Bad date: %s" % day), 400

    lats, lngs = [], []
    for a in Anchor.query.all():
        for p in (a.polygon or []):
            lats.append(float(p[0]))
            lngs.append(float(p[1]))
    for leg in RouteLeg.query.all():
        for p in (leg.points or []):
            lats.append(float(p[0]))
            lngs.append(float(p[1]))
    if not lats:
        return jsonify(error="No corridor is configured yet"), 500
    pad = 0.12
    box = {"s": min(lats) - pad, "n": max(lats) + pad,
           "w": min(lngs) - pad, "e": max(lngs) + pad}

    snap = _issued_for(day, None)
    plan = {}
    if snap is not None:
        for r in (snap.rows or []):
            if r.get("day") == day:
                plan.setdefault(engine.norm_plate(r["plate"]), r)

    # A run has started when the truck has REACHED ITS FIRST STOP - the mine,
    # or A Ngo for a route that begins there (user 22/09/2026). Being seen at
    # QL49 on the way home used to count, which painted tomorrow's truck
    # green tonight. Only the day's window is read: a visit older than that
    # cannot start this run.
    visits, roles = _visits_and_roles(since=_day_bounds(day)[0] - timedelta(days=1))
    arrivals = {}
    for v in visits:
        if v.get("enter"):
            arrivals.setdefault((engine.norm_plate(v["plate"]), v["anchor_id"]), []).append(v["enter"])
    # What the Monitor shows counts too (23/09/2026): a time the monitoring
    # team typed in for a truck whose GPS is dead is an arrival like any
    # other, and the map should not keep it red.
    stamped = actuals.stamps_for(day)

    # Ping times are local (see gps_ingest), so the freshness clock is too.
    fresh_after = datetime.utcnow() + LOCAL_OFFSET - GPS_MAX_AGE
    last, recent = {}, {}
    for g in (_own_pings(GpsPing.query.filter(GpsPing.dt >= fresh_after))
              .order_by(GpsPing.dt).all()):
        k = engine.norm_plate(g.plate)
        last[k] = g
        recent.setdefault(k, []).append((g.dt, g.lat, g.lng, g.speed or 0.0))
    now_local = datetime.utcnow() + LOCAL_OFFSET

    trucks, unseen = [], []
    # A company login is handed its own trucks' positions and nothing else -
    # the same fleet rule as the Fleet page (fleet_scope).
    from .fleet_scope import visible_keys
    mine = visible_keys(current_user)
    for t in Truck.query.order_by(Truck.plate).all():
        if (t.status or "") == "deactivated":
            continue
        k = engine.norm_plate(t.plate)
        if mine is not None and k not in mine:
            continue
        p = plan.get(k)
        started = False
        if p is not None:
            try:
                am = datetime.strptime((p.get("t") or {}).get("arrive_mine"),
                                       "%Y-%m-%dT%H:%M")
                # At its first stop since shortly before it was due there.
                first_role = p.get("start_role") or "xppl"
                first = roles.get(first_role)
                seen = list(arrivals.get((k, first), []))
                st = stamped.get((k, "fh", first_role, "enter"))
                if st is not None:
                    seen.append(st)
                started = any(e >= am - timedelta(hours=6) for e in seen)
            except (TypeError, ValueError):
                started = False
        g = last.get(k)
        if g is None:
            unseen.append({"plate": t.plate, "planned": p is not None,
                           "started": started})
            continue
        lat, lng = float(g.lat), float(g.lng)
        outside = not (box["s"] <= lat <= box["n"]
                       and box["w"] <= lng <= box["e"])
        since = _idle_since(recent.get(k, []))
        trucks.append({
            # The provider's address and how long the truck has stood still
            # (user 22/09/2026): idle since the first of the run of pings at
            # this spot with no speed, measured to now.
            "address": getattr(g, "address", "") or "",
            "idle_since": since.strftime("%Y-%m-%d %H:%M") if since else None,
            "idle_min": int((now_local - since).total_seconds() // 60) if since else None,
            "plate": t.plate, "driver": t.driver or "",
            "sub": (p or {}).get("sub") or "",
            # Where it really is (22/09/2026): the map is free to pan there
            # now. `outside` still says it is off the corridor.
            "lat": lat, "lng": lng,
            "outside": outside,
            "seen_at": g.dt.strftime("%Y-%m-%d %H:%M"),
            "planned": p is not None, "started": started,
        })
    return jsonify(date=day, box=box, trucks=trucks, unseen=unseen,
                   issued=snap is not None)


@bp.post("/track/remark")
@login_required
def track_remark():
    """The monitor team's note on one truck for one day - the handover lives
    in the row, not in a chat. One note per (day, truck); newest writer wins
    and is named on it."""
    if "monitor" not in _views():
        return jsonify(error="Not your view"), 403
    if _role() in ("subcontractor", "spectator"):
        return jsonify(error="The Monitor is view-only for this login"), 403
    d = request.get_json(force=True, silent=True) or {}
    day = (d.get("date") or "").strip()
    key = engine.norm_plate((d.get("plate") or "").strip())
    if not day or not key:
        return jsonify(error="date and plate are required"), 400
    try:
        _day_bounds(day)
    except ValueError:
        return jsonify(error="Bad date: %s" % day), 400
    m = MonitorRemark.query.filter_by(day=day, key=key).first()
    if m is None:
        m = MonitorRemark(day=day, key=key)
        db.session.add(m)
    m.text = (d.get("text") or "").strip()[:300]
    m.by = current_user.username
    m.at = datetime.utcnow()
    _act("edit", "Monitor remark on %s (%s): %s"
         % (key, _dmy(day), m.text or "(cleared)"))
    db.session.commit()
    return jsonify(ok=True, key=key, text=m.text, by=m.by, at=_fmt(m.at))


@bp.post("/track/actual")
@login_required
def track_actual():
    """A person's actual time for one Monitor cell (22/09/2026).

    The monitoring team and admins may type one in where the GPS missed it
    or got it wrong - a time the driver phoned in, a border crossing the box
    slept through. It is stored as a stamp with the person's name, shown
    with a mark, and the GPS job never writes over it. Clearing removes only
    a typed time; a GPS time is left as it is."""
    if _role() not in ("monitor", "admin"):
        return jsonify(error="Only the monitoring team or an admin may enter a time"), 403
    d = request.get_json(force=True, silent=True) or {}
    day = (d.get("date") or "").strip()
    key = engine.norm_plate((d.get("plate") or "").strip())
    leg = (d.get("leg") or "").strip()
    cell = (d.get("cell") or "").strip()
    try:
        _day_bounds(day)
    except ValueError:
        return jsonify(error="Bad date: %s" % day), 400
    if not key or leg not in ("fh", "bh"):
        return jsonify(error="plate and leg are required"), 400
    spec = {k: (r, e) for k, _l, _f, r, e in (LOC_FH if leg == "fh" else LOC_BH)}
    if cell not in spec:
        return jsonify(error="unknown cell %s" % cell), 400
    role, edge = spec[cell]
    if role is None:
        leg, role, edge = actuals.MANUAL_ONLY[(leg, cell)]
    raw = (d.get("at") or "").strip()
    at = None
    if raw:
        try:
            at = datetime.strptime(raw, "%Y-%m-%dT%H:%M")
        except ValueError:
            return jsonify(error="a time reads YYYY-MM-DDTHH:MM"), 400
    s = actuals.set_manual(day, key, leg, role, edge, at, current_user.username)
    _act("edit", "Monitor actual %s %s/%s for %s (%s): %s"
         % (key, leg, cell, _dmy(day), current_user.username,
            at.strftime("%d/%m %H:%M") if at else "(cleared)"))
    # set_manual committed the stamp before the line above was queued; without
    # this the activity line was rolled back and the feed showed nothing.
    db.session.commit()
    return jsonify(ok=True, plate=key, leg=leg, cell=cell,
                   at=s.at.strftime("%Y-%m-%dT%H:%M") if s else None,
                   by=(s.by if s else ""))


@bp.get("/track")
@login_required
def track():
    """Every truck, place by place: what the plan said and what happened.

    Where a place has not been reached yet the actual is an ESTIMATE, marked as
    one: the plan carried forward by however late the truck already is, or - for
    a truck still on the road with nothing confirmed - the distance left to the
    mine over the planner's own empty-running speed.
    """
    day = request.args.get("date") or \
        (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    only = _req_sub_id()

    snap = _issued_for(day, only)
    if snap:
        plan_rows = [r for r in (snap.rows or [])
                     if only is None or r.get("sub_id") == only]
        source = "issued %s by %s" % (_fmt(snap.issued_at), snap.issued_by or "?")
        issued = True
    else:
        # It used to fall back to a live revision here, which broke rule 2: the
        # monitor was scoring trucks against a plan nobody had committed to, and
        # one that moves with the day, so it reported trucks "missed" that were
        # never promised for it. Nothing is issued, so there is nothing to
        # measure against, and this says so.
        plan_rows = []
        source = None
        issued = False

    # A sheet is filed the day BEFORE the trucks run, so the board's date and the
    # loop's date are rarely the same. Match a truck to the first loop it starts
    # on or after this date.
    by_plate = {}
    for r in sorted(plan_rows, key=lambda x: x["t"]["arrive_mine"]):
        if r["day"] < day:
            continue
        by_plate.setdefault(r["plate"], r)

    due = _lists_for_run_day(day, only)
    dl = due[0] if due else None
    listed = []
    if due:
        listed = [r.plate for r in
                  DailyListRow.query.filter(
                      DailyListRow.list_id.in_([x.id for x in due]),
                      DailyListRow.state == "approved")
                  .order_by(DailyListRow.plate).all()]
    sub = db.session.get(Subcontractor, only) if only else None
    sub_short = (sub.short or sub.name) if sub else ""

    phones = {engine.norm_plate(t.plate): (t.phone or "").strip()
              for t in Truck.query.all()}

    # The actuals are READ, not worked out (22/09/2026): the GPS job stamps
    # each one once, after every pull, and a stamped time is permanent. This
    # page no longer rebuilds a single visit.
    roles = geofence.roles()
    lo, _hi = _day_bounds(day)
    seen_anchor = actuals.seen_anchor_ids()
    stamped = actuals.stamps_for(day)
    by_hand = actuals.stamped_by(day)
    paths = _route_paths(day)

    # Only for the "on the road" estimate of a truck with nothing stamped yet:
    # where each truck last was, in this run's window. Columns, not objects.
    last_ping = {}
    for pl, dt, la, ln in (_own_pings(db.session.query(GpsPing.plate, GpsPing.dt,
                                                       GpsPing.lat, GpsPing.lng)
                                      .filter(GpsPing.dt >= lo, GpsPing.dt <= lo + CYCLE_SPAN))
                           .order_by(GpsPing.dt).all()):
        last_ping[engine.norm_plate(pl)] = _Ping(pl, dt, la, ln)

    home = RouteLeg.query.filter_by(leg_key="mine_border").first()
    to_mine = list(reversed(home.points or [])) if home else []
    empty = RouteLeg.query.filter_by(leg_key="port_mine").first()
    empty_kmh = (empty.speed if empty and empty.speed else 40.0)

    # Stamps and pings are on the LOCAL clock already (gps_ingest stores
    # UTC+7); shifting them again showed a 22:14 arrival as 05:14 next day
    # and made every delay seven hours worse (22/09/2026).
    iso = lambda d: d.strftime("%Y-%m-%dT%H:%M") if d else None
    blind = set()
    for _k, _l, _p, role, _e in LOC_FH + LOC_BH:
        if role is None:                 # timed by the plan, marked by no zone (Unload)
            continue
        aid = roles.get(role)
        if aid is None or aid not in seen_anchor:
            blind.add(role)

    # Only what the planner assigned. The approved list is wider than the plan -
    # a truck with no arrival time is approved but cannot be planned, and the
    # planner did not send it anywhere. Watching it here asks the monitoring
    # team to chase a truck nobody dispatched, and marks it late against a time
    # that was never promised.
    not_planned = sorted(set(listed) - set(by_plate.keys()))
    rows = []
    _droutes = _day_route_ids(day)
    _troutes = {x.id: x.name for x in _Route.query.all()}
    for plate in sorted(by_plate.keys()):
        p = by_plate.get(plate)
        plan = (p or {}).get("t") or {}
        pkey = engine.norm_plate(plate)
        path = paths.get(pkey, DEFAULT_PATH)

        # Mine first, as the stamps were made - see actuals and _match_cycle.
        # Until the mine is stamped every later place is an estimate.
        def pick(role, edge, leg):
            if role is None:
                # Unloads: no zone marks it, only a person can (see actuals).
                return stamped.get((pkey, leg, "unload", "enter"))
            return stamped.get((pkey, leg, role, edge))

        def who(role, edge, leg):
            return by_hand.get((pkey, leg, role or "unload", edge or "enter"), "")

        last_seen = None
        for key, label, field, role, edge in LOC_FH + LOC_BH:
            leg = "fh" if (key, label, field, role, edge) in LOC_FH else "bh"
            got = pick(role, edge, leg)
            if got:
                last_seen = {"place": label, "leg": leg, "at": iso(got)}

        # Nothing confirmed yet, but pinging on the road: the distance left says
        # more than the plan does.
        enroute = None
        if last_seen is None:
            g = last_ping.get(engine.norm_plate(plate))
            if g is not None and to_mine:
                km = engine.remaining_km_along_route(to_mine, g.lat, g.lng)
                if km is not None:
                    enroute = {"at": iso(g.dt), "km_to_mine": round(km, 1),
                               "eta": iso(g.dt + timedelta(hours=km / empty_kmh))}

        # Walked in the order the truck runs, carrying the delay forward: an hour
        # lost at the border is still lost at the port. Confirmed times reset it,
        # because the corridor's gates can absorb a delay as easily as create one.
        drift = [0]

        def cells(spec, leg):
            out = []
            for key, label, field, role, edge in spec:
                if not _applies(leg, role, edge, path):
                    # Not a place this truck's route goes. Nothing is
                    # estimated for it and nothing carries through it.
                    out.append({"key": key, "label": label, "plan": None,
                                "actual": None, "estimate": None, "delay": None,
                                "blind": False, "na": True})
                    continue
                got = pick(role, edge, leg)
                planned = plan.get(field) if field else None
                cell = {"key": key, "label": label, "plan": planned,
                        "actual": iso(got), "estimate": None, "delay": None,
                        "blind": role in blind, "by": who(role, edge, leg)}
                if got and planned:
                    d = _mins(planned, iso(got))
                    cell["delay"] = d
                    if d is not None:
                        drift[0] = d
                elif not got and planned:
                    if enroute and leg == "fh" and key == "mine":
                        cell["estimate"] = enroute["eta"]
                        cell["delay"] = _mins(planned, enroute["eta"])
                        if cell["delay"] is not None:
                            drift[0] = cell["delay"]
                    else:
                        cell["estimate"] = (datetime.strptime(planned, "%Y-%m-%dT%H:%M")
                                            + timedelta(minutes=drift[0])
                                            ).strftime("%Y-%m-%dT%H:%M")
                        cell["delay"] = drift[0]
                out.append(cell)
            return out

        # Each leg's cells in that leg's own journey order. The page draws the
        # columns from `locations[leg]`, so the two legs no longer have to share
        # a key set - the loaded run has eight events, the run home four.
        def by_column(spec_cells):
            return list(spec_cells)

        phone = phones.get(engine.norm_plate(plate)) or ""
        rows.append({
            "plate": plate, "sub": (p or {}).get("sub") or sub_short,
            "phone": phone or DEFAULT_DRIVER_PHONE,
            "phone_known": bool(phone),
            "planned": bool(p), "route": (p or {}).get("route"),
            # The route the truck is declared onto for THIS day (else its
            # fleet route), which is not the same thing as "route" above -
            # that one is the way home the corridor planner picked, hue or
            # ql49. Named apart so neither can be read as the other.
            "route_name": _troutes.get(_droutes.get(engine.norm_plate(plate)), ""),
            "cycle_hours": (p or {}).get("cycle_hours"),
            "fh": by_column(cells(LOC_FH, "fh")),
            "bh": by_column(cells(LOC_BH, "bh")),
            "last_seen": last_seen, "enroute": enroute, "drift": drift[0],
        })

    moving = [r for r in rows if r["last_seen"] or r["enroute"]]
    running_late = [r for r in rows if (r["drift"] or 0) > ON_TIME_MINUTES]
    running_early = [r for r in rows if (r["drift"] or 0) < -ON_TIME_MINUTES]
    remarks = {m.key: {"text": m.text or "", "by": m.by or "",
                       "at": _fmt(m.at) if m.at else ""}
               for m in MonitorRemark.query.filter_by(day=day).all()}
    # The team's remarks are its own notes, often about the company itself:
    # a company login does not get them (16/11/2026).
    hide_remarks = _role() == "subcontractor"
    if hide_remarks:
        remarks = {}
    return jsonify(
        date=day, subcontractor_id=only, source=source, issued=issued,
        remarks=remarks, hide_remarks=hide_remarks,
        # Look, do not touch: a company login and a spectator write nothing here.
        read_only=_role() in ("subcontractor", "spectator"),
        # Who may type an actual time into a cell (right-click on the Monitor).
        may_edit_actual=_role() in ("monitor", "admin"),
        # The page draws one table per route, in the order routes were made.
        route_order=[x.name for x in _Route.query.order_by(_Route.id).all()],
        # Named rather than dropped: approved, not dispatched, and the reason is
        # almost always a missing arrival time on the sheet.
        not_planned=not_planned, not_planned_count=len(not_planned),
        locations={"fh": [{"key": k, "label": l} for k, l, _f, _r, _e in LOC_FH],
                   "bh": [{"key": k, "label": l} for k, l, _f, _r, _e in LOC_BH]},
        blind=sorted(blind), rows=rows, on_time_minutes=ON_TIME_MINUTES,
        summary={
            "trucks": len(rows),
            "planned": sum(1 for r in rows if r["planned"]),
            "moving": len(moving),
            "on_the_road": sum(1 for r in rows if r["enroute"]),
            "not_seen": sum(1 for r in rows if not r["last_seen"] and not r["enroute"]),
            "late": len(running_late),
            "early": len(running_early),
            "worst_late": max([r["drift"] for r in running_late] or [0]),
            "home": sum(1 for r in rows if r["bh"][0]["actual"]),
        })


WEEK_COLS = [
    ("Company", "sub", 14), ("Truck", "plate", 13), ("Loop", "loop", 6),
    ("Dispatched by", "source", 14),
    ("Arrive mine", "arrive_mine", 15), ("Load start", "load_start", 15),
    ("Load end", "load_end", 15), ("Arrive border", "arrive_border", 15),
    ("Cross border", "cross_border", 15), ("Reach QL49", "ql49_arrive", 15),
    ("Enter QL49", "ql49_in", 15), ("Arrive port", "arrive_port", 15),
    ("Unload start", "unload_start", 15), ("Unload end", "unload_end", 15),
    ("Depart port", "depart_port", 15), ("Back at mine", "back", 15),
    ("Road home", "route", 11), ("Cycle (h)", "cycle_hours", 10),
    ("Waiting (h)", "total_wait", 11),
    ("Wait: mine bay", "mine_queue", 14), ("Wait: border", "border_gate", 13),
    ("Wait: QL49 in", "ql49_gate", 13), ("Wait: port", "port_queue", 12),
    ("Wait: QL49 out", "ql49_out_gate", 14),
]


@bp.get("/revision.xlsx")
@login_required
def revision_export():
    """One revised day as a workbook - the revision as it stands RIGHT NOW,
    issued or not. The title says which, because a working revision and a
    commitment support different conversations."""
    only = _req_sub_id()
    day = request.args.get("date") or (
        datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    try:
        _day_bounds(day)
    except ValueError:
        return jsonify(error="Bad date: %s" % day), 400
    sh = (request.args.get("shift") or "").strip().upper()
    sh = sh if sh in SHIFT_HOURS else None
    data = _revision_workbook(day, only, current_user.username, sh)
    if data is None:
        return jsonify(error="There is no revised plan for %s%s to export."
                             % (_dmy(day), (" " + sh) if sh else "")), 404
    sub = db.session.get(Subcontractor, only) if only else None
    fname = _plan_file_name(day, sh, (sub.short or sub.name) if sub else None)
    return Response(data,
                    mimetype="application/vnd.openxmlformats-officedocument."
                             "spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="%s"' % fname})


def _revision_workbook(day, only, by, shift=None):
    """The Revision workbook as bytes, or None when the day has no revised plan.

    One builder for the download button and for the draft email sent on Issue
    (09/11/2026), so the file mailed is the file the page gives.
    """
    import io
    import openpyxl
    from openpyxl.styles import Font, Alignment

    d = _revision_data(day, only, shift)
    if not d["rows"]:
        return None
    who = "All companies"
    if only:
        s = db.session.get(Subcontractor, only)
        who = (s.short or s.name) if s else str(only)
    snap = _issued_for(day, only)
    if shift:
        # A shift's file says whether THAT shift was issued (24/11/2026): the
        # PM file read "Issued 23/11 16:12" - the AM issue - before PM was.
        snap = next((x for x in PlanSnapshot.query.filter_by(day=day, subcontractor_id=only)
                     .order_by(PlanSnapshot.issued_at.desc()).all()
                     if (x.shift or "") == shift), None)
    issued_line = (("%sIssued %s%s" % ((shift + " shift: ") if shift else "",
                                       _fmt(snap.issued_at) or "",
                    (" by " + snap.issued_by)
                    if getattr(snap, "issued_by", "") else ""))
                   if snap is not None else
                   "%sNOT ISSUED YET — a working revision, not a commitment"
                   % ((shift + " shift ") if shift else ""))

    dt = lambda v: datetime.strptime(v, "%Y-%m-%dT%H:%M") if v else None
    head = Font(bold=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Revision"
    ws.append(["Revised plan for %s%s — %s — local time (UTC+7)"
               % (_dmy(day), (" %s shift" % shift) if shift else "", who)])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append([issued_line + " · exported %s by %s"
               % ((datetime.utcnow() + LOCAL_OFFSET).strftime("%d/%m/%Y %H:%M"),
                  by)])
    ws["A2"].font = Font(italic=True, size=9)
    ws.append([c[0] for c in WEEK_COLS])
    for c in ws[3]:
        c.font = head
        c.alignment = Alignment(horizontal="center")
    for r in d["rows"]:
        line = []
        for _, key, _w in WEEK_COLS:
            if key == "source":
                line.append("plan" if r["from_plan"] else "readiness")
            elif key == "route":
                line.append("Hue" if r["route"] == "hue" else "QL49")
            elif key in r:
                line.append(r[key])
            elif key in r["t"]:
                line.append(dt(r["t"][key]))
            else:
                line.append(round(r["waits"].get(key, 0.0), 2))
        ws.append(line)
    for i, (_lbl, key, w) in enumerate(WEEK_COLS, 1):
        col = openpyxl.utils.get_column_letter(i)
        ws.column_dimensions[col].width = w
        if key in ("arrive_mine", "load_start", "load_end", "arrive_border",
                   "cross_border", "ql49_arrive", "ql49_in", "arrive_port",
                   "unload_start", "unload_end", "depart_port", "back"):
            for cell in ws[col][3:]:
                cell.number_format = "ddd dd/mm/yyyy hh:mm"
    ws.freeze_panes = "E4"
    ws.auto_filter.ref = "A3:%s%d" % (
        openpyxl.utils.get_column_letter(len(WEEK_COLS)), 3 + len(d["rows"]))

    ws2 = wb.create_sheet("Figures used")
    ws2.append(["Every number below is in force NOW - what this revision was "
                "computed from."])
    ws2["A1"].font = Font(italic=True)
    ws2.append([])
    ws2.append(["Figure", "Value", "Unit", "Group"])
    for c in ws2[3]:
        c.font = head
    for p in PlanSetting.query.order_by(PlanSetting.ordering).all():
        ws2.append([p.label, p.value, p.unit, p.group])
    for col, w in zip("ABCD", (42, 14, 10, 12)):
        ws2.column_dimensions[col].width = w

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


@bp.get("/week.xlsx")
@login_required
def week_export():
    """The week as a workbook: the plan, the day totals, and the figures it was
    computed from.

    The figures travel WITH the plan on purpose. This file is what a company is
    sent and what a revised plan is later compared against, and a comparison
    against a plan whose assumptions were not written down cannot say which
    factor moved.
    """
    import io
    import openpyxl
    from openpyxl.styles import Font, Alignment

    only = _req_sub_id()
    d = _week_data(request.args.get("start"), only,
                   request.args.get("roll", "1") != "0")
    who = "All companies"
    if only:
        s = db.session.get(Subcontractor, only)
        who = (s.short or s.name) if s else str(only)

    dt = lambda v: datetime.strptime(v, "%Y-%m-%dT%H:%M") if v else None
    head = Font(bold=True)
    wb = openpyxl.Workbook()

    ws = wb.active
    ws.title = "Plan"
    ws.append(["Dispatch plan  %s to %s  -  %s  -  local time (UTC+7)"
               % (_dmy(d["start"]), _dmy(d["end"]), who)])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append([])
    ws.append([c[0] for c in WEEK_COLS])
    for c in ws[3]:
        c.font = head
        c.alignment = Alignment(horizontal="center")
    for r in d["rows"]:
        line = []
        for _, key, _w in WEEK_COLS:
            if key == "source":
                line.append("plan" if r["from_plan"] else "readiness")
            elif key == "route":
                line.append("Hue" if r["route"] == "hue" else "QL49")
            elif key in r:
                line.append(r[key])
            elif key in r["t"]:
                line.append(dt(r["t"][key]))
            else:
                # An explicit 0 rather than a blank: this file gets diffed
                # against a revised plan, and "no wait" must not read as
                # "not recorded".
                line.append(round(r["waits"].get(key, 0.0), 2))
        ws.append(line)
    for i, (_lbl, key, w) in enumerate(WEEK_COLS, 1):
        col = openpyxl.utils.get_column_letter(i)
        ws.column_dimensions[col].width = w
        if key in ("arrive_mine", "load_start", "load_end", "arrive_border",
                   "cross_border", "ql49_arrive", "ql49_in", "arrive_port",
                   "unload_start", "unload_end", "depart_port", "back"):
            for cell in ws[col][3:]:
                cell.number_format = "ddd dd/mm/yyyy hh:mm"
    ws.freeze_panes = "E4"
    ws.auto_filter.ref = "A3:%s%d" % (
        openpyxl.utils.get_column_letter(len(WEEK_COLS)), 3 + len(d["rows"]))

    ws2 = wb.create_sheet("By day")
    ws2.append(["Date", "Day", "Trucks", "First dispatch", "Issued by plan",
                "Mean cycle (h)", "Worst (h)", "Over 48 h", "Via Hue", "Via QL49",
                "Waiting (h)", "Most of it"])
    for c in ws2[1]:
        c.font = head
    for s in d["summary"]:
        day = datetime.strptime(s["date"], "%Y-%m-%d")
        ws2.append([day, day.strftime("%a"), s["trucks"], s["entering"],
                    s["from_plan"], s["mean_cycle"], s["worst_cycle"],
                    s["over_48"], s["hue"], s["ql49"], s["wait_hours"],
                    (s["biggest_queue"] or "").replace("_", " ")])
    for col, w in zip("ABCDEFGHIJKL", (12, 6, 8, 14, 14, 14, 10, 10, 9, 9, 12, 16)):
        ws2.column_dimensions[col].width = w
    ws2.freeze_panes = "A2"
    for cell in ws2["A"][1:]:
        cell.number_format = "dd/mm/yyyy"

    ws3 = wb.create_sheet("Figures used")
    ws3.append(["Every number below was in force when this plan was made. A "
                "revised plan is compared against these, not against today's."])
    ws3["A1"].font = Font(italic=True)
    ws3.append([])
    ws3.append(["Figure", "Value", "Unit", "Group"])
    for c in ws3[3]:
        c.font = head
    for p in PlanSetting.query.order_by(PlanSetting.ordering).all():
        ws3.append([p.label, p.value, p.unit, p.group])
    ws3.append([])
    ws3.append(["Leg", "km", "km/h", "hours"])
    for c in ws3[ws3.max_row]:
        c.font = head
    for r in RouteLeg.query.order_by(RouteLeg.id).all():
        km = 0.0
        if r.points:
            km = sum(engine.haversine_km(r.points[i][0], r.points[i][1],
                                         r.points[i + 1][0], r.points[i + 1][1])
                     for i in range(len(r.points) - 1))
        ws3.append([r.label or r.leg_key, round(km, 1), r.speed,
                    round(km / r.speed, 2) if r.speed else None])
    ws3.append([])
    ws3.append(["Loops issued by the plan included",
                "yes" if d["rolled"] else "no (first dispatch only)"])
    ws3.append(["Later readiness times ignored", d["superseded"]])
    ws3.append(["Generated", (datetime.utcnow() + LOCAL_OFFSET).strftime("%d/%m/%Y %H:%M")])
    ws3.append(["Generated by", current_user.username])
    for col, w in zip("ABCD", (42, 14, 10, 12)):
        ws3.column_dimensions[col].width = w

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    name = "dispatch_plan_%s_%s.xlsx" % (
        d["start"], who.replace(" ", "-").replace("/", "-"))
    return Response(buf.read(),
                    mimetype="application/vnd.openxmlformats-officedocument."
                             "spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="%s"' % name})


def _act(action, detail):
    """One line in the activity feed saying what this person just DID to the
    data - written server-side with the write itself, so it cannot be missed
    the way a page-side recorder can. Queued on the session; the endpoint's
    own commit lands it."""
    try:
        db.session.add(ActivityEvent(user_id=current_user.id,
                                     username=current_user.username,
                                     action=action, detail=str(detail)[:300]))
    except Exception:
        pass


def _road_plate(p):
    """The plate as it reads on the truck: 20H01378 -> 20H-013.78."""
    m = re.match(r"^(\d{2}[A-Z]{1,2})(\d{3})(\d{2})$", str(p or ""))
    return "%s-%s.%s" % m.groups() if m else p


@bp.get("/xppl.xlsx")
@login_required
def xppl_export():
    """One issued day, packaged for the XPPL team.

    Sheet 1 is what the mine acts on: who arrives when, and the loading slots.
    Sheet 2 carries the full corridor timing per truck, for reference. None of
    the planner's internal figures travel - waits, speeds and assumptions are
    ours, and this file leaves the building. Only the ISSUED plan exports:
    XPPL must never receive a draft that is still moving.
    """
    import io
    import openpyxl
    from openpyxl.styles import Font

    if "planner" not in _views():
        return jsonify(error="Not your view"), 403
    day = request.args.get("date") or (
        datetime.utcnow() + LOCAL_OFFSET + timedelta(days=1)).strftime("%Y-%m-%d")
    try:
        _day_bounds(day)
    except ValueError:
        return jsonify(error="Bad date: %s" % day), 400
    snap = _issued_for(day, None)
    if snap is None:
        return jsonify(error="No issued plan covers %s. Issue the plan first - "
                             "XPPL should only receive the committed one."
                             % _dmy(day)), 404
    rows = [r for r in (snap.rows or []) if r.get("day") == day]
    if not rows:
        return jsonify(error="The issued plan has no trucks for %s." % _dmy(day)), 404

    drivers = {engine.norm_plate(t.plate): (t.driver or "")
               for t in Truck.query.all()}
    dt = lambda v: datetime.strptime(v, "%Y-%m-%dT%H:%M") if v else None
    rows.sort(key=lambda r: (r.get("t") or {}).get("arrive_mine") or "9999")
    head = Font(bold=True)
    title = Font(bold=True, size=13)

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Mine arrivals"
    ws.append(["XPPL Mine — truck arrivals — %s" % _dmy(day)])
    ws["A1"].font = title
    ws.append([])
    cols1 = ["No", "Truck", "Driver", "Company", "Arrive mine", "Load start",
             "Load end", "Departs mine", "Back at mine (return)"]
    ws.append(cols1)
    for c in ws[3]:
        c.font = head
    for i, r in enumerate(rows, 1):
        t = r.get("t") or {}
        ws.append([i, _road_plate(r["plate"]),
                   drivers.get(engine.norm_plate(r["plate"]), ""),
                   r.get("sub") or "",
                   dt(t.get("arrive_mine")), dt(t.get("load_start")),
                   dt(t.get("load_end")), dt(t.get("load_end")),
                   dt(t.get("back"))])
    for col, w in zip("ABCDEFGHI", (5, 13, 22, 12, 17, 17, 17, 17, 19)):
        ws.column_dimensions[col].width = w
        if col in "EFGHI":
            for cell in ws[col][3:]:
                cell.number_format = "dd/mm/yyyy hh:mm"
    ws.freeze_panes = "A4"
    ws.auto_filter.ref = "A3:I%d" % (3 + len(rows))

    ws2 = wb.create_sheet("Full timing")
    ws2.append(["Full corridor timing — %s" % _dmy(day)])
    ws2["A1"].font = title
    ws2.append([])
    cols2 = [("No", None), ("Truck", None), ("Company", None),
             ("Arrive mine", "arrive_mine"), ("Load start", "load_start"),
             ("Load end", "load_end"), ("Arrive border", "arrive_border"),
             ("Cross border", "cross_border"), ("Enter QL49", "ql49_in"),
             ("Arrive port", "arrive_port"), ("Unload start", "unload_start"),
             ("Unload end", "unload_end"), ("Depart port", "depart_port"),
             ("Back at mine", "back"), ("Road home", None)]
    ws2.append([c[0] for c in cols2])
    for c in ws2[3]:
        c.font = head
    for i, r in enumerate(rows, 1):
        t = r.get("t") or {}
        ws2.append([i, _road_plate(r["plate"]), r.get("sub") or ""]
                   + [dt(t.get(k)) for _lbl, k in cols2[3:14]]
                   + [(r.get("route") or "").upper()])
    for i, (_lbl, k) in enumerate(cols2, 1):
        col = openpyxl.utils.get_column_letter(i)
        ws2.column_dimensions[col].width = 13 if i > 3 else (5, 13, 12)[i - 1]
        if k:
            for cell in ws2[col][3:]:
                cell.number_format = "dd/mm hh:mm"
    ws2.freeze_panes = "A4"
    ws2.auto_filter.ref = "A3:O%d" % (3 + len(rows))

    for sheet in (ws, ws2):
        sheet.append([])
        sheet.append(["Issued %s%s · exported %s by %s" % (
            _fmt(snap.issued_at) or "",
            (" by " + snap.issued_by) if getattr(snap, "issued_by", "") else "",
            (datetime.utcnow() + LOCAL_OFFSET).strftime("%d/%m/%Y %H:%M"),
            current_user.username)])
        sheet.cell(row=sheet.max_row, column=1).font = Font(italic=True, size=9)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(buf.read(),
                    mimetype="application/vnd.openxmlformats-officedocument."
                             "spreadsheetml.sheet",
                    headers={"Content-Disposition":
                             'attachment; filename="XPPL_plan_%s.xlsx"' % day})


@bp.get("/summary")
@login_required
def summary():
    """Every company's list for one day, in one place - what a manager needs to
    see before approving anything."""
    day = request.args.get("date") or (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    only = _req_sub_id()      # follow the picker: the total covers what is shown
    out, tot = [], {"committed": 0, "trucks": 0, "sent": 0, "pending": 0}
    q = Subcontractor.query.filter_by(active=True)
    if only:
        q = q.filter(Subcontractor.id == only)
    for sub in q.order_by(Subcontractor.name).all():
        committed = FleetCommitment.query.filter_by(
            subcontractor_id=sub.id, released_on="").count()
        dl = _find_list(day, sub.id)
        rows = DailyListRow.query.filter_by(list_id=dl.id).all() if dl else []
        sent = sum(1 for r in rows if (r.state or "") == "approved")
        pend = sum(1 for r in rows if (r.state or "") == "pending")
        if not committed and not rows and only != sub.id:
            continue                     # company not in play - do not list it
        missing = 0
        if committed and rows:
            keys = {r.key for r in rows}
            missing = FleetCommitment.query.filter(
                FleetCommitment.subcontractor_id == sub.id,
                FleetCommitment.released_on == "",
                ~FleetCommitment.key.in_(keys)).count()
        out.append({"id": sub.id, "name": sub.name, "short": sub.short or sub.name,
                    "committed": committed, "state": (dl.state if dl else "none"),
                    "trucks": len(rows), "sent": sent, "pending": pend,
                    "missing": missing,
                    "confirmed_at": _fmt(dl.confirmed_at) if dl else None})
        tot["committed"] += committed; tot["trucks"] += len(rows)
        tot["sent"] += sent; tot["pending"] += pend
    return jsonify(date=day, parties=out, total=tot, role=_role())

@bp.get("/latest")
@login_required
def latest():
    """The date the page should open on.

    A sheet is dated by the day its trucks run, so the sheet being worked is
    usually tomorrow's. Prefer tomorrow's list, then today's, then the most
    recently submitted, then the newest of any state, then today.
    """
    today = (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    q = DailyList.query
    if _role() == "subcontractor":
        q = q.filter_by(subcontractor_id=getattr(current_user, "subcontractor_id", None))
    tomorrow = (datetime.utcnow() + LOCAL_OFFSET + timedelta(days=1)).strftime("%Y-%m-%d")
    for d, why in ((tomorrow, "tomorrow"), (today, "today")):
        t = q.filter_by(list_date=d).order_by(DailyList.id.desc()).first()
        if t:
            return jsonify(date=t.list_date, subcontractor_id=t.subcontractor_id,
                           why=why, today=today)
    sub = (q.filter(DailyList.submitted_at.isnot(None))
           .order_by(DailyList.submitted_at.desc()).first())
    if sub:
        return jsonify(date=sub.list_date, subcontractor_id=sub.subcontractor_id,
                       why="most recently submitted", today=today)
    any_list = q.order_by(DailyList.list_date.desc()).first()
    if any_list:
        return jsonify(date=any_list.list_date, subcontractor_id=any_list.subcontractor_id,
                       why="newest list", today=today)
    return jsonify(date=today, subcontractor_id=None, why="no lists yet", today=today)


# Who a revision is addressed to. The subcontractor belongs here as much as
# the monitor and the mine: it is the party that actually has to run to the
# revised times, and it was the one party being issued a plan without being
# told. Its own scoping still applies - a subcontractor login only ever sees a
# notice for its own company, or one issued for every company at once.
_DEFAULT_AUDIENCE = "monitor,mine,subcontractor"


def _day_start(day):
    return datetime.strptime(day, "%Y-%m-%d")


def _standing(day, only):
    """What the day looks like before it is committed to.

    Three questions the plan itself does not answer, because a plan describes
    what should happen rather than what is still outstanding:

      loading   how many of the day's trucks actually load ON the day. The mine
                has two bays at an hour each, so more than 48 trucks cannot all
                load in one day however many arrive - the rest slide into the
                next, and that spill is the first thing a headline count hides.
      carrying  how many trucks are still out on an earlier dispatch when this
                day opens. At a 56 h cycle a truck sent yesterday is still on
                the road today, so a plate promised again today may not be free
                to keep that promise.
      promise   of the last day that actually ran, how many trucks reached the
                mine as promised. Rule 3 applies: a truck the GPS never saw is
                NOT counted as a failure, only as unverified.
    """
    today = _revision_data(day, only)
    start = _day_start(day)

    # -- loading -------------------------------------------------------------
    on_day, spill = 0, {}
    for r in today["rows"]:
        ls = (r.get("t") or {}).get("load_start")
        if not ls:
            continue
        if ls[:10] == day:
            on_day += 1
        else:
            spill[ls[:10]] = spill.get(ls[:10], 0) + 1

    # -- carrying ------------------------------------------------------------
    # Three days back covers a 56 h cycle with room to spare; further back a
    # truck is either home or is a problem no arithmetic here is going to find.
    carrying, clash = [], []
    promised_today = set(r["plate"] for r in today["rows"])
    for back in (1, 2, 3):
        prev = (start - timedelta(days=back)).strftime("%Y-%m-%d")
        try:
            pdata = _revision_data(prev, only)
        except Exception:
            continue
        for r in pdata["rows"]:
            closes = (r.get("t") or {}).get("back")
            if not closes:
                continue
            try:
                when = datetime.strptime(closes, "%Y-%m-%dT%H:%M")
            except ValueError:
                continue
            if when <= start:
                continue                      # home before the day began
            item = {"plate": r["plate"], "sub": r.get("sub"),
                    "from_day": prev, "closes": closes}
            carrying.append(item)
            if r["plate"] in promised_today:
                clash.append(item)            # promised again while still out

    # -- promise -------------------------------------------------------------
    promise = None
    owner = dict((dl.id, dl.subcontractor_id) for dl in DailyList.query.all())
    approved = DailyListRow.query.filter(DailyListRow.state == "approved").all()
    ran = sorted(set(r.arrive_date for r in approved
                     if r.arrive_date and r.arrive_date < day), reverse=True)
    if ran:
        past = ran[0]
        expected = {}
        for r in approved:
            if r.arrive_date != past or not r.arrive_hhmm:
                continue
            if only is not None and owner.get(r.list_id) != only:
                continue
            expected[engine.norm_plate(r.plate)] = (r.plate, r.arrive_hhmm)
        # Only the mine arrivals of that one day are read below, so only the
        # pings from just before it are needed (22/10/2026). Built from the
        # whole history this took 60 s - 527,000 pings, every one against every
        # zone - and the worker was killed at 30: "Issue revision & notify"
        # failed with a page of HTML where the planner expected an answer.
        visits, roles = _visits_and_roles(since=datetime.strptime(past, "%Y-%m-%d"))
        mine_id = roles.get("xppl")
        seen = {}
        for v in visits:
            if v.get("anchor_id") != mine_id:
                continue
            e = v.get("enter")
            if not e or e.strftime("%Y-%m-%d") != past:
                continue
            k = engine.norm_plate(v.get("plate"))
            if k not in seen or e < seen[k]:
                seen[k] = e
        on_time, late, unseen = [], [], []
        for k in sorted(expected):
            plate, hhmm = expected[k]
            got = seen.get(k)
            if not got:
                unseen.append(plate)
                continue
            try:
                h, m = hhmm.split(":")
                due = datetime.strptime(past, "%Y-%m-%d") + timedelta(
                    hours=int(h), minutes=int(m))
            except ValueError:
                continue
            mins = int(round((got - due).total_seconds() / 60))
            row = {"plate": plate, "late_min": mins}
            if mins > 60:
                late.append(row)
            else:
                on_time.append(row)
        promise = {"day": past, "promised": len(expected),
                   "on_time": len(on_time), "late": len(late),
                   "late_rows": sorted(late, key=lambda x: -x["late_min"])[:10],
                   # Deliberately not "failed": the GPS pulls every few hours,
                   # so silence is missing evidence, not a missing truck.
                   "unverified": len(unseen), "unverified_rows": unseen[:20]}

    return {
        "date": day, "subcontractor_id": only,
        "loading": {"on_day": on_day, "total": len(today["rows"]),
                    "spill": [{"date": d, "trucks": n}
                              for d, n in sorted(spill.items())]},
        "carrying": {"count": len(carrying), "rows": carrying[:20],
                     "clash": len(clash), "clash_rows": clash[:20]},
        "promise": promise,
    }


@bp.get("/revision/standing")
@login_required
def revision_standing():
    day = request.args.get("date") or (
        datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    return jsonify(**_standing(day, _req_sub_id()))


@bp.get("/revision/audience")
@login_required
def revision_audience():
    """Who a revision would reach, so the button can say so before it is used."""
    aud = [a.strip() for a in
           (request.args.get("audience") or _DEFAULT_AUDIENCE).split(",") if a.strip()]
    users = User.query.filter(User.role.in_(aud)).all()
    return jsonify(audience=aud,
                   users=[{"username": u.username, "role": u.role} for u in users],
                   count=len(users),
                   may_issue=_role() in ("planner", "admin"))


@bp.post("/revision/issue")
@login_required
def revision_issue():
    """Issue the revised day, and tell the people who have to act on it.

    Same bar as issuing a week, and the same reason: a decision, not a save, and
    one that belongs to the control tower rather than to the team being planned.
    From here the monitoring team watches against these times and the mine
    expects these trucks, so it leaves a record of what was issued and who was
    told.
    """
    if _role() not in ("planner", "admin"):
        return jsonify(error="Issuing a revision is the planner's. A manager approves "
                             "the readiness list; the plan is issued by Logistics Asia."), 403
    d = request.get_json(force=True, silent=True) or {}
    day = d.get("date") or (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    only = _req_sub_id(d)
    # AM / PM days (21/11/2026): each shift is issued on its own timetable.
    sh = (d.get("shift") or "").strip().upper()
    if _shift_mode(day) and sh not in SHIFT_HOURS:
        return jsonify(error="Pick AM or PM: from %s each shift is issued on its own."
                             % _dmy(SHIFT_MODE_FROM), code="need_shift"), 400
    sh = sh if _shift_mode(day) else ""
    data = _revision_data(day, only, sh or None)
    if not data["rows"]:
        return jsonify(error="There is no revised plan for this %s to issue."
                             % (("day's " + sh + " shift") if sh else "day")), 400

    # Issuing the same day twice is abnormal (user 09/11/2026: "Gimme a warning
    # first"). Nothing is written until the planner confirms, and the page
    # sends reissue=true only after showing who issued it and when.
    _all_before = PlanSnapshot.query.filter_by(day=day, subcontractor_id=only).order_by(
        PlanSnapshot.issued_at.desc()).all()
    before = [b for b in _all_before if not sh or (b.shift or "") == sh]
    if before and not d.get("reissue"):
        return jsonify(error="This day has already been issued.", reissue_needed=True,
                       times=len(before), last_at=_fmt(before[0].issued_at),
                       last_by=before[0].issued_by or ""), 409

    # Freeze it. Without this the monitor has nothing to compare against, and
    # the figures are stored with the rows for the same reason the week does it:
    # a difference can only be attributed if the assumptions are known.
    rows = data["rows"]
    if sh:
        # The day's plan in force holds both shifts: the other one exactly as
        # it was last issued, this one as planned now. Every reader of "the
        # plan for the day" keeps working on one snapshot.
        last = _all_before[0] if _all_before else None
        keep = [r for r in ((last.rows or []) if last else [])
                if (r.get("shift") or "") and r.get("shift") != sh]
        rows = sorted(keep + rows, key=lambda r: (r.get("t") or {}).get("arrive_mine") or "")
    snap = PlanSnapshot(week_start=_week_start(day).strftime("%Y-%m-%d"),
                        day=day, subcontractor_id=only,
                        issued_by=current_user.username,
                        issued_at=datetime.utcnow(),
                        note=(d.get("note") or "").strip()[:300],
                        rows=rows, figures=_figures_now(), shift=sh)
    db.session.add(snap)

    st = _standing(day, only)
    subs = dict((x.id, (x.short or x.name)) for x in Subcontractor.query.all())
    who = subs.get(only, "all companies")
    audience = d.get("audience") or _DEFAULT_AUDIENCE

    n = Notice(kind="revision", day=day, subcontractor_id=only,
               title="Revised plan issued for %s%s (%s)" % (day, (" " + sh) if sh else "", who),
               audience=audience, created_by=current_user.username,
               created_at=datetime.utcnow(),
               detail={"trucks": len(data["rows"]),
                       "loading_on_day": st["loading"]["on_day"],
                       "loading_spill": st["loading"]["spill"],
                       "carrying": st["carrying"]["count"],
                       "clash": st["carrying"]["clash"],
                       "mean_cycle": data["summary"]["mean_cycle"],
                       "note": (d.get("note") or "").strip()[:300]})
    db.session.add(n)
    db.session.commit()

    # The draft email: the issued file, to the planner only, to review before
    # forwarding it to the team. Sent after the commit - the issue stands
    # whether or not the mail goes.
    mail = _mail_issue_draft(day, only, None if only is None else who,
                             current_user.username, reissue=bool(before), shift=sh or None)
    n.detail = dict(n.detail or {}, mail=mail)
    db.session.commit()

    aud = [a.strip() for a in audience.split(",") if a.strip()]
    told = [u.username for u in User.query.filter(User.role.in_(aud)).all()]
    return jsonify(ok=True, id=n.id, snapshot_id=snap.id, day=day,
                   audience=audience, notified=told, notified_count=len(told),
                   detail=n.detail, mail=mail)


# Who gets the draft of the coal loading plan email when a revision is issued
# (user 09/11/2026: "Send to me", "Me only" - he reviews the Excel file and
# forwards it to the team himself). COAL_PLAN_DRAFT_TO in .env overrides it.
DRAFT_TO_DEFAULT = "phitchayuth.ya@logisticsasia.co.th"
DRAFT_SIGNATURE = ("Phitchayuth Yamsri", "Process Analyst and Development",
                   "Logistics Asia ( LA )")


def _plan_file_name(day, shift=None, company=None):
    """The plan workbook's file name, as the team saves it by hand (09/12/2026):
    'AM Shift (0600-1800) Plan load_2026-12-09.xlsx'. The hours come from the
    shift itself, so PM reads (1800-0600). A day before shifts, or no shift
    picked: the older 'Plan Load_2026-12-09.xlsx'. A one-company file names it last."""
    co = ("_" + company.replace(" ", "")) if company else ""
    if shift in SHIFT_HOURS:
        a, b = SHIFT_HOURS[shift]
        return "%s Shift (%02d00-%02d00) Plan load_%s%s.xlsx" % (shift, a, b % 24, day, co)
    return "Plan Load_%s%s.xlsx" % (day, co)


def _draft_mail_parts(day, company=None, shift=None):
    """Subject, file name, text and html of the draft - the team's own email,
    word for word: 'Coal loading Plan ... as of 10 Nov 2026' with the Revision
    file renamed 'Plan Load_2026-11-10.xlsx'."""
    dd = datetime.strptime(day, "%Y-%m-%d")
    tag = (" - %s" % company) if company else ""
    tag = ((" %s shift" % shift) if shift else "") + tag
    subject = ("Coal loading Plan Mine-ChanMay / Mine-A Ngo / A Ngo-ChanMay as of %s%s"
               % (dd.strftime("%d %b %Y"), tag))
    fname = _plan_file_name(day, shift, company)
    line = "Please see coal plan loading as of %s, thank you." % dd.strftime("%d %B %Y")
    text = "Dear all,\n\n    %s\n\nBest Regards,\n%s\n" % (line, "\n".join(DRAFT_SIGNATURE))
    html = ('<div style="font-family:Calibri,Arial,sans-serif;font-size:11pt">'
            '<p>Dear all,</p><p style="margin-left:48px">%s</p>'
            '<p>Best Regards,</p><p>%s</p></div>'
            % (line, "<br>".join(DRAFT_SIGNATURE)))
    return subject, fname, text, html


def _mail_issue_draft(day, only, company, by, reissue=False, shift=None):
    """Send the draft; returns what happened, for the page and the notice."""
    from . import mailer
    to = (os.environ.get("COAL_PLAN_DRAFT_TO") or DRAFT_TO_DEFAULT).strip()
    if not mailer.configured():
        return {"sent": False, "to": to, "why": "mail relay not configured"}
    subject, fname, text, html = _draft_mail_parts(day, company, shift)
    if (os.environ.get("COALAPP_ENV") or "").strip().lower() == "staging":
        subject = "[STAGING] " + subject
    data = _revision_workbook(day, only, by, shift)
    if data is None:
        return {"sent": False, "to": to, "why": "no revised plan to attach"}
    ok, msg = mailer.send_mail(to, subject, html=html, text=text, files=[(
        fname, data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")])
    out = {"sent": bool(ok), "to": to, "subject": subject, "file": fname,
           "reissue": bool(reissue)}
    if not ok:
        out["why"] = msg
    return out


@bp.get("/alerts")
@login_required
def alerts():
    """What has happened that this person has not seen yet.

    Only confirming raises one. A submit moves the list from the supervisor to
    the manager and leaves every row `applied`, which is not yet plannable;
    confirming is what turns rows `approved`, and approved is what the planner
    can actually build a day from. Alerting on submit would be telling the
    planner about work that is not theirs to do yet.

    Never raised for whoever did it - they were there - and a subcontractor
    login only ever hears about its own company.
    """
    seen = getattr(current_user, "alerts_seen_at", None)
    # A week back at most. A login left unused for a month should open on a
    # clean board, not on a month of history it can do nothing about.
    floor = datetime.utcnow() - timedelta(days=7)
    since = max(seen, floor) if seen else floor

    subs = {x.id: (x.short or x.name) for x in Subcontractor.query.all()}
    mine = getattr(current_user, "subcontractor_id", None) if _role() == "subcontractor" else None

    out = []
    q = DailyList.query.filter(DailyList.confirmed_at.isnot(None))
    for dl in q.order_by(DailyList.confirmed_at.desc()).limit(50).all():
        if dl.confirmed_at is None or dl.confirmed_at <= since:
            continue
        if mine is not None and dl.subcontractor_id != mine:
            continue
        if (dl.confirmed_by or "") == current_user.username:
            continue
        rows = DailyListRow.query.filter_by(list_id=dl.id, state="approved").all()
        due = {}
        for r in rows:
            if r.arrive_date and r.arrive_hhmm:
                due[r.arrive_date] = due.get(r.arrive_date, 0) + 1
        out.append({
            "kind": "confirmed",
            "sheet_date": dl.list_date,
            "company": subs.get(dl.subcontractor_id, "(no company)"),
            "subcontractor_id": dl.subcontractor_id,
            "by": dl.confirmed_by,
            "at": _fmt(dl.confirmed_at),
            "approved": len(rows),
            # The day the planner cares about, which is not the sheet's date.
            "due": [{"date": d, "trucks": n} for d, n in sorted(due.items())],
            "no_time": sum(1 for r in rows if not (r.arrive_date and r.arrive_hhmm)),
        })
    # Notices are addressed rather than derived: a revision leaves no state
    # change of its own, so without the record there would be nothing to show.
    role = _role()
    for n in (Notice.query.filter(Notice.created_at > since)
              .order_by(Notice.created_at.desc()).limit(50).all()):
        aud = [a.strip() for a in (n.audience or "").split(",") if a.strip()]
        # An admin sees everything; otherwise it has to have been sent to you.
        if role != "admin" and role not in aud:
            continue
        if mine is not None and n.subcontractor_id not in (None, mine):
            continue
        if (n.created_by or "") == current_user.username:
            continue
        d = n.detail or {}
        out.append({
            "kind": n.kind or "revision",
            "sheet_date": n.day,
            "company": subs.get(n.subcontractor_id, "all companies"),
            "subcontractor_id": n.subcontractor_id,
            "by": n.created_by, "at": _fmt(n.created_at),
            "title": n.title,
            "approved": d.get("trucks") or 0,
            "due": [{"date": n.day, "trucks": d.get("loading_on_day") or 0}],
            "no_time": 0,
            "note": d.get("note") or "",
            "carrying": d.get("carrying") or 0,
            "clash": d.get("clash") or 0,
        })
    out.sort(key=lambda a: a.get("at") or "", reverse=True)
    return jsonify(alerts=out, count=len(out))


@bp.post("/alerts/seen")
@login_required
def alerts_seen():
    """Clear this person's alerts. Their own mark only."""
    current_user.alerts_seen_at = datetime.utcnow()
    db.session.commit()
    return jsonify(ok=True, at=_fmt(current_user.alerts_seen_at))


@bp.get("/plan-day")
@login_required
def plan_day():
    """The day at the mine the planner should show.

    The planner asks a different question from the readiness board, and the two
    answers are normally a day apart. The board works on the sheet being built,
    which is today's; the planner works on the day those trucks actually reach
    the mine, which is tomorrow. Opening the planner on the board's date drew an
    empty plan while a full sheet sat one day ahead - which reads, fairly, as
    "the manager submitted the list and the planner cannot see it".

    So the day comes from the arrivals themselves: today if trucks are due
    today, else the next day that has any, else the most recent day that did -
    a quiet morning still opens on the run just finished rather than on nothing.
    """
    today = (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    only = _req_sub_id()

    # Every declared truck is due where it says (07/10/2026) - the planner no
    # longer waits for the approval chain; only a denied truck is left out.
    owner = {dl.id: dl.subcontractor_id for dl in DailyList.query.all()}
    sheet_day = {dl.id: dl.list_date for dl in DailyList.query.all()}
    days = {}
    for r in _plannable_rows().all():
        if not r.arrive_date or not r.arrive_hhmm:
            continue
        if only is not None and owner.get(r.list_id) != only:
            continue
        d = _run_day(r, sheet_day.get(r.list_id))     # an extra trip: its sheet's day
        days[d] = days.get(d, 0) + 1

    if not days:
        return jsonify(date=today, trucks=0, why="nothing due", today=today,
                       days=[])
    if today in days:
        day, why = today, "due today"
    else:
        ahead = sorted(d for d in days if d > today)
        if ahead:
            day, why = ahead[0], "next day with trucks due"
        else:
            day, why = max(days), "most recent day with trucks"
    # Enough for a picker to label each day: how many are due, and whether the
    # planner has issued it. These are RUN days - the day trucks reach the mine -
    # which is not the same list as the days sheets were sent under.
    issued = set()
    for snap in PlanSnapshot.query.filter(PlanSnapshot.day.isnot(None)).all():
        issued.add(snap.day)
    return jsonify(date=day, trucks=days[day], why=why, today=today,
                   days=[{"date": d, "trucks": n, "issued": d in issued}
                         for d, n in sorted(days.items(), reverse=True)])


@bp.get("/suggest")
@login_required
def suggest():
    """Fill in what the GPS can already answer, and be honest about the rest.

    The subcontractor is being asked three things - which leg, loaded or empty,
    and where - that the positions already imply. So they are offered filled in,
    with the evidence beside them, and the subcontractor corrects what is wrong
    rather than typing fifty rows from nothing.

    Rule 3 holds throughout: a truck the GPS has not seen gets NO suggestion at
    all. It is left blank and said to be unseen, because a guess presented in
    the same colour as a fact is worse than an empty cell.
    """
    day = request.args.get("date") or (
        datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    only = _req_sub_id()
    # Once the day is declared, the hint is the one stamped at that moment -
    # read back, not recomputed, so it neither moves nor costs anything.
    dl = _find_list(day, only) if only is not None else None
    if dl is not None and dl.hint_at and dl.hint:
        return jsonify(**dict(_fleet_scoped_hint(dl.hint, day, only), stamped=True,
                              stamped_at=_local(dl.hint_at).strftime("%Y-%m-%d %H:%M"),
                              stamped_by=dl.hint_by or ""))
    # A day before yesterday with no stamp (declared before stamping began,
    # 08/10/2026): nothing to fill in any more, and replaying its GPS took 64 s
    # and held a worker - 02/10 opened showing 10/11's trucks, then nothing
    # (user 10/11/2026). Answer at once instead.
    if day < (datetime.utcnow() + LOCAL_OFFSET - timedelta(days=1)).strftime("%Y-%m-%d"):
        return jsonify(date=day, rows=[], trucks=0, seen=0, unseen=0,
                       subcontractor_id=only, stamped=False, too_old=True)
    return jsonify(**dict(_gps_view(day, only), stamped=False))


def _fleet_scoped_hint(view, day, only):
    """A stamped GPS hint, cut to the trucks active in the company's fleet on
    the day (29/11/2026) - hints stamped before the fix still carry trucks other
    companies own or that left the fleet. The stamp itself is not rewritten."""
    if not only or day < FLEET_RULE_FROM or not isinstance(view, dict):
        return view
    ok = _fleet_active_keys(only, day)
    rows = [r for r in (view.get("rows") or []) if engine.norm_plate(r.get("plate") or "") in ok]
    seen = sum(1 for r in rows if r.get("seen_at"))
    return dict(view, rows=rows, trucks=len(rows), seen=seen, unseen=len(rows) - seen)


def _stamp_hint(dl, day, sub_id):
    """Keep the GPS hint as it stands now, the first time the day is declared.

    Never again after that (user, 08/10/2026: "if uploaded at 10 am, hint
    should use the location at 10 am and it stays there" - and a corrected
    sheet later does not move it). A failure here never fails the declaration:
    the sheet is already saved, and the page falls back to the live hint."""
    if dl is None or dl.hint_at is not None:
        return
    # Worked out AFTER the declaration has answered (26/10/2026). Replaying four
    # days of pings takes 6 s on a quiet box; with one CPU shared by the minute
    # GPS pull and the logistics app it ran past gunicorn's 30 s, the worker was
    # killed, and Bac Nam's 27/10 upload failed with an HTML error page. The
    # moment it stands for is still the moment of the declaration.
    args = (dl.id, day, sub_id, current_user.username or "", datetime.utcnow())
    if not HINT_IN_BACKGROUND:
        _stamp_hint_now(*args)
        return
    import threading
    from flask import current_app
    app = current_app._get_current_object()

    def run():
        with app.app_context():
            _stamp_hint_now(*args)
            db.session.remove()
    threading.Thread(target=run, daemon=True).start()


HINT_IN_BACKGROUND = True      # tests turn it off to see the stamp at once


def _stamp_hint_now(list_id, day, sub_id, who, at):
    try:
        dl = db.session.get(DailyList, list_id)
        if dl is None or dl.hint_at is not None:
            return
        if not DailyListRow.query.filter_by(list_id=list_id).count():
            return
        view = _gps_view(day, sub_id)
        dl = db.session.get(DailyList, list_id)
        if dl is None or dl.hint_at is not None:
            return                           # another save stamped it meanwhile
        dl.hint, dl.hint_at, dl.hint_by = view, at, who
        db.session.commit()
    except Exception:
        db.session.rollback()


# The loop, in the order the road forces: out one way, back the same way.
# Each position may have several geofences on it. The first role names the
# position on screen. NOTE (14/10/2026): the Detour route zone is NOT on the
# Lalay border's stretch - it is ~37 km north of it, and trucks coming home run
# port -> Detour -> A Ngo -> border -> mine. Grouping it with the border here
# only labels a truck's stretch of road for the GPS hint; it is deliberately
# NOT treated as the border for actual times.
ROAD_CHAIN = (("xppl",), ("border", "detour"), ("ql49",), ("port",))


def _road_segment(vs, roles, by_id, at):
    """Between geofences, which stretch of the loop the truck is on.

    The last two chain positions it passed give a direction along
    mine - border - QL49 - port, and the label names the stretch ahead:
    "QL49 > Chan May port". A sequence that fits no direction reads
    "Unknown" - a guess shown as a fact sends an investigation the wrong
    way, which is worse than admitting there is nothing to go on.

    Returns (label, step): step +1 is outbound (toward the port), -1 is
    returning (toward the mine), None when the label is "Unknown".
    """
    idx = {}
    for i, group in enumerate(ROAD_CHAIN):
        for role in group:
            aid = roles.get(role)
            if aid is not None:
                idx[aid] = i

    def name(i):
        a = by_id.get(roles.get(ROAD_CHAIN[i][0]))
        return a.name if a else ROAD_CHAIN[i][0]

    # Only changes of position carry direction, so repeats collapse.
    path = []
    for v in vs:
        if v["anchor_id"] in idx and v["enter"] <= at:
            if not path or path[-1] != idx[v["anchor_id"]]:
                path.append(idx[v["anchor_id"]])
    if not path:
        return "Unknown", None
    last = path[-1]
    if len(path) == 1:
        # An end of the line alone still points one way; a middle stop
        # alone could be heading either way.
        if last == 0:
            return "%s > %s" % (name(0), name(1)), 1
        if last == len(ROAD_CHAIN) - 1:
            return "%s > %s" % (name(last), name(last - 1)), -1
        return "Unknown", None
    step = 1 if last > path[-2] else -1
    nxt = last + step
    if nxt < 0 or nxt >= len(ROAD_CHAIN):
        nxt, step = last - step, -step   # past the end, the only way is back
    return "%s > %s" % (name(last), name(nxt)), step


# ── the day's GPS picture, pulled once (22/09/2026) ─────────────────────────
# The supervisor pulls the declared trucks, and the GPS is pulled with them:
# one picture of where every truck was, saved. The supervisor's page shows it
# and the manager's page shows the SAME one, so a manager decides on what the
# supervisor saw rather than on a newer, different answer. It is taken again
# only when the supervisor pulls again (an upload), and never once a list for
# the day is confirmed - that decision's evidence stays as it was.

GPS_PULLERS = ("supervisor", "admin")


def _day_confirmed(day):
    return DailyList.query.filter_by(list_date=day, state="confirmed").first() is not None


def _take_gps_snapshot(day, retake=False):
    """The day's picture: the saved one, or a new pull when there is none -
    or when `retake`, unless the day is confirmed."""
    snap = GpsSnapshot.query.filter_by(day=day).first()
    if snap is not None and (not retake or _day_confirmed(day)):
        return snap
    data = _gps_view(day, None)
    if snap is None:
        snap = GpsSnapshot(day=day)
        db.session.add(snap)
    snap.data = data
    snap.taken_at = datetime.utcnow()
    snap.taken_by = getattr(current_user, "username", "") or ""
    db.session.commit()
    return snap


def _snapshot_view(snap, only):
    """The saved picture, narrowed to one company the way _gps_view narrows:
    a company's fleet is whatever is on its most recent list."""
    data = dict(snap.data or {})
    rows = list(data.get("rows") or [])
    if only is not None:
        dl = (DailyList.query.filter_by(subcontractor_id=only)
              .order_by(DailyList.list_date.desc()).first())
        if dl:
            keys = {r.key for r in DailyListRow.query.filter_by(list_id=dl.id).all()}
            rows = [r for r in rows if engine.norm_plate(r["plate"]) in keys]
    seen = sum(1 for r in rows if r.get("seen_at"))
    data.update(rows=rows, subcontractor_id=only, trucks=len(rows), seen=seen,
                unseen=len(rows) - seen, taken_at=_fmt(snap.taken_at),
                taken_by=snap.taken_by or "", frozen=_day_confirmed(snap.day))
    return data


@bp.get("/gps")
@login_required
def gps_snapshot():
    """The supervisor's page's GPS: the day's saved picture. Opening the day
    with none yet pulls it - for the supervisor only; anyone else is told
    it has not been pulled."""
    day = request.args.get("date") or (
        datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    only = _req_sub_id()
    snap = GpsSnapshot.query.filter_by(day=day).first()
    if snap is None and _role() in GPS_PULLERS:
        snap = _take_gps_snapshot(day)
    if snap is None:
        return jsonify(date=day, rows=[], trucks=0, seen=0, unseen=0,
                       taken_at=None, pending=True,
                       note="The GPS is pulled when the supervisor opens this day.")
    return jsonify(**_snapshot_view(snap, only))


def _gps_view(day, only):
    """The GPS answer for every truck, shared by the declaration page and the
    approval page. One computation, so what a subcontractor is offered and what
    a manager checks it against can never be two different answers."""
    anchors = Anchor.query.all()
    roles = {a.role: a.id for a in anchors if a.role}
    by_id = {a.id: a for a in anchors}
    lo, _hi = _day_bounds(day)
    window_start = lo - CYCLE_SPAN
    # Only visits entered since window_start are used below.
    visits, _r = _visits_and_roles(since=window_start)

    # A position older than 24 hours is treated as no position at all: the
    # truck shows "no GPS", with no stale place offered in its stead.
    # GpsPing.dt is already UTC+7 (the providers report local time and it is
    # stored unshifted - see gps_ingest), so "now" must be local too.
    fresh_after = max(window_start,
                      datetime.utcnow() + LOCAL_OFFSET - GPS_MAX_AGE)
    last = {}
    for g in (_own_pings(GpsPing.query.filter(GpsPing.dt >= fresh_after))
              .order_by(GpsPing.dt).all()):
        last[engine.norm_plate(g.plate)] = g

    per_plate = {}
    for v in visits:
        if v.get("enter") and v["enter"] >= window_start:
            per_plate.setdefault(engine.norm_plate(v["plate"]), []).append(v)

    # The way home, and the speed the planner uses for an empty truck, so the
    # estimate here and the plan cannot disagree about how long the run takes.
    home = RouteLeg.query.filter_by(leg_key="mine_border").first()
    to_mine = list(reversed(home.points or [])) if home else []
    empty_leg = RouteLeg.query.filter_by(leg_key="port_mine").first()
    empty_kmh = (empty_leg.speed if empty_leg and empty_leg.speed else 40.0)

    trucks = Truck.query.order_by(Truck.plate).all()
    if only is not None:
        names = {only}
        # A company's fleet is its own trucks, its commitments and what its
        # sheets have declared (fleet_scope, 21/10/2026). This used to be its
        # most recent list only - and a company with no list yet fell through
        # to the WHOLE fleet: a new Hoanh Son login opened its Subcontractor
        # page on Bac Nam's 54 trucks.
        from .fleet_scope import company_keys
        keys = company_keys(only)
        # From the fleet rule on (29/11/2026): only the trucks active in the
        # company's fleet on the day. company_keys() also holds every plate its
        # sheets EVER declared - Bac Nam's 29/11 sheet named 31 Bao Binh trucks,
        # all denied, and they then stood on Bac Nam's page for every later day
        # (84 rows against a fleet of 50).
        if day >= FLEET_RULE_FROM:
            keys = keys & _fleet_active_keys(only, day)
        trucks = [t for t in trucks if engine.norm_plate(t.plate) in keys]

    out = []
    port_id = roles.get("port")
    mine_id = roles.get("xppl")
    for t in trucks:
        k = engine.norm_plate(t.plate)
        g = last.get(k)
        row = {"plate": t.plate, "driver": t.driver or "",
               "status": "", "load": "", "location": "", "road": "",
               "eta_date": "", "eta_time": "", "km_out": None,
               "seen_at": None, "why": "", "confident": False}

        if g is None:
            row["why"] = "no GPS position in the last 24 hours"
            out.append(row)
            continue

        # Ping times are already local; _fmt would shift them 7h ahead.
        row["seen_at"] = g.dt.strftime("%Y-%m-%d %H:%M")

        # Where it is: inside a geofence if it is in one, otherwise on the road.
        here = None
        for a in anchors:
            if a.polygon and engine.point_in_polygon(g.lat, g.lng, a.polygon):
                here = a
                break
        row["location"] = here.name if here else "On the road"

        # Which leg: the port splits the loop. Seen at the port since it last
        # left the mine and it is on its way home; otherwise it is running out.
        vs = sorted(per_plate.get(k, []), key=lambda x: x["enter"])
        road_step = None
        if here is None:
            # Between geofences the checkpoint sequence, not the leg guess,
            # says which stretch of road it is on.
            row["road"], road_step = _road_segment(vs, roles, by_id, g.dt)
        last_mine = None
        for v in vs:
            if v["anchor_id"] == mine_id:
                last_mine = v["enter"]
        passed_port = any(v["anchor_id"] == port_id
                          and (last_mine is None or v["enter"] > last_mine)
                          for v in vs)
        if not vs:
            row["why"] = "seen by GPS, but not yet at any checkpoint - leg unknown"
            out.append(row)
            continue

        row["status"] = "BH" if passed_port else "FH"
        row["load"] = "Empty" if passed_port else "Loaded"
        row["confident"] = True
        row["why"] = ("passed the port at %s" % _fmt(
                          [v for v in vs if v["anchor_id"] == port_id][-1]["enter"])
                      if passed_port else "not yet at the port on this run")

        # Only a returning truck gets an estimate, because only a returning
        # truck has an arrival to estimate. When the road sequence says the
        # truck is heading the other way, the leg guess lost the argument:
        # a km-to-mine figure beside a port-bound label would be a lie.
        if passed_port and to_mine and road_step != 1:
            km = engine.remaining_km_along_route(to_mine, g.lat, g.lng)
            if km is not None:
                row["km_out"] = round(km, 1)
                eta = g.dt + timedelta(hours=km / empty_kmh)
                row["eta_date"] = eta.strftime("%Y-%m-%d")
                row["eta_time"] = eta.strftime("%H:%M")
        out.append(row)

    seen = sum(1 for r in out if r["seen_at"])
    return dict(date=day, subcontractor_id=only, rows=out,
                trucks=len(out), seen=seen, unseen=len(out) - seen,
                empty_kmh=empty_kmh)


@bp.get("/approvals")
@login_required
def approvals():
    """Everything waiting on a decision, with the evidence beside it.

    The supervisor sends a list; the manager decides it. That decision is the
    only thing on this page, and it carries more than the board does on purpose:
    against every declared row sits what the GPS says about the same truck, so a
    manager can see where the two disagree before approving rather than after.

    A disagreement is not an accusation. The pulls are hours apart and a truck
    can move a long way between them, so it is reported as a difference to look
    at, never as a false declaration.
    """
    if "approvals" not in _views():
        return jsonify(error="Not your view"), 403
    day = request.args.get("date") or (
        datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    only = _req_sub_id()

    # The supervisor's picture, exactly as the supervisor saw it - this page
    # never pulls the GPS itself (22/09/2026).
    gsnap = GpsSnapshot.query.filter_by(day=day).first()
    gps = {engine.norm_plate(r["plate"]): r
           for r in ((gsnap.data or {}).get("rows", []) if gsnap else [])}
    subs = {s.id: (s.short or s.name) for s in Subcontractor.query.all()}

    q = DailyList.query.filter_by(list_date=day)
    if only is not None:
        q = q.filter_by(subcontractor_id=only)

    out = []
    for dl in q.order_by(DailyList.id).all():
        _mtrucks = {engine.norm_plate(t.plate): t for t in Truck.query.all()}
        _mroutes = {x.id: x.name for x in _Route.query.all()}
        rows = DailyListRow.query.filter_by(list_id=dl.id).order_by(
            DailyListRow.plate).all()
        items, counts = [], {"pending": 0, "applied": 0, "approved": 0, "denied": 0}
        for r in rows:
            counts[r.state or "pending"] = counts.get(r.state or "pending", 0) + 1
            g = gps.get(r.key) or {}
            # Compare only where BOTH sides actually know something. A truck
            # between geofences reports "On the road", which contradicts
            # nothing: with pings hours apart that is the ordinary case, and
            # flagging it marked 50 of 58 rows on the first real list. A check
            # that fires on almost every row is one nobody reads.
            diffs = []
            declared_leg = (r.note or "").strip()
            if (g.get("status") and declared_leg in ("FH", "BH")
                    and g["status"] != declared_leg):
                diffs.append("leg: declared %s, GPS says %s" % (declared_leg, g["status"]))
            gp = (g.get("location") or "").strip()
            dp = (r.location or "").strip()
            if (gp and dp and gp != "On the road"
                    and dp.lower() != "on the road"
                    and gp.lower() != dp.lower()):
                diffs.append("place: declared %s, GPS at %s" % (dp, gp))
            _t = _mtrucks.get(r.key or engine.norm_plate(r.plate))
            _rid = r.route_id or (_t.route_id if _t else None)
            items.append({
                "plate": r.plate, "state": r.state or "pending", "ready": bool(r.ready),
                "trip": _trip_no(r),
                "shift": _row_shift(r, day) if _shift_mode(day) else "",
                "late": _is_late(r, day),
                # The route declared for the day (else the fleet's), so the
                # manager sees which run each truck is approving onto - the
                # same fact the supervisor and the declaration list show.
                "route": _mroutes.get(_rid, "") if _rid else "",
                "status": r.note or "", "load": r.sheet_status or "",
                "location": r.location or "", "reason": r.reason or "",
                "arrive_date": r.arrive_date or "", "arrive_hhmm": r.arrive_hhmm or "",
                "back_in_service": r.back_in_service or "", "remark": r.remark or "",
                "gps_seen": g.get("seen_at"), "gps_status": g.get("status") or "",
                "gps_location": g.get("location") or "",
                "gps_eta": ((g.get("eta_date") or "") + " " + (g.get("eta_time") or "")).strip(),
                "gps_km_out": g.get("km_out"),
                "differs": diffs,
            })
        out.append({
            "list_id": dl.id, "state": dl.state,
            "subcontractor_id": dl.subcontractor_id,
            "company": subs.get(dl.subcontractor_id, "(no company)"),
            "submitted_by": dl.submitted_by, "submitted_at": _fmt(dl.submitted_at),
            "confirmed_by": dl.confirmed_by, "confirmed_at": _fmt(dl.confirmed_at),
            "reject_reason": dl.reject_reason or "",
            "counts": counts, "rows": items,
            "waiting": counts.get("applied", 0),
            "approval_closed": _approval_closed(day),
            "can_decide": _can("confirm", dl.state)
                          and (_role() == "admin" or not _approval_closed(day)),
        })
    total_waiting = sum(o["waiting"] for o in out)
    return jsonify(date=day, lists=out, waiting=total_waiting,
                   role=_role(), may_decide=_role() in ("manager", "planner", "admin"),
                   gps_taken_at=_fmt(gsnap.taken_at) if gsnap else None,
                   gps_taken_by=(gsnap.taken_by or "") if gsnap else "")


@bp.post("/list/amend/request")
@login_required
def amend_request():
    """The company asks for its list back.

    Once submitted the declaration is not theirs to change - a supervisor is
    working from it, and a list that moves under somebody is worse than one that
    is briefly wrong. So the answer to "I need to fix this" is a request with a
    reason on it, which somebody answers, rather than a refusal.
    """
    d = request.get_json(force=True, silent=True) or {}
    day = d.get("date") or (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    sub_id = _req_sub_id(d)
    dl = _find_list(day, sub_id)
    if not dl:
        return jsonify(error="There is no list for %s to amend." % _dmy(day)), 404
    if _can("edit", dl.state):
        return jsonify(error="This list is still yours to edit - just change it."), 400
    note = (d.get("note") or "").strip()
    if not note:
        return jsonify(error="Say what needs changing. The supervisor sees this."), 400
    dl.amend_state = "pending"
    dl.amend_by = current_user.username
    dl.amend_by_role = _role()
    dl.amend_at = datetime.utcnow()
    dl.amend_note = note[:300]
    dl.amend_decided_by = ""
    dl.amend_decided_at = None
    dl.amend_reason = ""
    _act("edit", "Asked to amend the %s list: %s" % (_dmy(day), note))
    db.session.commit()
    return jsonify(ok=True, amend_state=dl.amend_state, at=_fmt(dl.amend_at))


@bp.post("/list/amend/decide")
@login_required
def amend_decide():
    """The supervisor answers it. Theirs, because it is their step the list is
    sitting on: the company sent it to them and it has gone no further."""
    if not _may("readiness"):
        return jsonify(error="Only the supervisor answers an amend request"), 403
    d = request.get_json(force=True, silent=True) or {}
    day = d.get("date") or (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    dl = _find_list(day, _req_sub_id(d))
    if not dl or (dl.amend_state or "") != "pending":
        return jsonify(error="There is no request waiting on this list."), 404
    allow = bool(d.get("allow"))
    reason = (d.get("reason") or "").strip()[:300]

    if allow:
        # The revise path: an allowed amend hands even a confirmed list back -
        # everything decided steps to pending, the sheet returns to the
        # company as a draft, and the supervisor's re-submit alone approves
        # the fixed sheet (amend_state 'allowed' is what marks the round).
        moved = 0
        for r in DailyListRow.query.filter_by(list_id=dl.id).all():
            if (r.state or "pending") != "pending":
                r.state = "pending"
                moved += 1
        dl.state = "draft"
        dl.submitted_by, dl.submitted_at = "", None
        dl.confirmed_by, dl.confirmed_at = "", None
        dl.reject_reason = ""
        dl.amend_state = "allowed"
    else:
        if not reason:
            return jsonify(error="Say why. The company sees this."), 400
        dl.amend_state = "denied"
        moved = 0
    dl.amend_decided_by = current_user.username
    dl.amend_decided_at = datetime.utcnow()
    dl.amend_reason = reason
    _act("edit", ("Amend allowed — gave the %s list back (%d row(s) to pending)"
                  % (_dmy(day), moved)) if allow
                 else "Amend declined for %s: %s" % (_dmy(day), reason))
    db.session.commit()
    return jsonify(ok=True, amend_state=dl.amend_state, state=dl.state,
                   rows_returned=moved)


@bp.get("/dates")
@login_required
def dates():
    """The days that actually have a sheet, newest first.

    A free date field invites the one mistake nobody catches: typing a day
    nothing was ever filed under and reading the empty page as "they sent
    nothing". Every day offered here has something behind it, except today and
    tomorrow: today because it is running, tomorrow because that is the day a
    new sheet is normally declared for. A sheet's date is the day its trucks
    are used.

    A subcontractor sees only the days it has sent.
    """
    today = (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    only = getattr(current_user, "subcontractor_id", None) \
        if _role() == "subcontractor" else None

    subs = {x.id: (x.short or x.name) for x in Subcontractor.query.all()}
    q = DailyList.query
    if only is not None:
        q = q.filter_by(subcontractor_id=only)

    by_day = {}
    for dl in q.all():
        d = by_day.setdefault(dl.list_date, {
            "date": dl.list_date, "lists": 0, "trucks": 0,
            "companies": [], "states": [], "waiting": 0, "amend": 0})
        d["lists"] += 1
        d["trucks"] += DailyListRow.query.filter_by(list_id=dl.id).count()
        d["companies"].append(subs.get(dl.subcontractor_id, "(no company)"))
        d["states"].append(dl.state)
        d["waiting"] += DailyListRow.query.filter_by(
            list_id=dl.id, state="applied").count()
        if (dl.amend_state or "") == "pending":
            d["amend"] += 1

    tomorrow = (datetime.utcnow() + LOCAL_OFFSET + timedelta(days=1)).strftime("%Y-%m-%d")
    for d in (today, tomorrow):
        if d not in by_day:
            by_day[d] = {"date": d, "lists": 0, "trucks": 0, "companies": [],
                         "states": [], "waiting": 0, "amend": 0}
    rows = sorted(by_day.values(), key=lambda x: x["date"], reverse=True)

    # "Latest" means the newest day that has something on it, which is not
    # always today: on a quiet morning today is empty and yesterday is the day
    # everyone is still working.
    latest = next((r["date"] for r in rows if r["lists"]), None)
    for r in rows:
        r["today"] = (r["date"] == today)
        r["tomorrow"] = (r["date"] == tomorrow)
        r["latest"] = (r["date"] == latest)
        r["companies"] = sorted(set(r["companies"]))
        r["states"] = sorted(set(r["states"]))
    return jsonify(dates=rows, today=today, tomorrow=tomorrow, latest=latest, role=_role(),
                   scoped=(only is not None))


_PREV_TRIP = re.compile(r"b[ốổoồ]c\s*m[ỏo]|b[ổố]\s*m[ỏo]", re.I)
_REPAIR = re.compile(r"h[ỏo]ng|s[ửu]a", re.I)


def _untimed_group(remark):
    """Why a truck declared BH carries no time, from the remark as typed:
    'prev' - still on its previous trip ('Bốc mỏ 30/09': loaded the day before),
    'repair' - broken down or in repair ('Xe hỏng…', '…sửa xe'),
    '' - nothing said. The page then asks the GPS whether it came anyway."""
    t = remark or ""
    if _REPAIR.search(t):
        return "repair"
    if _PREV_TRIP.search(t):
        return "prev"
    return ""


@bp.get("/bh-untimed")
@login_required
def bh_untimed():
    """Opportunity lost (Reports > Scorecard, 10/11/2026): every truck a company
    declared BH (coming back) with no time at the mine, per day, with the remark
    it typed - plus how many trucks were declared and how many BH, for scale.

    Read-only. A company login sees its own sheets only."""
    frm = request.args.get("from") or ""
    to = request.args.get("to") or ""
    if not (re.match(r"^\d{4}-\d{2}-\d{2}$", frm) and re.match(r"^\d{4}-\d{2}-\d{2}$", to)):
        return jsonify(error="from and to are needed, as YYYY-MM-DD"), 400
    q = (db.session.query(DailyList.list_date, DailyList.subcontractor_id, DailyListRow)
         .join(DailyListRow, DailyListRow.list_id == DailyList.id)
         .filter(DailyList.list_date >= frm, DailyList.list_date <= to))
    if _role() == "subcontractor":
        q = q.filter(DailyList.subcontractor_id == getattr(current_user, "subcontractor_id", None))
    subs = {s.id: (s.short or s.name) for s in Subcontractor.query.all()}
    days, rows = {}, []
    for day, sid, r in q.all():
        dd = days.setdefault(day, {"declared": 0, "bh": 0, "untimed": 0})
        dd["declared"] += 1
        if (r.note or "").strip() != "BH":
            continue
        dd["bh"] += 1
        if (r.arrive_hhmm or "").strip():
            continue
        dd["untimed"] += 1
        remark = (r.remark or r.reason or "").strip()
        rows.append({"day": day, "plate": r.plate,
                     "key": re.sub(r"[^A-Z0-9]", "", (r.plate or "").upper()),
                     "company": subs.get(sid, ""), "location": r.location or "",
                     "remark": remark, "group": _untimed_group(remark)})
    rows.sort(key=lambda x: (x["day"], x["company"], x["plate"]))
    return jsonify(days=days, rows=rows)


@bp.get("/list")
@login_required
def get_list():
    day = request.args.get("date") or datetime.utcnow().strftime("%Y-%m-%d")
    if _asked_all():
        return jsonify(_all_payload(day))
    sub_id = _req_sub_id()
    dl = _find_list(day, sub_id)
    out = _list_payload(dl, day)
    if dl is None:
        out["subcontractor_id"] = sub_id
        s = db.session.get(Subcontractor, sub_id) if sub_id else None
        out["subcontractor"] = s.name if s else None
    return jsonify(out)


@bp.post("/list")
@login_required
def save_list():
    """Replace the day's rows. Allowed while draft/rejected; once confirmed only
    a manager or admin may change it."""
    d = request.get_json(force=True, silent=True) or {}
    day = d.get("date") or datetime.utcnow().strftime("%Y-%m-%d")
    if _asked_all(d):
        return _one_company_only()
    sub_id = _req_sub_id(d)
    # The supervisor board says which company + day its table was drawn for
    # (01/12/2026). If that is not the sheet being saved, the table on screen
    # belongs to another sheet - saving it would replace this one's rows.
    drawn = d.get("drawn")
    if isinstance(drawn, dict) and (
            str(drawn.get("date") or "") != day
            or str(drawn.get("sub") or "") != str(d.get("subcontractor_id") or "")):
        _refused("Board save for %s refused: the table on screen was for %s, company %s"
                 % (_dmy(day), drawn.get("date"), drawn.get("sub")))
        return jsonify(error="The table on screen is not this company's list for this day. "
                             "Nothing was saved - reload the page and try again.",
                       code="stale_board"), 409
    dl = _find_list(day, sub_id)
    state = dl.state if dl else "none"
    # AM / PM days (21/11/2026): the company's page saves one shift at a time,
    # merged like a file. A row already sent on is protected row by row, so the
    # sheet as a whole is not locked by the other shift's progress.
    shift = (d.get("shift") or "").strip().upper()
    smode = _shift_mode(day)
    merge = smode and shift in SHIFT_HOURS
    if not _can("edit", state) and not (merge and _role() in ("subcontractor", "admin")):
        return jsonify(error="Your role may not edit this list (state: %s)" % state), 403
    if smode and _role() == "subcontractor" and not merge:
        return jsonify(error="Say whether this is the AM (06:00-18:00) or the PM "
                             "(18:00-06:00) declaration.", code="need_shift"), 400

    if not dl:
        dl = DailyList(list_date=day, subcontractor_id=sub_id, state="draft")
        db.session.add(dl)
        db.session.flush()

    incoming = [r for r in (d.get("rows") or []) if (r.get("plate") or "").strip()]
    if _role() == "subcontractor":
        bad_day = _shift_day_refusal(day, shift) if merge else _not_tomorrow(day)
        if bad_day:
            return bad_day
    if not smode:
        late = _same_day_rows(incoming)
        if late:
            return _same_day_refusal(late)
        trip_bad = _number_trips(incoming, day)
        if trip_bad:
            return _trips_refusal(trip_bad)
    elif not merge:
        trip_bad = _check_shift_rows(incoming, day)
        if trip_bad:
            return _trips_refusal(trip_bad)
    unknown = _resolve_routes(incoming)
    if unknown:
        return jsonify(error="%d truck(s) name a route that does not exist: %s. "
                             "Pick a route from the list."
                             % (len(unknown), ", ".join("%s (%s)" % u for u in unknown[:6])),
                       code="unknown_route", plates=[u[0] for u in unknown]), 400
    if merge:
        bad = _merge_shift(dl, day, shift, incoming, _role() == "subcontractor")
        if bad:
            db.session.rollback()
            _refused("%s declaration for %s refused: %s" % (shift, _dmy(day), " ".join(bad)))
            return jsonify(error="The %s declaration was not saved: %s" % (
                shift, " ".join(bad[:6]) + (" …" if len(bad) > 6 else "")),
                code="shift", problems=bad), 400
        db.session.flush()
        denied = _apply_fleet_rule(dl)
        dl.content_hash = _content_hash(dl.id)
        _restate(dl)
        _act("edit", "Saved the %s declaration for %s — %d truck(s)"
             % (shift, _dmy(day), len(incoming)))
        if denied:
            _act("refused", "Not in the fleet, denied on the %s sheet: %s" % (_dmy(day), ", ".join(denied)))
        db.session.commit()
        _stamp_hint(dl, day, sub_id)
        out = _list_payload(dl, day)
        out["missing_fleet"] = _fleet_gaps(dl, sub_id)
        out["fleet_denied"] = denied
        return jsonify(out)

    # Keep the state a row already has: a row sitting with the manager, or already
    # decided, must not be dragged back to pending because the supervisor saved
    # the page. The tick is intent; the state is where the row actually is.
    # Per trip (21/11/2026): a truck can be on the sheet more than once.
    # On an AM / PM day a row is matched by its shift instead of its number.
    _now_rows = DailyListRow.query.filter_by(list_id=dl.id).all()
    if smode:
        # The row's own shift - the file it came in - timed or not (04/12/2026).
        # An untimed row used to be keyed "" while the board sends its shift
        # back ("PM"), so the two never met: the save dropped the row's state
        # to pending and its declared time - BBC's PM sheet for 05/12 lost
        # its 11:10 the moment the supervisor saved it.
        _pk = lambda x: (x.key, _row_shift(x, day))
    else:
        _pk = lambda x: (x.key, _trip_no(x))
    prior = {_pk(r): (r.state or "pending") for r in _now_rows}
    # The rows as they stand, so a field this caller never mentions survives.
    before = {_pk(x): x for x in _now_rows}
    DailyListRow.query.filter_by(list_id=dl.id).delete()
    for r in incoming:
        # Same mapping as an uploaded sheet. The old code here read "arrive"
        # while the parser produced "arrive_time", so a time typed on the board
        # was stored and a time from a sheet was not - or the other way about,
        # depending which page you were on.
        key = engine.norm_plate((r.get("plate") or "").strip())
        trip = _trip_no(r)
        # A trip just added takes the state the truck's first trip is in: the
        # truck has been through the chain, this is another time for it. Only
        # a manager or admin can still edit a list that far along.
        k2 = (key, r.get("shift") or "") if smode else (key, trip)
        if smode and k2 not in before and (key, "") in before:
            k2 = (key, "")               # a row from before shifts were written
        st = prior.get(k2) or ((not smode) and prior.get((key, 1))) or "pending"
        row, _runs = _declared_row(r, dl.id, st, before.get(k2))
        row.trip = trip
        if smode:
            old = before.get(k2)
            row.shift = r.get("shift") or (old.shift if old is not None else "") or ""
            # The board is not the company: when it declared stays as it was.
            row.declared_at = old.declared_at if old is not None else None
        if "ready" in r:
            row.ready = bool(r.get("ready"))
        db.session.add(row)
    db.session.flush()
    denied = _apply_fleet_rule(dl)
    dl.content_hash = _content_hash(dl.id)
    twin = None if d.get("force") else _duplicate_of(dl)
    if twin is not None:
        db.session.rollback()
        return jsonify(error="This is word for word the sheet already declared for %s. "
                             "Nothing on it has changed, so it has not been saved. "
                             "Change what is different, or send it again on purpose."
                             % _dmy(twin.list_date),
                       duplicate_of=twin.list_date, code="duplicate"), 409
    _act("edit", "Saved the declaration for %s — %d truck(s)"
         % (_dmy(day), len(incoming)))
    if denied:
        _act("refused", "Not in the fleet, denied on the %s sheet: %s" % (_dmy(day), ", ".join(denied)))
    db.session.commit()
    _stamp_hint(dl, day, sub_id)
    out = _list_payload(dl, day)
    out["fleet_denied"] = denied
    # Saving stays free - a half-filled sheet is normal while answers are being
    # chased - but the gap is named NOW, to the person who can fill it, rather
    # than surfacing later as a refusal on the supervisor's submit.
    out["missing_fleet"] = _fleet_gaps(dl, sub_id)
    return jsonify(out)


def _not_launched():
    """Plates (normalised) whose route is built but not running yet.

    Those trucks have nothing to declare, so the sheet does not ask for them.
    A truck with no route at all is still asked for: only a route somebody
    has marked as not launched excuses one."""
    off = {r.id for r in _Route.query.filter(_Route.launched.is_(False)).all()}
    if not off:
        return set()
    return {engine.norm_plate(t.plate) for t in Truck.query.all()
            if t.route_id in off}


def _fleet_gaps(dl, sub_id):
    """Fleet trucks with no update on this list - no row at all, or a row with
    a blank status. Judged against the committed roster when one is registered,
    else against the company's own active trucks - less the trucks whose route
    has not launched.

    The company's own (05/11/2026): with one company the whole truck table was
    its fleet, and when PTS, Hoanh Son and BBC joined, Bac Nam's sheet could not
    be submitted until it declared their 71 trucks too. A truck with no company
    on it still counts for every company, as it always did."""
    roster = _roster(sub_id) if sub_id else {}
    if roster:
        fleet = {k: c.plate for k, c in roster.items()}
    else:
        fleet = {engine.norm_plate(t.plate): t.plate
                 for t in Truck.query.all()
                 if (t.status or "") != "deactivated"
                 and not (sub_id and t.subcontractor_id
                          and t.subcontractor_id != sub_id)}
    for k in _not_launched():
        fleet.pop(k, None)
    have = {(r.key or engine.norm_plate(r.plate)): (r.note or "").strip()
            for r in DailyListRow.query.filter_by(list_id=dl.id).all()}
    return sorted(fleet[k] for k in fleet if not have.get(k))


# The day's rhythm: when each desk is supposed to hold the day, local time,
# anchored to the RUN day (-1 = the day before the trucks run). The manager
# has no window on purpose - nothing waits on them - and the monitor's window
# is the run day itself. One constant, so changing the rhythm is one edit.
# From the WI "The day in one page": readiness declared by 12:00; the
# supervisor validates 12:00-13:30 and gaps are re-sent by 14:00 (that whole
# stretch is the supervisor's desk here); the manager approves by 16:00 (15:00
# until 06/11/2026, then 15:30, then 16:00 the same day at the user's request); the
# plan is issued by 16:30 (standing to the control tower from 15:30) and is
# visible to all at 17:00. All the day before; the monitor holds the run day.
FLOW_WINDOWS = {
    "declare": (-1, "08:00", "12:00"),
    "submit":  (-1, "12:00", "14:00"),
    "approve": (-1, "14:00", "16:00"),
    "plan":    (-1, "15:30", "16:30"),
}


def _approval_closed(day, today=None, now_l=None):
    """Whether the manager may no longer approve this run day's trucks
    (22/10/2026). Approval belongs to the day before the run day; once the run
    day itself has begun, the approval day has passed and a late approval is
    refused - "please denied approval if it's already pass the date". The
    admin is not held to it (see act_list), so a mistake can still be put
    right."""
    if day and _shift_mode(day) and today is None:
        # AM / PM days (24/11/2026): the PM shift is approved on the day itself
        # (by 10:30), so approval stays open until the day's PM cut-off, 10:45.
        now_l = now_l or (datetime.utcnow() + LOCAL_OFFSET)
        return now_l > _due(day, *SHIFT_CUTOFF["PM"])
    today = today or (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d")
    if day and _shift_mode(day):
        return day < today
    return bool(day) and day <= today


def _stage_window(day, key):
    w = FLOW_WINDOWS.get(key)
    if not w:
        return None
    off, a, b = w
    d = datetime.strptime(day, "%Y-%m-%d") + timedelta(days=off)
    iso = d.strftime("%Y-%m-%d")
    return {"label": "%s–%s · %s" % (a, b, _dmy(iso)), "ends": iso + "T" + b}


def _declared_stamp(day, sub_id):
    """When the company filed this day's sheet: (last, by whom, first), local
    time, or (None, "", None).

    Read from the activity log, because the sheet itself keeps no time of its
    own: every upload and every save writes a line naming the day. Only the
    company's own people count - the supervisor's board saves the same sheet
    and writes the same line - unless nobody from the company ever touched it,
    in which case the sheet was put in for them and the first upload is the
    honest answer."""
    tag = _dmy(day)
    evs = (ActivityEvent.query
           .filter(ActivityEvent.action.in_(("upload", "edit")),
                   db.or_(ActivityEvent.detail.like("Readiness sheet for %s %%" % tag),
                          ActivityEvent.detail.like("Saved the declaration for %s %%" % tag)))
           .order_by(ActivityEvent.ts).all())
    if not evs:
        return None, "", None
    own = ({u.username for u in User.query.filter_by(subcontractor_id=sub_id).all()}
           if sub_id else set())
    mine = [e for e in evs if e.username in own]
    if not mine:
        up = [e for e in evs if e.action == "upload"]
        if not up:
            return None, "", None
        return _local(up[0].ts), up[0].username or "", _local(up[0].ts)
    return _local(mine[-1].ts), mine[-1].username or "", _local(mine[0].ts)


# ── the Process page in two lanes, AM and PM (03/12/2026) ───────────────────
# From SHIFT_MODE_FROM each shift runs its own chain to its own timetable, so
# the page draws one line per shift. The sheet keeps one submit / approve
# stamp for the day, so each shift's is written to ListStep from now on.
FLOW_SHIFT_STEP = {"declare": "company", "submit": "supervisor",
                   "approve": "manager", "plan": "la"}
FLOW_ORDER = ("declare", "submit", "approve", "plan")


def _lane_of(r, day):
    """The lane a row belongs to; a row with no file and no time is AM's."""
    return _row_shift(r, day) or "AM"


def _step_stamp(dl, day, rows, step, who, now):
    """Write which shift(s) a submit / approve moved, with how many rows."""
    if not _shift_mode(day):
        return
    counts = {}
    for r in rows:
        k = _lane_of(r, day)
        counts[k] = counts.get(k, 0) + 1
    for sh, n in sorted(counts.items()):
        db.session.add(ListStep(list_id=dl.id, shift=sh, step=step, at=now, by=who, n=n))


def _step_tag(dl, day, rows):
    """' · PTS PM' for the activity line, so the log names company and shift."""
    if not _shift_mode(day):
        return ""
    sub = db.session.get(Subcontractor, dl.subcontractor_id) if dl.subcontractor_id else None
    lanes = sorted({_lane_of(r, day) for r in rows})
    return " · %s %s" % ((sub.short or sub.name) if sub else "", "+".join(lanes))


def _shift_flow_window(day, shift, key):
    """A stage's window on the shift's own timetable: the company's 'by 14:00',
    then each desk from the one before it to its own deadline."""
    if key not in FLOW_SHIFT_STEP:
        if key == "watch":
            lo, hi = _shift_window(day, shift)
            return {"label": "run %s–%s · %s" % (lo.strftime("%H:%M"), hi.strftime("%H:%M"),
                                                 _dmy(day)), "ends": None}
        return None
    steps = {k: (off, hm) for k, _l, off, hm in SHIFT_STEPS[shift]}
    off, hm = steps[FLOW_SHIFT_STEP[key]]
    end = _due(day, off, hm)
    i = FLOW_ORDER.index(key)
    if i == 0:
        label = "by %s · %s" % (hm, _dmy(end.strftime("%Y-%m-%d")))
    else:
        _poff, phm = steps[FLOW_SHIFT_STEP[FLOW_ORDER[i - 1]]]
        label = "%s–%s · %s" % (phm, hm, _dmy(end.strftime("%Y-%m-%d")))
    return {"label": label, "ends": end.strftime("%Y-%m-%dT%H:%M")}


def _lane_snaps(day, sub_id, shift):
    """(first, latest) plan issued for this shift of the day - the company's own
    or the all-companies one. A plan issued before shifts were split counts for
    both lanes."""
    q = (PlanSnapshot.query.filter_by(day=day)
         .filter(PlanSnapshot.issued_at.isnot(None))
         .filter(db.or_(PlanSnapshot.subcontractor_id == sub_id,
                        PlanSnapshot.subcontractor_id.is_(None)))
         .filter(db.or_(PlanSnapshot.shift == shift, PlanSnapshot.shift.is_(None),
                        PlanSnapshot.shift == ""))
         .order_by(PlanSnapshot.issued_at).all())
    return (q[0], q[-1]) if q else (None, None)


def _lane_stamps(dl, day, shift, lanes_sent):
    """{'submit': (local, by), 'approve': (local, by)} for one shift. From
    ListStep when the sheet has any; for a sheet sent before those were
    written, the day's one stamp is given to the shift it must have been:
    before the run day it was the AM file, on the day the PM file (if the PM
    lane sent anything)."""
    out = {}
    steps = ListStep.query.filter_by(list_id=dl.id).order_by(ListStep.at).all()
    if steps:
        for s in steps:
            if s.shift == shift:
                out[s.step] = (_local(s.at), s.by or "")
        return out
    for step, at, by in (("submit", dl.submitted_at, dl.submitted_by),
                         ("approve", dl.confirmed_at, dl.confirmed_by)):
        if not at:
            continue
        loc = _local(at)
        guess = ("AM" if loc.strftime("%Y-%m-%d") < day
                 else "PM" if "PM" in lanes_sent else "AM")
        if guess == shift:
            out[step] = (loc, by or "")
    return out


def _lane_declared(day, sub_id, rows):
    """(last, by, first) for one shift's rows, from the rows' own declared_at;
    the login is the save / upload line nearest that moment."""
    ats = [r.declared_at for r in rows if getattr(r, "declared_at", None)]
    if not ats:
        return None, "", None
    last, first = max(ats), min(ats)
    tag = _dmy(day)
    evs = (ActivityEvent.query
           .filter(ActivityEvent.action.in_(("upload", "edit")),
                   ActivityEvent.ts >= last - timedelta(minutes=5),
                   ActivityEvent.ts <= last + timedelta(minutes=5),
                   db.or_(ActivityEvent.detail.like("Readiness sheet for %s %%" % tag),
                          ActivityEvent.detail.like("Saved the declaration for %s %%" % tag)))
           .all())
    by = ""
    if evs:
        own = ({u.username for u in User.query.filter_by(subcontractor_id=sub_id).all()}
               if sub_id else set())
        evs.sort(key=lambda e: (e.username not in own, abs((e.ts - last).total_seconds())))
        by = evs[0].username or ""
    return _local(last), by, _local(first)


def _flow_lanes(day, dl, subs, sub_id=None, today=None, now_l=None):
    """One company's shift day as two chains, AM then PM."""
    sid = dl.subcontractor_id if dl is not None else sub_id
    lanes = [_flow_entry(day, dl, subs, sub_id=sid, today=today, shift=sh, now_l=now_l)
             for sh in ("AM", "PM")]
    return {"company": subs.get(sid, "(no company)") if sid else None,
            "sheet_state": dl.state if dl is not None else "",
            "missed": any(x.get("missed") for x in lanes),
            "shifts": lanes}


def _flow_entry(day, dl, subs, sub_id=None, today=None, shift=None, now_l=None):
    """One company's day, as five stages: declare, submit, approve, plan,
    watch. Each stage is done, doing (started but unfinished), waiting (the
    chain is stuck on it), idle (not reached), none - there was nothing for
    this desk to do, so nobody at it did anything - or missed. None is NOT
    done: a tick says a person did their work, and on a day with no coal load
    the planner and the monitor did no work. `now` names the first stage that
    is waiting or doing - whose desk the day is sitting on.

    Missed (05/10/2026): the run day came and the company never declared a
    sheet for it. That day used to drop off the page - a quiet past day earned
    no card - so the one day the chain broke was the one day nobody could
    see. A sheet that never came is not "pending" either: nothing can still
    be done about a day that has already run. `sub_id` names the company when
    there is no sheet to read it from.

    `shift` (03/12/2026): only that shift's rows, on that shift's timetable -
    one lane of the two the Process page draws on an AM / PM day. A shift
    with no rows is a shift with no sheet, missed once the shift has begun."""
    st = {"pending": 0, "applied": 0, "approved": 0, "denied": 0}
    rows = []
    sheet, lane_st, first_snap = dl, {}, None
    if dl is not None:
        rows = DailyListRow.query.filter_by(list_id=dl.id).all()
        if shift:
            sent_lanes = {_lane_of(r, day) for r in rows
                          if (r.state or "pending") in ("applied", "approved", "denied")}
            lane_st = _lane_stamps(dl, day, shift, sent_lanes)
            rows = [r for r in rows if _lane_of(r, day) == shift]
        for r in rows:
            k = r.state or "pending"
            st[k] = st.get(k, 0) + 1
        sub_id = dl.subcontractor_id
        if shift and not rows:
            dl = None
    now_local = now_l or (datetime.utcnow() + LOCAL_OFFSET)
    if today is None:
        today = now_local.strftime("%Y-%m-%d")
    if shift:
        missed = dl is None and now_local >= _shift_window(day, shift)[0]
    else:
        missed = dl is None and day <= today
    gaps = (_fleet_gaps(dl, sub_id) if dl is not None and shift != "PM" else [])
    if shift:
        first_snap, snap = _lane_snaps(day, sub_id, shift)
        if dl is None or not st["approved"]:
            # Nothing of theirs is in that plan: no sheet for the shift, or a
            # sheet still on its way when the shift's plan went out.
            first_snap = snap = None
    else:
        snap = _issued_for(day, sub_id)
    if missed:
        # No sheet, no truck of theirs in any plan. The week's plan covers the
        # day on paper, and the day's plan went out for the companies that did
        # declare (28/10/2026: Hoanh Son missed 27/10 yet read "plan issued"
        # and "live on Monitor" off Bac Nam's plan) - neither is theirs.
        snap = None

    stages = []
    sname = (shift + " ") if shift else ""
    if missed:
        stages.append({"key": "declare", "who": "Subcontractor",
                       "state": "missed", "note": "no %ssheet was declared" % sname})
    elif dl is None:
        stages.append({"key": "declare", "who": "Subcontractor",
                       "state": "waiting",
                       "note": ("no %s sheet declared yet" % shift) if shift
                               else "no sheet declared for this day"})
    elif gaps:
        stages.append({"key": "declare", "who": "Subcontractor", "state": "doing",
                       "note": "%d of %d trucks updated - %d missing: %s"
                               % (len(rows), len(rows) + len(gaps), len(gaps),
                                  ", ".join(gaps[:6])
                                  + ("…" if len(gaps) > 6 else ""))})
    else:
        stages.append({"key": "declare", "who": "Subcontractor", "state": "done",
                       "note": "%d trucks declared" % len(rows)})

    sent = st["applied"] + st["approved"] + st["denied"]

    # A day nobody can run is not a day somebody forgot about. When every truck
    # is answered and every answer is a reason it is NOT running, there is
    # nothing to tick - so Submit rightly refuses, nothing reaches the manager,
    # and the list stays a draft for ever. Read literally that came out as
    # "nothing sent to the manager yet", which is word for word what a
    # supervisor who has not looked at the sheet gets. Two very different days,
    # one sentence. Judged on the declared status rather than the tick, because
    # the tick is the supervisor's choice and this is the company's answer.
    all_down = bool(rows) and not gaps and not sent and all(
        not readiness_import.is_running(r.note) for r in rows)

    # And whether a plan can come out of this sheet at all. The planner seeds
    # from trucks arriving at the mine to LOAD - that is what a mine arrival
    # time is - so a sheet with no arrival time for this day has nothing to
    # plan, however many trucks are on it and however correctly they are
    # declared. A day of nothing but FH is the ordinary way that happens: those
    # trucks are already loaded and running to port, so they are delivering,
    # but none of them is coming back to start a new cycle.
    #
    # Without this the chain marched on to the Planner, sat there as "20
    # approved truck(s), no plan issued yet", and went overdue at 16:30 -
    # asking for a plan that cannot exist. A day nobody can plan is not a
    # planner who has not planned it.
    if shift:
        # A PM truck due after midnight is still this day's PM (06:00-06:00).
        due_at_mine = sum(1 for r in rows if (r.arrive_hhmm or "").strip()
                          and _shift_of(day, r.arrive_date, r.arrive_hhmm))
        due_elsewhere = sum(1 for r in rows if (r.arrive_hhmm or "").strip()
                            and (r.arrive_date or "").strip()
                            and not _shift_of(day, r.arrive_date, r.arrive_hhmm))
    else:
        due_at_mine = sum(1 for r in rows
                          if r.arrive_date == day and (r.arrive_hhmm or "").strip())
        due_elsewhere = sum(1 for r in rows
                            if (r.arrive_date or "").strip() and r.arrive_date != day
                            and (r.arrive_hhmm or "").strip())
    nothing_to_plan = bool(rows) and not due_at_mine
    sub_by = (lane_st.get("submit", (None, ""))[1] if shift
              else (dl.submitted_by if dl is not None else ""))
    conf_by = (lane_st.get("approve", (None, ""))[1] if shift
               else (dl.confirmed_by if dl is not None else ""))
    if shift:
        revise = bool(lane_st.get("submit") and lane_st.get("approve")
                      and lane_st["submit"][0] == lane_st["approve"][0])
    else:
        revise = bool(dl is not None and dl.confirmed_by
                      and dl.confirmed_by == dl.submitted_by)

    if dl is None:
        sup = {"state": "idle", "note": ""}
    elif dl.state == "rejected" and (not shift or st["pending"]):
        sup = {"state": "doing",
               "note": "rejected by the manager, back with the supervisor"
                       + ((": " + dl.reject_reason) if dl.reject_reason else "")}
    elif sent:
        sup = {"state": "done",
               "note": "%d sent%s%s" % (sent,
                       (", %d held back" % st["pending"]) if st["pending"] else "",
                       (" by " + sub_by) if sub_by else "")}
    elif all_down:
        sup = {"state": "none",
               "note": "no trucks available today, %d declared down" % len(rows)}
    else:
        sup = {"state": "waiting" if stages[-1]["state"] == "done" else "idle",
               "note": "nothing sent to the manager yet"}
    stages.append(dict({"key": "submit", "who": "Supervisor"}, **sup))

    if dl is None:
        man = {"state": "idle", "note": ""}
    elif nothing_to_plan and not (st["approved"] or st["denied"]):
        # The chain stops at the supervisor. Approving trucks that cannot be
        # planned would make nothing plannable, so there is no decision here -
        # the sheet was sent, and that is where a day with no coal load ends.
        # A manager who already decided keeps that on the record (below).
        man = {"state": "none", "note": "nothing to approve - no coal load"}
    elif st["applied"] and _approval_closed(day, today):
        man = {"state": "missed",
               "note": "approval closed - %d truck(s) never approved" % st["applied"]}
    elif st["applied"]:
        man = {"state": "waiting",
               "note": "%d truck(s) awaiting approval" % st["applied"]}
    elif (dl.state == "confirmed" and not shift) or st["approved"] or st["denied"]:
        # A revise round is approved by the supervisor's own re-submit: the
        # same name on both means the manager step was passed through, not
        # acted on, and the card must not read as if a manager decided it.
        # (A shift lane reads it from the two stamps being one moment.)
        if revise:
            man = {"state": "done",
                   "note": "approved with the supervisor's re-submit (revise)"}
        else:
            man = {"state": "done",
                   "note": "%d approved, %d denied%s"
                           % (st["approved"], st["denied"],
                              (" by " + conf_by) if conf_by else "")}
    elif all_down:
        man = {"state": "none", "note": "nothing to approve"}
    else:
        man = {"state": "idle", "note": ""}
    stages.append(dict({"key": "approve", "who": "Manager"}, **man))

    if snap is not None:
        stages.append({"key": "plan", "who": "Planner", "state": "done",
                       "note": "plan issued"
                               + ((" by " + snap.issued_by)
                                  if getattr(snap, "issued_by", "") else "")})
    elif nothing_to_plan:
        stages.append({"key": "plan", "who": "Planner", "state": "none",
                       "note": "nothing to plan - no truck is due at the mine"
                               + ((", %d due on another day" % due_elsewhere)
                                  if due_elsewhere else "")})
    elif st["approved"]:
        stages.append({"key": "plan", "who": "Planner", "state": "waiting",
                       "note": "%d approved truck(s), no plan issued yet"
                               % st["approved"]})
    else:
        stages.append({"key": "plan", "who": "Planner", "state": "idle", "note": ""})

    if snap is not None:
        watch = {"state": "done", "note": "the day is live on Monitor"}
    elif nothing_to_plan:
        watch = {"state": "none", "note": "nothing to watch"}
    else:
        watch = {"state": "idle", "note": ""}
    stages.append(dict({"key": "watch", "who": "Monitor"}, **watch))

    # Each stage carries its window, and a stage still open past its window
    # says so - "pending" and "pending, and late" are different situations.
    # When each desk actually did its part (02/10/2026): the window says when
    # it was due, this says when it happened and who did it. Local time.
    did = {}
    again = None
    if shift:
        if dl is not None:
            d_last, d_by, d_first = _lane_declared(day, sub_id, rows)
            if not d_last and shift == "AM":
                d_last, d_by, d_first = _declared_stamp(day, sub_id)
            if d_last:
                did["declare"] = (d_last, d_by, d_first)
            for k in ("submit", "approve"):
                if k in lane_st:
                    did[k] = (lane_st[k][0], lane_st[k][1], None)
        if first_snap is not None:
            did["plan"] = (_local(first_snap.issued_at),
                           getattr(first_snap, "issued_by", "") or "", None)
            if snap.id != first_snap.id:
                again = _local(snap.issued_at).strftime("%Y-%m-%d %H:%M")
    elif dl is not None:
        d_last, d_by, d_first = _declared_stamp(day, sub_id)
        if d_last:
            did["declare"] = (d_last, d_by, d_first)
        if dl.submitted_at:
            did["submit"] = (_local(dl.submitted_at), dl.submitted_by or "", None)
        if dl.confirmed_at:
            did["approve"] = (_local(dl.confirmed_at), dl.confirmed_by or "", None)
    if not shift and snap is not None and snap.issued_at:
        # The FIRST issue is when the planner did the job. A plan issued again
        # the next evening is a revision, and timing the desk by it made a
        # plan that went out on time read as a day late (29/09/2026).
        first = snap
        if snap.day == day:
            first = (PlanSnapshot.query.filter_by(day=day)
                     .filter(PlanSnapshot.issued_at.isnot(None))
                     .order_by(PlanSnapshot.issued_at).first()) or snap
        did["plan"] = (_local(first.issued_at), getattr(first, "issued_by", "") or "", None)
        if first.id != snap.id:
            again = _local(snap.issued_at).strftime("%Y-%m-%d %H:%M")

    for s in stages:
        w = (_shift_flow_window(day, shift, s["key"]) if shift
             else _stage_window(day, s["key"]))
        if w and not w.get("ends"):
            s["window"] = w["label"]          # the shift's run hours: no deadline
            w = None
        got = did.get(s["key"])
        if got:
            s["at"] = got[0].strftime("%Y-%m-%d %H:%M")
            s["by"] = got[1]
            if got[2] and got[2].strftime("%Y-%m-%d %H:%M") != s["at"]:
                s["first_at"] = got[2].strftime("%Y-%m-%d %H:%M")
            if s["key"] == "plan" and again:
                s["again_at"] = again
            if w:
                try:
                    over = (got[0] - datetime.strptime(w["ends"], "%Y-%m-%dT%H:%M")
                            ).total_seconds() // 60
                    s["late_min"] = int(over) if over > 0 else 0
                except ValueError:
                    pass
        if w:
            s["window"] = w["label"]
            if s["state"] in ("waiting", "doing"):
                try:
                    s["overdue"] = now_local > datetime.strptime(
                        w["ends"], "%Y-%m-%dT%H:%M")
                except ValueError:
                    pass
        elif s["key"] == "watch" and not shift:
            s["window"] = "run day · " + _dmy(day)

    now = next((s for s in stages if s["state"] in ("waiting", "doing")), None)
    closed = next((s for s in stages if s["key"] == "approve" and s["state"] == "missed"), None)
    if closed is not None and (now is None or now["key"] != "submit"):
        # Nothing further can happen to this day: it was never approved, so it
        # is not monitored. Said in red at the top, not as "complete".
        now = dict(closed, state="missed", closed=True, overdue=True)
    if missed:
        return {"company": subs.get(sub_id) if sub_id else None, "shift": shift or "",
                "sheet_state": "", "no_load": False, "no_load_note": "",
                "missed": True, "stages": stages,
                "now": {"who": "Subcontractor", "missed": True, "overdue": True,
                        "window": stages[0].get("window", ""),
                        "note": "no %ssheet was declared for %s, so no truck was "
                                "approved and %s" % (sname, _dmy(day),
                                "a plan was issued without one" if snap is not None
                                else "no plan was issued")}}

    # Said once, at the top of the card, from the moment the sheet lands: a
    # day with no coal load is the single most important fact about that day,
    # and a note under the fourth of five dots is not where anyone finds it.
    if all_down:
        no_load = ("every truck is declared down (%d of %d), so nothing runs and "
                   "there is no plan to issue" % (len(rows), len(rows)))
    elif nothing_to_plan:
        no_load = ("no truck is due at the mine to load"
                   + ((" - %d due on another day" % due_elsewhere) if due_elsewhere
                      else "")
                   + ", so there is no plan to issue")
    else:
        no_load = ""

    return {"company": (subs.get(sub_id, "(no company)") if dl is not None
                        else subs.get(sub_id) if sub_id else None),
            "shift": shift or "",
            "sheet_state": sheet.state if sheet is not None else "",
            "no_load": bool(no_load),
            "no_load_note": no_load,
            "stages": stages,
            "now": ({"who": now["who"], "note": now["note"],
                     "overdue": bool(now.get("overdue")),
                     "closed": bool(now.get("closed")),
                     "window": now.get("window", "")} if now
                    else {"who": "",
                          "note": "no trucks available today" if all_down
                                  else "nothing to plan - no truck is due at "
                                       "the mine" if nothing_to_plan
                                  else "the whole chain has run"})}


GO_LIVE_KEY = "flowGoLive_v1"


def _go_live(tomorrow):
    """When each company with trucks in the fleet is first expected to declare.

    06/11/2026: the Process page expected only companies that had already
    declared a sheet, so PTS and BBC - 60 trucks in the fleet since 04/11 -
    were not on it at all. A company with active trucks is expected from the
    first run day it is seen with them, and that date is written down the
    first time, so it does not slide forward every day and a day it then
    misses shows as missed. {subcontractor_id: 'YYYY-MM-DD'}."""
    row = db.session.get(KVStore, GO_LIVE_KEY)
    try:
        known = {int(k): v for k, v in _json.loads(row.value).items()} if row and row.value else {}
    except (ValueError, TypeError):
        known = {}
    with_trucks = {sid for (sid,) in db.session.query(Truck.subcontractor_id)
                   .filter(Truck.subcontractor_id.isnot(None),
                           db.func.coalesce(Truck.status, "") != "deactivated")
                   .distinct().all()}
    new = {sid: tomorrow for sid in with_trucks if sid not in known}
    if new:
        known.update(new)
        payload = _json.dumps({str(k): v for k, v in known.items()})
        try:
            if row is None:
                db.session.add(KVStore(key=GO_LIVE_KEY, value=payload))
            else:
                row.value = payload
            db.session.commit()
        except Exception:                   # a lost race just writes it next time
            db.session.rollback()
    return {sid: d for sid, d in known.items() if sid in with_trucks}


@bp.get("/flow")
@login_required
def flow():
    """The chain per day: where each day stands and whose desk it is on."""
    if "flow" not in _views():
        return jsonify(error="Not your view"), 403
    now_local = datetime.utcnow() + LOCAL_OFFSET
    today = now_local.strftime("%Y-%m-%d")
    tomorrow = (now_local + timedelta(days=1)).strftime("%Y-%m-%d")
    back = min(int(request.args.get("days") or 7), 31)
    days = sorted({(now_local - timedelta(days=i)).strftime("%Y-%m-%d")
                   for i in range(back)} | {today, tomorrow}, reverse=True)
    subs = {s.id: (s.short or s.name) for s in Subcontractor.query.all()}
    # Who is expected to declare: every company that has declared a day, from
    # its first one on. Before a company's first sheet it was not on the
    # system yet, and that is not a day it missed.
    since = dict(db.session.query(DailyList.subcontractor_id,
                                  db.func.min(DailyList.list_date))
                 .filter(DailyList.subcontractor_id.isnot(None))
                 .group_by(DailyList.subcontractor_id).all())
    # ...and every company with trucks in the fleet, from its go-live day.
    for sid, first in _go_live(tomorrow).items():
        since[sid] = min(since.get(sid, first), first)
    # A subcontractor login sees its own company's days only (21/10/2026) -
    # another company's card names that company's trucks.
    mine = (getattr(current_user, "subcontractor_id", None)
            if _role() == "subcontractor" else None)
    if _role() == "subcontractor":
        since = {k: v for k, v in since.items() if k == mine}
    out, missed = [], []
    for day in days:
        q = DailyList.query.filter_by(list_date=day)
        if _role() == "subcontractor":
            q = q.filter(DailyList.subcontractor_id == mine)
        lists = q.order_by(DailyList.id).all()
        have = {dl.subcontractor_id for dl in lists}
        absent = sorted((sid for sid, first in since.items()
                         if first <= day and sid not in have),
                        key=lambda sid: subs.get(sid, ""))
        # AM / PM days (03/12/2026): one chain per shift, side by side.
        one = (lambda dl_, sid_=None: _flow_lanes(day, dl_, subs, sub_id=sid_, today=today,
                                                   now_l=now_local)) \
            if _shift_mode(day) else \
            (lambda dl_, sid_=None: _flow_entry(day, dl_, subs, sub_id=sid_, today=today))
        entries = ([one(dl) for dl in lists] + [one(None, sid) for sid in absent])
        if not entries:
            if day not in (today, tomorrow):
                continue    # before anybody was on the system
            entries = [one(None, mine)]
        for e in entries:
            if e.get("shifts"):
                missed += [{"date": day, "company": e["company"], "shift": x["shift"]}
                           for x in e["shifts"] if x.get("missed")]
            elif e.get("missed"):
                missed.append({"date": day, "company": e["company"]})
        out.append({"date": day, "today": day == today, "tomorrow": day == tomorrow,
                    "companies": entries})
    return jsonify(days=out, today=today, missed=missed, back=back)


@bp.post("/list/<action>")
@login_required
def act_list(action):
    if action not in ("submit", "confirm", "reject", "reopen"):
        return jsonify(error="unknown action"), 404
    d = request.get_json(force=True, silent=True) or {}
    day = d.get("date") or datetime.utcnow().strftime("%Y-%m-%d")
    if _asked_all(d):
        return _one_company_only()
    sub_id = _req_sub_id(d)
    dl = _find_list(day, sub_id)
    state = dl.state if dl else "none"
    if not _can(action, state):
        return jsonify(error="Your role (%s) may not %s a list in state '%s'"
                             % (_role(), action, state)), 403
    if not dl:
        return jsonify(error="no list for %s" % _dmy(day)), 404
    if action == "confirm" and _role() != "admin" and _approval_closed(day):
        prev = (datetime.strptime(day, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        return jsonify(error="Approval for %s is closed: it had to be approved on %s, "
                             "and that day has passed." % (_dmy(day), _dmy(prev)),
                       code="approval_closed"), 403
    if action == "submit":
        # A sheet saved before the fleet rule, or a truck taken out of the fleet
        # since: checked again before anything moves on (26/11/2026).
        _apply_fleet_rule(dl)
        db.session.flush()
        rows = DailyListRow.query.filter_by(list_id=dl.id).all()

        # The whole fleet answers before the list moves on: a truck missing
        # from the sheet is NOT a truck reported unavailable - it is a truck
        # nobody has asked about, and submitting around it hides the gap. The
        # company declares every truck (FH, BH, or the reason it is not
        # running); until then the declaration stays where it can be fixed.
        gaps = _fleet_gaps(dl, sub_id)
        if gaps:
            return jsonify(error="%d truck(s) have no update on this sheet: %s. "
                                 "Every truck needs a status (FH, BH, or the "
                                 "reason it is not running) before the list "
                                 "can be sent on."
                                 % (len(gaps), ", ".join(gaps)),
                           code="incomplete", missing=gaps), 400

        # Only the ticked rows go. Trucks still being chased stay with the
        # supervisor and can be sent later - one unresolved truck must not hold
        # up the thirty that are ready.
        moving = [r for r in rows if r.ready and (r.state or "pending") == "pending"]
        if not moving:
            return jsonify(error="No new trucks are ticked. Tick the trucks you are "
                                 "sending to the manager."), 400

    who, now = current_user.username, datetime.utcnow()
    moved = 0
    if action == "submit":
        # The normal chain stands: the supervisor sends, the MANAGER approves.
        # The one exception (2026-09-17) is a REVISE - a sheet handed back
        # through an allowed amend request. It was already approved once; the
        # fix does not need a second trip up the ladder, so the supervisor's
        # re-submit approves it directly and closes the revise round.
        revise = (dl.amend_state or "") == "allowed"
        for r in moving:
            r.state = "approved" if revise else "applied"
            moved += 1
        dl.submitted_by, dl.submitted_at = who, now
        _step_stamp(dl, day, moving, "submit", who, now)
        if revise:
            dl.confirmed_by, dl.confirmed_at = who, now
            _step_stamp(dl, day, moving, "approve", who, now)
            dl.amend_state = ""          # the round is closed by this approval
            _act("edit", "Revise re-submitted & approved %d truck(s) for %s%s"
                 % (moved, _dmy(day), _step_tag(dl, day, moving)))
        else:
            _act("edit", "Submitted %d truck(s) for %s to the manager%s"
                 % (moved, _dmy(day), _step_tag(dl, day, moving)))
        dl.reject_reason = ""
    elif action == "confirm":
        # Decide every row currently sitting with the manager: ticked is
        # approved, unticked is denied. Rows the supervisor has not sent are
        # untouched - they are not the manager's to decide yet.
        decided = DailyListRow.query.filter_by(list_id=dl.id, state="applied").all()
        for r in decided:
            r.state = "approved" if r.ready else "denied"
            moved += 1
        if not moved:
            return jsonify(error="Nothing is waiting for approval."), 400
        dl.confirmed_by, dl.confirmed_at = who, now
        _step_stamp(dl, day, decided, "approve", who, now)
        _act("edit", "Confirmed %d row(s) for %s%s"
             % (moved, _dmy(day), _step_tag(dl, day, decided)))
    elif action == "reject":
        reason = (d.get("reason") or "").strip()
        if not reason:
            return jsonify(error="a reason is required to reject"), 400
        for r in DailyListRow.query.filter_by(list_id=dl.id, state="applied").all():
            r.state = "pending"          # straight back to the supervisor
            moved += 1
        dl.rejected_by, dl.rejected_at = who, now
        dl.reject_reason = reason
        _act("edit", "Rejected the %s list: %s" % (_dmy(day), reason))
    db.session.commit()
    _restate(dl)
    db.session.commit()
    return jsonify(_list_payload(dl, day))


@bp.get("/config")
@login_required
def config():
    out = []
    for s in Shift.query.filter_by(active=True).order_by(Shift.ordering).all():
        checks = ShiftCheck.query.filter_by(shift_id=s.id).order_by(ShiftCheck.ordering).all()
        out.append({
            "id": s.id, "name": s.name,
            "start": s.start_hhmm, "end": s.end_hhmm,
            "checks": [{"code": c.code, "label": c.label} for c in checks],
        })
    return jsonify(shifts=out, role=getattr(current_user, "role", "monitor"))


@bp.get("/board")
@login_required
def board():
    """For one shift on one day: per check, which trucks are done and which are not."""
    day = request.args.get("date") or datetime.utcnow().strftime("%Y-%m-%d")
    try:
        lo, hi = _day_bounds(day)
    except ValueError:
        return jsonify(error="bad date"), 400

    shift = None
    sid = request.args.get("shift_id", type=int)
    if sid:
        shift = db.session.get(Shift, sid)
    if shift is None:
        shift = Shift.query.filter_by(active=True).order_by(Shift.ordering).first()
    if shift is None:
        return jsonify(error="no shifts configured"), 404

    checks = ShiftCheck.query.filter_by(shift_id=shift.id).order_by(ShiftCheck.ordering).all()
    sub_id = _req_sub_id()
    # By the day the trucks are DUE here, not the day the sheet was filed.
    due = _lists_for_run_day(day, sub_id)
    confirmed = [x for x in due if x.state == "confirmed"]
    # Any confirmed list opens the shift. The one kept for the message below is
    # the most advanced, so "still a draft" is only said when that is the whole
    # truth for the day.
    dl = (confirmed or due or [None])[0]

    # The confirmed list is what opens the cycles. Without one there is nothing to
    # expect, so the board is dormant - it does not invent work.
    if not confirmed:
        why = {
            "none": "No truck list has been made for this date.",
            "draft": "The list for this date is still a draft - the supervisor has "
                     "not submitted it yet.",
            "submitted": "The list has been submitted but the manager has not "
                         "confirmed it yet. Checks begin once it is confirmed.",
            "rejected": "The manager sent this list back. It must be corrected, "
                        "re-submitted and confirmed before monitoring starts.",
        }.get(dl.state if dl else "none", "No confirmed list for this date.")
        return jsonify(
            date=day, shift={"id": shift.id, "name": shift.name,
                             "start": shift.start_hhmm, "end": shift.end_hhmm},
            trucks=0, dormant=True, dormant_reason=why, checks=[],
            list_state=(dl.state if dl else "none"), role=_role(),
            subcontractor_id=sub_id,
        )

    # Only trucks actually SENT are monitored. A truck held back as pending was
    # never dispatched, so chasing it through the checkpoints would be nonsense.
    approved = [r.plate for r in
                DailyListRow.query.filter(
                    DailyListRow.list_id.in_([x.id for x in confirmed]),
                    DailyListRow.state == "approved")
                .order_by(DailyListRow.plate).all()]
    # The shift watches what the planner dispatched, for the same reason the
    # table above it does: a truck the plan never included was not sent, and
    # counting it as missed at a checkpoint blames a company for a truck nobody
    # asked to be there. Without an issued plan there is nothing narrower to go
    # on, so the confirmed list stands in.
    snap = _issued_for(day, sub_id)
    planned = {r.get("plate") for r in (snap.rows or [])} if snap else set()
    expected = [p for p in approved if p in planned] if planned else approved
    if not expected:
        return jsonify(
            date=day, shift={"id": shift.id, "name": shift.name,
                             "start": shift.start_hhmm, "end": shift.end_hhmm},
            trucks=0, dormant=True,
            dormant_reason="The confirmed list has no trucks marked ready.",
            checks=[], list_state=dl.state, role=_role(),
        )

    # Read from the stamps the Monitor table reads (22/09/2026), so the two
    # can no longer disagree, and no visit is rebuilt to answer.
    roles = geofence.roles()
    deadline = _shift_deadline(day, shift)
    overdue = datetime.utcnow() >= deadline

    # A checkpoint we have never once observed is blind, not failing. Never let a
    # blind checkpoint report trucks as 'missed' - that manufactures alarms.
    seen_anchor = actuals.seen_anchor_ids()
    stamped = actuals.stamps_for(day)
    paths = _route_paths(day)

    def on_route(plate, code):
        ev = CHECK_EVENTS.get(code)
        return ev is None or _applies(ev[0], ev[1], ev[2],
                                      paths.get(engine.norm_plate(plate), DEFAULT_PATH))

    def evidence(plate, code):
        ev = CHECK_EVENTS.get(code)
        if not ev:
            return None
        leg, role, edge = ev
        return stamped.get((engine.norm_plate(plate), leg, role, edge))

    out_checks = []
    for chk in checks:
        role_name, edge, phrase = CHECK_SPEC.get(chk.code, (None, "enter", chk.code))
        aid = roles.get(role_name) if role_name else None
        blind = (aid is None) or (aid not in seen_anchor)

        done, pending, missed, unverified = [], [], [], []
        for plate in expected:
            if not on_route(plate, chk.code):
                continue           # its route does not pass here
            when = evidence(plate, chk.code) if role_name else None
            if when:
                done.append({"plate": plate, "at": when.strftime("%Y-%m-%d %H:%M")})
            elif blind:
                unverified.append({"plate": plate})
            elif overdue:
                missed.append({"plate": plate})
            else:
                pending.append({"plate": plate})

        out_checks.append({
            "code": chk.code,
            "label": chk.label or phrase,
            "blind": blind,
            "blind_note": ("This checkpoint has never been observed by GPS. Trucks "
                           "are shown as unverified, not missed - we cannot see "
                           "here, which is not the same as a truck failing to "
                           "arrive." if blind else ""),
            "done": done, "pending": pending, "missed": missed,
            "unverified": unverified,
            "done_count": len(done), "pending_count": len(pending),
            "missed_count": len(missed), "unverified_count": len(unverified),
        })

    return jsonify(
        date=day,
        shift={"id": shift.id, "name": shift.name,
               "start": shift.start_hhmm, "end": shift.end_hhmm},
        trucks=len(expected),
        dormant=False,
        shift_over=overdue,
        deadline=_fmt(deadline),
        checks=out_checks,
        list_state=dl.state,
        confirmed_by=dl.confirmed_by,
        role=_role(),
    )


# ─── Today at the mine, by company ────────────────────────────────────────────
# The manager's question once the chain has run: of each company's trucks, how
# many did the plan send to the mine today, how many did it not - and why - and
# of the ones it sent, which have not turned up.
#
# The day is the day AT THE MINE, the same date its sheet carries. And a truck the
# GPS cannot see is "cannot verify", never "did not come": silence is missing
# evidence, not a missing truck.

_RUNNING = ("FH", "BH")


def _sheet_for_mine_day(day, sub_id):
    """The company's sheet for `day`, or its newest one before it.

    A sheet is dated by the day its trucks run, so the sheet for `day` is the one
    dated `day`. The newest earlier sheet stands in only to size the fleet."""
    return (DailyList.query
            .filter(DailyList.subcontractor_id == sub_id, DailyList.list_date <= day)
            .order_by(DailyList.list_date.desc()).first())


def _why_not_assigned(row, day):
    """One short reason a fleet truck is not in the day's plan, read off its row."""
    if row is None:
        return "Not on the sheet"
    status = (row.note or "").strip()
    if status and status not in _RUNNING:
        return status                       # Breakdown, Maintenance, No driver ...
    if (row.state or "pending") == "denied":
        return "Denied by the manager"
    if status == "FH":
        return "FH - loaded, not due at the mine"
    if not row.arrive_date:
        return "No arrival time"
    if row.arrive_date != day:
        return "Due another day"
    return "Approved, not planned"


def _hhmm(dt_local, day):
    """A local time, with the date only when it is not `day`. The value is
    already local (a plan time or a ping time); nothing is added."""
    if not dt_local:
        return None
    loc = dt_local
    if loc.strftime("%Y-%m-%d") == day:
        return loc.strftime("%H:%M")
    return loc.strftime("%d/%m/%Y %H:%M")


def _today_by_company(day, now):
    lo, _hi = _day_bounds(day)
    grace = timedelta(minutes=ON_TIME_MINUTES)
    # Plans, pings, stamps and mine arrivals are all on the local clock;
    # `now` and `lo` arrive in UTC, so they are moved onto it once here.
    now_l = now + LOCAL_OFFSET
    lo_l = lo + LOCAL_OFFSET

    # Read from the mine arrivals the GPS job records (22/09/2026) - an arrival
    # once seen is a fact and is not worked out again. A mine arrival is looked
    # for from 12 hours before the planned time, and planned times fall on
    # `day`; a day back covers that with room to spare.
    roles = geofence.roles()
    mine_id = roles.get("xppl")
    mine_enters = {}
    for m in MineArrival.query.filter(MineArrival.at >= lo_l - timedelta(days=1)).all():
        mine_enters.setdefault(m.key, []).append(m.at)

    anchors = [a for a in Anchor.query.all() if a.polygon]
    last_ping = {}
    for g in (_own_pings(GpsPing.query.filter(GpsPing.dt >= lo_l - timedelta(hours=12),
                                              GpsPing.dt <= now_l))
              .order_by(GpsPing.dt).all()):
        last_ping[engine.norm_plate(g.plate)] = g

    def where(g):
        for a in anchors:
            if engine.point_in_polygon(g.lat, g.lng, a.polygon):
                return a
        return None

    keys = ("fleet", "assigned", "not_assigned", "arrived", "late",
            "did_not_come", "unverified", "not_due", "bh", "fh", "other")
    total = dict.fromkeys(keys, 0)
    companies, issued = [], False
    for sub in Subcontractor.query.filter_by(active=True).order_by(Subcontractor.name).all():
        planned = {}
        snap = _issued_for(day, sub.id)
        if snap:
            issued = True
            for r in snap.rows or []:
                if r.get("sub_id") == sub.id and r.get("day") == day:
                    planned.setdefault(engine.norm_plate(r["plate"]), r)

        committed = {c.key: c.plate for c in FleetCommitment.query.filter_by(
            subcontractor_id=sub.id, released_on="").all()}
        sheet = _sheet_for_mine_day(day, sub.id)
        rows = {}
        if sheet:
            for r in DailyListRow.query.filter_by(list_id=sheet.id).all():
                rows[r.key or engine.norm_plate(r.plate)] = r
        if committed:
            fleet, basis = committed, "committed"
        else:
            # No fleet registered for this company: the trucks on its latest
            # sheet are the best record of what it has. The page says so.
            fleet, basis = {k: r.plate for k, r in rows.items()}, "sheet"
        if not fleet and not planned:
            continue

        # Only the sheet for this day says why a truck is not running on it. An
        # older sheet can size the fleet but not explain today - and when no
        # sheet was declared for today, that IS the reason.
        planning = sheet if sheet is not None and sheet.list_date == day else None

        # What the company declared for this day, in the terms the manager
        # reads: backhaul, fronthaul, or some reason it is not running.
        bh = fh = other = applied = 0
        other_groups = {}
        if planning is not None:
            for r in rows.values():
                s = (r.note or "").strip().upper()
                if s == "BH":
                    bh += 1
                elif s == "FH":
                    fh += 1
                else:
                    other += 1
                    other_groups.setdefault((r.note or "").strip() or "No status",
                                            []).append(r.plate)
                if (r.state or "") == "applied":
                    applied += 1

        reasons = {}
        for k in sorted(set(fleet) - set(planned), key=lambda x: fleet[x]):
            why = (_why_not_assigned(rows.get(k), day) if planning is not None
                   else "No sheet declared for %s" % _dmy(day))
            reasons.setdefault(why, []).append(fleet[k])

        arrived, late, gone, blind, waiting = [], [], [], [], []
        for k in sorted(planned, key=lambda x: planned[x]["plate"]):
            r = planned[k]
            item = {"plate": r["plate"], "planned": None}
            if r.get("start_role") and r["start_role"] != "xppl":
                # Its run starts elsewhere (A Ngo): the mine is not where it
                # is due, so there is nothing to judge here.
                item["elsewhere"] = r.get("start_name") or r["start_role"]
                waiting.append(item)
                continue
            try:
                due = datetime.strptime((r.get("t") or {}).get("arrive_mine"),
                                        "%Y-%m-%dT%H:%M")
            except (TypeError, ValueError):
                waiting.append(item)          # planned without a time: nothing to judge
                continue
            item["planned"] = _hhmm(due, day)
            window = (due - timedelta(hours=12), min(now_l, due + timedelta(hours=24)))
            got = min((e for e in mine_enters.get(k, [])
                       if window[0] <= e <= window[1]), default=None)
            g = last_ping.get(k)
            if got is None and g is not None and g.dt >= window[0]:
                here = where(g)
                if here is not None and here.id == mine_id:
                    got = g.dt                # at the mine now, visit not built yet
            if got is not None:
                mins = int(round((got - due).total_seconds() / 60))
                item.update(arrived=_hhmm(got, day), late_min=mins)
                arrived.append(item)
                if mins > ON_TIME_MINUTES:
                    late.append(item)
            elif now_l < due + grace:
                waiting.append(item)
            elif g is not None and g.dt >= due + grace:
                here = where(g)
                item.update(last_seen=_hhmm(g.dt, day),
                            where=here.name if here else "On the road")
                gone.append(item)
            else:
                item.update(last_seen=_hhmm(g.dt, day) if g else None)
                blind.append(item)

        c = {
            "id": sub.id, "company": sub.short or sub.name,
            "fleet": len(fleet), "fleet_basis": basis,
            "sheet_date": sheet.list_date if sheet else None,
            "planning_sheet": planning.list_date if planning is not None else None,
            "assigned": len(planned), "not_assigned": len(set(fleet) - set(planned)),
            "bh": bh, "fh": fh, "other": other,
            "other_detail": sorted(
                ({"status": s, "plates": sorted(p)}
                 for s, p in other_groups.items()),
                key=lambda x: (-len(x["plates"]), x["status"])),
            "sheet_state": planning.state if planning is not None else "",
            "waiting": applied,
            "approval_closed": bool(planning is not None
                                    and _approval_closed(planning.list_date)),
            "can_decide": bool(planning is not None
                               and _can("confirm", planning.state)
                               and (_role() == "admin"
                                    or not _approval_closed(planning.list_date))),
            "reasons": sorted(({"reason": k, "count": len(v), "plates": v}
                               for k, v in reasons.items()),
                              key=lambda x: (-x["count"], x["reason"])),
            "outside_fleet": sorted(planned[k]["plate"] for k in set(planned) - set(fleet)),
            "arrived": len(arrived), "arrived_rows": arrived, "late": len(late),
            "did_not_come": len(gone), "did_not_come_rows": gone,
            "unverified": len(blind), "unverified_rows": blind,
            "not_due": len(waiting), "not_due_rows": waiting,
        }
        companies.append(c)
        for k in keys:
            total[k] += c[k]

    return dict(date=day, now=_fmt(now), issued=issued, companies=companies,
                total=total, on_time_minutes=ON_TIME_MINUTES)


@bp.get("/today-by-company")
@login_required
def today_by_company():
    """Per company, for one day at the mine: assigned, not assigned and why, and
    which assigned trucks have not turned up."""
    if "approvals" not in _views():
        return jsonify(error="Not your view"), 403
    day = request.args.get("date")
    if not day:
        # No date asked for: open on the LATEST day any company has declared -
        # usually tomorrow's sheet - because that is the one waiting on the
        # manager, not the day already running.
        day = (db.session.query(db.func.max(DailyList.list_date)).scalar()
               or (datetime.utcnow() + LOCAL_OFFSET).strftime("%Y-%m-%d"))
    try:
        _day_bounds(day)
    except ValueError:
        return jsonify(error="Bad date: %s" % day), 400
    return jsonify(**_today_by_company(day, datetime.utcnow()))
