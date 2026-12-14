"""
Weekly check of the marathon build; silent while on track.

Independent of Garmin's plan and its estimates: only the runs actually done
(distance, moving time, per-second pace) and the race dates from the calendar.

- Volume, from Tanda's model (J Hum Sport Exerc 2011; SEE ≈ 4 min, fitted on
  marathons of 2:47–3:36): marathon pace from the 8 weeks before the race,
      Pm = 17.1 + 140·exp(−0.0053·K) + 0.55·P     (s/km)
  K = mean weekly km, P = mean training pace (s/km). Solved for K at the goal
  pace and the current P, it gives the volume the last 8 weeks need. A 2-week
  taper pulls that 8-week mean down, so the build itself needs K / TAPER_SHARE.
  Lagging: reaching it by the final block needs more than +10% a week (with one
  easier week in four), or, in the final block, the model predicts the goal is
  missed by more than its error.
- Long run: a peak of ~32 km about 4 weeks out (Pfitzinger & Douglas,
  Advanced Marathoning; most plans peak at 32–35 km). Lagging: the longest run
  of the last 14 days can't get there at +2 km a week (one easier week in four).
- Marathon-pace work, from the build phase on: ≥20 min in ≥5-min stretches at
  goal pace ±4% (grade-adjusted) over 14 days (a minimum; plans like
  Pfitzinger's and Hansons' have far more by the peak).
- Race check (context): Riegel's T2 = T1·(42.195/d)^1.06 from the last race.
  It flatters low-mileage runners, so a slower-than-goal result is a red flag.
No check within a week of a race or in the taper.

Run weekly by .github/workflows/plan_check.yml.
"""

import argparse
import math
import os
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from html import escape as esc
from statistics import mean

from dotenv import load_dotenv

from garmin_sync import activity_samples, fmt_pace, is_run
from plan_sources import fmt_hhmm, garmin_client, garmin_races, local_today
from telegram import tg_send

load_dotenv()

RACE_NAME = "Милан"
RACE_DAY = date(2027, 4, 4)
GOAL_S = 3 * 3600 + 46 * 60            # the goal set in the Garmin plan: keep in sync
MARATHON_KM = 42.195
GOAL_PACE = GOAL_S / MARATHON_KM       # s/km (≈5:21)
MP = 1000 / GOAL_PACE                  # m/s

BUILD_FROM = date(2026, 10, 5)         # first week of the build
FINAL_BLOCK = RACE_DAY - timedelta(weeks=8) + timedelta(days=1)   # Tanda's 8 weeks (Monday)
TAPER_FROM = RACE_DAY - timedelta(weeks=2) + timedelta(days=1)
LONG_PEAK_BY = RACE_DAY - timedelta(weeks=4)
MP_FROM = date(2026, 12, 21)           # two weeks into the build phase

TANDA_SEE_S = 4 * 60
TAPER_SHARE = 0.91                     # 8-week mean with a 2-week taper at ~65% = 0.91 of the build volume
MAX_GROWTH = 0.10                      # weekly volume growth
LOAD_WEEKS = 0.75                      # one easier week in four
LONG_PEAK_KM = 32
LONG_STEP_KM = 2
MP_MIN = 20                            # minutes at marathon pace per 14 days
MP_TOL = 0.04
MP_REP_S = 5 * 60
RIEGEL = 1.06


def tanda_pace(k: float, p: float) -> float:
    """Marathon pace (s/km) from mean weekly km and mean training pace (s/km)."""
    return 17.1 + 140.0 * math.exp(-0.0053 * k) + 0.55 * p


def tanda_volume(goal_pace: float, p: float) -> float:
    """Mean weekly km the model needs for goal_pace at training pace p (inf: out of reach at this p)."""
    x = (goal_pace - 17.1 - 0.55 * p) / 140.0
    if x <= 0:
        return math.inf
    return max(0.0, -math.log(x) / 0.0053)


