"""
people.py
=========
Builds people.html: where everyone works, week by week, on the roadmap's items.

  Rows    Everyone who logs time in Tempo, grouped by the team (board) and
          discipline the Sprint Load page gives them (sprint-load/dashboard.html).
          People Sprint Load doesn't list are classified with Sprint Load's own
          rules (Jira group first, then issue types).
  Weeks   The Roadmap window (config/roadmap.json), Monday-based.
  Past    Tempo worklogs, attributed to the real author, rolled up issue -> epic.
          Pong Internal (PI) time splits into Internal and Time off.
  Future  Open Jira work with a remaining estimate, placed per person on
          working days (public holidays skipped):
            1. PMO allocations from Plan mode (people-plan.json) take their
               share of each day first, working that game's own tickets;
            2. everything else runs one ticket after another at 7h a day in
               priority order (the PMO order from Plan mode, else: current sprint
               by Jira rank, next sprint, PMO-added work, game work, next up).
               A next-sprint ticket waits for its sprint to start (a next sprint
               Jira hasn't dated yet, e.g. "IG Sprint 21", starts the day after
               the active "IG Sprint 20" ends, two weeks a sprint). Hours still
               going after their sprint's last day are spill-over (kind 'o', red
               on the page): the sprint holds more than the person can do.
               Game work on a Game Pipeline board queues by the game's next
               Roadmap date (dated fix version / release / epic due), else the
               pipeline's own velocity finish date.
            Plan mode (people-plan.json, Jira untouched) can also override a
            ticket's hours, hold it until a date (a date on an unscheduled ticket
            puts it on the plan), hide it ("tix"), and add work Jira doesn't
            have yet: hours on a game inside a sprint or date range ("work").
          Each planned ticket's task (from its title) is kept per person so the
          page can say "Sizzling Deluxe – Review", not just the game.
          Anything else sits in the person's unscheduled tray (counted, not
          drawn). Work that runs past the page's window is counted per person
          ("plan runs to ..."). The Game Pipeline's own velocity finish stays on
          the chart as a marker for comparison.
          Work under an epic that is Closed / Done, Canceled or On Hold in Jira,
          or On Hold / Cancelled on the Game Pipeline board, is left off the
          plan (shared/plan_rules.py; listed in the footer); hours already
          logged on it still show.
  Calendar  Planned hours land on working days only: weekends and the public
            holidays in config/igaming|v2|css.json are skipped (shared/plan_rules.py).
  Capacity  7h per person per working day, as Sprint Load: 35h a normal week,
            less in a holiday week. Only shades the weekly pills; never coloured
            as over / under.

Read-only: Tempo + Jira reads only.
Usage:  python people.py [--today YYYY-MM-DD]
Credentials: JIRA_EMAIL / JIRA_API_TOKEN, TEMPO_API_TOKEN (locally read from the
timesheet scripts' .env when not in the environment).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from dotenv import dotenv_values, load_dotenv

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

HERE = Path(__file__).resolve().parent     # people/ — template + page
PLAN_FILE = HERE / "people-plan.json"      # PMO plan, written by the page's Plan mode
GH_REPO = "mayankyadav1994/pong-exec-dashboard"
KIND_RANK = {"s": 0, "f": 1, "c": 2, "n": 3, "p": 4, "o": 5}  # a week cell shows its strongest kind
# kinds: c = current (active) sprint, s = a future sprint, f = game work queued,
#        n = next up (Plan mode), p = PMO allocation (Plan mode)
ROOT = HERE.parent                         # repo root — config/, shared/, other dashboards
load_dotenv(ROOT / ".env")
load_dotenv(ROOT / "game-pipeline" / ".env")
# Local runs: the Tempo token lives with the timesheet scripts. CI: repo secret.
if not os.environ.get("TEMPO_API_TOKEN"):
    _sib = ROOT.parent / "email_updates" / "timesheet_reminders" / ".env"
    if _sib.exists():
        _tok = dotenv_values(_sib).get("TEMPO_API_TOKEN")
        if _tok:
            os.environ["TEMPO_API_TOKEN"] = _tok

sys.path.insert(0, str(ROOT / "shared"))   # shared/jira_client.py, shared/plan_rules.py
from jira_client import jira_get, jira_jql  # noqa: E402  (needs env loaded)
from plan_rules import (HOURS_PER_DAY, assumed_sprint_dates, is_meeting, load_holidays,  # noqa: E402
                         parked_reason, pipeline_parked, pipeline_status, sprint_number)


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# Shared rules, imported rather than copied so the pages can't drift apart.
SL = _load_module("sprint_load", ROOT / "sprint-load" / "sprint_load.py")    # people, capacity
GP = _load_module("build_jira_data", ROOT / "game-pipeline" / "build_jira_data.py")  # lanes, velocity

RM = json.loads((ROOT / "config" / "roadmap.json").read_text(encoding="utf-8"))
TEMPLATE = HERE / "people.template.html"
OUTPUT = HERE / "people.html"
SITE = "https://ponggamestudios.atlassian.net"
TEMPO = "https://api.tempo.io/4"
TODAY = date.today()

CAP_SPRINT = float(SL.CAPACITY_H)       # 70h per person per sprint
CAP_WEEK = HOURS_PER_DAY * 5            # 35h in a week with no public holiday
HOLIDAYS = load_holidays()              # shared list: config/igaming|v2|css.json
# Jira group -> discipline, as Sprint Load maps it (older sprint_load.py
# copies don't define it, so fall back to the same two groups).
DISCIPLINE_GROUPS = getattr(SL, "DISCIPLINE_GROUPS", {"QA Team": "QA", "Development": "Dev"})
PROJECTS = ("IG", "V2", "CSS")
LINE_OF_PROJECT = {"IG": "ig", "V2": "v2", "CSS": "css"}
SPRINT_FIELDS = ("customfield_10103", "customfield_10020")
FEEDS = ("ig", "igf", "v2")             # Game Pipeline boards: IG games, IG features, V2
INTERNAL_PROJECT = "PI"                 # "Pong Internal": meetings, admin, leave ...
AWAY_RE = re.compile(r"vacation|personal day|time off|in lieu|sick|holiday|leave|bereave", re.I)
ACTIVE_WEEKS = 6                        # logged within this many weeks = active
RANK_FIELD = "customfield_10104"        # Jira Rank (lexorank string, sorts as text)
QUEUE_YEARS = 5                         # stop queueing this far out (flagged, never silent)
TEAM_OF_SLUG = {"dams": "DAMS", "ig": "iGaming", "v2": "V2", "css": "Cloud Services"}
TEAM_OF_PROJECT = {"IG": "iGaming", "V2": "V2", "CSS": "Cloud Services"}
TEAM_ORDER = ["DAMS", "iGaming", "V2", "Cloud Services", "Other"]
# People who log time but are not production capacity (PMO etc.): they get no
# row on this page. Add an Atlassian account id here to leave someone off.
NOT_ON_PAGE = {
    "712020:da3fa0a4-1cce-4854-9a23-791c90e14429": "Mayank Yadav (PMO)",
    "712020:01b677be-cd90-4124-a966-d26c4fd2f4fe": "Vladimir Kolotilenko",
}
LINES = {
    "ig":       {"label": "iGaming",        "color": "blue"},
    "v2":       {"label": "V2",             "color": "violet"},
    "css":      {"label": "Cloud Services", "color": "teal"},
    "internal": {"label": "Internal",       "color": "grey"},
    "away":     {"label": "Time off",       "color": "amber"},
    "other":    {"label": "Other projects", "color": "pink"},
}
GAME_RE = {"IG": RM["spaces"]["igaming"]["game_re"], "V2": RM["spaces"]["v2"]["game_re"]}
F_META = ["project", "issuetype", "summary", "parent", "fixVersions", "status"]
F_OPEN = F_META + ["assignee", "timeestimate", "timeoriginalestimate", "timespent",
                   "subtasks", RANK_FIELD, *SPRINT_FIELDS]


# ── small helpers ────────────────────────────────────────────────────────────
def pd(s):
    return date.fromisoformat(str(s)[:10]) if s else None


def monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def month_add(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, 1)


def r1(x: float) -> float:
    return round(x + 1e-9, 1)


def window(today: date) -> tuple[date, date]:
    """The Roadmap's forward window. History always starts 1 Jan (Jan-Mar: last
    year) — who worked where this year is the point of the page — whether or
    not the Roadmap's own `from_year_start` is on."""
    w = RM["window"]
    first = today.replace(day=1)
    start = min(month_add(first, -w["months_back"]),
                date(today.year - (1 if today.month <= 3 else 0), 1, 1))
    end = month_add(first, w["months_forward"] + 1) - timedelta(days=1)
    return start, end


