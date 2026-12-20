"""
web_app.py — FastAPI web UI for the 718 duty scheduler.

Run:
    python -m uvicorn web_app:app --reload

Then open http://127.0.0.1:8000

SECURITY / DEPLOYMENT NOTE
--------------------------
This app has NO authentication. It is intended to be run on the LOCALHOST
of one administrator's machine only. Do NOT expose it on a network interface
(don't pass `--host 0.0.0.0`); if you need multi-user access, put a reverse
proxy with auth in front. uvicorn's default bind is 127.0.0.1, which is
the safe configuration.

WHAT THIS FILE PROVIDES
-----------------------
A small browser-based UI for the whole workflow:

  Dashboard           → today's group + today's schedule + combined auto-plan
  /users              → CRUD for the platoon roster (add, edit, deactivate, delete)
  /vacations          → manage vacation date ranges per person
  /outings            → view and (re)plan outings for upcoming weeks
  /strikeforce        → manage 타격대 (quick-reaction force) rotation + settings
  /calendar           → grid view of vacation/outing/strike-force by person × day
  /schedules          → list saved schedules, bulk-generate by date range
  /schedule/{date}    → view or generate a single day's schedule
  /ledger             → cumulative work-count statistics

DESIGN NOTES
------------
- All data goes through store.py (JSON files).
- Solver / outing_scheduler modules are pure and side-effect-free; the routes
  here orchestrate them and persist the results.
- For calendar responses, we usually return a fragment (just the updated
  table row) for cell requests, full pages otherwise.
"""

import datetime
import csv
import hashlib
import io
import json
import zipfile

from filelock import Timeout
from fastapi.routing import APIRoute
from fastapi.responses import Response, JSONResponse
from typing import Optional

from fastapi import FastAPI, Form, Request, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

import domain
from ledger import LegacyDay
import ledger
import store
import outing_scheduler
import strikeforce_scheduler
from constants import work_group, Timetable
from solver import feasibility_report, SLOT_24H, SITE_NAMES


class StoreRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def serialized(request):
            if request.method == 'POST' and request.headers.get('sec-fetch-site') == 'cross-site':
                raise HTTPException(403, '이 화면에서 직접 요청해 주세요.')
            try:
                with store.transaction():
                    return await handle(request)
            except Timeout:
                raise HTTPException(409, '다른 작업을 처리 중입니다. 잠시 후 다시 시도하세요.')
        return serialized


app = FastAPI(title="718 Duty Scheduler")
app.router.route_class = StoreRoute
app.mount('/static', StaticFiles(directory='static'), name='static')
# Jinja2Templates uses jinja2.select_autoescape() by default — autoescape is
# ON for .html / .xml files. Confirmed by inspecting `templates.env.autoescape`.
# No template uses `|safe`, `|raw`, or `{% autoescape false %}`, so all
# user-supplied strings (names, notes) are HTML-escaped.
templates = Jinja2Templates(directory='templates')


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@app.exception_handler(HTTPException)
async def show_problem(request: Request, exc: HTTPException):
    if 'text/html' in request.headers.get('accept', ''):
        return templates.TemplateResponse(request, 'problem.html', {'message': exc.detail},
                                          status_code=exc.status_code, headers=exc.headers)
    return JSONResponse({'detail': exc.detail}, status_code=exc.status_code, headers=exc.headers)


# Thin re-exports — kept locally so existing call sites don't have to change.
# Actual implementations live in domain.py so the CLI driver shares them.
compute_today_group = domain.today_group
build_statuses = domain.build_statuses


def parse_date(s: str) -> datetime.date:
    """Parse YYYY-MM-DD with a clean 400 on malformed input."""
    try:
        parsed = datetime.date.fromisoformat(s)
        if parsed.isoformat() != s:
            raise ValueError
        return parsed
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail=f"날짜 형식 오류: {s!r}")


def parse_monday(s: str) -> datetime.date:
    """Parse + assert Monday. Routes that take a `week_start` form field use this."""
    d = parse_date(s)
    try:
        domain.require_monday(d)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return d


def parse_csv_ints(s: str) -> list[int]:
    """
    Parse a comma-separated list of integers, ignoring blank tokens and
    raising HTTPException on any non-numeric token (used by the user-edit
    form for preference hour lists).
    """
    out: list[int] = []
    for raw in s.replace(' ', '').split(','):
        if not raw:
            continue
        try:
            out.append(int(raw))
        except ValueError:
            raise HTTPException(
                400, f"숫자만 입력 가능: {raw!r} (쉼표로 구분)"
            )
    return out


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