def mp_seconds(samples: list[dict]) -> float:
    """Seconds in continuous ≥5-min stretches at marathon pace (1-minute buckets, grade-adjusted)."""
    buckets: dict[int, list] = {}
    for p in samples:
        v = p.get("directGradeAdjustedSpeed") or p.get("directSpeed")
        if v:
            buckets.setdefault(int((p.get("sumMovingDuration") or 0) // 60), []).append(v)
    total, run, prev = 0, 0, None
    for k, vs in sorted(buckets.items()):
        at_mp = abs(mean(vs) / MP - 1) <= MP_TOL
        if at_mp and run and k == prev + 1:
            run += 60
        else:
            total += run if run >= MP_REP_S else 0
            run = 60 if at_mp else 0
        prev = k
    return total + (run if run >= MP_REP_S else 0)


@dataclass
class Build:
    weeks: list[float]       # km of the recent full weeks not touched by a race
    pace: float              # mean training pace of the last 8 weeks, s/km
    longest: float           # km, last 14 days
    mp_min: float | None     # minutes at marathon pace, last 14 days (None before MP_FROM)
    race: tuple[str, float, float] | None   # last race: title, km, seconds


def load(c, today: date) -> tuple[Build, list[dict]]:
    monday = today - timedelta(days=today.weekday())
    races = garmin_races(c, today, back=84, ahead=7)
    acts = [a for a in c.get_activities_by_date((monday - timedelta(weeks=8)).isoformat(), today.isoformat())
            if is_run(a) and date.fromisoformat(a["startTimeLocal"][:10]) < monday]
    day = lambda a: date.fromisoformat(a["startTimeLocal"][:10])
    km = lambda a: (a.get("distance") or 0) / 1000

    # Taper, race week and recovery say nothing about the build
    race_weeks = {r["date"] - timedelta(days=r["date"].weekday()) + timedelta(weeks=k)
                  for r in races for k in (-1, 0, 1)}
    weeks = [sum(km(a) for a in acts if m <= day(a) < m + timedelta(7))
             for m in (monday - timedelta(weeks=k) for k in range(1, 9)) if m not in race_weeks][:3]
    dist = sum(km(a) for a in acts)
    moving = sum(a.get("movingDuration") or a.get("duration") or 0 for a in acts)
    recent = [a for a in acts if day(a) >= monday - timedelta(days=14)]

    mp_min = None
    if today >= MP_FROM:
        mp_s = 0
        for a in recent:
            # A run that never reached marathon pace has nothing to count: skip its download
            if (a.get("maxSpeed") or 0) < MP * (1 - MP_TOL) or (a.get("duration") or 0) < MP_REP_S:
                continue
            try:
                mp_s += mp_seconds(activity_samples(c, a["activityId"]))
            except Exception as exc:
                print(f"Plan check: details unavailable for {a['activityId']}: {exc!r}")
        mp_min = mp_s / 60

    race = None
    for r in sorted(races, key=lambda r: r["date"], reverse=True):
        done = [a for a in acts if day(a) == r["date"] and km(a) >= 0.95 * (r["km"] or 0) > 0]
        if r["date"] < today and done:
            a = max(done, key=km)
            race = (r["title"], km(a), a.get("duration") or 0)
            break
    return Build(weeks, moving / dist if dist else 0, max(map(km, recent), default=0), mp_min, race), races


def check(c, today: date, verbose: bool = False) -> list[str] | None:
    """Lagging items as message lines ([] = on track); None when no check applies this week."""
    if not BUILD_FROM <= today < TAPER_FROM:
        return None
    b, races = load(c, today)
    if any(abs((r["date"] - today).days) <= 7 for r in races):
        print("Race within a week: no check.")
        return None

    monday = today - timedelta(days=today.weekday())
    lines, context = [], []

    # Volume: what Tanda's model needs at the current training pace, and whether it is reachable
    need = tanda_volume(GOAL_PACE, b.pace)
    build_need = need / TAPER_SHARE
    k3 = mean(b.weeks) if len(b.weeks) >= 2 else None
    if b.pace and k3:
        if monday < FINAL_BLOCK:
            eff_weeks = (FINAL_BLOCK - monday).days / 7 * LOAD_WEEKS
            reachable = k3 * (1 + MAX_GROWTH) ** eff_weeks
            if build_need > reachable:
                # What the same model predicts at the volume a safe ramp reaches
                predicted = tanda_pace(reachable * TAPER_SHARE, b.pace) * MARATHON_KM
                need_txt = (f"~{need:.0f} км/нед в среднем за 8 недель до старта (с подводкой; в развитии ~{build_need:.0f})"
                            if math.isfinite(need) else "объём, недостижимый при таком темпе")
                lines.append(
                    f"• <b>Объём</b>: сейчас {k3:.0f} км/нед. Для {fmt_hhmm(GOAL_S)} при твоём среднем темпе "
                    f"тренировок {fmt_pace(b.pace)}/км модель Tanda требует {need_txt}. Ростом до 10% в неделю "
                    f"к {FINAL_BLOCK:%d.%m} выйдешь на ~{reachable:.0f} — это ≈{fmt_hhmm(predicted)}.")
        else:
            predicted = tanda_pace(mean(b.weeks), b.pace) * MARATHON_KM
            if predicted > GOAL_S + TANDA_SEE_S:
                lines.append(f"• <b>Прогноз по тренировкам</b> (Tanda): ≈{fmt_hhmm(predicted)} при {mean(b.weeks):.0f} "
                             f"км/нед и среднем темпе {fmt_pace(b.pace)}/км — цель {fmt_hhmm(GOAL_S)}.")

    # Long run: can it reach the peak by ~4 weeks out at +2 km a week?
    eff_weeks = max(0.0, (LONG_PEAK_BY - monday).days / 7 * LOAD_WEEKS)
    if b.longest + LONG_STEP_KM * eff_weeks < LONG_PEAK_KM:
        lines.append(f"• <b>Длительный</b>: самый длинный за 2 недели {b.longest:.0f} км. Чтобы к "
                     f"{LONG_PEAK_BY:%d.%m} дойти до {LONG_PEAK_KM} км, прибавляй по {LONG_STEP_KM} км каждую "
                     f"неделю, кроме разгрузочной.")

    if b.mp_min is not None and b.mp_min < MP_MIN:
        lines.append(f"• <b>Марафонский темп</b> {fmt_pace(GOAL_PACE)}/км: за 2 недели {b.mp_min:.0f} мин, нужно "
                     f"≥{MP_MIN}. Добавь в длительный 2–3 отрезка по 10–15 мин в этом темпе.")

    if b.race:
        title, km, secs = b.race
        riegel = secs * (MARATHON_KM / km) ** RIEGEL
        if riegel > GOAL_S:
            lines.append(f"• <b>Старт</b> «{esc(title)}» ({fmt_hhmm(secs)}) по формуле Ригеля даёт "
                         f"≈{fmt_hhmm(riegel)} на марафоне — медленнее цели даже по этой, оптимистичной оценке.")
        else:
            context.append(f"«{esc(title)}» ({fmt_hhmm(secs)}) по Ригелю ≈{fmt_hhmm(riegel)} — формула "
                           f"оптимистична при малом объёме.")

    if verbose:
        print(f"weeks (km): {[round(w, 1) for w in b.weeks]} | mean pace {fmt_pace(b.pace)} | "
              f"longest 14 d {b.longest:.1f} | MP min {b.mp_min if b.mp_min is None else round(b.mp_min)}")
        print(f"Tanda: need {need:.1f} km/wk over the last 8 weeks, build {build_need:.1f}; "
              f"at {k3 and round(k3)} km/wk → {fmt_hhmm(tanda_pace(k3 or 0, b.pace) * MARATHON_KM) if b.pace else '—'}")
        print(f"race: {b.race}")
    if lines:
        weeks_left = (RACE_DAY - today).days // 7
        lines.insert(0, f"📉 <b>Подготовка к марафону ({esc(RACE_NAME)}, {fmt_hhmm(GOAL_S)}) отстаёт</b> — "
                        f"до старта {weeks_left} нед.")
        lines += [f"<i>{x}</i>" for x in context]
    return lines


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="print instead of sending")
    parser.add_argument("--date", type=date.fromisoformat, help="check as of this date (testing)")
    args = parser.parse_args()

    # Numbers stay out of CI logs: Actions logs of this public repo are public
    lines = check(garmin_client(), args.date or local_today(), verbose=args.dry_run and not os.environ.get("CI"))
    if not lines:
        print("On track: nothing to send." if lines == [] else "No check this week.")
        return
    if args.dry_run:
        print("\n".join(lines) if not os.environ.get("CI") else f"Lagging: {len(lines) - 1} item(s).")
    elif not tg_send("\n".join(lines)):
        sys.exit("Failed to send plan check to Telegram")
    else:
        print("Lag reported.")


if __name__ == "__main__":
    main()
