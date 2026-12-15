"""
Training plan for today → Telegram, on demand: the user sends "?" to the bot,
a Cloudflare Worker (telegram_worker/worker.js) starts this workflow.

The session is chosen independently of Garmin's plan and scores (coach.py):
recovery from raw HRV / resting HR / sleep against the athlete's own
baselines, load from Banister's TRIMP, paces from Daniels' VDOT, the week by
phase and spacing rules. Garmin's plan for the day is shown for comparison.
Recovery data comes from Garmin, or from Tredict if Garmin is unavailable.

Usage:
    python daily_plan.py                    # build and send to Telegram
    python daily_plan.py --dry-run          # print the message instead of sending
    python daily_plan.py --source tredict   # force a source (testing)
"""

import argparse
import html
import os
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import mean, median

import coach
import watch_workout
from cardiac_drift import HARD_TITLE
from garmin_sync import activity_samples
from garmin_sync import fmt_pace as _pace
from plan_sources import Snapshot, garmin_client, garmin_snapshot, hr_zones, local_today, tredict_snapshot
from telegram import tg_send

# Classification of past sessions, calibrated on Aug-Oct 2026 runs. Garmin's
# own training-effect labels call easy runs in the heat TEMPO/THRESHOLD, so
# they are not used. Tredict effort per hour (when available) separates
# intervals (>=120) from easy runs (<=108); effort alone grows with duration.
HARD_EFFORT_PER_H = 120
HARD_AVG_HR = 152
LONG_KM = 16
LONG_MIN = 90
RACE_KM = 30            # race-length run → protected recovery window
RACE_RECOVERY_DAYS = 14
MAX_RUN_STREAK = 6      # consecutive running days before a forced rest
REST_WEEKDAY = 5        # Saturday: always a day off
LONG_WEEKDAY = 6        # Sunday: the only day for the long run

LEVELS = {"green": 0, "yellow": 1, "red": 2}
LEVEL_LABEL = {
    "green": "🟢 <b>можно работать</b>",
    "yellow": "🟡 <b>лёгкий день</b>",
    "red": "🔴 <b>отдых</b>",
}
WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
WEEKDAYS_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля",
              "августа", "сентября", "октября", "ноября", "декабря"]


# ── Readiness rules ──────────────────────────────────────────────────────────

@dataclass
class Readiness:
    level: str = "green"
    reasons: list[str] = field(default_factory=list)   # why the day is yellow/red
    limits: list[str] = field(default_factory=list)    # why intensity is off (bot's own schedule rules)
    quality_ok: bool = True     # threshold / VO2 session allowed
    long_ok: bool = False       # long run allowed
    day_off: bool = False       # scheduled rest day

    def cap(self, level: str, reason: str) -> None:
        if LEVELS[level] > LEVELS[self.level]:
            self.level = level
        self.reasons.append(reason)

    def no_quality(self, reason: str) -> None:
        self.quality_ok = False
        self.limits.append(reason)


def is_hard(run: dict) -> bool:
    title = run["title"].replace("​", "")   # Garmin names may contain zero-width spaces
    return ((run.get("effort_per_h") or 0) >= HARD_EFFORT_PER_H
            or (run["hr"] or 0) >= HARD_AVG_HR
            or bool(HARD_TITLE.search(title)))


def is_long(run: dict) -> bool:
    return run["km"] >= LONG_KM or run["min"] >= LONG_MIN


def fmt_pace(s: float | None) -> str:
    return _pace(s, "/км")