@app.get('/', response_class=HTMLResponse)
def dashboard(
    request: Request,
    auto_sf: Optional[int] = None,
    auto_out: Optional[int] = None,
    auto_sched: Optional[int] = None,
    auto_skip: Optional[int] = None,
    auto_fail: Optional[int] = None,
    auto_dates: str = '',
):
    today = datetime.date.today()
    group = domain.today_group(today)
    is_weekend = domain.is_weekend(today)
    active = store.active_users()
    book = store.load_ledger()
    today_sched = store.schedule_on(today)

    # If today's schedule exists, prepare slot-grid + per-person data so the
    # dashboard can render the full assignment inline (saves one click).
    by_slot_site = None
    per_person = None
    times = None
    place_cap = None
    statuses = None
    if today_sched:
        times = Timetable[group]
        place_cap = domain.place_for(group, is_weekend)
        statuses = build_statuses(today, active, longnight_names=set())
        by_slot_site, per_person = domain.invert_schedule(today_sched['assignments'])

    # Default start for the combined auto-plan form: this week's Monday.
    this_monday = domain.monday_of(today)

    auto_summary = None
    if any(v is not None for v in (auto_sf, auto_out, auto_sched, auto_skip, auto_fail)):
        auto_summary = {
            'sf': auto_sf or 0,
            'outings': auto_out or 0,
            'sched_added': auto_sched or 0,
            'sched_skipped': auto_skip or 0,
            'sched_failed': auto_fail or 0,
            'dates': [parse_date(day).isoformat() for day in auto_dates.split(',')[:84] if day],
        }

    return templates.TemplateResponse(request, 'dashboard.html', {
        'today': today,
        'this_monday': this_monday,
        'group_letter': work_group[group],
        'is_weekend': is_weekend,
        'active_count': len(active),
        'all_count': len(store.load_users()),
        'days_recorded': book.get('days_recorded', 0),
        'last_date': book.get('last_date'),
        'has_today_schedule': today_sched is not None,
        'times': times,
        'slot_24h': SLOT_24H[group] if today_sched else None,
        'place_cap': place_cap,
        'site_names': SITE_NAMES,
        'by_slot_site': by_slot_site,
        'per_person': per_person,
        'statuses': statuses,
        'auto_summary': auto_summary,
    })


# ---------------------------------------------------------------------------
# Users CRUD
# ---------------------------------------------------------------------------

@app.get('/users', response_class=HTMLResponse)
def users_page(request: Request):
    users = store.load_users()
    return templates.TemplateResponse(request, 'users.html', {'users': users})


@app.post('/users')
def users_create(name: str = Form(...)):
    name = name.strip()
    if not name:
        raise HTTPException(400, "이름을 입력하세요")
    if store.user_by_name(name):
        raise HTTPException(400, f"이미 존재하는 이름입니다: {name!r}")
    users = store.load_users()
    users.append(store.User(
        id=store.next_user_id(),
        name=name,
        active=True,
        display_order=len(users),
        preferences={},  # user can fill in via edit page
    ))
    store.save_users(users)
    return RedirectResponse('/users', status_code=303)


@app.post('/users/{user_id}/toggle')
def users_toggle(user_id: int):
    users = store.load_users()
    for u in users:
        if u.id == user_id:
            u.active = not u.active
            break
    else:
        raise HTTPException(404, "대원을 찾을 수 없습니다")
    store.save_users(users)
    return RedirectResponse('/users', status_code=303)


@app.post('/users/{user_id}/delete')
def users_delete(user_id: int):
    target = store.user_by_id(user_id)
    if not target:
        raise HTTPException(404, '대원을 찾을 수 없습니다.')
    history = store.load_ledger()
    if (any(row.user_id == user_id for row in
            store.load_vacations() + store.load_outings() + store.load_strikeforce())
            or any(target.name in row['assignments'] for row in store.load_schedules().values())
            or any(history.get(k, {}).get(target.name) for k in (*ledger.COUNTERS, 'last_outing'))):
        raise HTTPException(409, '기록이 있는 대원은 삭제할 수 없습니다. 비활성화를 사용하세요.')
    users = [u for u in store.load_users() if u.id != user_id]
    store.save_users(users)
    return RedirectResponse('/users', status_code=303)


@app.get('/users/{user_id}/edit', response_class=HTMLResponse)
def users_edit(request: Request, user_id: int):
    user = store.user_by_id(user_id)
    if not user:
        raise HTTPException(404, "대원을 찾을 수 없습니다")
    return templates.TemplateResponse(request, 'user_edit.html', {'user': user})


@app.post('/users/{user_id}/edit')
def users_edit_post(
    user_id: int,
    name: str = Form(...),
    active: Optional[str] = Form(None),
    times3_a: str = Form(''),
    times2_a: str = Form(''),
    times3_b: str = Form(''),
    times2_b: str = Form(''),
    times3_c: str = Form(''),
    times2_c: str = Form(''),
):
    users = store.load_users()
    for u in users:
        if u.id == user_id:
            name = name.strip()
            if not name or any(other.id != user_id and other.name == name for other in users):
                raise HTTPException(409, '이름을 비워 두거나 다른 대원과 같은 이름을 쓸 수 없습니다.')
            if u.name != name:
                try:
                    store.rename_history(u.name, name, ledger.COUNTERS)
                except ValueError as exc:
                    raise HTTPException(409, str(exc)) from exc
            u.name = name
            u.active = active == 'on'
            u.preferences = {
                'A': store.Preferences(times3=parse_csv_ints(times3_a), times2=parse_csv_ints(times2_a)),
                'B': store.Preferences(times3=parse_csv_ints(times3_b), times2=parse_csv_ints(times2_b)),
                'C': store.Preferences(times3=parse_csv_ints(times3_c), times2=parse_csv_ints(times2_c)),
            }
            break
    else:
        raise HTTPException(404, "대원을 찾을 수 없습니다")
    store.save_users(users)
    return RedirectResponse('/users', status_code=303)


# ---------------------------------------------------------------------------
# Calendar grid (rows = people, columns = days)
# ---------------------------------------------------------------------------

