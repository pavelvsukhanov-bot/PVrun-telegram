"""
Independent session choice for the "?" plan: published methods on raw data
(HR, pace, distance from the watch), not Garmin's plan or its scores.

- Load: Banister's TRIMP per session, 7- and 42-day exponential averages
  (acute/chronic, as in Coggan's ATL/CTL); a fast ramp limits intensity.
- HRV (Plews et al. 2012–2013; Kiviniemi et al. 2007): ln RMSSD; the 7-day
  mean against the athlete's own 60-night baseline, smallest worthwhile change
  = 0.5 SD. Below it: train easy.
- Paces: Daniels' VDOT from the latest race (Daniels & Gilbert equations);
  E 65–74%, T 88%, I 97.5% of VDOT, M = marathon race pace at that VDOT.
- Week: ≤2 quality sessions, the type missing longest first, by phase
  (weeks to the race); volumes within Daniels' limits (T ≈ 8–10% of the week,
  I ≈ 6–8%, M ≈ 12–15%). Weekly volume +10% at most (one easier week in four),
  long run +2 km a week up to 32 km (plan_check.py has the sources).
"""

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import mean, median, pstdev

import plan_check as pc

# ── Load: Banister TRIMP ─────────────────────────────────────────────────────

ATL_DAYS, CTL_DAYS = 7, 42


def trimp(minutes: float, hr: float, hr_rest: float, hr_max: float) -> float:
    """Banister's TRIMP (male weighting): minutes × HRr × 0.64·e^(1.92·HRr)."""
    hrr = min(max((hr - hr_rest) / (hr_max - hr_rest), 0), 1)
    return minutes * hrr * 0.64 * math.exp(1.92 * hrr)


def load_ratio(acts: list[dict], today: date, hr_rest: float, hr_max: float) -> float | None:
    """Acute:chronic load (7- vs 42-day exponential averages of daily TRIMP) up to yesterday."""
    daily: dict[date, float] = {}
    for a in acts:
        if a["date"] < today and a.get("hr") and a.get("min"):
            daily[a["date"]] = daily.get(a["date"], 0) + trimp(a["min"], a["hr"], hr_rest, hr_max)
    if not daily:
        return None
    atl = ctl = 0.0
    d = min(daily)
    while d < today:
        x = daily.get(d, 0)
        atl += (x - atl) / ATL_DAYS
        ctl += (x - ctl) / CTL_DAYS
        d += timedelta(1)
    # Under ~6 weeks of history the chronic average hasn't settled
    return atl / ctl if ctl and (today - min(daily)).days >= CTL_DAYS else None


# ── HRV: Plews ───────────────────────────────────────────────────────────────

@dataclass
class Hrv:
    night: float          # ms, last night
    week: float           # ms, 7-night mean of ln RMSSD (back-transformed)
    low: float            # ms, baseline mean − SWC
    high: float           # ms, baseline mean + SWC
    week_low: bool        # 7-day mean below the smallest worthwhile change
    night_low: bool       # last night more than 1.5 SD below the baseline


def hrv(nights: dict[date, float], today: date) -> Hrv | None:
    """nights: RMSSD per night. Baseline: the 60 nights before the last 7 (needs ≥21)."""
    if today not in nights:
        return None
    week = [math.log(nights[d]) for d in (today - timedelta(i) for i in range(7)) if d in nights]
    base = [math.log(v) for d, v in nights.items() if today - timedelta(67) <= d < today - timedelta(6)]
    if len(base) < 21 or len(week) < 4:
        return None
    mu, sd = mean(base), pstdev(base)
    swc = 0.5 * sd
    w = mean(week)
    return Hrv(nights[today], math.exp(w), math.exp(mu - swc), math.exp(mu + swc),
               week_low=w < mu - swc, night_low=math.log(nights[today]) < mu - 1.5 * sd)


# ── Paces: Daniels' VDOT ─────────────────────────────────────────────────────

STANDARD_M = (5000, 10000, 21097.5, 42195)


def _vo2(v: float) -> float:              # ml/kg/min at v m/min
    return -4.60 + 0.182258 * v + 0.000104 * v * v


