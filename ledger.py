"""
ledger.py — fairness business logic on top of store.load_ledger / save_ledger.

The solver runs one day at a time, but fairness is a multi-day property
("Alice and Bob worked roughly the same total hours this month"). This
module folds a day's schedule into cumulative counters, exposes a
vacation-normalised fairness signal the solver can balance, and prints a
human-readable summary.

Persistence is delegated to `store.load_ledger()` / `store.save_ledger()`.
See docs/DOMAIN.md (fairness section) for the formula derivation and the
strike-force credit explanation.
"""

from typing import Dict, List, Tuple

from constants import Timetable, work_group
from store import User, load_ledger, save_ledger


def work_count_for_solver(ledger: dict, users: List[User]) -> Dict[str, int]:
    """
    Convert raw counters into a vacation-normalised "virtual work count" the
    solver can balance.

    The fairness signal uses COMBINED counts: real work + SF credit slots.
    This is the key to keeping SF members from being punished — their combined
    count (which includes the credit) is comparable to peers, so the spread
    term doesn't single them out as "behind".

    Formula (multiplied through by total_avail to keep everything integer):
        virtual[name] = combined[name] * total_avail
                        - total_combined * available_days[name]
    where:
        combined[name]   = work_count[name] + sf_credit_slots[name]
        total_combined   = sum of combined across all users
        total_avail      = sum of available_days across all users

    Interpretation:
      - virtual > 0 → person is ABOVE their fair share (combined)
      - virtual < 0 → person is BELOW their fair share
      - virtual ≈ 0 → dead even
    """
    sf_credit = ledger.get('sf_credit_slots', {})

    def combined_for(name: str) -> int:
        return (
            ledger['work_count'].get(name, 0)
            + sf_credit.get(name, 0)
        )

    total_combined = sum(combined_for(u.name) for u in users)
    total_avail = sum(ledger['available_days'].get(u.name, 0) for u in users)

    if total_avail == 0:
        # First day ever — no history. Return zeros so the solver has something
        # to balance, but the spread term will be trivial.
        return {u.name: 0 for u in users}

    return {
        u.name: (
            combined_for(u.name) * total_avail
            - total_combined * ledger['available_days'].get(u.name, 0)
        )
        for u in users
    }


COUNTERS = ('work_count', 'available_days', 'pref_match_count', 'sf_credit_slots')


class LegacyDay(ValueError):
    """A total without a per-day breakdown cannot be reversed safely."""


def without_day(book: dict, iso: str) -> dict:
    """Copy only the mutable counters. A failed solve must leave the caller untouched."""
    result = {**book, **{k: book.get(k, {}).copy() for k in COUNTERS}}
    if iso in book.get('recorded_dates', []):
        previous = book.get('daily_counts', {}).get(iso)
        if previous is None:
            raise LegacyDay("날짜별 통계가 없는 이전 근무표입니다. 기존 근무표와 통계를 유지했습니다.")
        for key in COUNTERS:
            for name, value in previous[key].items():
                result[key][name] -= value
    return result


def update(
    ledger: dict, schedule: Dict[str, List[Tuple[int, int]]],
    candidate_users: List[User], today_group: int, date_str: str,
    sf_users: List[User] | None = None,
) -> None:
    """Replace exactly one day's contribution, including standby credits."""
    totals = without_day(ledger, date_str)
    daily = {key: {} for key in COUNTERS}
    _count(daily, schedule, candidate_users, today_group, sf_users)
    for key in COUNTERS:
        for name, value in daily[key].items():
            totals[key][name] = totals[key].get(name, 0) + value
        ledger[key] = totals[key]
    ledger.setdefault('daily_counts', {})[date_str] = daily
    recorded = ledger.setdefault('recorded_dates', [])
    if date_str not in recorded:
        recorded.append(date_str)
        ledger['days_recorded'] = ledger.get('days_recorded', 0) + 1
    ledger['last_date'] = max(ledger.get('last_date') or '', date_str)


