"""
Recovery data for the training plan, normalized into one Snapshot.

Garmin is the primary source (training readiness, sleep score and stages, HRV
status with its personal range, resting HR, VO2max, race predictions). Tredict
is the fallback: its official API is stable, but it exposes only a subset.

Each source judges its own recovery signals (thresholds differ: Garmin gives a
personal HRV range, Tredict a single baseline); the training rules in
daily_plan.py are source-independent.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from statistics import mean
from zoneinfo import ZoneInfo

import tredict

DEFAULT_TZ = ZoneInfo("Europe/Madrid")   # only when Garmin can't tell where the athlete is

_garmin = None


def garmin_client():
    """One Garmin login per process, shared by every module that needs it."""
    global _garmin
    if _garmin is None:
        from garmin_sync import login   # Garmin login only when actually used
        _garmin = login()
    return _garmin


def local_offset() -> timedelta | None:
    """UTC offset where the athlete is, from the latest Garmin activity.

    The watch sets its clock from GPS/phone, so its local start time follows
    travel and moves to another country (the profile time zone is manual and
    goes stale). A new place is picked up with the first run there.
    """
    try:
        a = garmin_client().get_activities(0, 1)[0]
        return datetime.fromisoformat(a["startTimeLocal"]) - datetime.fromisoformat(a["startTimeGMT"])
    except (Exception, SystemExit) as exc:   # SystemExit: Garmin auth failed
        print(f"Local time unknown, using {DEFAULT_TZ}: {exc!r}")
        return None


def local_date_at(moment: datetime, offset: timedelta | None) -> date:
    """Calendar date of an aware datetime where the athlete is."""
    return (moment.astimezone(timezone.utc) + offset).date() if offset is not None else moment.astimezone(DEFAULT_TZ).date()


def local_today() -> date:
    return local_date_at(datetime.now(timezone.utc), local_offset())

PHASE_RU = {"BASE": "база", "BUILD": "развитие", "PEAK": "пик", "TAPER": "подводка", "TARGET_EVENT_DAY": "старт"}


@dataclass
class Signal:
    text: str                  # metric line shown to the user
    level: str | None = None   # "yellow" / "red" when it limits training
    reason: str = ""
    warning: bool = False      # counts towards "2 under-recovery signals → rest"
    short: str = ""            # compact form for the one-line summary ("" = not shown)


@dataclass
class Snapshot:
    source: str
    acts: list[dict]                                     # all sports, oldest first
    signals: list[Signal] = field(default_factory=list)
    acwr: float | None = None                            # acute:chronic load
    garmin_readiness: str = ""                           # Garmin's own score, for comparison only
    lt_hr: int | None = None                             # lactate threshold HR
    rest_hr: float | None = None                         # resting HR, 30-day mean
    plan_info: str = ""                                  # active Garmin plan today, e.g. "база, нед. 1/25"
    plan_today: list[dict] = field(default_factory=list) # Garmin plan sessions for today (empty = rest)
    races: list[dict] = field(default_factory=list)      # race events around today: date, title, km


def fmt_hm(seconds: float) -> str:
    h, m = divmod(round(seconds / 60), 60)
    return f"{h} ч {m:02d} мин"


def fmt_hhmm(seconds: float) -> str:
    h, m = divmod(round(seconds / 60), 60)
    return f"{h}:{m:02d}"


# ── Shared thresholds ────────────────────────────────────────────────────────

SLEEP_NORM_S = 7.5 * 3600   # adults 7–9 h (NSF / AASM); athletes in heavy training nearer the top

def missing(what: str) -> Signal:
    return Signal(f"{what}: нет данных за ночь", "yellow", f"нет данных: {what.lower()} — синхронизируй часы",
                  short=f"нет данных: {what.lower()}")


def sleep_signal(sec: float, need: float, text: str, score: int | None = None) -> Signal:
    short = f"сон {fmt_hhmm(sec)}" + (f" ({score})" if score is not None else "")
    if sec < 5 * 3600:
        return Signal(text, "red", f"сон всего {fmt_hm(sec)}", short=short)
    if sec < 6.5 * 3600 or sec < 0.85 * need or (score is not None and score < 60):
        return Signal(text, "yellow", f"сон хуже нормы ({fmt_hm(sec)})", warning=True, short=short)
    return Signal(text, short=short)


def rhr_signal(today_hr: float, norm: float) -> Signal:
    text = f"Пульс покоя: {today_hr:.0f} (норма {norm:.0f})"
    short = f"пульс покоя {today_hr:.0f}"
    if today_hr - norm >= 8:
        return Signal(text, "red", f"пульс покоя выше нормы на {today_hr - norm:.0f}", short=short)
    if today_hr - norm >= 5:
        return Signal(text, "yellow", f"пульс покоя выше нормы на {today_hr - norm:.0f}", warning=True, short=short)
    return Signal(text, short=short)


# ── Garmin (primary) ─────────────────────────────────────────────────────────

def garmin_lt_hr(c) -> int | None:
    """Threshold HR the athlete's running zones are built on, when they are LT-based
    (set by hand, e.g. after an independent check); else Garmin's detected LTHR."""
    try:
        z = next((x for x in c.get_heart_rate_zones_v2() or [] if x.get("sport") == "RUNNING"), None)
        if z and z.get("trainingMethod") == "LACTATE_THRESHOLD" and z.get("lactateThresholdHeartRateUsed"):
            return z["lactateThresholdHeartRateUsed"]
    except Exception as exc:
        print(f"Garmin HR zones unavailable: {exc!r}")
    return ((c.get_lactate_threshold() or {}).get("speed_and_heart_rate") or {}).get("heartRate")