def _fraction(t: float) -> float:          # share of VO2max sustainable for t minutes
    return 0.8 + 0.1894393 * math.exp(-0.012778 * t) + 0.2989558 * math.exp(-0.1932605 * t)


def vdot(meters: float, seconds: float) -> float:
    # GPS overestimates race distance: snap to the standard distance within 3%
    meters = next((s for s in STANDARD_M if abs(meters / s - 1) <= 0.03), meters)
    t = seconds / 60
    return _vo2(meters / t) / _fraction(t)


def _pace_at_vo2(vo2: float) -> float:     # s/km
    a, b, c = 0.000104, 0.182258, -4.60 - vo2
    v = (-b + math.sqrt(b * b - 4 * a * c)) / (2 * a)
    return 60000 / v


T_SHARE = 0.88     # Daniels: threshold pace runs at 88% of VDOT


def vdot_from_threshold(speed: float) -> float:
    """VDOT whose Daniels threshold pace is this speed (m/s): the inverse of paces()["t"]."""
    return _vo2(speed * 60) / T_SHARE


def race_seconds(vd: float, meters: float) -> float:
    lo, hi = 60.0, 600 * 60.0
    for _ in range(60):                    # time where the race's demand meets VDOT × sustainable share
        t = (lo + hi) / 2
        if _vo2(meters / (t / 60)) > vd * _fraction(t / 60):
            lo = t
        else:
            hi = t
    return (lo + hi) / 2


def paces(vd: float) -> dict[str, tuple[float, float]]:
    """Daniels training paces, s/km (fast, slow) per watch zone."""
    m = race_seconds(vd, 42195) / 42.195
    t, i = _pace_at_vo2(T_SHARE * vd), _pace_at_vo2(0.975 * vd)
    return {"e": (_pace_at_vo2(0.74 * vd), _pace_at_vo2(0.65 * vd)), "m": (m, m), "t": (t, t), "v": (i, i)}


# ── Week plan ────────────────────────────────────────────────────────────────

QUALITY_RU = {"T": "порог", "M": "марафонский темп", "I": "интервалы МПК"}


def phase(today: date) -> tuple[str, list[str]]:
    """Phase name and the order quality types are wanted in."""
    weeks = (pc.RACE_DAY - today).days / 7
    if today >= pc.TAPER_FROM:
        return "подводка", ["M"]
    if weeks <= 5:
        return "пик", ["M", "I", "T"]
    if today >= pc.MP_FROM:
        return "развитие", ["M", "T", "I"]
    return "база", ["T", "I"]