def _count(
    ledger: dict,
    schedule: Dict[str, List[Tuple[int, int]]],
    candidate_users: List[User],
    today_group: int,
    sf_users: List[User] | None,
) -> None:
    """Compute ordinary shifts, preference matches and separate standby credits."""
    times = Timetable[today_group]
    group_letter = work_group[today_group]

    # First pass: real workers. Their actual slots set the day's "average"
    # which we'll use to credit SF members.
    for user in candidate_users:
        ledger['available_days'][user.name] = (
            ledger['available_days'].get(user.name, 0) + 1
        )
        slots = schedule.get(user.name, [])
        ledger['work_count'][user.name] = (
            ledger['work_count'].get(user.name, 0) + len(slots)
        )
        prefs = user.preferences.get(group_letter)
        if prefs is None or not slots:
            continue
        preferred = set(prefs.times3) | set(prefs.times2)
        matches = sum(1 for (slot_idx, _site_idx) in slots if times[slot_idx] in preferred)
        ledger['pref_match_count'][user.name] = (
            ledger['pref_match_count'].get(user.name, 0) + matches
        )

    # Second pass: strike-force credit.
    # Average slots per ACTUAL working candidate today. Stored as integer in
    # the ledger (CP-SAT solver requires integers downstream). Long-run average
    # comes out roughly fair; week-to-week variance ≤ 1 slot.
    if sf_users:
        actual_workers = [u for u in candidate_users if schedule.get(u.name)]
        if actual_workers:
            total_slots_today = sum(
                len(schedule.get(u.name, [])) for u in actual_workers
            )
            sf_credit = round(total_slots_today / len(actual_workers))
        else:
            sf_credit = 2
        sf_credit = max(1, sf_credit)  # never credit below 1

        sf_credit_slots = ledger.setdefault('sf_credit_slots', {})
        for user in sf_users:
            ledger['available_days'][user.name] = (
                ledger['available_days'].get(user.name, 0) + 1
            )
            # NOTE: SF credit goes into its OWN field, NOT into work_count.
            # This keeps `work_count` a clean record of REAL slots worked, so
            # the preference-match rate (matches / work_count) doesn't get
            # diluted by SF days where no actual matching could happen.
            sf_credit_slots[user.name] = (
                sf_credit_slots.get(user.name, 0) + sf_credit
            )

def print_summary(ledger: dict) -> None:
    """Show cumulative counts with utilisation rate ((work + sf_credit) / avail)."""
    days = ledger.get('days_recorded', 0)
    print(f"\n=== 누적 근무 통계 (총 {days}일 기록, 마지막: {ledger.get('last_date', 'never')}) ===")

    sf_credit = ledger.get('sf_credit_slots', {})
    rows = []
    for name, work in ledger['work_count'].items():
        sf = sf_credit.get(name, 0)
        avail = ledger['available_days'].get(name, 0)
        matches = ledger['pref_match_count'].get(name, 0)
        # Utilization includes SF credit (matches the fairness signal).
        rate = (work + sf) / avail if avail > 0 else 0.0
        rows.append((name, work, sf, avail, matches, rate))
    rows.sort(key=lambda r: -r[5])  # by utilisation descending

    if rows:
        rates = [r[5] for r in rows if r[3] > 0]
        if rates:
            print(f"  활용률 분포: 최대 {max(rates):.2f}, 최소 {min(rates):.2f}, "
                  f"차이 {max(rates) - min(rates):.2f} (slots/day)\n")

    print(f"  {'name':<8} {'실근무':>5} {'타크레딧':>7} {'가용일':>6} "
          f"{'활용률':>7} {'선호일치':>8} {'일치율':>6}")
    for name, work, sf, avail, matches, rate in rows:
        rate_str = f"{rate:.2f}" if avail > 0 else '—'
        # Match rate uses REAL work only, not SF credit (since SF days have no
        # slots to match against).
        match_rate = f"{matches / work * 100:.0f}%" if work > 0 else '—'
        print(f"  {name:<8} {work:>5} {sf:>7} {avail:>6} "
              f"{rate_str:>7} {matches:>8} {match_rate:>6}")
