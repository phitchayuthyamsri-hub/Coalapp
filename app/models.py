"""
Database models. SQLite by default; one shared dataset for the whole team.
Users exist only for login — operational data is global (shared source of truth).
"""
from datetime import datetime
from flask_sqlalchemy import SQLAlchemy
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash

db = SQLAlchemy()


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    pw_hash = db.Column(db.String(255), nullable=False)
    created = db.Column(db.DateTime, default=datetime.utcnow)
    is_admin = db.Column(db.Boolean, default=False, nullable=False)
    allowed_tabs = db.Column(db.Text)  # JSON list of allowed tab keys; NULL = all tabs
    lang = db.Column(db.String(2), default="en")
    default_page = db.Column(db.String(20))   # tab key to open on login
    can_edit = db.Column(db.Boolean, default=True, nullable=False)
    allowed_apps = db.Column(db.Text)   # JSON list of app keys; NULL = all apps
    # Sessions this login opened before this moment are ended on their next
    # request (21/10/2026) - "log everyone out". UTC. Never set for an admin.
    logout_before = db.Column(db.DateTime)
    # spectator = read-only observer (no submit, no confirm, no upload)
    role = db.Column(db.String(20), default="monitor")
    # spectator | subcontractor | monitor | supervisor | manager | admin
    # Set only for role='subcontractor': which company this login belongs to.
    # It scopes everything they can see to their own trucks.
    subcontractor_id = db.Column(db.Integer, index=True)
    # Which OPERATIONS positions this login may open (JSON list of view keys:
    # subcontractor, readiness, approvals, planner, monitor, map, flow).
    # NULL = follow the role's ladder, which is the default for everyone.
    allowed_views = db.Column(db.Text)
    # When this person last cleared their alerts. A confirmed list newer than
    # this is still waiting to be looked at. Held per user rather than per list
    # because the same list is news to the planner and old to the manager who
    # confirmed it.
    alerts_seen_at = db.Column(db.DateTime)

    def set_password(self, pw):
        self.pw_hash = generate_password_hash(pw)

    def check_password(self, pw):
        return check_password_hash(self.pw_hash, pw)


class Truck(db.Model):
    """Fleet entry."""
    id = db.Column(db.Integer, primary_key=True)
    plate = db.Column(db.String(40), unique=True, nullable=False)
    status = db.Column(db.String(20), default="online")  # online/maintenance/breakdown/deactivated
    # The person driving it. Held here rather than on the daily list because a
    # truck keeps its driver across days, and the monitor needs the name beside
    # the plate when a truck is late.
    driver = db.Column(db.String(120), default="")
    phone = db.Column(db.String(40), default="")
    gps_provider = db.Column(db.String(40), default="")
    eff_from = db.Column(db.String(10), default="")  # YYYY-MM-DD
    eff_to = db.Column(db.String(10), default="")
    added = db.Column(db.DateTime, default=datetime.utcnow)
    # When this truck was last ASKED for, which is not when it last answered.
    # Pacing on the last ping instead would poll a silent truck hardest, which
    # is backwards: a truck that has stopped reporting is the one where more
    # requests achieve least.
    gps_last_pull = db.Column(db.DateTime, index=True)
    # The one route this truck runs. Set on the declaration list, kept here
    # because a truck keeps its route across days. One column, so one route -
    # a truck cannot be on two, and readiness will later be split by it.
    # Since 30/09 only the fallback for a day whose sheet names no route, and
    # since 21/10 no longer shown on the Fleet page.
    route_id = db.Column(db.Integer, index=True)
    # The subcontractor company the truck belongs to (21/10/2026). Decides
    # which company's logins see it on the Fleet page; set by the admin.
    subcontractor_id = db.Column(db.Integer, index=True)