def garmin_snapshot(today: date) -> Snapshot:
    """Raises (or exits) if Garmin is unavailable; the caller falls back to Tredict."""
    c = garmin_client()
    d = today.isoformat()

    acts = []
    for a in c.get_activities_by_date((today - timedelta(days=370)).isoformat(), d):
        km = (a.get("distance") or 0) / 1000
        sec = a.get("duration") or 0
        acts.append({
            "date":  date.fromisoformat(a["startTimeLocal"][:10]),
            "sport": "running" if "run" in (a.get("activityType") or {}).get("typeKey", "") else
                     (a.get("activityType") or {}).get("typeKey", "other"),
            "title": a.get("activityName") or "",
            "km":    km,
            "min":   sec / 60,
            "pace":  sec / km if km else None,
            "hr":    round(a["averageHR"]) if a.get("averageHR") else None,
            "max_hr": a.get("maxHR"),
            "load":  a.get("activityTrainingLoad"),
            "id":    a.get("activityId"),
            "race":  (a.get("eventType") or {}).get("typeKey") == "race",
        })
    snap = Snapshot("Garmin", sorted(acts, key=lambda a: a["date"]))

    # Recovery from raw measurements against the athlete's own baselines (coach.py has
    # the methods); Garmin's readiness score is shown for comparison only
    import coach   # here: coach → plan_check → plan_sources
    wake = [x for x in c.get_training_readiness(d) or [] if x.get("inputContext") == "AFTER_WAKEUP_RESET"]
    if wake:
        snap.garmin_readiness = f"готовность {wake[0].get('score')}"

    nights = {date.fromisoformat(x["calendarDate"]): x["lastNightAvg"]
              for x in (c.get_hrv_data_range((today - timedelta(70)).isoformat(), d) or {}).get("hrvSummaries") or []
              if x.get("lastNightAvg")}
    h = coach.hrv(nights, today)
    if h:
        text = f"ВСР: {h.night:.0f} мс, 7 дней {h.week:.0f} (твоя норма {h.low:.0f}–{h.high:.0f})"
        short = f"ВСР {h.night:.0f}, 7 дн. {h.week:.0f} ({h.low:.0f}–{h.high:.0f})"
        if h.week_low and h.night_low:
            snap.signals.append(Signal(text, "red", f"ВСР низкая и ночью, и за 7 дней ({h.week:.0f} при норме от {h.low:.0f})", short=short))
        elif h.week_low:
            snap.signals.append(Signal(text, "yellow", f"ВСР за 7 дней ниже нормы ({h.week:.0f} при норме от {h.low:.0f})", warning=True, short=short))
        elif h.night_low:
            snap.signals.append(Signal(text, "yellow", f"ВСР за ночь сильно ниже нормы ({h.night:.0f})", warning=True, short=short))
        else:
            snap.signals.append(Signal(text, short=short))
    else:
        snap.signals.append(missing("ВСР"))

    sleep = (c.get_sleep_data(d) or {}).get("dailySleepDTO") or {}
    if sleep.get("sleepTimeSeconds"):
        sec = sleep["sleepTimeSeconds"]
        snap.signals.append(sleep_signal(sec, SLEEP_NORM_S, f"Сон: {fmt_hm(sec)} (норма от {fmt_hm(SLEEP_NORM_S)})"))
    else:
        snap.signals.append(missing("Сон"))

    rhr = {date.fromisoformat(x["calendarDate"]): x["value"]
           for x in c.get_rhr_daily((today - timedelta(30)).isoformat(), d) or [] if x.get("value")}
    base = [v for k, v in rhr.items() if k < today]
    if today in rhr and len(base) >= 7:
        snap.signals.append(rhr_signal(rhr[today], mean(base)))
    rest = mean(base) if base else 50
    snap.rest_hr = mean(base) if base else None
    hr_max = max((a.get("max_hr") or 0 for a in acts), default=0)
    if hr_max > rest + 40:
        snap.acwr = coach.load_ratio(snap.acts, today, rest, hr_max)

    try:
        snap.lt_hr = garmin_lt_hr(c)
    except Exception as exc:
        print(f"Garmin lactate threshold unavailable: {exc!r}")
    try:
        snap.plan_info, snap.plan_today = garmin_plan(c, today)
    except Exception as exc:
        print(f"Garmin training plan unavailable: {exc!r}")
    try:
        snap.races = garmin_races(c, today)
    except Exception as exc:
        print(f"Garmin race events unavailable: {exc!r}")
    return snap


