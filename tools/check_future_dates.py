"""Run the offline suite on the calendar days where date logic usually breaks."""

import datetime as dt
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EDGES = ((1, 1), (1, 2), (1, 15), (2, 28), (3, 1), (6, 30), (11, 22), (12, 30), (12, 31))


def offsets(today):
    days = {0, 1, 45, 110, 200}
    for year in range(today.year, today.year + 4):
        edges = [dt.date(year, month, day) for month, day in EDGES]
        edges.append(dt.date(year, 3, 1) - dt.timedelta(days=1))      # 29 Feb in leap years
        days.update((edge - today).days for edge in edges)
    return sorted(d for d in days if 0 <= d <= 3 * 366)


def run(days):
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/", "-q", "-p", "no:cacheprovider"], cwd=ROOT,
        env={**os.environ, "NOVA_TEST_DAYS_AHEAD": str(days)}, capture_output=True, text=True, errors="replace")
    return days, result.returncode, result.stdout[-3000:] + result.stderr[-1000:]


if __name__ == "__main__":
    today = dt.datetime.now(dt.timezone.utc).date()
    with ThreadPoolExecutor(os.cpu_count() or 2) as pool:
        results = list(pool.map(run, offsets(today)))
    failed = [r for r in results if r[1]]
    for days, _, output in failed:
        print(f"=== {today + dt.timedelta(days=days)} (+{days}) ===\n{output}")
    print(f"{len(results) - len(failed)}/{len(results)} sanada hammasi o'tdi")
    sys.exit(bool(failed))