class Route(db.Model):
    """One directed path: a named, ordered list of Locations, and its KIND.

    Settled 20/09/2026. A corridor is not one line and the way home is not the
    way out reversed, so each direction is its own route rather than a second
    leg on a shared one: Mine to Port is one route, Port to Mine is another,
    Mine to A Ngo is another again. That keeps a path a single thing that can
    be named, reused and locked to on its own.

    `kind` says which half of a cycle the path serves:
        fronthaul   the laden run out
        backhaul    the way home
        any         either, or neither - a path that is just a path

    It is a label on the path, not a rule about it: nothing is refused for
    disagreeing with its kind, because a stop list cannot know which way a
    truck meant to be going.
    """
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(80), unique=True, nullable=False)
    kind = db.Column(db.String(12), default="any")   # fronthaul / backhaul / any
    # Whether trucks are running it yet (21/09/2026). A route can be built -
    # stops, legs, trucks assigned - ahead of the day it starts, and until then
    # its trucks are not asked for on the declaration: they are not "missing",
    # there is nothing for them to do. New routes start launched, so a truck is
    # only excused when somebody has said its route is not running.
    launched = db.Column(db.Boolean, default=True)
    sequence = db.Column(db.JSON, default=list)      # [anchor_id, ...] in order
    note = db.Column(db.String(300), default="")
    created_by = db.Column(db.String(80), default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class Visit(db.Model):
    """One truck inside one zone - what engine.build_visits() derives.

    The derived layer (plan of 19/09/2026). Every analytics page rebuilds these
    from the whole ping table on each request, which is work that grows with
    history and is repeated constantly. A visit, once its zone has been left
    and the window has settled, can never change: stored here, it is computed
    once and read forever.

    `frozen_at` set = settled and trusted. NULL = still in the live tail, kept
    for comparison only. Nothing reads this table until the switch-over.
    """
    id = db.Column(db.Integer, primary_key=True)
    plate = db.Column(db.String(40), index=True, nullable=False)
    anchor_id = db.Column(db.Integer, index=True, nullable=False)
    anchor_name = db.Column(db.String(120), default="")
    visit_num = db.Column(db.Integer, default=0)
    enter = db.Column(db.DateTime, index=True, nullable=False)
    exit = db.Column(db.DateTime)
    open = db.Column(db.Boolean, default=False)
    ping_count = db.Column(db.Integer, default=0)
    frozen_at = db.Column(db.DateTime)
    __table_args__ = (db.UniqueConstraint("plate", "anchor_id", "enter",
                                          name="uq_visit"),)


class Cycle(db.Model):
    """One mine-to-mine run - what engine.recompute_sequences() derives.

    Columns are the timing fields the status engine already reads, one per
    stage, so a stored row hands back exactly the dict it was built from. A
    cycle is CLOSED when `xppl_r` is set: the truck reached the mine again.
    Only a closed cycle is ever frozen - an open one is still being written by
    the road.
    """
    id = db.Column(db.Integer, primary_key=True)
    plate = db.Column(db.String(40), index=True, nullable=False)
    cycle_date = db.Column(db.DateTime, index=True, nullable=False)
    xppl_in = db.Column(db.DateTime)
    xppl_out = db.Column(db.DateTime)
    loading_in = db.Column(db.DateTime)
    loading_out = db.Column(db.DateTime)
    lalay_out_in = db.Column(db.DateTime)
    lalay_out_out = db.Column(db.DateTime)
    ql49_out_in = db.Column(db.DateTime)
    ql49_out_out = db.Column(db.DateTime)
    chan_may_in = db.Column(db.DateTime)
    chan_may_out = db.Column(db.DateTime)
    ql49_back_in = db.Column(db.DateTime)
    ql49_back_out = db.Column(db.DateTime)
    detour_in = db.Column(db.DateTime)
    detour_out = db.Column(db.DateTime)
    lalay_back_in = db.Column(db.DateTime)
    lalay_back_out = db.Column(db.DateTime)
    xppl_r = db.Column(db.DateTime)
    backhaul_type = db.Column(db.String(20))
    frozen_at = db.Column(db.DateTime)
    __table_args__ = (db.UniqueConstraint("plate", "cycle_date",
                                          name="uq_cycle"),)


class GpsPing(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    plate = db.Column(db.String(40), index=True, nullable=False)
    dt = db.Column(db.DateTime, index=True, nullable=False)
    lat = db.Column(db.Float, nullable=False)
    lng = db.Column(db.Float, nullable=False)
    speed = db.Column(db.Float, default=0.0)
    status = db.Column(db.String(40), default="")
    source = db.Column(db.String(120), default="")
    # The provider's own reading of where that is ("X. La Lay, Quảng Trị"),
    # kept as sent (22/09/2026). TCT sends one on every position; a provider
    # that does not leaves it blank.
    address = db.Column(db.String(200), default="")


class Anchor(db.Model):
    """Geofence zone. polygon stored as JSON list of [lat,lng].

    `polygon` and `min_dwell_min` here are the CURRENT shape - what the maps
    draw and what a ping captured from now on is judged by. Every shape the
    zone has ever had, and when each took effect, is in AnchorVersion, and
    that is what the visit engine reads, so a change never rewrites history.
    """
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    color = db.Column(db.String(20), default="#34c759")
    category = db.Column(db.String(40), default="")
    caption = db.Column(db.String(60), default="")
    polygon = db.Column(db.JSON, nullable=False)
    min_dwell_min = db.Column(db.Integer, default=5)
    role = db.Column(db.String(20), default="")  # xppl/loading/border/ql49/ql49b/ql49p/port/detour

    # -- working conditions of the PLACE (20/09/2026) -----------------------
    # What the site is and when it can be used. These describe the place, not
    # its shape, so they change in place and are deliberately NOT versioned:
    # none of them can alter how a past ping was judged, which is the only
    # thing AnchorVersion exists to protect.
    #
    # loading_time_min is NOT min_dwell_min above. min_dwell_min is the
    # geofence threshold - how long a truck must sit inside before the engine
    # calls it a visit at all. loading_time_min is how long the work there is
    # expected to take. One is a measuring rule, the other is a fact about the
    # site, and they are easy to confuse, so they are named apart.
    loc_type = db.Column(db.String(20), default="")     # load/unload/load_unload/border/highway

    # A window belongs to a DIRECTION, not to the place (user, 20/09/2026).
    # QL49 admits traffic to the port on one schedule and traffic back on
    # another; Lalay is open one way and unrestricted the other. One pair of
    # times could say neither. "out" is the laden run towards Chan May, "back"
    # is the return towards XPPL - the same words the cycle engine already
    # uses (lalay_out_in, lalay_back_in), so there is one vocabulary, not two.
    # All four blank = no restriction in either direction.
    window_out_open = db.Column(db.String(5), default="")    # "HH:MM", to port
    window_out_close = db.Column(db.String(5), default="")   # may be < open: over midnight
    window_back_open = db.Column(db.String(5), default="")   # "HH:MM", to mine
    window_back_close = db.Column(db.String(5), default="")
    loading_bays = db.Column(db.Integer)                # NULL = not recorded, which is not 0
    loading_time_min = db.Column(db.Integer)            # planned minutes of work on site

    # A retired zone stops matching from this moment and never before. It is
    # kept, not deleted, because the visits it produced are still history.
    retired_at = db.Column(db.DateTime)


class AnchorVersion(db.Model):
    """One shape of a geofence and the moment it took effect.

    valid_from is on the same clock as GpsPing.dt (local, UTC+7), because the
    only thing it is ever compared with is a ping's time. NULL means "since
    the beginning" - the shape a zone had before anyone changed it.
    """
    id = db.Column(db.Integer, primary_key=True)
    anchor_id = db.Column(db.Integer, index=True, nullable=False)
    polygon = db.Column(db.JSON, nullable=False)
    min_dwell_min = db.Column(db.Integer, default=5)
    valid_from = db.Column(db.DateTime, index=True)
    set_by = db.Column(db.String(80), default="")


class RouteLeg(db.Model):
    """Per-leg polyline + speed. points stored as JSON list of [lat,lng]."""
    id = db.Column(db.Integer, primary_key=True)
    leg_key = db.Column(db.String(40), unique=True, nullable=False)
    label = db.Column(db.String(120), default="")
    points = db.Column(db.JSON)  # None until drawn
    # The leg's real road distance. Authoritative when set, because the drawn
    # line is thinned for the map and re-summing it loses about a percent -
    # and because summing thousands of points on every plan run is wasteful
    # when the number is already known.
    road_km = db.Column(db.Float)
    speed = db.Column(db.Float, default=40.0)
    # Which two Locations this leg runs between (20/09/2026). The six original
    # legs are keyed by fixed names the planner calls by hand and carry NULLs
    # here; a leg added since says which stops it joins, which is what a
    # planner walking a route's stops needs in order to find it.
    from_anchor_id = db.Column(db.Integer, index=True)
    to_anchor_id = db.Column(db.Integer, index=True)
    # Which way round, when there is more than one way between the same two
    # stops - "A Luoi" against "Dakrong". The corridor has always had this: two
    # legs home from the port, one via QL9 and one via QL49, told apart by hand
    # in their keys. A leg added from the page says it properly, so the pair of
    # stops plus the via is what has to be unique, not the pair alone.
    via = db.Column(db.String(40), default="")


class DataIssue(db.Model):
    """Something wrong or missing in what a subcontractor sent - a phone that
    cannot be dialled, a driver nobody named, one number on two trucks.

    The control tower enters their lists as given and does not repair them
    (05/11/2026): the gap should cost the company that left it. This is the
    record that makes that stick - when the missing number is needed at 2am,
    the date it was first reported and the file it came in are already here.
    """
    id = db.Column(db.Integer, primary_key=True)
    subcontractor_id = db.Column(db.Integer, index=True)   # None = not one company
    plate = db.Column(db.String(400), default="")           # one, or several, or blank
    kind = db.Column(db.String(20), default="other")        # phone|driver|trailer|plate|gps|list|other
    sent = db.Column(db.String(300), default="")            # exactly what they sent
    detail = db.Column(db.Text, default="")                 # what is wrong, and what it breaks
    source = db.Column(db.String(200), default="")          # the file / message it came in
    first_seen = db.Column(db.String(10), default="")       # YYYY-MM-DD it was first sent so
    last_seen = db.Column(db.String(10), default="")        # YYYY-MM-DD it was last sent so
    status = db.Column(db.String(10), default="open", index=True)   # open|fixed
    fixed_at = db.Column(db.DateTime)
    fixed_by = db.Column(db.String(80), default="")
    fixed_note = db.Column(db.String(300), default="")
    created_by = db.Column(db.String(80), default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


class Notice(db.Model):
    """Something the operation has been told, and who it was told to.

    The confirmed-list alert is derived from DailyList timestamps, which works
    because confirming is a state change with a time on it. Issuing a revision
    is not: it is a decision that leaves no other trace, so it needs a record of
    its own or there is nothing to alert anyone about afterwards.
    """
    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(20), default="revision")
    day = db.Column(db.String(10), index=True)      # the day at the mine
    subcontractor_id = db.Column(db.Integer, index=True)   # None = all companies
    title = db.Column(db.String(200), default="")
    detail = db.Column(db.JSON)                     # the figures as they stood
    # Which roles this was addressed to, comma separated. Stored rather than
    # inferred so a later change to who counts as "monitoring" cannot silently
    # rewrite who was told at the time.
    audience = db.Column(db.String(120), default="monitor,mine")
    created_by = db.Column(db.String(80), default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


class DispatchPlanRow(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    plate = db.Column(db.String(40))
    key = db.Column(db.String(40), index=True)
    load_start = db.Column(db.DateTime)
    port_arrive = db.Column(db.DateTime)


class LoadActualRow(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    plate = db.Column(db.String(40))
    key = db.Column(db.String(40), index=True)
    load_in = db.Column(db.DateTime)
    net = db.Column(db.Float)
    ticket = db.Column(db.String(80), default="")


class SubFleetRow(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    plate = db.Column(db.String(40))
    key = db.Column(db.String(40), index=True)
    declared_haul = db.Column(db.String(20), default="")
    claimed_arrive_mine = db.Column(db.DateTime)


class KVStore(db.Model):
    """Shared key-value mirror of the full tool's localStorage (team-wide)."""
    key = db.Column(db.String(255), primary_key=True)
    value = db.Column(db.Text)


class LoginEvent(db.Model):
    """One row per successful login (for country / history)."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, index=True)
    username = db.Column(db.String(80))
    ts = db.Column(db.DateTime, default=datetime.utcnow)
    ip = db.Column(db.String(64))
    country = db.Column(db.String(80))
    country_code = db.Column(db.String(4))


class AreaTime(db.Model):
    """Aggregated dwell time per user / area / day."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, index=True)
    username = db.Column(db.String(80))
    page = db.Column(db.String(40))
    day = db.Column(db.String(10))   # YYYY-MM-DD
    seconds = db.Column(db.Integer, default=0)
    __table_args__ = (db.UniqueConstraint("user_id", "page", "day", name="uq_areatime"),)


class ActivityEvent(db.Model):
    """One row per discrete user action (tab open, sort, upload, calc, etc.)."""
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, index=True)
    username = db.Column(db.String(80))
    ts = db.Column(db.DateTime, default=datetime.utcnow, index=True)
    action = db.Column(db.String(40))   # open_tab | sort | upload | calculate | export | manual_time | language | edit
    detail = db.Column(db.String(300))


class ReturnRoute(db.Model):
    """Per-truck, per-day return-route selection and cost (WI LA-NT-001 §5.3).

    One row per truck per plan date — the route changes daily, so this is a
    record, not an attribute of the truck. Retained so that "route selected and
    cost incurred per truck" is reportable rather than absorbed.
    """
    id = db.Column(db.Integer, primary_key=True)
    plate = db.Column(db.String(40), nullable=False)
    key = db.Column(db.String(40), index=True, nullable=False)   # normalized plate
    plan_date = db.Column(db.String(10), index=True, nullable=False)  # YYYY-MM-DD
    route = db.Column(db.String(10), default="hue")   # hue (default) | ql49
    cost_variance = db.Column(db.Float)               # only for the non-default route
    note = db.Column(db.String(300), default="")
    set_by = db.Column(db.String(80))
    set_at = db.Column(db.DateTime, default=datetime.utcnow)
    approved_by = db.Column(db.String(80))
    approved_at = db.Column(db.DateTime)
    __table_args__ = (db.UniqueConstraint("key", "plan_date", name="uq_returnroute"),)


class Shift(db.Model):
    """A monitoring shift. Shifts are DATA, not code - NT can add, remove or
    retime them without a rebuild (the 2-or-3 shift question stays open)."""
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(60), nullable=False)
    start_hhmm = db.Column(db.String(5), default="06:00")   # local time, UTC+7
    end_hhmm = db.Column(db.String(5), default="14:00")
    ordering = db.Column(db.Integer, default=0)
    active = db.Column(db.Boolean, default=True, nullable=False)


class ShiftCheck(db.Model):
    """One agenda line on a shift. `code` names the corridor event the check
    asks about; it maps onto the Anchor roles the geofence engine already
    detects, so a check is answered from GPS rather than by hand."""
    id = db.Column(db.Integer, primary_key=True)
    shift_id = db.Column(db.Integer, index=True, nullable=False)
    code = db.Column(db.String(30), nullable=False)
    # arrive_mine | load_done | depart_border | depart_ql49 | arrive_port | unload_done
    label = db.Column(db.String(160), default="")
    ordering = db.Column(db.Integer, default=0)


class DailyList(db.Model):
    """The day's truck list as it moves supervisor -> manager.

    draft -> submitted -> confirmed, or submitted -> rejected (back to draft).
    Once confirmed the list is locked: only a manager or an admin may change it.
    """
    id = db.Column(db.Integer, primary_key=True)
    # The day these trucks are USED - the day they run at the mine. Not the day
    # the sheet was sent: one date, meaning one thing, on every page.
    list_date = db.Column(db.String(10), index=True, nullable=False)   # YYYY-MM-DD
    # One list per subcontractor per day - the manager reviews each company's
    # list separately. NULL means a legacy list from before per-sub lists.
    subcontractor_id = db.Column(db.Integer, index=True)
    state = db.Column(db.String(12), default="draft", nullable=False)
    submitted_by = db.Column(db.String(80))
    submitted_at = db.Column(db.DateTime)
    confirmed_by = db.Column(db.String(80))
    confirmed_at = db.Column(db.DateTime)
    rejected_by = db.Column(db.String(80))
    rejected_at = db.Column(db.DateTime)
    reject_reason = db.Column(db.String(400), default="")
    # Asking for the list back. Once it is sent, the company cannot edit it -
    # correctly, because somebody is now working from it - so instead of a
    # locked door there is a request, and a supervisor who answers it.
    amend_state = db.Column(db.String(10), default="")   # ''|pending|allowed|denied
    amend_by = db.Column(db.String(80), default="")
    amend_at = db.Column(db.DateTime)
    amend_note = db.Column(db.String(300), default="")
    amend_by_role = db.Column(db.String(20), default="")
    # The GPS hint as it stood when the company FIRST declared the day
    # (08/10/2026): stamped once, never moved by a later upload or save, so the
    # hint beside a declaration is what the GPS said when it was made.
    hint_at = db.Column(db.DateTime)                 # UTC
    hint_by = db.Column(db.String(80), default="")
    hint = db.Column(db.JSON)                        # _gps_view(day, sub)
    amend_decided_by = db.Column(db.String(80), default="")
    amend_decided_at = db.Column(db.DateTime)
    amend_reason = db.Column(db.String(300), default="")
    # A fingerprint of what the list actually says. Two lists with the same one
    # are the same declaration filed twice - usually yesterday's sheet sent
    # again with the date changed and nothing else looked at.
    content_hash = db.Column(db.String(40), index=True)
    # 'use' once list_date means the day the trucks are used. Sheets filed before
    # that carried the day they were SENT; startup moves each forward one day,
    # exactly once, and stamps it - so no restart can move it again.
    date_basis = db.Column(db.String(8), default="use")

    __table_args__ = (db.UniqueConstraint("list_date", "subcontractor_id",
                                          name="uq_daily_list"),)

    @property
    def locked(self):
        return self.state == "confirmed"


class DailyListRow(db.Model):
    """One truck on the day's list.

    Each row carries its own state, separate from the list's. Ticking a truck
    sends it; leaving it unticked holds it as `pending` with a written reason,
    so a truck that is not going is parked rather than deleted and can still be
    sent or rejected later.
    """
    id = db.Column(db.Integer, primary_key=True)
    list_id = db.Column(db.Integer, index=True, nullable=False)
    plate = db.Column(db.String(40), nullable=False)
    key = db.Column(db.String(40), index=True)     # normalised plate
    ready = db.Column(db.Boolean, default=True, nullable=False)   # the tick
    state = db.Column(db.String(10), default="pending")       # pending|approved|denied
    location = db.Column(db.String(60), default="")           # from the sheet
    sheet_status = db.Column(db.String(30), default="")       # Loaded / Empty
    reason = db.Column(db.String(300), default="")  # required when held back (Gap Rule)
    arrive_date = db.Column(db.String(10), default="")  # planned arrival at the mine
    arrive_hhmm = db.Column(db.String(5), default="")
    # When a truck that is not running is expected back. The sheet has always
    # asked for it; until now it was read and thrown away.
    back_in_service = db.Column(db.String(10), default="")
    # The declarer's own words. Separate from note, which carries the status
    # itself, so a remark is not overwritten by it.
    remark = db.Column(db.String(300), default="")
    note = db.Column(db.String(300), default="")
    # The route this truck runs on THIS day (30/09/2026). A truck no longer
    # has one route for good: the declaration says which, day by day. NULL
    # means the sheet did not say, and the fleet's own route applies.
    route_id = db.Column(db.Integer)
    # Which run of the truck this row is, 1 for the first (21/11/2026). A truck
    # on a short route (Mine : A Ngo) is back at the mine within the day, so it
    # can be declared again on the same sheet at a later time: trip 2, 3 ...
    # An extra trip belongs to the plan of the sheet it is on, even when it
    # reaches the mine after midnight.
    trip = db.Column(db.Integer, default=1)
    # AM / PM files (21/11/2026, from the 24/11 sheets): which file the row came
    # in - AM is the day 06:00-18:00, PM 18:00 to 06:00 the next morning - and
    # when the company declared it, so a file after the deadline reads late.
    shift = db.Column(db.String(2), default="")
    declared_at = db.Column(db.DateTime)


class ListStep(db.Model):
    """When the supervisor sent, and the manager approved, one SHIFT of a
    day's sheet (03/12/2026). The sheet keeps one submitted_at / confirmed_at
    for the whole day, so once the PM file went through, the AM file's times
    were gone - and the Process page shows AM and PM as two chains. A new
    table, so nothing about the existing rows has to be migrated."""
    id = db.Column(db.Integer, primary_key=True)
    list_id = db.Column(db.Integer, index=True, nullable=False)
    shift = db.Column(db.String(2), default="")
    step = db.Column(db.String(10), nullable=False)      # submit | approve
    at = db.Column(db.DateTime, default=datetime.utcnow)  # UTC
    by = db.Column(db.String(80), default="")
    n = db.Column(db.Integer, default=0)                  # rows it moved


class MonitorRemark(db.Model):
    """The monitor team's own note on one truck for one day.

    Shift handover written in the row itself - "driver called, border queue,
    resumes 14:00" - rather than in a chat the next shift never rereads. One
    note per (day, truck); the newest writer wins and is named.
    """
    id = db.Column(db.Integer, primary_key=True)
    day = db.Column(db.String(10), index=True, nullable=False)
    key = db.Column(db.String(40), index=True, nullable=False)   # normalised plate
    text = db.Column(db.String(300), default="")
    by = db.Column(db.String(80), default="")
    at = db.Column(db.DateTime)


class GpsIngestRun(db.Model):
    """One row per GPS ingestion poll (audit trail + status for /gps-capture)."""
    id = db.Column(db.Integer, primary_key=True)
    provider = db.Column(db.String(40), index=True)   # tct | adsun | ...
    source = db.Column(db.String(120), default="")    # api:tct etc.
    started = db.Column(db.DateTime, default=datetime.utcnow)
    finished = db.Column(db.DateTime)
    fetched = db.Column(db.Integer, default=0)        # rows returned by provider
    inserted = db.Column(db.Integer, default=0)       # new rows stored (dedup'd)
    error = db.Column(db.String(500), default="")

class Subcontractor(db.Model):
    """A haulage company committed to the project."""
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False)
    short = db.Column(db.String(40), default="")      # what appears in tables
    active = db.Column(db.Boolean, default=True, nullable=False)
    contact = db.Column(db.String(200), default="")
    added = db.Column(db.DateTime, default=datetime.utcnow)


class FleetCommitment(db.Model):
    """One truck committed by one subcontractor for the project.

    This is the contract, not a convenience index. The fleet is agreed up front
    and holds for the project, so a truck cannot leave by quietly missing from
    tomorrow's sheet - it leaves only by an explicit, recorded release. Daily
    readiness is measured against these rows.
    """
    id = db.Column(db.Integer, primary_key=True)
    subcontractor_id = db.Column(db.Integer, index=True, nullable=False)
    plate = db.Column(db.String(40), nullable=False)
    key = db.Column(db.String(40), index=True, nullable=False)   # normalised
    committed_from = db.Column(db.String(10), default="")        # YYYY-MM-DD
    released_on = db.Column(db.String(10), default="")           # set = no longer committed
    release_reason = db.Column(db.String(300), default="")
    released_by = db.Column(db.String(80), default="")
    released_at = db.Column(db.DateTime)
    note = db.Column(db.String(300), default="")
    __table_args__ = (db.UniqueConstraint("subcontractor_id", "key",
                                          name="uq_commitment"),)

    @property
    def committed(self):
        return not self.released_on

class PlanSetting(db.Model):
    """A tunable number the planner uses.

    These are estimates that will be corrected as the operation runs, so they are
    rows rather than constants - changing a loading time or a gate window must not
    require a deployment.
    """
    key = db.Column(db.String(40), primary_key=True)
    value = db.Column(db.String(40), default="")
    label = db.Column(db.String(160), default="")
    unit = db.Column(db.String(20), default="")
    group = db.Column(db.String(30), default="")
    ordering = db.Column(db.Integer, default=0)
    updated_by = db.Column(db.String(80), default="")
    updated_at = db.Column(db.DateTime)


class PlanSnapshot(db.Model):
    """A week's plan, frozen at the moment it was issued.

    The plan the subcontractor works to has to stop moving, for two reasons.
    It is the document they were sent - recomputing it later would quietly
    rewrite what they agreed to. And it is what the revision is compared
    against: a baseline recomputed from today's readiness moves whenever the
    day moves, so every difference cancels itself out and the comparison reads
    zero however badly the day went.

    The figures are stored WITH the rows, because a difference can only be
    attributed to a factor if the assumptions behind the promise are known.
    """
    id = db.Column(db.Integer, primary_key=True)
    week_start = db.Column(db.String(10), index=True, nullable=False)  # Monday
    # Set when this freezes ONE day - a revision issued for that day. NULL means
    # the snapshot is the week, issued in advance. Both are the same act: a plan
    # stops moving at the moment somebody commits to it.
    day = db.Column(db.String(10), index=True)
    # NULL means the snapshot covers every company, planned together.
    subcontractor_id = db.Column(db.Integer, index=True)
    issued_by = db.Column(db.String(80), default="")
    issued_at = db.Column(db.DateTime, default=datetime.utcnow)
    note = db.Column(db.String(300), default="")
    rows = db.Column(db.JSON)        # the planned loops, exactly as issued
    # AM or PM when a shift was issued (21/11/2026). The rows still hold the
    # whole day: the other shift as it was issued, this one as planned now.
    shift = db.Column(db.String(2), default="")
    figures = db.Column(db.JSON)     # every planning figure in force that day


# ── what the GPS has already said, kept (22/09/2026) ────────────────────────
# The pages used to rebuild every visit from every ping on every load, so a
# time already seen was worked out again, and again, and could in principle
# come out different. What has been observed is now written down once and
# read back: the GPS job fills what is still blank, and nothing overwrites
# what is filled.

class ActualStamp(db.Model):
    """One observed time on the Monitor: this truck, this run day, this event.

    An event is (leg, role, edge) - "fh, border, exit" is Crosses. Written
    once by the GPS job and permanent from then on. A time the truck has not
    finished making - leaving a zone it is still inside - is not written until
    it has left, because the last ping inside is not yet the exit.
    """
    __tablename__ = "actual_stamp"
    __table_args__ = (db.UniqueConstraint("day", "key", "leg", "role", "edge",
                                          name="uq_actual_stamp"),)
    id = db.Column(db.Integer, primary_key=True)
    day = db.Column(db.String(10), index=True, nullable=False)   # Monitor's run day
    key = db.Column(db.String(40), index=True, nullable=False)   # normalised plate
    leg = db.Column(db.String(2), nullable=False)                # fh / bh
    role = db.Column(db.String(20), nullable=False)              # xppl, border, ...
    edge = db.Column(db.String(5), nullable=False)               # enter / exit
    at = db.Column(db.DateTime, nullable=False)                  # local time, as pings
    stamped_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Blank for a time the GPS job wrote; the username for one a person typed
    # in on the Monitor (22/09/2026). The job never writes over either.
    by = db.Column(db.String(80), default="")


class MineArrival(db.Model):
    """A truck entering the mine, as the GPS saw it. Permanent once written.

    The Managers page asks whether each planned truck reached the mine around
    its planned time; this is the record it reads instead of rebuilding
    visits."""
    __tablename__ = "mine_arrival"
    __table_args__ = (db.UniqueConstraint("key", "at", name="uq_mine_arrival"),)
    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(40), index=True, nullable=False)
    at = db.Column(db.DateTime, index=True, nullable=False)


class GpsGapFill(db.Model):
    """A hole in a truck's captured positions, and what the provider's route
    history gave for it (24/11/2026). Kept so the same hole is not asked about
    over and over: a provider that had nothing is asked again a few times while
    the hole is recent - trackers upload what they stored out of signal late -
    and then left alone."""
    __tablename__ = "gps_gap_fill"
    id = db.Column(db.Integer, primary_key=True)
    plate = db.Column(db.String(40), index=True, nullable=False)   # as the provider names it
    source = db.Column(db.String(30), nullable=False)               # api:tct2 ...
    gap_from = db.Column(db.DateTime, index=True, nullable=False)   # local time, last ping before
    gap_to = db.Column(db.DateTime, nullable=False)                 # first ping after, or when asked
    tries = db.Column(db.Integer, default=0)
    got = db.Column(db.Integer, default=0)                          # positions added
    tried_at = db.Column(db.DateTime)                               # UTC
    note = db.Column(db.String(200), default="")


class AnchorSeen(db.Model):
    """A Location the GPS has seen at least one truck inside. A checkpoint
    never seen is 'blind', and a blind checkpoint cannot report a truck as
    missed. Once seen, always seen."""
    __tablename__ = "anchor_seen"
    anchor_id = db.Column(db.Integer, primary_key=True)
    first_at = db.Column(db.DateTime)


class GpsSnapshot(db.Model):
    """Where every truck was, as pulled when the supervisor pulled the day's
    declaration. The supervisor's page and the manager's page both read this
    one picture, so the manager decides on exactly what the supervisor saw.
    Taken again when the supervisor pulls again; never once a list for the
    day is confirmed."""
    __tablename__ = "gps_snapshot"
    id = db.Column(db.Integer, primary_key=True)
    day = db.Column(db.String(10), unique=True, nullable=False)
    taken_at = db.Column(db.DateTime, default=datetime.utcnow)   # UTC
    taken_by = db.Column(db.String(80), default="")
    data = db.Column(db.JSON, default=dict)                      # _gps_view(day, None)


class CoalRptWeigh(db.Model):
    """Daily/Weekly report, data list 1 'Input_Actual data loading': one row per
    weighbridge ticket, as the team's Calculation file holds it (11/11/2026)."""
    __tablename__ = "coal_rpt_weigh"
    id = db.Column(db.String(40), primary_key=True)              # TicketID
    # the team's loading day: Date Out + Time Out - 6 h (a day runs 06:00-06:00)
    day = db.Column(db.String(10), index=True, nullable=False)
    ap = db.Column(db.String(1), default="d")                    # d = AM 06-18, n = PM 18-06
    day_in = db.Column(db.String(10))                            # gate-in date (Date In)
    plate = db.Column(db.String(32), index=True)                 # normalised Truck No
    plate_raw = db.Column(db.String(40))
    net_t = db.Column(db.Float, default=0)                       # net weight in tons
    contract = db.Column(db.String(120), index=True)
    customer = db.Column(db.String(160))
    market = db.Column(db.String(16))                            # Oversea / Domestic


class CoalRptReady(db.Model):
    """Daily/Weekly report, data list 2 'Truck readiness': one row per truck
    registration (Registration Trucklist export), keyed by its ID."""
    __tablename__ = "coal_rpt_ready"
    id = db.Column(db.String(64), primary_key=True)
    reg_date = db.Column(db.String(10), index=True, nullable=False)
    contract = db.Column(db.String(120), index=True)
    plate = db.Column(db.String(32), index=True)
    plate_raw = db.Column(db.String(40))
    country = db.Column(db.String(30))
    company = db.Column(db.String(80))                           # Transport Company
    sub = db.Column(db.String(80))                               # Subcontractor
    status = db.Column(db.String(30))                            # Registration Status