def garmin_plan(c, today: date) -> tuple[str, list[dict]]:
    """Today's sessions of the active Garmin adaptive plan ("" if no plan covers today).

    Adaptive plan sessions are not in Garmin's calendar API, but the plan's
    taskList carries the coming days.
    """
    plans = [p for p in (c.get_training_plans() or {}).get("trainingPlanList", [])
             if p.get("trainingPlanCategory") == "FBT_ADAPTIVE"
             and (p.get("trainingStatus") or {}).get("statusKey") != "Completed"]
    if not plans:
        return "", []
    plan = c.get_adaptive_training_plan_by_id(max(plans, key=lambda p: p.get("createDate") or "")["trainingPlanId"])
    d = today.isoformat()
    if not plan.get("startDate", "")[:10] <= d <= plan.get("endDate", "")[:10]:
        return "", []
    phase = next((ph.get("trainingPhase", "") for ph in plan.get("adaptivePlanPhases") or []
                  if ph.get("startDate", "") <= d <= ph.get("endDate", "")), "")
    week = (today - date.fromisoformat(plan["startDate"][:10])).days // 7 + 1
    info = f"{PHASE_RU.get(phase, phase.lower())}, нед. {week}/{plan.get('durationInWeeks')}"
    tasks = [t for t in plan.get("taskList") or [] if t.get("calendarDate") == d]
    if not tasks:
        return "", []   # the taskList only covers the coming days: no data is not a rest day
    sessions = []
    for t in tasks:
        w = t.get("taskWorkout") or {}
        if t.get("calendarDate") != d or not w.get("workoutName") or w.get("restDay"):
            continue
        sessions.append({
            "name":  w["workoutName"],
            "desc":  w.get("workoutDescription") or "",
            "sport": (w.get("sportType") or {}).get("sportTypeKey", ""),
            "label": w.get("trainingEffectLabel") or "",
            "long":  bool(t.get("longWkt")),
            "min":   round((w.get("estimatedDurationInSecs") or 0) / 60),
        })
    return info, sessions


def garmin_races(c, today: date, back: int = 15, ahead: int = 2) -> list[dict]:
    """Race events from the Garmin calendar, from `back` days ago to `ahead` days ahead.

    Garmin clears isRace once the event date has passed, so a past event with a
    target distance counts as a race too.
    """
    months = {(d.year, d.month) for d in (today + timedelta(days=k) for k in range(-back, ahead + 1))}
    races = {}
    for y, m in months:
        for i in (c.get_scheduled_workouts(y, m) or {}).get("calendarItems", []):
            if i.get("itemType") != "event" or not i.get("date"):
                continue
            day = date.fromisoformat(i["date"])
            past = day < date.today() and ((i.get("completionTarget") or {}).get("value") or 0) > 0
            if i.get("isRace") or past:
                if -back <= (day - today).days <= ahead:
                    races[(day, i.get("title"))] = {
                        "date": day, "title": i.get("title") or "старт",
                        "km": ((i.get("completionTarget") or {}).get("value") or 0) / 1000,
                    }
    return sorted(races.values(), key=lambda r: r["date"])


# ── Tredict (fallback) ───────────────────────────────────────────────────────

def by_day(records: dict) -> dict[date, list]:
    return {datetime.strptime(k, "%Y%m%d").date(): v for k, v in records.items()}


def local_date(ts: str, offset_s: int | None = None, tz_name: str | None = None) -> date:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if offset_s is not None:
        return (dt + timedelta(seconds=offset_s)).date()
    return dt.astimezone(ZoneInfo(tz_name) if tz_name else DEFAULT_TZ).date()