def assess(today: date, snap: Snapshot) -> tuple[Readiness, list[str]]:
    """Returns readiness and metric lines for the message (not yet HTML-escaped)."""
    r = Readiness()
    lines = []
    past = [x for x in snap.acts if x["sport"] == "running" and x["date"] < today]

    warnings = 0   # physiological under-recovery signals; two together mean rest
    for s in snap.signals:
        lines.append(s.text)
        if s.level:
            r.cap(s.level, s.reason)
        warnings += s.warning
    if warnings >= 2:
        r.cap("red", "несколько признаков недовосстановления сразу")

    # A ramp is an injury risk from intensity first: cut quality, keep easy volume
    if snap.acwr:
        lines.append(f"Нагрузка 7/42 дня (TRIMP): {snap.acwr:.2f}")
        if snap.acwr > 1.8:
            r.cap("yellow", f"нагрузка за неделю резко выросла ({snap.acwr:.2f})")
        elif snap.acwr > 1.5:
            r.no_quality(f"нагрузка за неделю быстро растёт ({snap.acwr:.2f})")

    week_km = sum(x["km"] for x in past if x["date"] >= today - timedelta(7))
    month_km = sum(x["km"] for x in past if x["date"] >= today - timedelta(28)) / 4
    lines.append(f"Бег за 7 дней: {week_km:.0f} км (в среднем {month_km:.0f} км/нед)")

    # Race recovery window: any race-length run, or a run of >=15 km on a race day from the calendar
    race_days = {x["date"] for x in snap.races}
    races = [x for x in past if (x["km"] >= RACE_KM or (x["date"] in race_days and x["km"] >= 15))
             and (today - x["date"]).days <= RACE_RECOVERY_DAYS]
    if races:
        last = races[-1]
        days = (today - last["date"]).days
        race = "марафона" if last["km"] >= 42 else "полумарафона" if last["km"] >= 20 else f"забега {last['km']:.0f} км"
        rest, easy, no_quality = (2, 7, 14) if last["km"] >= RACE_KM else (1, 3, 7)   # (days) marathon vs half
        if days <= rest:
            r.cap("red", f"{days} дн. после {race} — отдых")
            r.quality_ok = False
        elif days <= easy:
            r.cap("yellow", f"{days} дн. после {race} — восстановление")
            r.quality_ok = False
        elif days <= no_quality:
            r.no_quality(f"{days} дн. после {race} — интенсивность рано")
    for race in snap.races:
        if race["date"] == today + timedelta(1):
            r.cap("yellow", f"завтра старт: {race['title']}")
            r.quality_ok = False

    # Session spacing. Long runs are their own weekly key session, not one of the 2 quality ones
    hard = [x for x in past if (today - x["date"]).days <= 7 and is_hard(x) and not is_long(x)]
    if any(is_hard(x) or is_long(x) for x in past if x["date"] == today - timedelta(1)):
        r.no_quality("вчера была тяжёлая или длительная тренировка")
    if len(hard) >= 2:
        r.no_quality(f"{len(hard)} интенсивные за 7 дней — лимит недели")

    longs = [x for x in past if is_long(x) and x["km"] < RACE_KM]
    days_since_long = (today - longs[-1]["date"]).days if longs else None
    if today.weekday() == LONG_WEEKDAY:
        r.quality_ok = False    # Sunday is reserved for the long run
        if not races and (days_since_long is None or days_since_long >= 6):
            r.long_ok = True

    streak = 0
    while any(x["date"] == today - timedelta(streak + 1) for x in past):
        streak += 1
    if streak >= MAX_RUN_STREAK:
        r.cap("red", f"{streak} дней подряд с бегом — нужен день отдыха")

    if today.weekday() == REST_WEEKDAY:
        r.day_off = True
        r.cap("red", "суббота — выходной")

    if r.level != "green":
        r.quality_ok = r.long_ok = False
    return r, lines


# ── Session choice (coach.py) ────────────────────────────────────────────────

RACE_LOOKBACK_DAYS = 120   # VDOT from a race older than this no longer says much


def race_vdot(snap: Snapshot, today: date) -> tuple[float, str] | None:
    """VDOT of the latest race (flagged as a race on the watch) and a label for it."""
    races = [a for a in snap.acts if a.get("race") and a["sport"] == "running" and a["km"] >= 5
             and 0 < (today - a["date"]).days <= RACE_LOOKBACK_DAYS]
    if not races:
        return None
    a = races[-1]
    return coach.vdot(a["km"] * 1000, a["min"] * 60), f"{a['km']:.1f} км {a['date']:%d.%m}"


# Fitness from recent threshold work, for when the last race undersells it (a race run
# conservatively, or none for months). Daniels' threshold pace is the pace at the
# lactate threshold, so steady stretches at threshold HR give VDOT = VO2(v_T) / 0.88.
TEMPO_LOOKBACK_DAYS = 42
TEMPO_MIN_S = 8 * 60            # HR needs minutes to settle; shorter stretches overshoot
TEMPO_HR_BAND = (-6, 8)         # settled HR around LTHR (bpm): threshold-intensity work
TEMPO_MIN_STRETCHES = 2
TEMPO_MAX_GAIN = 4              # VDOT points above the race value: more is likely a GPS/HR glitch