CALENDAR_DAYS_DEFAULT = 14


def _calendar_status_for(uid: int, d: datetime.date,
                          vac_by_day: dict, out_by_day: dict,
                          strike_by_day: dict) -> str:
    """Return one of '' | 'vacation' | 'weekend_sat'/'weekend_sun'/'weekday' | 'strike'."""
    if uid in strike_by_day.get(d, set()):
        return 'strike'
    if uid in vac_by_day.get(d, set()):
        return 'vacation'
    o_kind = out_by_day.get(d, {}).get(uid)
    if o_kind:
        return o_kind
    return ''


@app.get('/calendar', response_class=HTMLResponse)
def calendar_view(request: Request,
                   start: Optional[str] = None,
                   days: int = CALENDAR_DAYS_DEFAULT):
    """
    Render a grid: rows = active users, columns = N days starting at `start`
    (default: today). Each cell shows the person's status for that day and is
    clickable to cycle through {none → vacation → outing → none}.
    """
    if start:
        start_date = parse_date(start)
    else:
        start_date = datetime.date.today()

    days = max(1, min(60, days))  # clamp 1–60

    # Snap to the Monday of the week ONLY for week-aligned views (≥ 7 days).
    # For short ranges (1, 3 days) we keep the raw start so "next 1 day"
    # actually shows tomorrow rather than this week's Monday.
    if days >= 7:
        start_date = start_date - datetime.timedelta(days=start_date.weekday())

    date_list = [start_date + datetime.timedelta(days=i) for i in range(days)]
    users = store.active_users()

    # Pre-index vacations, outings, strike-force by date for O(1) cell lookups
    vac_by_day: dict = {}
    for v in store.load_vacations():
        for d in date_list:
            iso = d.isoformat()
            if v.start <= iso <= v.end:
                vac_by_day.setdefault(d, set()).add(v.user_id)
    out_by_day: dict = {}
    for o in store.load_outings():
        d = datetime.date.fromisoformat(o.outing_date)
        if d in date_list:
            out_by_day.setdefault(d, {})[o.user_id] = o.kind
    strike_by_day: dict = {}
    for s in store.load_strikeforce():
        for d in date_list:
            iso = d.isoformat()
            if s.start <= iso <= s.end:
                strike_by_day.setdefault(d, set()).add(s.user_id)

    # Pre-build cells matrix for the template (avoids a function call per cell)
    rows = []
    for u in users:
        cells = []
        for d in date_list:
            status = _calendar_status_for(
                u.id, d, vac_by_day, out_by_day, strike_by_day,
            )
            cells.append({'date': d, 'status': status})
        rows.append({'user': u, 'cells': cells})

    return templates.TemplateResponse(request, 'calendar.html', {
        'start_date': start_date,
        'date_list': date_list,
        'rows': rows,
        'prev_start': start_date - datetime.timedelta(days=days),
        'next_start': start_date + datetime.timedelta(days=days),
    })


@app.post('/calendar/cell', response_class=HTMLResponse)
def calendar_cell_toggle(
    request: Request,
    user_id: int = Form(...),
    date_str: str = Form(...),
):
    """
    Cycle this cell's status: none → vacation → outing(weekend/weekday auto)
                                  → none.
    Returns just the updated cell HTML (calendar.js swaps it in).
    """
    d = parse_date(date_str)
    user = store.user_by_id(user_id)
    if not user:
        raise HTTPException(404, "대원을 찾을 수 없습니다")

    # If the user is on strike-force standby that day, the cell is read-only:
    # strike force is managed on its own page (so the toggle here doesn't
    # accidentally clobber a planned rotation).
    if user.id in store.strikeforce_user_ids_on(d):
        return templates.TemplateResponse(request, '_calendar_cell.html', {
            'user_id': user.id, 'date': d, 'status': 'strike',
        })

    # Determine current state
    on_vac = user.id in store.vacation_user_ids_on(d)
    out_kind = None
    for o in store.load_outings():
        if o.user_id == user.id and o.outing_date == d.isoformat():
            out_kind = o.kind
            break

    if on_vac and any(v.user_id == user.id and v.start <= date_str <= v.end
                      and (v.start != v.end or v.kind != 'vacation' or v.notes != '(달력에서 추가)')
                      for v in store.load_vacations()):
        raise HTTPException(409, '등록된 휴가·사고는 휴가 관리에서 변경하세요.')
    # Cycle: none → vacation → outing → none
    if not on_vac and not out_kind:
        # add vacation
        vacs = store.load_vacations()
        vacs.append(store.Vacation(
            id=store.next_vacation_id(),
            user_id=user.id,
            start=d.isoformat(), end=d.isoformat(),
            kind='vacation', notes='(달력에서 추가)',
        ))
        store.save_vacations(vacs)
        new_status = 'vacation'
    elif on_vac and not out_kind:
        # remove vacation, add outing (kind by day-of-week)
        vacs = [v for v in store.load_vacations()
                if not (v.user_id == user.id and v.start == d.isoformat() and v.end == d.isoformat())]
        store.save_vacations(vacs)

        if d.weekday() == 5:
            kind = 'weekend_sat'
        elif d.weekday() == 6:
            kind = 'weekend_sun'
        else:
            kind = 'weekday'
        outs = store.load_outings()
        outs.append(store.Outing(
            id=store.next_outing_id(),
            user_id=user.id,
            outing_date=d.isoformat(),
            kind=kind,
        ))
        store.save_outings(outs)
        new_status = kind
    else:
        # remove outing, leave clear
        outs = [o for o in store.load_outings()
                if not (o.user_id == user.id and o.outing_date == d.isoformat())]
        store.save_outings(outs)
        new_status = 'vacation' if on_vac else ''

    return templates.TemplateResponse(request, '_calendar_cell.html', {
        'user_id': user.id,
        'date': d,
        'status': new_status,
    })