def tredict_snapshot(today: date) -> Snapshot:
    efforts = {d: sum(e[0] for e in v) for d, v in by_day(tredict.get("efforts")["trainingEfforts"]).items()}

    acts = []
    for a in tredict.get("activityList", pageSize=200, extendedSummary=1)["_embedded"]["activityList"]:
        s = a.get("summary") or {}
        # Tredict stores each activity's own time zone, so trips abroad get the right date
        day, minutes = local_date(a["date"], tz_name=a.get("timezone")), (s.get("duration") or 0) / 60
        acts.append({
            "date":  day,
            "sport": a.get("sportType"),
            "title": a.get("title") or "",
            "km":    (s.get("distance") or 0) / 1000,
            "min":   minutes,
            "pace":  s.get("pace"),
            "hr":    s.get("heartrate"),
            "load":  efforts.get(day),
            # Tredict effort per hour separates intervals (>=120) from easy runs (<=108)
            "effort_per_h": efforts.get(day, 0) / (minutes / 60) if minutes else 0,
        })
    snap = Snapshot("Tredict", sorted(acts, key=lambda a: a["date"]))

    hrv = by_day(tredict.get("hrv")["hrv"])
    if today in hrv:
        night, base = hrv[today]
        r3 = mean(hrv[d][0] / hrv[d][1] for d in (today - timedelta(i) for i in range(3)) if d in hrv and hrv[d][1])
        text = f"ВСР: {night} мс (норма {base})"
        short = f"ВСР {night} (норма {base})"
        # A crash (<60%) is red on its own: good nights before it must not mask it
        if night / base < 0.6 or (night / base < 0.75 and r3 < 0.9):
            snap.signals.append(Signal(text, "red", f"ВСР {night} мс — сильно ниже нормы {base}", short=short))
        elif night / base < 0.85 or r3 < 0.9:
            snap.signals.append(Signal(text, "yellow", f"ВСР ниже нормы ({night} при норме {base})", warning=True, short=short))
        else:
            snap.signals.append(Signal(text, short=short))
    else:
        snap.signals.append(missing("ВСР"))

    sleep = by_day(tredict.get("sleep")["sleep"])
    if today in sleep:
        sec, base = sleep[today]
        snap.signals.append(sleep_signal(sec, base, f"Сон: {fmt_hm(sec)} (норма {fmt_hm(base)})"))
    else:
        snap.signals.append(missing("Сон"))

    rhr = {local_date(v["timestamp"], v.get("timezoneOffsetInSeconds")): v["hrRestDynamic"]
           for v in tredict.get("bodyvalues")["bodyvalues"] if v.get("hrRestDynamic")}
    prev = [rhr[today - timedelta(i)] for i in range(1, 15) if today - timedelta(i) in rhr]
    if today in rhr and prev:
        snap.signals.append(rhr_signal(rhr[today], mean(prev)))

    def load(days: int) -> float:
        return sum(efforts.get(today - timedelta(i), 0) for i in range(1, days + 1))
    if load(28):
        snap.acwr = load(7) / (load(28) / 4)
    return snap


# ── HR zones ─────────────────────────────────────────────────────────────────

def easy_hr_max() -> int | None:
    """Top of the athlete's easy HR zone (Tredict zones, else from Garmin's LT); None if unknown."""
    lt = None
    try:
        lt = garmin_lt_hr(garmin_client())
    except (Exception, SystemExit) as exc:
        print(f"Garmin lactate threshold unavailable: {exc!r}")
    try:
        return hr_zones(lt)[0]["easy"][1]
    except Exception as exc:
        print(f"HR zones unavailable: {exc!r}")
        return None


def zones_from_lt(lt: int) -> dict:
    return {"recovery_max": round(lt * .78), "easy": (round(lt * .79), round(lt * .89)),
            "steady": (round(lt * .90), round(lt * .95)), "threshold": (round(lt * .96), lt),
            "vo2_min": lt + 1}


def hr_zones(lt_hr: int | None) -> tuple[dict, str | None]:
    """Zones from Garmin's lactate-threshold HR (the athlete keeps it current there);
    Tredict's zones only when Garmin has none (they were set once and go stale)."""
    if lt_hr:
        return zones_from_lt(lt_hr), None
    try:
        zones = tredict.get("zones", sportType="running")["zones"]["running"]["heartrate"]
        z = zones[max(zones)]
        if len(z) == 5:
            return {"recovery_max": z[0]["to"], "easy": (z[1]["from"], z[1]["to"]),
                    "steady": (z[2]["from"], z[2]["to"]), "threshold": (z[3]["from"], z[3]["to"]),
                    "vo2_min": z[4]["from"]}, None
    except (Exception, SystemExit) as exc:   # SystemExit: Tredict token rejected
        print(f"Tredict zones unavailable: {exc!r}")
    raise RuntimeError("No HR zones: Tredict and Garmin lactate threshold both unavailable")