def week_target(acts: list[dict], today: date) -> float:
    """Km for this week: +10% on the recent level (median of 4 full weeks: taper and
    recovery weeks don't drag it), no more than Tanda's volume; every 4th week easier."""
    monday = today - timedelta(days=today.weekday())
    weeks = [sum(a["km"] for a in acts if a["sport"] == "running" and m <= a["date"] < m + timedelta(7))
             for m in (monday - timedelta(weeks=k) for k in range(1, 5))]
    level = median(weeks) if any(weeks) else 30
    runs = [a for a in acts if a["sport"] == "running" and monday - timedelta(weeks=8) <= a["date"] < monday]
    dist = sum(a["km"] for a in runs)
    need = pc.tanda_volume(pc.GOAL_PACE, sum(a["min"] for a in runs) * 60 / dist) / pc.TAPER_SHARE if dist else math.inf
    target = min(level * (1 + pc.MAX_GROWTH), max(need, level))
    if today >= pc.RACE_DAY - timedelta(days=6):
        return target * 0.5
    if today >= pc.TAPER_FROM:
        return target * 0.7
    if ((monday - pc.BUILD_FROM).days // 7) % 4 == 3:
        return target * 0.8
    return target


def long_km(acts: list[dict], today: date, target: float) -> float:
    longest = max((a["km"] for a in acts if a["sport"] == "running" and today - timedelta(14) <= a["date"] < today),
                  default=10)
    if today >= pc.TAPER_FROM:
        return min(longest, 20 if (pc.RACE_DAY - today).days > 7 else 0)
    # ≤40% of the week, but never below what was already run
    km = min(longest + pc.LONG_STEP_KM, pc.LONG_PEAK_KM, max(0.4 * target, longest, 14))
    if (((today - timedelta(days=today.weekday())) - pc.BUILD_FROM).days // 7) % 4 == 3:
        km = 0.8 * longest
    return round(km)


@dataclass
class Plan:
    title: str
    code: str
    why: list[str] = field(default_factory=list)


def minutes_at(km: float, pace_s: float) -> int:
    return round(km * pace_s / 60)


def session(today: date, acts: list[dict], level: str, quality_ok: bool, long_ok: bool,
            done_types: dict[str, date], p: dict | None) -> Plan:
    """Today's session as a watch code. done_types: last date of each quality type."""
    name, wanted = phase(today)
    target = week_target(acts, today)
    monday = today - timedelta(days=today.weekday())
    done = sum(a["km"] for a in acts if a["sport"] == "running" and monday <= a["date"] < today)
    weeks_left = (pc.RACE_DAY - today).days // 7
    why = [f"{name}, до старта {weeks_left} нед.; неделя: {done:.0f} из ~{target:.0f} км"]
    e_pace = mean(p["e"]) if p else 400
    taper = today >= pc.TAPER_FROM

    if level == "yellow":
        return Plan("Лёгкий бег", f"{min(45, max(30, minutes_at(6, e_pace)))}e", why)

    if long_ok:
        km = long_km(acts, today, target)
        total = minutes_at(km, e_pace)
        # From the build on, every other long run finishes at marathon pace (Pfitzinger's MP long runs)
        if p and today >= pc.MP_FROM and today.isocalendar().week % 2 == 0 and km >= 18:
            mp = min(round(0.2 * km * p["m"][0] / 60), 40)
            return Plan(f"Длительный {km} км, финиш в М-темпе", f"{total - mp}e|{mp}m", why)
        return Plan(f"Длительный {km} км", f"{total}e", why)

    if quality_ok:
        todo = sorted(wanted, key=lambda k: (done_types.get(k, date.min), wanted.index(k)))[0]
        scale = 0.6 if taper else 1.0
        why.append(f"давно не было: {QUALITY_RU[todo]}" if todo not in done_types else
                   f"{QUALITY_RU[todo]} — {(today - done_types[todo]).days} дн. назад")
        if todo == "T":
            t_min = min(max(round(0.09 * target * (p["t"][0] if p else 330) / 60 * scale), 16), 40)
            reps = max(2, round(t_min / 8))
            return Plan(f"Порог {reps}×8 мин", f"w15e|{reps}x8t/2e|c10e", why)
        if todo == "I":
            i_min = min(max(round(0.07 * target * (p["v"][0] if p else 300) / 60 * scale), 12), 20)
            reps = min(max(round(i_min / 3), 4), 6)
            return Plan(f"Интервалы {reps}×3 мин", f"w15e|{reps}x3v/3r|c10e", why)
        m_min = min(max(round(0.13 * target * (p["m"][0] if p else 345) / 60 * scale), 20), 50)
        if m_min <= 30:
            return Plan(f"М-темп {m_min} мин", f"w15e|{m_min}m|c10e", why)
        half = round(m_min / 2)
        return Plan(f"М-темп 2×{half} мин", f"w15e|2x{half}m/3e|c10e", why)

    # Easy day: what is left of the week, spread over the days left (Saturday off, Sunday long)
    days_left = [today + timedelta(i) for i in range((6 - today.weekday()) + 1)]
    run_days = [d for d in days_left if d.weekday() != 5]
    sunday_km = long_km(acts, today, target) if today.weekday() < 6 else 0
    easy_days = max(1, len(run_days) - (1 if sunday_km else 0))
    km = min(max((target - done - sunday_km) / easy_days, 6), 14)
    minutes = minutes_at(km, e_pace)
    if level == "green" and today.weekday() in (2, 4):   # strides twice a week keep the legs quick
        return Plan("Лёгкий бег + ускорения", f"{minutes}e|6x20sv/90sr", why)
    return Plan("Лёгкий бег", f"{minutes}e", why)