# ---------------------------------------------------------------------------
# Vacations
# ---------------------------------------------------------------------------

@app.get('/vacations', response_class=HTMLResponse)
def vacations_page(request: Request):
    vacations = store.load_vacations()
    users_by_id = {u.id: u for u in store.load_users()}
    return templates.TemplateResponse(request, 'vacations.html', {
        'vacations': sorted(vacations, key=lambda v: v.start, reverse=True),
        'users': store.active_users(),
        'users_by_id': users_by_id,
    })


def check_available(user_id, start, end):
    spans = store.load_vacations() + store.load_strikeforce()
    overlap = any(r.user_id == user_id and r.start <= end and start <= r.end for r in spans)
    if overlap or any(o.user_id == user_id and start <= o.outing_date <= end
                      for o in store.load_outings()):
        raise HTTPException(409, '해당 기간에 휴가, 외출 또는 타격대 일정이 있습니다. 달력을 확인하세요.')


@app.post('/vacations')
def vacations_create(
    user_id: int = Form(...),
    start: str = Form(...),
    end: str = Form(...),
    kind: str = Form('vacation'),
    notes: str = Form(''),
):
    parse_date(start); parse_date(end)
    if start > end:
        raise HTTPException(400, "시작일은 종료일과 같거나 이전이어야 합니다")
    if not store.user_by_id(user_id):
        raise HTTPException(404, "대원을 찾을 수 없습니다")
    check_available(user_id, start, end)
    vacations = store.load_vacations()
    vacations.append(store.Vacation(
        id=store.next_vacation_id(),
        user_id=user_id,
        start=start, end=end,
        kind=kind, notes=notes,
    ))
    store.save_vacations(vacations)
    return RedirectResponse('/vacations', status_code=303)


@app.post('/vacations/{vac_id}/delete')
def vacations_delete(vac_id: int):
    vacs = [v for v in store.load_vacations() if v.id != vac_id]
    store.save_vacations(vacs)
    return RedirectResponse('/vacations', status_code=303)


@app.post('/vacations/bulk-delete')
def vacations_bulk_delete(ids: list[int] = Form(default=[])):
    """Delete every vacation whose id is in `ids` (from checkboxes)."""
    store.delete_vacations_by_ids(set(ids))
    return RedirectResponse('/vacations', status_code=303)


# ---------------------------------------------------------------------------
# Outings
# ---------------------------------------------------------------------------

@app.get('/outings', response_class=HTMLResponse)
def outings_page(request: Request, week: Optional[str] = None):
    """Show outings for the week containing `week` (defaults to current week)."""
    if week:
        anchor = parse_date(week)
    else:
        anchor = datetime.date.today()
    monday = anchor - datetime.timedelta(days=anchor.weekday())

    outings = sorted(store.load_outings(), key=lambda o: o.outing_date, reverse=True)
    users_by_id = {u.id: u for u in store.load_users()}
    return templates.TemplateResponse(request, 'outings.html', {
        'outings': outings,
        'users': store.active_users(),
        'users_by_id': users_by_id,
        'week_monday': monday,
        'sat': monday + datetime.timedelta(days=5),
        'sun': monday + datetime.timedelta(days=6),
    })


@app.post('/outings')
def outings_create(
    user_id: int = Form(...),
    outing_date: str = Form(...),
    kind: str = Form('weekend_sat'),
):
    parse_date(outing_date)
    if not store.user_by_id(user_id):
        raise HTTPException(404, "대원을 찾을 수 없습니다")
    check_available(user_id, outing_date, outing_date)
    outings = store.load_outings()
    outings.append(store.Outing(
        id=store.next_outing_id(),
        user_id=user_id,
        outing_date=outing_date,
        kind=kind,
    ))
    store.save_outings(outings)
    return RedirectResponse('/outings', status_code=303)


@app.post('/outings/plan')
def outings_plan(
    week_start: str = Form(...),
    num_weeks: int = Form(1),
):
    """
    Run the outing scheduler for `num_weeks` *new* weeks starting at or after
    `week_start` (a Monday).

    Skip-and-shift: any week that already has outings on either Sat or Sun is
    treated as "already done" and we shift to the next free week. Re-running
    the same form won't create duplicates.
    """
    monday = parse_monday(week_start)
    if num_weeks < 1 or num_weeks > 12:
        raise HTTPException(400, "주 수는 1~12 사이여야 합니다")

    planned = 0
    wk = monday
    safety_iterations = num_weeks + 24
    while planned < num_weeks and safety_iterations > 0:
        safety_iterations -= 1
        sat = wk + datetime.timedelta(days=5)
        sun = wk + datetime.timedelta(days=6)
        # If either Sat or Sun already has outings, treat the week as done
        # and skip to the next one.
        already = (
            len(store.outing_user_ids_on(sat)) > 0
            or len(store.outing_user_ids_on(sun)) > 0
        )
        if already:
            wk += datetime.timedelta(weeks=1)
            continue

        plans = outing_scheduler.plan_week(wk)
        new_outings = outing_scheduler.plans_to_outings(plans)
        if new_outings:
            all_outings = store.load_outings()
            all_outings.extend(new_outings)
            store.save_outings(all_outings)
            book = store.load_ledger()
            for plan in plans:
                book['last_outing'][plan.user_name] = {
                    'date': plan.outing_date.isoformat(),
                    'kind': plan.kind,
                }
            store.save_ledger(book)
            planned += 1
        wk += datetime.timedelta(weeks=1)

    return RedirectResponse(f'/outings?week={monday.isoformat()}', status_code=303)