def is_workday(d: date) -> bool:
    return d.weekday() < 5 and d not in HOLIDAYS


def workdays(d0: date, d1: date) -> list[date]:
    """Mon-Fri, public holidays excluded, d0..d1 inclusive."""
    return [d0 + timedelta(i) for i in range((d1 - d0).days + 1) if is_workday(d0 + timedelta(i))]


def next_workday(d: date) -> date:
    d = d + timedelta(days=1)
    while not is_workday(d):
        d += timedelta(days=1)
    return d


def task_of(summary: str | None, game: str | None) -> str:
    """The task part of a ticket title, for labels: 'Gen2 Game: Sizzling Deluxe -
    Review' -> 'Review'; 'Game: Devil's Delight - GDD' -> 'GDD'; '[FE] - Lava
    Features' -> '[FE] Lava Features'."""
    s = re.sub(r"^\s*(Gen2\s*-?\s*)?Game:\s*", "", summary or "", flags=re.I).strip()
    s = re.sub(r"\s*\[V\]\s*", " ", s).strip()
    s = re.sub(r"^(\[[^\]]+\])\s*[-–:]\s*", r"\1 ", s)
    g = re.sub(r"\s*\[V\]\s*", " ", game or "").strip().lower()
    if g and s.lower().startswith(g):
        rest = s[len(g):].strip(" -–:,")
        return (rest or "Game task")[:60]
    parts = re.split(r"\s+[-–]\s+", s, maxsplit=1)
    if len(parts) == 2 and not parts[0].startswith("["):
        return parts[1].strip()[:60]
    return (s or "Task")[:60]


def clean_name(summary: str, proj: str) -> str:
    s = summary or ""
    if proj in GAME_RE:
        s = re.sub(GAME_RE[proj], "", s, flags=re.I).strip()
    s = re.sub(r"\s*\[V\]\s*", " ", s)
    return re.sub(r"\s{2,}", " ", s).strip(" -") or summary


# ── Tempo ────────────────────────────────────────────────────────────────────
def tempo_worklogs(d0: date, d1: date) -> list[dict]:
    tok = os.environ.get("TEMPO_API_TOKEN", "").strip()
    if not tok:
        sys.exit("TEMPO_API_TOKEN is not set (and no local timesheet .env to read it from).")
    hdr = {"Authorization": f"Bearer {tok}", "Accept": "application/json"}
    url, out = f"{TEMPO}/worklogs?from={d0}&to={d1}&limit=1000", []
    while url:
        for attempt in range(4):
            r = requests.get(url, headers=hdr, timeout=90)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 * (attempt + 1))
                continue
            r.raise_for_status()
            break
        d = r.json()
        out += d.get("results") or []
        url = (d.get("metadata") or {}).get("next")
    return out


# ── Jira ─────────────────────────────────────────────────────────────────────
def jql_in(field: str, vals, fields: list[str]) -> dict:
    """{key: issue} for `field in (vals)`. A deleted or unreadable issue makes
    Jira reject the whole query, so failing chunks are split until the bad
    value is isolated and skipped."""
    out: dict = {}

    def run(chunk):
        try:
            for it in jira_jql(f"{field} in ({','.join(str(v) for v in chunk)})", fields):
                out[it["key"]] = it
        except requests.HTTPError as e:
            if e.response is None or e.response.status_code != 400:
                raise
            if len(chunk) > 1:
                mid = len(chunk) // 2
                run(chunk[:mid])
                run(chunk[mid:])

    vals = sorted({v for v in vals if v})
    for i in range(0, len(vals), 100):
        run(vals[i:i + 100])
    return out


def users(account_ids) -> dict:
    """accountId -> {name, type, active} via /user/bulk."""
    ids, out = sorted(set(account_ids)), {}
    for i in range(0, len(ids), 80):
        d = jira_get("/user/bulk", {"accountId": ids[i:i + 80], "maxResults": 200})
        for u in d.get("values") or []:
            out[u["accountId"]] = {"name": u.get("displayName") or u["accountId"],
                                   "type": u.get("accountType"), "active": u.get("active", True)}
    return out


