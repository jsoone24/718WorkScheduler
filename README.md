# 718 Duty Scheduler

[한국어 사용 안내](README.ko.md) · [Scheduling rules](docs/DOMAIN.md) · [Solver](docs/SOLVER.md)

I served in Auxiliary Police Unit 718 in Seoul from 2018 to 2020.
I first tried to automate my squad's duty roster in 2018 but didn't finish
the project then. An early version of the scheduler appeared in 2020.

In 2026, I used AI coding tools to rebuild the scheduler with OR-Tools
CP-SAT and add a local web interface.

For each day, the scheduler fills the required posts with the officers available.
It accounts for leave and standby assignments, then weighs shift preferences
against the workload each officer has already covered.

![Generating seven daily rosters and opening Monday's assignments](docs/media/plan-week.gif)

## Run locally

On Linux with Python 3.12 and `venv` installed, run this from the project root.

```sh
sh run-local.sh
```

Open [the dashboard](http://127.0.0.1:8000). On first use, the script creates
a virtual environment, installs the dependencies and seeds a roster of 21
fictional officers. Stop the server with Ctrl+C.

The app has no login. Keep it on `127.0.0.1` and use it from one trusted computer.
Backups contain names and absence details.

## Plan a week

1. Check the roster and preferred hours under **대원 관리**. Deactivate officers who have left. Renaming them also changes how their names appear on past schedules.
2. Record leave and training dates under **휴가 관리**.
3. On the dashboard, choose the starting week and duration. **전부 자동 배정 실행** plans standby duty, outings and daily shifts in that order. If the rotations are already set, open **근무표** and use **기간 근무표 만들기** to generate just the daily rosters.
4. Select **보기** next to a date to compare assignments with the required headcount. Use **두 근무 교환** to swap duties. To keep specific assignments, select them before clicking **재생성**.
5. Check **근무 통계** to compare workloads. Export or print a saved schedule from the schedule page.

![Daily roster showing assigned and required headcounts by shift and post](docs/media/daily-roster.png)

Batch generation skips saved dates. If someone's availability changes, regenerate
the affected day. The scheduler replaces that day's contribution to the workload
totals and leaves later rosters alone. If it cannot find a valid replacement,
the saved roster and totals stay unchanged.

## How assignments work

[solver.py](solver.py) uses OR-Tools CP-SAT. Each shift has a required headcount
at each post. An officer can cover at most one post in the same time slot.
The solver uses a 30-second time limit and a default fairness weight of 10.
See the [solver notes](docs/SOLVER.md) for the objective and constraints.

| Status | Korean | What it means | Solver effect |
|---|---|---|---|
| `normal` | (default) | On duty | Works 1–4 slots; balanced within 1 of every other normal worker |
| `absent` | 사고/휴가 | Vacation, sick, training | 0 slots; doesn't count as available |
| `outing` | 외출 | Off-base for the day | 0 slots; doesn't count as available |
| `strike` | 타격대 | Quick-reaction standby | 0 slots; counted as available + credited in fairness |
| `longnight` | 긴밤자 | Sleep-through-the-night exemption (Group B only) | 1–2 slots, never the 02:00 / 04:00 slots |

The [scheduling rules](docs/DOMAIN.md) explain the rotation calendar and standby credits.

## Data and backups

`run-local.sh` uses `~/.local/share/718-scheduler` by default, or
`$XDG_DATA_HOME/718-scheduler` if set. Running Python directly defaults to
`data/` in the working directory. Set `SCHEDULER_DATA_DIR` to use the same
folder in both cases.

Choose **전체 자료 백업** to download a ZIP. To restore a backup, stop the app,
unpack a trusted archive into a new directory and point the launcher at the
folder containing `users.json`.

```sh
SCHEDULER_DATA_DIR="$HOME/718-restored" sh run-local.sh
```

Keep hidden files in place so the app can recover interrupted writes.
If an operation returns HTTP 409, let the first job finish before retrying.
Back up older records before replanning. Totals without daily entries cannot
be recalculated for individual dates.

## Development

Run the tests after the first launch.

```sh
.venv/bin/python -m pytest -q
```

The tests use temporary data. [constants.py](constants.py) defines the unit's
time slots and staffing requirements. See the [architecture guide](docs/ARCHITECTURE.md)
for the CLI, web app, storage and planning modules.