@app.post('/outings/{outing_id}/delete')
def outings_delete(outing_id: int):
    rows = [o for o in store.load_outings() if o.id != outing_id]
    store.save_outings(rows)
    return RedirectResponse('/outings', status_code=303)


@app.post('/outings/bulk-delete')
def outings_bulk_delete(ids: list[int] = Form(default=[])):
    """Delete every outing whose id is in `ids` (from checkboxes)."""
    store.delete_outings_by_ids(set(ids))
    return RedirectResponse('/outings', status_code=303)


# ---------------------------------------------------------------------------
# Strike force (타격대)
# ---------------------------------------------------------------------------

@app.get('/strikeforce', response_class=HTMLResponse)
def strikeforce_page(request: Request, week: Optional[str] = None):
    """
    Manage strike-force assignments. Shows:
      - this week's roster (auto-plan button)
      - upcoming + past assignments
      - settings for size & duration
    """
    if week:
        anchor = parse_date(week)
    else:
        anchor = datetime.date.today()
    monday = anchor - datetime.timedelta(days=anchor.weekday())

    settings = store.load_settings()
    duration = int(settings['strike_force_days'])
    week_end = monday + datetime.timedelta(days=duration - 1)

    items = sorted(store.load_strikeforce(), key=lambda s: s.start, reverse=True)
    users_by_id = {u.id: u for u in store.load_users()}

    # Highlight the rows that overlap THIS week
    this_week_iso_range = (monday.isoformat(), week_end.isoformat())
    return templates.TemplateResponse(request, 'strikeforce.html', {
        'items': items,
        'users': store.active_users(),
        'users_by_id': users_by_id,
        'week_monday': monday,
        'week_end': week_end,
        'this_week_range': this_week_iso_range,
        'settings': settings,
    })


@app.post('/strikeforce/plan')
def strikeforce_plan(
    week_start: str = Form(...),
    num_weeks: int = Form(1),
):
    """
    Auto-plan strike force for `num_weeks` *new* weeks starting at or after
    `week_start` (a Monday).

    Skip-and-shift behaviour: any week that is already fully filled (size
    already met) is skipped, and we shift forward to find the next free week.
    Re-running the same form won't create duplicates — each click only adds
    `num_weeks` genuinely new assignments.
    """
    monday = parse_monday(week_start)
    if num_weeks < 1 or num_weeks > 12:
        raise HTTPException(400, "주 수는 1~12 사이여야 합니다")

    settings = store.load_settings()
    size = int(settings['strike_force_size'])

    planned = 0
    wk = monday
    safety_iterations = num_weeks + 24  # don't loop forever on weird data
    while planned < num_weeks and safety_iterations > 0:
        safety_iterations -= 1
        existing_count = sum(
            1 for s in store.load_strikeforce() if s.start == wk.isoformat()
        )
        if existing_count >= size:
            wk += datetime.timedelta(weeks=1)
            continue   # this week is full; try next
        new_items = strikeforce_scheduler.plan_week(wk)
        if new_items:
            existing = store.load_strikeforce()
            existing.extend(new_items)
            store.save_strikeforce(existing)
            planned += 1
        wk += datetime.timedelta(weeks=1)
    return RedirectResponse(f'/strikeforce?week={monday.isoformat()}', status_code=303)


@app.post('/strikeforce')
def strikeforce_create(
    user_id: int = Form(...),
    start: str = Form(...),
    end: str = Form(...),
):
    """Manually add a strike-force assignment."""
    parse_date(start); parse_date(end)
    if start > end:
        raise HTTPException(400, "시작일은 종료일과 같거나 이전이어야 합니다")
    if not store.user_by_id(user_id):
        raise HTTPException(404, "대원을 찾을 수 없습니다")
    check_available(user_id, start, end)
    items = store.load_strikeforce()
    items.append(store.StrikeForce(
        id=store.next_strikeforce_id(),
        user_id=user_id, start=start, end=end,
    ))
    store.save_strikeforce(items)
    return RedirectResponse('/strikeforce', status_code=303)


@app.post('/strikeforce/{sf_id}/delete')
def strikeforce_delete(sf_id: int):
    rows = [s for s in store.load_strikeforce() if s.id != sf_id]
    store.save_strikeforce(rows)
    return RedirectResponse('/strikeforce', status_code=303)


@app.post('/strikeforce/bulk-delete')
def strikeforce_bulk_delete(ids: list[int] = Form(default=[])):
    """Delete every strike-force assignment whose id is in `ids`."""
    store.delete_strikeforce_by_ids(set(ids))
    return RedirectResponse('/strikeforce', status_code=303)