def threshold_stretches(samples: list[dict], lt_hr: int, rest_hr: float) -> list[float]:
    """Speeds (m/s) of continuous ≥8-min stretches at threshold HR, projected to LTHR along
    the heart-rate reserve: v × (LTHR − rest) / (HR − rest). Grade-adjusted, 30-s buckets.
    HR drift over a stretch raises HR at the same pace, so the projection errs slow."""
    buckets: dict[int, list] = {}
    for x in samples:
        v, h = x.get("directGradeAdjustedSpeed") or x.get("directSpeed"), x.get("directHeartRate")
        if v and h:
            buckets.setdefault(int((x.get("sumMovingDuration") or 0) // 30), []).append((v, h))
    lo, hi = lt_hr + TEMPO_HR_BAND[0], lt_hr + TEMPO_HR_BAND[1]
    out, cur, prev = [], [], None
    for k, b in sorted(buckets.items()) + [(None, [])]:     # sentinel closes the last stretch
        v, h = (mean(x[0] for x in b), mean(x[1] for x in b)) if b else (0, 0)
        if k is not None and lo <= h <= hi and v >= 2.5 and (not cur or k == prev + 1):
            cur.append((v, h))
        else:
            if len(cur) * 30 >= TEMPO_MIN_S:
                sv, sh = mean(x[0] for x in cur), mean(x[1] for x in cur)
                out.append(sv * (lt_hr - rest_hr) / (sh - rest_hr))
            cur = [(v, h)] if k is not None and lo <= h <= hi and v >= 2.5 else []
        prev = k
    return out


def tempo_vdot(snap: Snapshot, today: date) -> tuple[float, int] | None:
    """VDOT from threshold stretches of the last 6 weeks (median) and how many there were."""
    if not snap.lt_hr or not snap.rest_hr:
        return None
    speeds = []
    for a in snap.acts:
        if (a["sport"] != "running" or a.get("race") or not a.get("id")
                or not 0 < (today - a["date"]).days <= TEMPO_LOOKBACK_DAYS
                or (a.get("max_hr") or 0) < snap.lt_hr + TEMPO_HR_BAND[0]):
            continue    # never reached threshold HR: skip the detail download
        try:
            speeds += threshold_stretches(activity_samples(garmin_client(), a["id"]), snap.lt_hr, snap.rest_hr)
        except Exception as exc:
            print(f"Tempo VDOT: details unavailable for {a['id']}: {exc!r}")
    if len(speeds) < TEMPO_MIN_STRETCHES:
        return None
    return coach.vdot_from_threshold(median(speeds)), len(speeds)


def pace_vdot(snap: Snapshot, today: date) -> tuple[float, str] | None:
    """VDOT for training paces: the latest race, raised by recent threshold work when that
    shows more (a race is a floor: it can be run below capacity, never above)."""
    race, tempo = race_vdot(snap, today), tempo_vdot(snap, today)
    if not tempo or (race and tempo[0] <= race[0]):
        return race
    vd = min(tempo[0], race[0] + TEMPO_MAX_GAIN) if race else tempo[0]
    label = f"пороговые отрезки за {TEMPO_LOOKBACK_DAYS // 7} нед.: {tempo[1]}"
    return vd, label + (f"; забег {race[1]} — {race[0]:.0f}" if race else "")


def quality_done(snap: Snapshot, today: date, p: dict | None, z: dict) -> dict[str, date]:
    """Last date of each quality type (T / M / I) in the last 10 days, from per-second data:
    pace bands from VDOT when known, else HR zones."""
    done: dict[str, date] = {}
    for a in snap.acts:
        if a["sport"] != "running" or not 0 < (today - a["date"]).days <= 10 or not (is_hard(a) or is_long(a)):
            continue
        kind = "T" if is_hard(a) else None     # Tredict (no samples): a hard run counts as threshold
        if a.get("id"):
            try:
                samples = activity_samples(garmin_client(), a["id"])
                # Pace first; work done to HR targets (e.g. Garmin's sessions) shows in HR instead
                kind = classify(samples, p, z) or classify(samples, None, z) or (None if is_long(a) else kind)
            except Exception as exc:
                print(f"Quality check: details unavailable for {a['id']}: {exc!r}")
        if kind:
            done[kind] = max(done.get(kind, date.min), a["date"])
    return done


def classify(samples: list[dict], p: dict | None, z: dict) -> str | None:
    """I / T / M by continuous work (30-s buckets): stretches of ≥2 / ≥5 / ≥10 min, so strides
    and downhill spikes don't count. Pace bands from VDOT (p), or HR zones when p is None."""
    buckets: dict[int, list] = {}
    for x in samples:
        v = x.get("directGradeAdjustedSpeed") or x.get("directSpeed")
        if v:
            buckets.setdefault(int((x.get("sumMovingDuration") or 0) // 30), []).append((v, x.get("directHeartRate") or 0))
    rows = [(k, mean(v for v, _ in b), mean(h for _, h in b)) for k, b in sorted(buckets.items())]

    def minutes(test, min_rep: float) -> float:
        total, run, prev = 0.0, 0.0, None
        for k, v, h in rows + [(None, 0, 0)]:
            if k is not None and test(v, h) and (run == 0 or k == prev + 1):
                run += 0.5
            else:
                total += run if run >= min_rep else 0
                run = 0.5 if k is not None and test(v, h) else 0
            prev = k
        return total

    if p:
        speed = {k: 1000 / v[0] for k, v in p.items()}
        if minutes(lambda v, h: v >= 0.97 * speed["v"], 2) >= 6:
            return "I"
        if minutes(lambda v, h: v >= 0.97 * speed["t"], 5) >= 12:
            return "T"
        if minutes(lambda v, h: v >= 0.96 * speed["m"], 10) >= 15:
            return "M"
        return None
    if minutes(lambda v, h: h >= z["vo2_min"], 2) >= 6:
        return "I"
    if minutes(lambda v, h: h >= z["threshold"][0], 5) >= 12:
        return "T"
    return None


def watch_problem(blocks: list, r: Readiness) -> str | None:
    """Checks the code against today's rules — it must not be harder than the plan allows."""
    def minutes(zones: str) -> float:   # sustained work (>=60 s) in these zones
        return sum(b.reps * b.seconds for b in blocks if b.zone in zones and b.seconds >= 60) / 60 + \
               sum(b.reps * b.rest_seconds for b in blocks if b.rest_zone in zones and b.rest_seconds >= 60) / 60
    total = sum(b.total for b in blocks) / 60
    if r.level != "green" and any(b.zone in "mtv" for b in blocks):
        return "сегодня только лёгкий бег, без ускорений"
    if not r.quality_ok and minutes("mtv"):
        return "интенсивные отрезки сегодня не разрешены (допустимы только ускорения короче минуты)"
    limit = 240 if r.long_ok else 35 if r.level == "red" else 75 if r.level == "yellow" else 100
    if total > limit:
        return f"слишком долго: {total:.0f} мин при лимите {limit} мин"
    if minutes("t") > 35:
        return f"{minutes('t'):.0f} мин в зоне ПАНО — больше 35"
    if minutes("v") > 22 or any(b.zone == "v" and b.seconds > 6 * 60 for b in blocks):
        return "слишком много работы в зоне МПК (больше 22 мин или отрезки длиннее 6 мин)"
    return None


def checked_code(code: str, r: Readiness) -> tuple[list | None, str | None]:
    try:
        blocks = watch_workout.parse(code)
    except ValueError as exc:
        return None, str(exc)
    problem = watch_problem(blocks, r)
    return (None, problem) if problem else (blocks, None)


# ── Message ──────────────────────────────────────────────────────────────────

def esc(s: str) -> str:
    return html.escape(s, quote=False)


def watch_button(code: str) -> dict:
    # The whole workout travels in the button (<=64 bytes): nothing is stored between steps
    return {"inline_keyboard": [[{"text": "⌚ Отправить на часы", "callback_data": f"W:{code}"}]]}


GARMIN_KIND = {"LACTATE_THRESHOLD": "T", "TEMPO": "T", "VO2MAX": "I", "ANAEROBIC_CAPACITY": "I", "SPEED": "I"}


def kind_of(blocks: list, long_run: bool) -> str:
    if long_run:
        return "long"
    zones = {b.zone for b in blocks if b.seconds >= 60}
    return "I" if "v" in zones else "T" if "t" in zones else "M" if "m" in zones else "easy"


def garmin_line(snap: Snapshot, ours: str | None) -> str | None:
    """Garmin's plan and score for the day, next to the independent choice."""
    parts = [esc(snap.garmin_readiness)] if snap.garmin_readiness else []
    runs = [x for x in snap.plan_today if x["sport"] == "running"]
    if snap.plan_info:
        if not runs:
            parts.append("по плану отдых")
        for x in runs:
            theirs = "long" if x["long"] else GARMIN_KIND.get(x["label"], "easy")
            same = "" if ours is None else " — совпадает по типу" if theirs == ours else " — тип другой"
            parts.append(f"«{esc(x['name'])}»" + (f" ≈{x['min']} мин" if x["min"] else "") + same)
    return f"📋 Garmin: {'; '.join(parts)}" if parts else None


def build_message(today: date, label: str, summary: str, r: Readiness, body: list[str], notes: list[str],
                  show_limits: bool = True) -> str:
    """Short on purpose: the same lines every morning are noise."""
    lines = [f"<b>{WEEKDAYS_SHORT[today.weekday()].capitalize()}, {today.day} {MONTHS_GEN[today.month - 1]}</b> · {label}",
             *(esc(n) for n in notes)]
    if summary:
        lines.append(esc(summary))
    # Recovery signals come first; two reasons explain the decision, the rest is noise
    reasons = list(dict.fromkeys(r.reasons + (r.limits if show_limits else [])))[:2]
    if reasons and not r.day_off:
        lines.append("⚠️ " + esc("; ".join(reasons)))
    return "\n".join(lines + [""] + body)


# ── Main ─────────────────────────────────────────────────────────────────────

def load_snapshot(today: date, source: str, notes: list[str]) -> Snapshot:
    if source in ("auto", "garmin"):
        try:
            return garmin_snapshot(today)
        except (Exception, SystemExit) as exc:   # SystemExit: Garmin auth failed
            if source == "garmin":
                raise
            print(f"Garmin unavailable, falling back to Tredict: {exc!r}", file=sys.stderr)
            notes.append("⚠️ Garmin недоступен — данные Tredict")
    return tredict_snapshot(today)   # Tredict auth failure exits 3 → workflow alert


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="print instead of sending")
    parser.add_argument("--date", type=date.fromisoformat, help="plan for this date (testing)")
    parser.add_argument("--source", choices=["auto", "garmin", "tredict"], default="auto")
    args = parser.parse_args()

    today = args.date or local_today()
    notes: list[str] = []
    snap = load_snapshot(today, args.source, notes)
    if args.date:   # testing a past day: plan it as that morning, before its run
        snap.acts = [a for a in snap.acts if a["date"] < today]
    zones, zones_note = hr_zones(snap.lt_hr)
    if zones_note:
        notes.append(zones_note)

    readiness, _ = assess(today, snap)
    summary = " · ".join(sig.short for sig in snap.signals if sig.short)
    label = "😴 <b>выходной</b>" if readiness.day_off else LEVEL_LABEL[readiness.level]
    keyboard, ours = None, None

    race_today = next((x for x in snap.races if x["date"] == today), None)
    if race_today:
        label, body = "🏁 <b>старт</b>", [f"Сегодня {esc(race_today['title'])}. Удачи!"]
        readiness.reasons.clear()
    elif readiness.day_off:
        race_tomorrow = any(x["date"] == today + timedelta(1) for x in snap.races)
        body = ["Бега нет — завтра старт." if race_tomorrow else "Бега нет — завтра длительный."]
    elif any(a["date"] == today and a["sport"] == "running" for a in snap.acts):
        label, body = "✅ <b>сделано</b>", ["Тренировка сегодня уже выполнена."]
        readiness.reasons.clear()   # limits for a finished day are irrelevant
        readiness.limits.clear()
    elif readiness.level == "red":
        body = [f"Отдых или 20–30 мин совсем легко, пульс до {zones['recovery_max']}."]
        ours = "rest"
    else:
        rv = pace_vdot(snap, today)
        p = coach.paces(rv[0]) if rv else None
        plan = coach.session(today, snap.acts, readiness.level, readiness.quality_ok, readiness.long_ok,
                             quality_done(snap, today, p, zones), p)
        blocks, problem = checked_code(plan.code, readiness)
        if blocks:
            total = sum(b.total for b in blocks) // 60
            ours = kind_of(blocks, readiness.long_ok)
            body = [f"🏃 <b>{esc(plan.title)}</b> · ≈{total} мин",
                    *(esc(x) for x in watch_workout.describe_lines(blocks, zones, p)),
                    f"<i>{esc('; '.join(plan.why))}" + (f"; темп по VDOT {rv[0]:.0f} ({esc(rv[1])})" if rv else "") + "</i>"]
            keyboard = watch_button(plan.code)
        else:   # a rule bug, not a user problem: fall back to the safe option
            print(f"Coach code rejected ({plan.code!r}): {problem}", file=sys.stderr)
            body = [f"🏃 Лёгкий бег 40 мин, пульс {zones['easy'][0]}–{zones['easy'][1]}."]
    garmin = garmin_line(snap, ours)
    if garmin:
        body.append(garmin)

    message = build_message(today, label, summary, readiness, body, notes)
    if args.dry_run:
        if os.environ.get("CI"):   # Actions logs of this public repo are public: no health data there
            print(f"Plan built ({len(message)} chars), button: {'yes' if keyboard else 'no'}.")
        else:
            print(message)
            print(f"[button] {keyboard['inline_keyboard'][0][0]['callback_data'] if keyboard else 'нет'}")
        return
    if not tg_send(message, keyboard):
        sys.exit("Failed to send plan to Telegram")
    print("Plan sent.")


if __name__ == "__main__":
    main()