# ── Game Pipeline forecast (port of applyForecast in game-pipeline/dashboard.js) ──
def pipeline_forecast(today: date) -> dict:
    """epic key -> {feed, name, ship, lanes{lane: end ISO}, hidden}.

    Same inputs the pipeline page uses: the board roster (in_roster or added in
    Edit Plan), shared status overrides (dropped when Jira has moved past them),
    measured velocity per lane over the roster, DEFAULT_VELOCITY fallback."""
    out: dict = {}
    for feed in FEEDS:
        data = json.loads((ROOT / "game-pipeline" / f"data-{feed}.json").read_text(encoding="utf-8"))
        pf = ROOT / "game-pipeline" / f"plan-{feed}.json"
        plan = json.loads(pf.read_text(encoding="utf-8")) if pf.exists() else {}
        added, hidden = set(plan.get("added") or []), set(plan.get("hidden") or [])
        shared = plan.get("status") or {}
        vel_ovr = (plan.get("config") or {}).get("velocities") or {}
        raw = [g for g in data.get("games") or [] if g.get("in_roster") is not False or g.get("jira") in added]
        ladder = sorted([s for s in data.get("sprints") or [] if s.get("start")], key=lambda s: s["start"])
        by_id = {str(s.get("id")): s for s in ladder}

        def past_count(d):
            return sum(1 for sid in d.get("sprints") or []
                       if (s := by_id.get(str(sid))) and pd(s["start"]) <= today)

        acc = {k: [0.0, 0] for k in GP.FORECAST_LANES}
        for g in raw:
            for d in g.get("disciplines") or []:
                if d.get("key") in acc:
                    acc[d["key"]][0] += d.get("spent") or 0.0
                    acc[d["key"]][1] += past_count(d)
        studio = {k: (sp / n if n else None) for k, (sp, n) in acc.items()}

        def base(k):
            return vel_ovr.get(k) or studio.get(k) or GP.DEFAULT_VELOCITY.get(k, 30)

        def eff(d):
            b, past, spent = base(d.get("key")), past_count(d), d.get("spent") or 0.0
            if past >= 2 and spent >= 8:
                return min(max(spent / past, 0.5 * b), 2 * b)
            return b

        def rem_of(d):
            if d.get("remaining") is not None:
                return max(0.0, float(d["remaining"]))
            return max(0.0, float(d.get("est") or 0) - float(d.get("spent") or 0))

        first_future = next((i for i, s in enumerate(ladder) if pd(s["start"]) > today), len(ladder))
        needs, max_need = {}, 0
        for g in raw:
            if g.get("delivered"):
                continue
            ws = pipeline_status(g.get("workflow_status"), shared.get(g.get("name")))
            if ws in GP.STATUS_TERMINAL:
                continue
            by_key = {d.get("key"): d for d in g.get("disciplines") or []}
            prod_open = any(by_key.get(k) and by_key[k].get("phase") not in ("done", "hold")
                            and rem_of(by_key[k]) > 0 for k in GP.PROD_LANES)
            qa_only = ws in GP.STATUS_QA_ONLY and not prod_open
            active = "qa" if qa_only else (g.get("current_stage") or "")
            lanes = {}
            for k in GP.FORECAST_LANES:
                d = by_key.get(k)
                if not d or d.get("phase") == "done" or (qa_only and k != "qa"):
                    continue
                rem = rem_of(d)
                if rem <= 0 and k != active:
                    continue
                lanes[k] = max(1, -(-rem // eff(d))) if rem > 0 else 1
                max_need = max(max_need, lanes[k])
            if lanes:
                needs[g["jira"]] = (g, lanes)

        ladder = [dict(s) for s in ladder]
        synth = max(0, int(max_need) - (len(ladder) - first_future))
        if synth and ladder:
            start = pd(ladder[-1]["start"])
            for i in range(synth):
                start = start + timedelta(days=GP.SPRINT_LEN_DAYS)
                ladder.append({"start": start.isoformat(),
                               "end": (start + timedelta(days=12)).isoformat(), "projected": True})
        if not ladder:
            continue

        def slot_end(n):
            s = ladder[min(first_future + int(n) - 1, len(ladder) - 1)]
            return s.get("end") or s["start"]

        for key, (g, lanes) in needs.items():
            out[key] = {"feed": feed, "name": g.get("name"),
                        "ship": slot_end(max(lanes.values())),
                        "lanes": {k: slot_end(n) for k, n in lanes.items()},
                        "hidden": g.get("name") in hidden}
    return out


def lane_of(issuetype: str, summary: str) -> str:
    """Pipeline lane for a ticket ('exclude' / 'release' / 'unmapped' otherwise)."""
    cat = GP.classify_child(issuetype)
    if cat in GP.REVIEWABLE_DISCIPLINES and GP.REVIEW_RE.search(summary or ""):
        cat = "review"
    return cat


def counts_own_remaining(f: dict) -> bool:
    """Pipeline rule: a parent with classified sub-tasks contributes its own
    remaining only when hours were logged on the parent itself."""
    subs = f.get("subtasks") or []
    has_cls = any(GP.classify_child(((s.get("fields") or {}).get("issuetype") or {}).get("name") or "")
                  not in ("exclude", "unmapped") for s in subs)
    return (not has_cls) or (f.get("timespent") or 0) > 0


def load_pmo_plan() -> dict:
    """people/people-plan.json, written by the page's Plan mode. A broken file
    is reported and ignored so the page still builds."""
    if not PLAN_FILE.exists():
        return {}
    try:
        return json.loads(PLAN_FILE.read_text(encoding="utf-8")) or {}
    except ValueError as e:
        print(f"  WARNING: {PLAN_FILE.name} is not valid JSON ({e}); PMO plan ignored")
        return {}


def active_sprints(issues: list) -> dict:
    """sprint_number() stem -> (number, end date) of each active sprint on the
    tickets, so an undated next sprint can follow it ("IG Sprint 20" -> 21)."""
    out: dict = {}
    for it in issues:
        for fld in SPRINT_FIELDS:
            for s in it["fields"].get(fld) or []:
                if isinstance(s, dict) and s.get("state") == "active" and (ed := pd(s.get("endDate"))):
                    if sn := sprint_number(s.get("name")):
                        out[sn[0]] = (sn[1], ed)
    return out


def sprint_window(f: dict, today: date, active: dict):
    """(start, end, label, state) of the ticket's active sprint, else its next
    future sprint. A future sprint Jira hasn't dated yet takes its dates from the
    active sprint of the same name (shared/plan_rules.py); dateless parking
    sprints ("Refined Backlog") don't count."""
    act = fut = None
    for fld in SPRINT_FIELDS:
        for s in f.get(fld) or []:
            if not isinstance(s, dict):
                continue
            sd, ed = pd(s.get("startDate")), pd(s.get("endDate"))
            if s.get("state") == "active" and ed:
                act = (next_workday(today) if ed > today else today, ed, s.get("name"), "active")
            elif s.get("state") == "future":
                if not (sd and ed):
                    sd, ed = assumed_sprint_dates(s.get("name"), active) or (None, None)
                if sd and ed and (fut is None or max(sd, next_workday(today)) < fut[0]):
                    fut = (max(sd, next_workday(today)), ed, s.get("name"), "future")
    return act or fut


def sprint_calendar(issues: list, active: dict, today: date, ahead: int = 6) -> list:
    """The active sprint of each board ("IG Sprint 20", "V2 Sprint 15" ...) and the
    next few after it, with Jira's dates where a ticket carries them, else the
    two-week cadence from the active one. Plan mode's "Add work" offers these."""
    seen, act_name = {}, {}
    for it in issues:
        for fld in SPRINT_FIELDS:
            for sp in it["fields"].get(fld) or []:
                if not isinstance(sp, dict) or not (sn := sprint_number(sp.get("name"))):
                    continue
                sd, ed = pd(sp.get("startDate")), pd(sp.get("endDate"))
                if sd and ed:
                    seen[sn] = (sp["name"], sd, ed)
                if sp.get("state") == "active":
                    act_name[sn[0]] = sp["name"]
    out = []
    for stem, (num, _end) in sorted(active.items()):
        m = re.match(r"^(.*?)\s*\d+\s*$", act_name.get(stem) or "")
        prefix = m.group(1) if m else stem.title()
        for n in range(num, num + ahead + 1):
            name, sd, ed = seen.get((stem, n)) or (f"{prefix} {n}", *(assumed_sprint_dates(f"{prefix} {n}", active) or (None, None)))
            if sd and ed and ed >= today:
                out.append({"n": name, "s": sd.isoformat(), "e": ed.isoformat()})
    return out


# ── Sprint Load: team + discipline ───────────────────────────────────────────
def sprint_load_people() -> tuple[dict, str]:
    """accountId -> {team, disc, src, boards[]} from the Sprint Load snapshot.
    A DAMS-roster member is DAMS; anyone else on several boards takes the board
    where they hold the most remaining work (Sprint Load's red rows)."""
    html = (ROOT / "sprint-load" / "dashboard.html").read_text(encoding="utf-8")
    i = html.index("const SNAPSHOTS = ") + len("const SNAPSHOTS = ")
    snaps, _ = json.JSONDecoder().raw_decode(html[i:])
    out, gen = {}, ""
    for slug, b in snaps.items():
        gen = max(gen, b.get("generated_at") or "")
        for p in b.get("people") or []:
            cand = {"team": TEAM_OF_SLUG.get(slug, slug), "slug": slug, "disc": p["discipline"],
                    "src": "Sprint Load · " + (p.get("discipline_source") or "issue types"),
                    "rank": (slug == "dams", p.get("remaining_h") or 0, p.get("tickets") or 0)}
            cur = out.get(p["account"])
            boards = (cur["boards"] if cur else []) + [TEAM_OF_SLUG.get(slug, slug)]
            if cur is None or cand["rank"] > cur["rank"]:
                cur = cand
            cur["boards"] = boards
            out[p["account"]] = cur
    return out, gen


def fallback_class(acct: str, type_votes: Counter, proj_hours: Counter) -> dict:
    """Sprint Load's rules for someone it doesn't list: DAMS roster -> issue-type
    prefixes; else Jira group (QA Team / Development); else issue-type vote."""
    if acct in SL.ROSTER:
        team, slug = "DAMS", "dams"
    else:
        top = max((p for p in proj_hours if p in TEAM_OF_PROJECT), key=lambda p: proj_hours[p], default=None)
        team, slug = (TEAM_OF_PROJECT[top], top.lower()) if top else ("Other", "ig")
    if slug != "dams":
        try:
            groups = [g.get("name") for g in jira_get("/user/groups", {"accountId": acct}) or []]
        except requests.HTTPError:
            groups = []
        hit = sorted({DISCIPLINE_GROUPS[g] for g in groups if g in DISCIPLINE_GROUPS})
        if len(hit) == 1:
            return {"team": team, "disc": hit[0], "src": "Jira group (not on Sprint Load)", "boards": []}
    votes = Counter()
    for t, n in type_votes.items():
        d = SL.discipline_of(slug, t)
        if d:
            votes[d] += n
    disc, _ = SL.pick_discipline(votes)
    return {"team": team, "disc": disc, "src": "ticket types (not on Sprint Load)", "boards": []}


# ── Roadmap cards per epic ───────────────────────────────────────────────────
def roadmap_cards() -> dict:
    """epic key -> [{s, t, d, r, src}] from the generated roadmap pages."""
    out = defaultdict(list)
    for sid, sp in RM["spaces"].items():
        f = ROOT / "roadmap" / sp["file"]
        if not f.exists():
            continue
        html = f.read_text(encoding="utf-8")
        i = html.find("const D = ")
        if i < 0:
            continue
        d, _ = json.JSONDecoder().raw_decode(html[i + len("const D = "):])
        glabel = {g["id"]: g["label"] for g in d.get("groups") or []}
        for c in d.get("cards") or []:
            for it in c.get("items") or []:
                out[it["key"]].append({"s": sp["title"], "g": glabel.get(c["group"], ""), "t": c["title"],
                                       "d": it.get("due") if c.get("source") == "epic-due" and it.get("due") else c["date"],
                                       "r": bool(c.get("released")), "src": c.get("source")})
        for p in d.get("pubs") or []:
            if p.get("key"):
                out[p["key"]].append({"s": sp["title"], "g": glabel.get(p["group"], ""), "t": "Go-live",
                                      "d": p["golive"], "r": False, "src": "golive"})
    for k in out:
        out[k].sort(key=lambda c: c["d"])
    return out


# ── build ────────────────────────────────────────────────────────────────────
def build(today: date) -> dict:
    t0 = time.time()
    win_start, win_end = window(today)
    w0 = monday(win_start)
    weeks = []
    d = w0
    while d <= win_end:
        weeks.append(d)
        d += timedelta(days=7)
    widx = {w: i for i, w in enumerate(weeks)}
    cur_wi = widx.get(monday(today), 0)
    print(f"Window {win_start} -> {win_end} ({len(weeks)} weeks), today {today}")

    # 1. Tempo worklogs ----------------------------------------------------------
    wl = tempo_worklogs(w0, today)
    print(f"  Tempo: {len(wl)} worklogs, {r1(sum(w['timeSpentSeconds'] for w in wl) / 3600)}h "
          f"({time.time() - t0:.0f}s)")

    # 2. Open Jira work (assigned or not: unassigned remaining = unstaffed) -------
    open_iss = jira_jql(f"project in ({', '.join(PROJECTS)}) AND statusCategory != Done", F_OPEN)
    print(f"  Jira: {len(open_iss)} open tickets ({time.time() - t0:.0f}s)")

    # 3. Metadata for every worklog issue, then parents up to the epic ------------
    issues = {it["key"]: it for it in open_iss}
    known_ids = {it["id"] for it in open_iss}
    issues.update(jql_in("id", {str(w["issue"]["id"]) for w in wl} - known_ids, F_META))
    for _ in range(3):
        missing = {(it["fields"].get("parent") or {}).get("key") for it in issues.values()} - {None} - set(issues)
        if not missing:
            break
        issues.update(jql_in("key", missing, F_META))
    by_id = {it["id"]: it for it in issues.values()}
    print(f"  Jira: {len(issues)} issues resolved ({time.time() - t0:.0f}s)")

    root_cache: dict = {}

    def root_of(key):
        if key not in root_cache:
            cur, hops = issues.get(key), 0
            while cur and cur["fields"]["issuetype"]["name"] != "Epic" and hops < 4:
                pk = (cur["fields"].get("parent") or {}).get("key")
                if not pk or pk not in issues:
                    break
                cur, hops = issues[pk], hops + 1
            root_cache[key] = cur["key"] if cur else key
        return root_cache[key]

    cards = roadmap_cards()
    fc = pipeline_forecast(today)
    pipe_parked = pipeline_parked(ROOT)
    print(f"  Game Pipeline velocity forecast: {len(fc)} epics "
          f"({sum(1 for v in fc.values() if v['hidden'])} hidden on the board)")

    def parked_why(rk) -> str | None:
        """Why an epic's open work is off the plan: its Jira status is Closed /
        Done / Canceled / On Hold, or the Game Pipeline board shows the game On
        Hold / Cancelled."""
        it = issues.get(rk)
        if not it or it["fields"]["issuetype"]["name"] != "Epic":
            return None
        return parked_reason(rk, (it["fields"].get("status") or {}).get("name"), pipe_parked)

    items: dict = {}

    def item_for(key) -> str:
        it = issues.get(key)
        if not it:
            iid = "unknown"
            items.setdefault(iid, {"n": "Unknown / unreadable issue", "l": "other", "k": "other"})
            return iid
        f = it["fields"]
        proj = f["project"]["key"]
        if proj == INTERNAL_PROJECT:
            away = bool(AWAY_RE.search(f.get("summary") or ""))
            iid = "PI:away" if away else "PI:internal"
            items.setdefault(iid, {"n": "Time off" if away else "Internal · meetings, admin, training",
                                   "l": "away" if away else "internal", "k": "internal", "sub": Counter()})
            items[iid]["sub"][f.get("summary") or "?"] += 1
            return iid
        if proj not in PROJECTS:
            iid = f"other:{proj}"
            items.setdefault(iid, {"n": f"{f['project'].get('name') or proj} ({proj})", "l": "other", "k": "other"})
            return iid
        rk = root_of(key)
        rf = issues[rk]["fields"]
        if rf["issuetype"]["name"] == "Epic":
            if rk not in items:
                summ = rf.get("summary") or rk
                is_game = proj in GAME_RE and re.search(GAME_RE[proj], summ, re.I)
                kind = "game" if is_game else ("release" if re.match(r"^\s*release\b", summ, re.I) else "feature")
                st = rf.get("status") or {}
                items[rk] = {"n": clean_name(summ, proj), "l": LINE_OF_PROJECT[proj], "k": kind, "key": rk,
                             "st": st.get("name"), "cards": cards.get(rk, []),
                             "dn": (st.get("statusCategory") or {}).get("key") == "done"}
                if rk in fc:
                    items[rk]["fc"] = {x: fc[rk][x] for x in ("ship", "lanes", "feed", "hidden")}
                why = parked_why(rk)
                if why:
                    items[rk]["parked"] = why
                    items[rk].pop("fc", None)          # no forecast for parked work
            return rk
        fvs = f.get("fixVersions") or rf.get("fixVersions") or []
        if fvs:
            iid = f"{proj}:fv:{fvs[0]['name']}"
            items.setdefault(iid, {"n": f"{fvs[0]['name']} · no epic", "l": LINE_OF_PROJECT[proj], "k": "version",
                                   "jql": f'project = {proj} AND fixVersion = "{fvs[0]["name"]}"'})
        else:
            iid = f"{proj}:none"
            items.setdefault(iid, {"n": f"{proj} · no epic or version", "l": LINE_OF_PROJECT[proj], "k": "other"})
        return iid

    # 4. Actuals -----------------------------------------------------------------
    actual = defaultdict(lambda: defaultdict(Counter))      # acct -> wi -> item -> h
    type_votes = defaultdict(Counter)
    proj_hours = defaultdict(Counter)
    last_log: dict = {}
    recent_cut = today - timedelta(weeks=12)
    unread = 0.0
    for w in wl:
        acct = (w.get("author") or {}).get("accountId")
        day = pd(w.get("startDate"))
        if not acct or not day or day < w0:
            continue
        h = (w.get("timeSpentSeconds") or 0) / 3600
        it = by_id.get(str(w["issue"]["id"]))
        iid = item_for(it["key"]) if it else item_for(None)
        if not it:
            unread += h
        actual[acct][widx[monday(day)]][iid] += h
        last_log[acct] = max(last_log.get(acct, day), day)
        if it and day >= recent_cut:
            proj_hours[acct][it["fields"]["project"]["key"]] += h
            type_votes[acct][it["fields"]["issuetype"]["name"]] += 1

    # 5. Plan ---------------------------------------------------------------------
    plan = defaultdict(lambda: defaultdict(dict))          # acct -> wi -> item -> [h, kind]
    tray = defaultdict(Counter)                            # acct -> item -> h
    unest = Counter()
    names_from_jira = {}
    unstaffed = Counter()
    planned_by = Counter()
    parked_h = defaultdict(Counter)                        # epic -> person name -> remaining h left out
    meeting_h = Counter()                                  # person name -> meeting-ticket remaining h left out

    units = defaultdict(list)                              # acct -> [{iid, h, k, nb, o}]
    tray_units = defaultdict(list)                         # acct -> unscheduled tickets (no sprint, no board)
    act_sprints = active_sprints(open_iss)                 # undated next sprints follow these

    def target(rk, f) -> date:
        """When game work is wanted: the earliest dated, unreleased fix version on
        the ticket or Roadmap date on its epic, else the pipeline's finish."""
        ds = [pd(v["releaseDate"]) for v in f.get("fixVersions") or []
              if v.get("releaseDate") and not v.get("released")]
        ds += [pd(c["d"]) for c in cards.get(rk, []) if not c["r"]]
        ds = [d for d in ds if d and d >= today]
        return min(ds) if ds else pd(fc[rk]["ship"])

    for it in open_iss:
        f = it["fields"]
        a = f.get("assignee") or {}
        acct = a.get("accountId")
        if acct:
            names_from_jira[acct] = a.get("displayName")
        rem_h = (f.get("timeestimate") or 0) / 3600
        iid = item_for(it["key"])
        rk = root_of(it["key"])
        if parked_why(rk):                                 # Canceled / On Hold epic: off the plan
            if rem_h > 0 and counts_own_remaining(f):
                parked_h[rk][a.get("displayName") or "Unassigned"] += rem_h
            continue
        if is_meeting(f.get("summary")):                   # meetings: overhead, not allocation
            meeting_h[a.get("displayName") or "Unassigned"] += rem_h
            continue
        lane = lane_of(f["issuetype"]["name"], f.get("summary") or "")
        fcast = fc.get(rk)
        on_pipeline = bool(fcast and not fcast["hidden"] and lane in fcast["lanes"])
        if on_pipeline and not counts_own_remaining(f):
            continue                                       # the sub-tasks carry this work
        sw = sprint_window(f, today, act_sprints)
        if not acct:
            if rem_h > 0 and (on_pipeline or sw):
                unstaffed[iid] += rem_h
            continue
        if rem_h <= 0:
            if not f.get("timeoriginalestimate") and (on_pipeline or sw):
                unest[acct] += 1
            continue
        rank = f.get(RANK_FIELD) or "~"
        task = task_of(f.get("summary"), (items.get(iid) or {}).get("n"))
        if sw:                                             # sprint work: its sprint's window
            tier = 0 if sw[3] == "active" else 1
            units[acct].append({"iid": iid, "h": rem_h, "k": "c" if tier == 0 else "s",
                                "nb": today if tier == 0 else sw[0], "ne": sw[1],
                                "key": it["key"], "task": task, "sn": sw[2],
                                "o": (tier, sw[0] if tier else sw[1], rank, it["key"])})
            planned_by["sprint"] += rem_h
        elif on_pipeline:
            units[acct].append({"iid": iid, "h": rem_h, "k": "f", "nb": today, "key": it["key"], "task": task,
                                "o": (2, target(rk, f), rank, it["key"])})
            planned_by["game work"] += rem_h
        else:
            tray[acct][iid] += rem_h
            tray_units[acct].append({"iid": iid, "h": rem_h, "k": "u", "nb": today, "key": it["key"], "task": task,
                                     "o": (2, date.max, rank, it["key"])})
            planned_by["unscheduled tray"] += rem_h

    # Queue: each person, HOURS_PER_DAY per working day, highest priority first.
    # A future-sprint ticket waits for its sprint; meanwhile the next ticket runs.
    beyond, clears, overflow = Counter(), {}, Counter()
    first_day = today if is_workday(today) else next_workday(today)
    horizon = today + timedelta(days=365 * QUEUE_YEARS)

    # PMO plan (people-plan.json, edited in the page's Plan mode):
    #   alloc  person on a game for a date range at a share of their day; works
    #          that game's own tickets first, the rest is PMO-planned hours
    #   next   games to pick up after their Jira work (hours beyond what Jira has)
    #   off    leave or part-time: takes a share of the day away
    #   park   a game not before a date for this person (Jira untouched)
    #   work   hours on a game in a window (a sprint or dates) that Jira doesn't have yet
    pmo_meta = load_pmo_plan()
    pmo_people = pmo_meta.get("people") or {}

    def pmo_item(e) -> str | None:
        iid, label = (e.get("item") or "").strip(), (e.get("label") or "").strip()
        if iid in items:
            return iid
        if not iid and not label:
            return None
        if not iid:
            iid = "pmo:" + re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
        if iid not in items:
            jira = re.match(r"^([A-Z][A-Z0-9]+)-\d+$", iid)
            items[iid] = {"n": label or iid, "l": LINE_OF_PROJECT.get(jira.group(1), "other") if jira else "other",
                          "k": "pmo", **({"key": iid} if jira else {})}
        return iid

    offs, allocs, pm_h = defaultdict(list), defaultdict(list), Counter()
    for acct, e in pmo_people.items():
        for o in e.get("off") or []:
            f, t = pd(o.get("from")), pd(o.get("to"))
            if f and t and t >= f:
                offs[acct].append((f, t, max(0.0, min(float(o.get("pct") or 100), 100.0)) / 100))
        for a in e.get("alloc") or []:
            f, t, iid = pd(a.get("from")), pd(a.get("to")), pmo_item(a)
            if f and t and iid and t >= max(f, today):
                allocs[acct].append((f, t, max(0.0, min(float(a.get("pct") or 100), 100.0)) / 100, iid))
        for k in e.get("park") or []:
            until, iid = pd(k.get("until")), pmo_item(k)
            if until and iid:
                for u in units.get(acct, []):
                    if u["iid"] == iid:
                        u["nb"] = max(u["nb"], until)
        for x in e.get("work") or []:
            f, t, iid, h = pd(x.get("from")), pd(x.get("to")), pmo_item(x), float(x.get("h") or 0)
            if f and t and iid and h > 0.05 and t >= max(f, today):
                units[acct].append({"iid": iid, "h": h, "k": "p", "nb": max(f, today), "ne": t,
                                    "key": "W:" + str(x.get("id")), "task": (x.get("task") or "").strip() or "PMO plan",
                                    "sn": x.get("sprint") or "", "o": (1, f, "~", str(x.get("id")))})
        for n, x in enumerate(e.get("next") or []):
            iid, h = pmo_item(x), float(x.get("h") or 0)
            have = sum(u["h"] for u in units.get(acct, []) if u["iid"] == iid)
            if iid and h - have > 0.05:
                units[acct].append({"iid": iid, "h": h - have, "k": "n", "nb": today, "o": (3, n)})

    # Ticket overrides from Plan mode (Jira untouched): tix = {key: {h, nb, hide}};
    # order = the person's tickets in PMO priority order (top first).
    hidden_units, pm_tix = defaultdict(list), Counter()
    unsched = defaultdict(list)                            # acct -> unscheduled tickets still off the plan
    for acct, us in tray_units.items():
        tix = (pmo_people.get(acct) or {}).get("tix") or {}
        for u in us:
            o = tix.get(u["key"]) or {}
            if o.get("nb") and pd(o["nb"]) and not o.get("hide"):
                tray[acct][u["iid"]] -= u["h"]             # scheduled by PMO: off the tray, onto the queue
                u["k"] = "f"
                units[acct].append(u)
            else:
                unsched[acct].append(u)
    for acct, e in pmo_people.items():
        tix = e.get("tix") or {}
        if not tix or acct not in units:
            continue
        keep = []
        for u in units[acct]:
            o = tix.get(u.get("key")) or {}
            if o.get("h") is not None and o.get("h") != "":
                u["jh"], u["h"] = u["h"], max(0.0, float(o["h"]))
                pm_tix["hours"] += 1
            if o.get("nb") and pd(o["nb"]):
                u["pnb"] = o["nb"]
                u["nb"] = max(u["nb"], pd(o["nb"]))
                pm_tix["start"] += 1
            if o.get("hide"):
                hidden_units[acct].append(u)
                pm_tix["hidden"] += 1
            else:
                keep.append(u)
        units[acct] = keep

    def off_frac(acct, d) -> float:
        return min(1.0, sum(fr for f, t, fr in offs.get(acct, ()) if f <= d <= t))

    def day_cap(acct, d) -> float:
        return HOURS_PER_DAY * (1 - off_frac(acct, d))

    tasks = defaultdict(lambda: defaultdict(dict))         # acct -> item -> ticket -> [task, h, kind, first, last]
    spill = Counter()                                      # acct -> hours placed after their sprint's end

    def put(acct, d, iid, use, k, u=None):
        if use <= 1e-9:
            return
        if u and u.get("ne") and d > u["ne"]:
            k = "o"                                        # past its sprint's end: spill-over
            spill[acct] += use
        wi = widx.get(monday(d))
        if wi is not None and d <= win_end:
            cell = plan[acct][wi].setdefault(iid, [0.0, k])
            cell[0] += use
            if KIND_RANK.get(k, 0) > KIND_RANK.get(cell[1], 0):
                cell[1] = k
        else:
            beyond[acct] += use
        if k in ("p", "n"):
            pm_h[k] += use
        tkey = ((u or {}).get("key") or k) + ("~o" if k == "o" and u else "")
        t = tasks[acct][iid].setdefault(tkey, [(u or {}).get("task") or ("PMO plan" if k == "p" else "Next up"), 0.0, k, d, d])
        t[1] += use
        t[3], t[4] = min(t[3], d), max(t[4], d)
        if KIND_RANK.get(k, 0) > KIND_RANK.get(t[2], 0):
            t[2] = k
        clears[acct] = max(clears.get(acct, d), d)

    def workdays_in(acct, d0, d1) -> list:
        d = d0 if is_workday(d0) else next_workday(d0)
        out = []
        while d <= d1:
            if day_cap(acct, d) > 1e-6:
                out.append(d)
            d = next_workday(d)
        return out

    def prio_key(acct):
        order = {k: n for n, k in enumerate((pmo_people.get(acct) or {}).get("order") or [])}
        return lambda u: (order.get(u.get("key"), len(order)), u["o"])

    for acct in set(units) | set(allocs):
        us = sorted(units.get(acct, []), key=prio_key(acct))
        left = [u["h"] for u in us]
        used = Counter()                                   # day -> hours already placed
        # 1. PMO allocations take their share of each day, working that game's own tickets first.
        for f, t, frac, iid in allocs.get(acct, []):
            for d in workdays_in(acct, max(f, first_day), min(t, horizon)):
                give = max(0.0, min(day_cap(acct, d) - used[d], day_cap(acct, d) * frac))
                used[d] += give
                for n, u in enumerate(us):
                    if give <= 1e-6:
                        break
                    if u["iid"] != iid or left[n] <= 1e-6:
                        continue
                    use = min(left[n], give)
                    left[n] -= use
                    give -= use
                    put(acct, d, iid, use, "p", u)
                put(acct, d, iid, give, "p")               # PMO-planned hours beyond the tickets
        # 2. Everything else, 7h per working day in priority order (PMO order, then
        #    current sprint, next sprint, game work, next up). A next-sprint ticket
        #    waits for its sprint to start. Work still going after its sprint's last
        #    day is spill-over (kind 'o'): the sprint holds more than the person can do.
        todo, d = sum(left), first_day
        while todo > 1e-6 and d <= horizon:
            cap = day_cap(acct, d) - used[d]
            for n, u in enumerate(us):
                if cap <= 1e-6:
                    break
                if left[n] <= 1e-6 or u["nb"] > d:
                    continue
                use = min(left[n], cap)
                left[n] -= use
                todo -= use
                cap -= use
                put(acct, d, u["iid"], use, u["k"], u)
            d = next_workday(d)
        if todo > 1e-6:
            overflow[acct] += todo                         # past the horizon: flagged

    def jira_key(tkey: str):
        """The Jira key behind a task key ("V2-1~o" -> "V2-1"); None for PMO-planned work."""
        k = tkey.split("~")[0]
        return None if k in ("p", "n", "o") or k.startswith("W:") else k

    def pmo_view(e):
        """This person's PMO plan for the page, items resolved to ids."""
        out = {}
        for k in ("alloc", "next", "off", "park", "notes", "work"):
            xs = [dict(x) for x in (e or {}).get(k) or []]
            for x in xs:
                if k in ("alloc", "next", "park", "work"):
                    x["item"] = pmo_item(x) or x.get("item")
            if xs:
                out[k] = xs
        if (e or {}).get("order"):
            out["order"] = list(e["order"])
        if (e or {}).get("tix"):
            out["tix"] = dict(e["tix"])
        return out or None

    # 6. People --------------------------------------------------------------------
    accts = set(actual) | set(plan) | set(tray)
    info = users(accts)
    sl_people, sl_gen = sprint_load_people()
    people = []
    for acct in accts:
        u = info.get(acct) or {"name": names_from_jira.get(acct) or acct, "type": "atlassian", "active": True}
        if u.get("type") and u["type"] != "atlassian":
            continue                                       # apps / bots
        if acct in NOT_ON_PAGE:
            continue                                       # PMO, not production capacity
        cls = sl_people.get(acct) or fallback_class(acct, type_votes[acct], proj_hours[acct])
        a_rows = [[wi, iid, r1(h)] for wi, row in sorted(actual[acct].items()) for iid, h in row.items() if h >= 0.05]
        p_rows = [[wi, iid, r1(v[0]), v[1]] for wi, row in sorted(plan[acct].items())
                  for iid, v in row.items() if v[0] >= 0.05]
        last = last_log.get(acct)
        people.append({
            "id": acct, "n": u["name"], "team": cls["team"], "disc": cls["disc"], "src": cls["src"],
            "boards": cls.get("boards") or [],
            "active": bool((last and last >= today - timedelta(weeks=ACTIVE_WEEKS)) or p_rows),
            "jira_active": u.get("active", True),
            "last": last.isoformat() if last else None,
            "a": a_rows, "p": p_rows,
            "tray": sorted(([iid, r1(h)] for iid, h in tray[acct].items() if h >= 0.05), key=lambda x: -x[1]),
            "clears": clears[acct].isoformat() if acct in clears else None,
            "beyond": r1(beyond[acct] + overflow[acct]),
            "unest": unest[acct],
            "pm": pmo_view(pmo_people.get(acct)),
            # the person's tickets in priority order, for Plan mode:
            # [key, item, task, Jira hours, planned hours, kind, sprint name, start override, hidden]
            "q": [[u["key"], u["iid"], u.get("task") or "", r1(u.get("jh", u["h"])), r1(u["h"]), u["k"],
                   u.get("sn") or "", u.get("pnb") or "", 1 if hid else 0]
                  for u, hid in sorted([(u, 0) for u in units.get(acct, []) if u.get("key")]
                                       + [(u, 1) for u in hidden_units.get(acct, [])]
                                       + [(u, 0) for u in unsched.get(acct, [])],
                                       key=lambda x: prio_key(acct)(x[0]))],
            # item -> planned tickets: [Jira key or None, task, hours, kind, first day, last day]
            "tk": {iid: [[jira_key(k), t[0], r1(t[1]), t[2], t[3].isoformat(), t[4].isoformat()]
                         for k, t in sorted(per.items(), key=lambda kv: (kv[1][3], -kv[1][1]))]
                   for iid, per in tasks[acct].items()},
        })
    team_rank = {t: i for i, t in enumerate(TEAM_ORDER)}
    disc_rank = {d: i for i, d in enumerate(SL.DISCIPLINE_ORDER)}
    people.sort(key=lambda p: (team_rank.get(p["team"], 99), disc_rank.get(p["disc"], 99), p["n"].lower()))

    used = {r[1] for p in people for r in p["a"] + p["p"]} | {t[0] for p in people for t in p["tray"]}
    used |= {x["item"] for p in people for k in ("alloc", "next", "park") for x in (p["pm"] or {}).get(k, [])
             if x.get("item") in items}
    for iid, h in unstaffed.items():
        if iid in items:
            items[iid]["unstaffed"] = r1(h)
            used.add(iid)
    out_items = {}
    for iid in used:
        it = dict(items[iid])
        if "sub" in it:
            it["sub"] = [s for s, _ in it["sub"].most_common(8)]
        out_items[iid] = it

    # console summary ---------------------------------------------------------------
    tot_a = sum(r[2] for p in people for r in p["a"])
    epic_a = sum(r[2] for p in people for r in p["a"] if out_items[r[1]].get("key"))
    pi_a = sum(r[2] for p in people for r in p["a"] if r[1].startswith("PI:"))
    print(f"  People: {len(people)} ({sum(p['active'] for p in people)} active), "
          f"{sum(1 for p in people if not p['src'].startswith('Sprint Load'))} not on Sprint Load")
    print(f"  Logged {r1(tot_a)}h: {epic_a / max(tot_a, 1):.0%} on epics, {pi_a / max(tot_a, 1):.0%} internal/time off, "
          f"{unread}h on unreadable issues")
    print("  Remaining hours placed: " + ", ".join(f"{k} {r1(v)}h" for k, v in planned_by.most_common()))
    print(f"  Unstaffed remaining on planned items: {r1(sum(unstaffed.values()))}h; "
          f"assigned tickets without an estimate: {sum(unest.values())}")
    late = sorted((p for p in people if p.get("clears")), key=lambda p: p["clears"], reverse=True)
    print(f"  Queue at {HOURS_PER_DAY:g}h/working day — latest finishes: " + "; ".join(
        f"{p['n']} {p['clears']}" + (f" ({p['beyond']}h past the window)" if p["beyond"] else "") for p in late[:8]))
    print(f"  {sum(1 for p in late if p['beyond'])} people's plan runs past {win_end}")
    parked = sorted(({"key": k, "n": items[k]["n"] if k in items else k, "why": parked_why(k),
                      "h": r1(sum(c.values())),
                      "people": [[n, r1(h)] for n, h in c.most_common() if h >= 0.05]}
                     for k, c in parked_h.items()), key=lambda x: -x["h"])
    print(f"  PMO plan: {len(pmo_people)} people · {r1(pm_h['p'])}h allocated · {r1(pm_h['n'])}h next up"
          f" · {sum(len(v) for v in offs.values())} time-off entries · ticket overrides: {dict(pm_tix)}"
          f" · {sum(1 for e in pmo_people.values() if e.get('order'))} people with a priority order")
    print(f"  Spill-over (sprint work past the sprint's end at 7h a day): {r1(sum(spill.values()))}h for {len(spill)} people; "
          + ", ".join(f"{(info.get(a) or {}).get('name', a)} {r1(h)}h" for a, h in spill.most_common(6)))
    print(f"  Left off the plan (meeting tickets): {r1(sum(meeting_h.values()))}h · "
          + ", ".join(f"{n} {r1(h)}h" for n, h in meeting_h.most_common(6)))
    print(f"  Left off the plan (Closed / Canceled / On Hold epics): {r1(sum(x['h'] for x in parked))}h on {len(parked)} epics")
    for x in parked[:15]:
        print(f"    {x['key']:<10} {x['h']:>7}h  {x['why']:<36} {x['n']}")

    # working-day calendar: 7h per working day, public holidays excluded --------
    cap_weeks = [HOURS_PER_DAY * len(workdays(w, w + timedelta(days=4))) for w in weeks]
    hol = sorted(d.isoformat() for d in HOLIDAYS if w0 <= d <= win_end and d.weekday() < 5)
    hol_until = max(HOLIDAYS).isoformat() if HOLIDAYS else None
    if not HOLIDAYS:
        print("  WARNING: no public holidays in config/igaming|v2|css.json; every weekday counts as worked")
    elif max(HOLIDAYS) < win_end:
        print(f"  WARNING: the public-holiday list ends {hol_until}; weeks after it assume every weekday is worked")

    nav = [{"id": k, "title": s["title"], "file": s["file"]} for k, s in RM["spaces"].items()]
    nav += [n for n in RM.get("extra_nav", []) if n.get("id") != "people"]
    nav.append({"id": "people", "title": "Resource Allocation", "file": OUTPUT.name})
    return {
        "generated": datetime.now(timezone.utc).isoformat(timespec="minutes"),
        "today": today.isoformat(), "cur_wi": cur_wi,
        "window": {"start": w0.isoformat(), "end": win_end.isoformat()},
        "weeks": [w.isoformat() for w in weeks],
        "cap_week": CAP_WEEK, "cap_sprint": CAP_SPRINT, "cap_weeks": cap_weeks,
        "hours_per_day": HOURS_PER_DAY, "holidays": hol, "holidays_until": hol_until,
        "nav": nav, "browse": f"{SITE}/browse/", "site": SITE,
        "lines": LINES, "teams": TEAM_ORDER, "disciplines": SL.DISCIPLINE_ORDER,
        "sprint_load_at": sl_gen,
        "sprints": sprint_calendar(open_iss, act_sprints, today),
        "plan_meta": {"repo": GH_REPO, "path": "people/people-plan.json",
                      "updated_by": pmo_meta.get("updated_by"), "updated_at": pmo_meta.get("updated_at")},
        "items": out_items, "people": people,
        "stats": {"logged_h": r1(tot_a), "epic_share": round(epic_a / max(tot_a, 1), 3),
                  "planned": {k: r1(v) for k, v in planned_by.items()},
                  "unstaffed_h": r1(sum(unstaffed.values())), "unestimated": sum(unest.values()),
                  "forecast_epics": len(fc), "parked": parked},
    }


def main():
    global TODAY
    ap = argparse.ArgumentParser()
    ap.add_argument("--today", help="override today (YYYY-MM-DD) for testing")
    ap.add_argument("--out", help="write the page here instead of people/people.html (previews)")
    args = ap.parse_args()
    TODAY = pd(args.today) if args.today else date.today()
    t0 = time.time()
    data = build(TODAY)
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html = TEMPLATE.read_text(encoding="utf-8").replace("/*__PEOPLE_DATA__*/null", payload)
    out = Path(args.out) if args.out else OUTPUT
    out.write_text(html, encoding="utf-8")
    print(f"Wrote {out} ({len(html) / 1024:.0f} KB) in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