@app.post('/strikeforce/settings')
def strikeforce_save_settings(
    strike_force_size: int = Form(...),
    strike_force_days: int = Form(...),
):
    """Update strike-force size and shift length."""
    if strike_force_size < 1 or strike_force_size > 21:
        raise HTTPException(400, "타격대 인원은 1~21명 사이여야 합니다")
    if strike_force_days < 1 or strike_force_days > 30:
        raise HTTPException(400, "기간은 1~30일 사이여야 합니다")
    s = store.load_settings()
    s['strike_force_size'] = strike_force_size
    s['strike_force_days'] = strike_force_days
    store.save_settings(s)
    return RedirectResponse('/strikeforce', status_code=303)


# ---------------------------------------------------------------------------
# Schedule
# ---------------------------------------------------------------------------

@app.get('/schedules', response_class=HTMLResponse)
def schedules_list(
    request: Request,
    ok: Optional[int] = None,
    skip: Optional[int] = None,
    fail: Optional[int] = None,
    failed_dates: str = "",
    wiped: Optional[int] = None,
):
    """
    List all generated schedules grouped by month, with quick-action forms
    at the top: pick a date to view, generate a single date, or generate a
    range of dates in one go.

    The optional `ok`/`skip`/`fail` query params are populated by the
    bulk-generate redirect and shown as a summary banner.
    """
    all_scheds = store.load_schedules()
    # Sort by date descending and group by 'YYYY-MM'
    by_month: dict = {}
    for date_str in sorted(all_scheds.keys(), reverse=True):
        s = all_scheds[date_str]
        d = datetime.date.fromisoformat(date_str)
        ym = d.strftime('%Y-%m')
        # How many slots filled vs total (a quick health check)
        total_slots = sum(len(v) for v in s['assignments'].values())
        active_in_sched = sum(1 for v in s['assignments'].values() if v)
        by_month.setdefault(ym, []).append({
            'date': d,
            'group': s['group'],
            'is_weekend': s['is_weekend'],
            'total_slots': total_slots,
            'active_count': active_in_sched,
        })

    today = datetime.date.today()
    next_week_end = today + datetime.timedelta(days=6)
    bulk_summary = None
    if ok is not None or skip is not None or fail is not None:
        bulk_summary = {'ok': ok or 0, 'skip': skip or 0, 'fail': fail or 0}
    return templates.TemplateResponse(request, 'schedules.html', {
        'failed_dates': [parse_date(day).isoformat() for day in failed_dates.split(',')[:60] if day],
        'by_month': by_month,
        'today': today,
        'default_range_start': today.isoformat(),
        'default_range_end': next_week_end.isoformat(),
        'bulk_summary': bulk_summary,
        'wiped': bool(wiped),
    })


@app.post('/auto-plan-all')
def auto_plan_all(
    start_week: str = Form(...),
    num_weeks: int = Form(2),
):
    """
    The full workflow in one click: 타격대 → 외출 → 근무표.

    For each of the next `num_weeks` weeks starting at `start_week` (Monday):
      1. Auto-plan strike force (skip if already filled this week)
      2. Auto-plan outings (skip if Sat/Sun already has outings this week)
      3. Generate daily schedules for each day in this week (skip existing)

    Each step's output feeds the next via the persistent store, and ledger
    fairness is updated chronologically so multi-week balance holds.

    Redirects to dashboard with a summary banner.
    """
    monday = parse_monday(start_week)
    if num_weeks < 1 or num_weeks > 12:
        raise HTTPException(400, "주 수는 1~12 사이여야 합니다")

    sf_size = int(store.load_settings()['strike_force_size'])
    active = store.active_users()
    existing_schedules = store.load_schedules()
    book = store.load_ledger()

    sf_added = 0
    outing_added = 0
    sched_added = 0
    sched_skipped = 0
    sched_failed: list[str] = []

    for i in range(num_weeks):
        wk = monday + datetime.timedelta(weeks=i)

        # Step 1 — SF for this week, only if not already filled
        existing_sf = [s for s in store.load_strikeforce() if s.start == wk.isoformat()]
        if len(existing_sf) < sf_size:
            new_sf = strikeforce_scheduler.plan_week(wk)
            if new_sf:
                rows = store.load_strikeforce()
                rows.extend(new_sf)
                store.save_strikeforce(rows)
                sf_added += len(new_sf)

        # Step 2 — outings for this week, only if Sat/Sun has none yet
        sat = wk + datetime.timedelta(days=5)
        sun = wk + datetime.timedelta(days=6)
        if not (store.outing_user_ids_on(sat) or store.outing_user_ids_on(sun)):
            plans = outing_scheduler.plan_week(wk)
            new_outings = outing_scheduler.plans_to_outings(plans)
            if new_outings:
                rows = store.load_outings()
                rows.extend(new_outings)
                store.save_outings(rows)
                outing_added += len(new_outings)
                for plan in plans:
                    book['last_outing'][plan.user_name] = {
                        'date': plan.outing_date.isoformat(),
                        'kind': plan.kind,
                    }
                store.save_ledger(book)

        # Step 3 — schedules for each day (Mon..Sun) of this week
        for d_offset in range(7):
            d = wk + datetime.timedelta(days=d_offset)
            iso = d.isoformat()
            if iso in existing_schedules:
                sched_skipped += 1
                continue
            sched = domain.generate_and_persist(d, active, book=book)
            if sched is None:
                sched_failed.append(iso)
                continue
            existing_schedules[iso] = True   # keep our local set in sync
            sched_added += 1
    # generate_and_persist mutated `book` in place; persist once at the end
    # to amortise the file write across the whole bulk operation.
    store.save_ledger(book)

    return RedirectResponse(
        f'/?auto_sf={sf_added}&auto_out={outing_added}'
        f'&auto_sched={sched_added}&auto_skip={sched_skipped}'
        f'&auto_fail={len(sched_failed)}' + ('&auto_dates=' + ','.join(sched_failed) if sched_failed else ''),
        status_code=303,
    )


@app.post('/schedules/wipe')
def schedules_wipe():
    """
    Delete ALL saved schedules and reset the cumulative ledger. Useful when
    the data has gone out of sync — e.g. after big rule changes (the per-day
    balance constraint, the SF crediting system) — and you want to regenerate
    everything from scratch with the current code.

    Outings, strike-force assignments, vacations, and users are NOT touched.
    Only schedules.json and ledger.json get wiped.
    """
    store.reset_schedules_and_ledger()
    return RedirectResponse('/schedules?wiped=1', status_code=303)


@app.post('/schedules/generate-range')
def schedules_generate_range(start: str = Form(...), end: str = Form(...)):
    """
    Generate schedules for every date in [start, end] inclusive.
    Skips dates that already have a saved schedule (does NOT overwrite).
    Updates the ledger chronologically so fairness across days remains correct.
    Returns a redirect to /schedules with a summary in the URL fragment.
    """
    start_d = parse_date(start)
    end_d = parse_date(end)
    if start_d > end_d:
        raise HTTPException(400, "시작일은 종료일과 같거나 이전이어야 합니다")

    # Hard cap so a typo can't trigger 1000 solver runs by accident.
    days_in_range = (end_d - start_d).days + 1
    if days_in_range > 60:
        raise HTTPException(400, f"한 번에 최대 60일까지만 생성 가능합니다 (요청: {days_in_range}일)")

    existing = store.load_schedules()
    book = store.load_ledger()
    active = store.active_users()

    succeeded: list[str] = []
    skipped_existing: list[str] = []
    failed: list[tuple[str, str]] = []  # (date, reason)

    # Iterate chronologically so the fairness ledger advances day-by-day
    # exactly as it would on a real day-after-day rollout.
    cur = start_d
    while cur <= end_d:
        iso = cur.isoformat()
        if iso in existing:
            skipped_existing.append(iso)
        else:
            sched = domain.generate_and_persist(cur, active, book=book)
            if sched is None:
                failed.append((iso, '실현 불가능 — 인원/제약 확인 필요'))
            else:
                succeeded.append(iso)
        if cur == end_d:
            break
        cur += datetime.timedelta(days=1)

    # Save the ledger once at the end (generate_and_persist mutated it in place
    # for each day, but skipped its own save when a `book` was supplied).
    store.save_ledger(book)

    summary = f"ok={len(succeeded)}&skip={len(skipped_existing)}&fail={len(failed)}"
    if failed:
        summary += "&failed_dates=" + ",".join(day for day, _ in failed)
    return RedirectResponse(f'/schedules?{summary}', status_code=303)


@app.get('/schedule', response_class=HTMLResponse)
def schedule_today(request: Request):
    return RedirectResponse(f'/schedule/{datetime.date.today().isoformat()}', status_code=303)


def revision(saved):
    return hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).hexdigest()


@app.get('/schedule/{date_str}', response_class=HTMLResponse)
def schedule_view(request: Request, date_str: str):
    d = parse_date(date_str)
    group = domain.today_group(d)
    is_weekend = domain.is_weekend(d)

    saved = store.schedule_on(d)
    book = store.load_ledger()
    active = store.active_users()
    statuses = build_statuses(d, active, longnight_names=set())
    issues = feasibility_report(group, is_weekend, active, statuses)

    by_slot_site = None
    per_person = None
    if saved:
        by_slot_site, per_person = domain.invert_schedule(saved['assignments'])
        if 'availability' in saved and saved['availability'] != domain.availability(active, statuses):
            issues = [*issues, '편성 후 대원이나 휴가·외출·타격대 상태가 변경됐습니다. 배포 전 다시 편성하세요.']

    return templates.TemplateResponse(request, 'schedule.html', {
        'date': d,
        'group_letter': work_group[group],
        'is_weekend': is_weekend,
        'legacy': d.isoformat() in book['recorded_dates'] and d.isoformat() not in book.get('daily_counts', {}),
        'has_schedule': saved is not None,
        'active': active,
        'statuses': statuses,
        'issues': issues,
        'times': Timetable[group],
        'slot_24h': SLOT_24H[group],
        'place_cap': domain.place_for(group, is_weekend),
        'site_names': SITE_NAMES,
        'by_slot_site': by_slot_site,
        'per_person': per_person,
        'revision': revision(saved),
        'shifts': [(name, slot, site) for name, slots in per_person or [] for slot, site in slots],
    })


@app.post('/schedule/{date_str}/generate')
def schedule_generate(date_str: str, version: str = Form(''),
                      locked: list[str] = Form([]), first: int = Form(-1), second: int = Form(-1)):
    d = parse_date(date_str)
    active = store.active_users()
    saved = store.schedule_on(d)
    fixed = {}
    if version or locked or first != -1 or second != -1:
        if not saved or version != revision(saved):
            raise HTTPException(409, '근무표가 변경되었습니다. 새로고침하고 다시 선택하세요.')
        assignments = saved['assignments']
        if first != -1 or second != -1:
            _, ordered = domain.invert_schedule(assignments)
            shifts = [(name, pair) for name, slots in ordered for pair in slots]
            if locked or not (0 <= first < len(shifts) and 0 <= second < len(shifts)):
                raise HTTPException(400, '교환할 두 근무를 선택하세요.')
            a, x = shifts[first]
            b, y = shifts[second]
            if a == b or x == y or set(assignments) != {u.name for u in active}:
                raise HTTPException(409, '같은 대원·같은 근무이거나 명단이 변경되었습니다.')
            assignments[a].remove(x)
            assignments[b].remove(y)
            assignments[a].append(y)
            assignments[b].append(x)
            fixed = assignments
        else:
            if not set(locked) <= assignments.keys():
                raise HTTPException(400, '명단에 없는 대원입니다.')
            fixed = {name: assignments[name] for name in locked}
    try:
        sched = domain.generate_and_persist(d, active, fixed=fixed)
    except LegacyDay as exc:
        raise HTTPException(409, str(exc)) from exc
    if sched is None:
        raise HTTPException(409, "편성할 수 없습니다. 기존 근무표는 유지됩니다. 시간 중복, 고정 대원과 휴가·외출 인원을 확인하세요.")
    return RedirectResponse(f'/schedule/{d.isoformat()}', status_code=303)


# ---------------------------------------------------------------------------
# Ledger view
# ---------------------------------------------------------------------------

@app.get('/ledger', response_class=HTMLResponse)
def ledger_view(request: Request):
    book = store.load_ledger()
    sf_credit_map = book.get('sf_credit_slots', {})

    # Count strike-force STINTS per user — each StrikeForce row = 1 stint
    # (typically a 1-week assignment), regardless of how many days it covers.
    sf_stints_by_user: dict = {}
    for sf in store.load_strikeforce():
        sf_stints_by_user[sf.user_id] = sf_stints_by_user.get(sf.user_id, 0) + 1

    users_by_name = {u.name: u for u in store.load_users()}

    rows = []
    for name, work in book['work_count'].items():
        sf_credit = sf_credit_map.get(name, 0)
        avail = book['available_days'].get(name, 0)
        matches = book['pref_match_count'].get(name, 0)
        # Combined for fairness, separate for match-rate display.
        combined = work + sf_credit
        utilization = combined / avail if avail > 0 else 0.0
        match_rate = (matches / work) if work > 0 else 0.0

        user = users_by_name.get(name)
        sf_stints = sf_stints_by_user.get(user.id, 0) if user else 0

        rows.append({
            'name': name,
            'work': work,                 # 실제 근무한 슬롯 (타격대 제외)
            'sf_credit': sf_credit,       # 타격대 크레딧 슬롯 (공정성 보정용)
            'sf_stints': sf_stints,       # 타격대를 한 횟수 (1회 = 한 주)
            'combined': combined,         # 총 인정 슬롯 (real + SF credit)
            'avail': avail,
            'utilization': utilization,   # combined / avail
            'matches': matches,
            'match_rate': match_rate,     # matches / 실근무 (타격대 제외)
        })
    rows.sort(key=lambda r: -r['utilization'])
    return templates.TemplateResponse(request, 'ledger.html', {
        'rows': rows,
        'days_recorded': book.get('days_recorded', 0),
        'last_date': book.get('last_date'),
    })


def attachment(payload, filename, media):
    return Response(payload, media_type=media, headers={
        'Content-Disposition': f'attachment; filename="{filename}"',
        'Cache-Control': 'no-store',
    })


@app.get('/exports/backup.zip')
def backup():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, path in store.data_files().items():
            payload = store._load_json(path, None)
            if payload is not None:
                archive.writestr(name, json.dumps(payload, ensure_ascii=False, indent=2))
    return attachment(stream.getvalue(), '718-backup.zip', 'application/zip')


@app.get('/exports/duty.csv')
def export_duty(start: str = '', end: str = ''):
    begin = parse_date(start) if start else datetime.date.min
    finish = parse_date(end) if end else datetime.date.max
    if begin > finish:
        raise HTTPException(400, '날짜 순서를 확인하세요.')
    stream = io.StringIO(newline='')
    writer = csv.writer(stream)
    writer.writerow(['날짜', '조', '시간', '근무지', '대원'])
    for iso, entry in sorted(store.load_schedules().items()):
        if begin <= parse_date(iso) <= finish:
            group = next(k for k, label in work_group.items() if label == entry['group'])
            rows = sorted((slot, site, name) for name, shifts in entry['assignments'].items()
                          for slot, site in shifts)
            for slot, site, name in rows:
                if name.lstrip().startswith(('=', '+', '-', '@')) or name.startswith(('\t','\r','\n')):
                    name = "'" + name
                hour = SLOT_24H[group][Timetable[group][slot]]
                writer.writerow([iso, entry['group'], f'{hour:02d}:00', SITE_NAMES[site], name])
    return attachment(stream.getvalue().encode('utf-8-sig'), '718-duty.csv', 'text/csv')
