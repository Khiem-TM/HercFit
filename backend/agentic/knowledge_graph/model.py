"""Tri thức cá nhân suy ra: những gì một huấn luyện viên chu đáo nhớ về người dùng.

Các hàm thuần trên dữ kiện đã chiếu, để worker dựng lại model bất cứ lúc nào
và test kiểm tra được từng con số. Ngày tháng là giờ địa phương (Asia/Ho_Chi_Minh).
Chỉ dữ kiện nghiệp vụ của backend nuôi model đã lưu; thống kê hội thoại được
tổng hợp lúc đọc, sau cổng phiên SQL.
"""

import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import mean, median, pstdev
from zoneinfo import ZoneInfo

from domains.health_records.schemas import (
    ACTIVITY_LABELS,
    ACTIVITY_ORDER,
    HRV_DROP_PCT,
    RHR_ELEVATION_BPM,
    WHO_ACTIVE_MINUTES_PER_WEEK,
    WORN_DAY_MIN_STEPS,
    activity_level_from_exercise,
    activity_level_from_steps,
    classify_bmi,
    recommended_sleep_hours,
)

LOCAL = ZoneInfo("Asia/Ho_Chi_Minh")
# 2: dữ liệu thiết bị (vận động, giấc ngủ, phục hồi, năng lượng), giới tính và mức vận động đã khai báo.
# 3: loại các lần cân bất hợp lý khỏi xu hướng, một nguồn duy nhất cho xu hướng/tốc độ, mức vận động có tính buổi tập.
MODEL_VERSION = 3
LEVELS = {"BEGINNER": "mới bắt đầu", "INTERMEDIATE": "trung cấp", "ADVANCED": "nâng cao"}
FOCUS = {"STRENGTH": "sức mạnh", "RUNNING": "chạy bộ", "HYBRID": "kết hợp sức mạnh và chạy"}
DISCIPLINES = {
    "STRENGTH": "sức mạnh",
    "ENDURANCE": "sức bền",
    "SPORT": "thể thao",
    "MIXED": "kết hợp",
}
PROFILE_FIELDS = (
    "experience_level",
    "primary_focus",
    "available_days",
    "session_minutes",
    "equipment",
)
SEX = {"MALE": "nam", "FEMALE": "nữ"}
DAILY_KEYS = (
    "steps",
    "distance_m",
    "active_minutes",
    "active_zone_minutes",
    "total_kcal",
    "active_kcal",
    "resting_hr_bpm",
    "hrv_ms",
    "spo2_avg_pct",
    "respiratory_rate",
    "vo2_max",
    "hydration_ml",
    "sleep_minutes",
)
MIN_WORN_DAYS = 7
# Nước, thức ăn và quần áo làm cân lệch khoảng 2 kg giữa các lần cân; khối lượng cơ thể
# thực sự thay đổi tối đa ~0,25 kg/ngày. Thay đổi lớn hơn là vấn đề dữ liệu, không phải xu hướng.
WEIGHT_NOISE_KG = 2.0
WEIGHT_RATE_KG_PER_DAY = 0.25
# Một xu hướng cần cả tốc độ theo tuần lẫn tổng thay đổi vượt mức nhiễu ngày qua ngày.
STABLE_KG_PER_WEEK = 0.1
STABLE_TOTAL_KG = 0.3
# Lượng tập đã ghi dưới mức này (mỗi tuần) không nâng mức vận động cũng không được tính là bằng chứng.
MIN_EXERCISE_MINUTES = 60


def parse_time(value):
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def parse_date(value):
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def number(value):
    try:
        return float(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def local_day(moment):
    return moment.astimezone(LOCAL).date()


def _round(value, digits=1):
    return None if value is None else round(value, digits)


def _avg(values, digits=None):
    values = [v for v in values if v is not None]
    return round(mean(values), digits) if values else None


def _metrics(facts):
    rows = []
    for fact in facts:
        data = fact.get("data") or {}
        at = parse_time(data.get("recorded_at")) or parse_time(fact.get("source_at"))
        weight, height, fat = (
            number(data.get("weight_kg")),
            number(data.get("height_cm")),
            number(data.get("body_fat_pct")),
        )
        # Mẫu từ thiết bị có thể chỉ mang một số đo (chỉ số mỡ cơ thể mà không có cân nặng).
        if at and (weight or height or fat):
            rows.append(
                {
                    "at": at,
                    "weight_kg": weight,
                    "height_cm": height,
                    "body_fat_pct": fat,
                    "device": (data.get("source") or "MANUAL") != "MANUAL",
                }
            )
    return sorted(rows, key=lambda row: row["at"])


def _days(facts):
    """Tổng hợp ngày từ thiết bị theo ngày địa phương."""
    days = {}
    for fact in facts:
        data = fact.get("data") or {}
        day = parse_date(data.get("local_date"))
        if day:
            days[day] = {key: number(data.get(key)) for key in DAILY_KEYS}
    return days


def _sleeps(facts):
    sessions = []
    for fact in facts:
        data = fact.get("data") or {}
        start, end, day = (
            parse_time(data.get("start_at")),
            parse_time(data.get("end_at")),
            parse_date(data.get("local_date")),
        )
        if start and end and day:
            sessions.append(
                {
                    "day": day,
                    "start": start,
                    "end": end,
                    "nap": bool(data.get("is_nap")),
                    **{
                        key: number(data.get(key))
                        for key in (
                            "minutes_asleep",
                            "deep_minutes",
                            "light_minutes",
                            "rem_minutes",
                            "efficiency_pct",
                        )
                    },
                }
            )
    return sorted(sessions, key=lambda session: session["end"])


def _workouts(facts):
    workouts = []
    for fact in facts:
        data = fact.get("data") or {}
        day = parse_date(data.get("local_date"))
        if day:
            workouts.append(
                {
                    "day": day,
                    "type": data.get("exercise_type") or "OTHER",
                    "name": data.get("display_name"),
                    "minutes": (number(data.get("active_seconds")) or 0) / 60,
                    "kcal": number(data.get("energy_kcal")),
                    "distance_km": (number(data.get("distance_m")) or 0) / 1000 or None,
                }
            )
    return sorted(workouts, key=lambda workout: workout["day"])


def _worn(days, start, end):
    """Các ngày đeo thiết bị trọn vẹn trong [start, end): hôm nay vẫn đang được ghi."""
    return {
        day: d
        for day, d in days.items()
        if start <= day < end and (d["steps"] or 0) >= WORN_DAY_MIN_STEPS
    }


def _exercise_week(sessions, workouts, today):
    """Số phút tập mỗi tuần trong 28 ngày gần nhất, từ buổi tập đã ghi và buổi vận động của thiết bị.

    Một buổi chạy có thể vừa được ghi vừa được đồng hồ ghi lại: mỗi ngày lấy giá trị lớn hơn."""
    start = today - timedelta(days=28)
    logged, recorded = defaultdict(float), defaultdict(float)
    for session in sessions:
        if start < session["day"] <= today:
            logged[session["day"]] += session["minutes"]
    for workout in workouts:
        if start < workout["day"] <= today:
            recorded[workout["day"]] += workout["minutes"]
    total = sum(max(logged[day], recorded[day]) for day in set(logged) | set(recorded))
    return round(total / 4) if total else None


def _observed_level(days, exercise_week, today):
    """Dữ liệu cho thấy gì: bước chân trong các ngày có đeo, được nâng lên bởi buổi tập mà số bước bỏ sót.

    Buổi tập là cận dưới (không phải buổi nào cũng được ghi), nên nó có thể nâng mức nhưng
    không bao giờ hạ mức; `basis` cho biết đã dùng bằng chứng nào."""
    worn = _worn(days, today - timedelta(days=28), today)
    steps = _avg(d["steps"] for d in worn.values()) if len(worn) >= MIN_WORN_DAYS else None
    candidates = []
    if steps is not None:
        candidates.append(("steps", activity_level_from_steps(steps)))
    if exercise_week is not None and exercise_week >= MIN_EXERCISE_MINUTES:
        candidates.append(("exercise", activity_level_from_exercise(exercise_week)))
    if not candidates:
        return None
    level = max((level for _, level in candidates), key=ACTIVITY_ORDER.index)
    return {
        "level": level,
        "basis": [basis for basis, _ in candidates],
        "steps_28d": steps,
        "exercise_minutes_week": exercise_week,
    }


def _profile(user, metrics, days, today, observed=None):
    height = next((m["height_cm"] for m in reversed(metrics) if m["height_cm"]), None)
    weight = next((m["weight_kg"] for m in reversed(metrics) if m["weight_kg"]), None)
    fat = next((m["body_fat_pct"] for m in reversed(metrics) if m["body_fat_pct"]), None)
    training = {
        key: value
        for key, value in (user.get("training_profile") or {}).items()
        if key in PROFILE_FIELDS and value not in (None, "", [])
    }
    bmi = _round(weight / (height / 100) ** 2) if weight and height else None
    resting = [
        d["resting_hr_bpm"]
        for day, d in days.items()
        if day > today - timedelta(days=7) and d["resting_hr_bpm"]
    ]
    vo2 = next(
        (days[day]["vo2_max"] for day in sorted(days, reverse=True) if days[day]["vo2_max"]), None
    )
    observed = observed or {}
    profile = {
        "age": user.get("age"),
        "sex": user.get("sex"),
        "height_cm": height,
        "weight_kg": weight,
        "bmi": bmi,
        "bmi_class": classify_bmi(bmi),
        "body_fat_pct": fat,
        "declared_level": user.get("activity_level"),
        "observed_level": observed.get("level"),
        "observed_basis": observed.get("basis"),
        "exercise_minutes_week": observed.get("exercise_minutes_week"),
        "resting_hr": round(median(resting)) if resting else None,
        "vo2_max": _round(vo2),
        "training": training or None,
    }
    return profile if any(value is not None for value in profile.values()) else None


def _conflicts(profile, observed):
    """Khai báo so với đo lường: đưa ra cho trợ lý, không bao giờ âm thầm tự giải quyết."""
    if not profile or not observed:
        return []
    declared, level = profile.get("declared_level"), observed["level"]
    if (
        declared not in ACTIVITY_ORDER
        or abs(ACTIVITY_ORDER.index(declared) - ACTIVITY_ORDER.index(level)) < 2
    ):
        return []
    if (
        ACTIVITY_ORDER.index(level) < ACTIVITY_ORDER.index(declared)
        and "steps" not in observed["basis"]
    ):
        # Chỉ riêng các buổi đã ghi là cận dưới: thiếu nhật ký không mâu thuẫn với điều đã khai báo.
        return []
    evidence = ", ".join(
        filter(
            None,
            [
                f"TB {int(observed['steps_28d'])} bước/ngày" if observed.get("steps_28d") else None,
                f"{observed['exercise_minutes_week']} phút tập/tuần"
                if "exercise" in observed["basis"]
                else None,
            ],
        )
    )
    return [
        f"Mức vận động khai báo '{ACTIVITY_LABELS[declared]}' nhưng dữ liệu ghi nhận "
        f"'{ACTIVITY_LABELS[level]}'" + (f" ({evidence}, 28 ngày)" if evidence else "")
    ]


def _activity(days, workouts, today, observed=None):
    worn28, worn7 = (
        _worn(days, today - timedelta(days=28), today),
        _worn(days, today - timedelta(days=7), today),
    )
    week = [d for day, d in days.items() if today - timedelta(days=6) <= day <= today]
    recent = [w for w in workouts if w["day"] > today - timedelta(days=7)]
    if not worn28 and not recent and today not in days:
        return None
    minutes = [d["active_minutes"] for d in week if d["active_minutes"] is not None]
    zone = [d["active_zone_minutes"] for d in week if d["active_zone_minutes"] is not None]
    steps28 = _avg((d["steps"] for d in worn28.values()))
    return {
        "steps_7d": _avg((d["steps"] for d in worn7.values())),
        "steps_28d": steps28,
        "worn_days_28d": len(worn28),
        "today_steps": (days.get(today) or {}).get("steps"),
        "active_minutes_7d": round(sum(minutes)) if minutes else None,
        "meets_who": sum(minutes) >= WHO_ACTIVE_MINUTES_PER_WEEK if minutes else None,
        "active_zone_minutes_7d": round(sum(zone)) if zone else None,
        "total_kcal_7d": _avg((d["total_kcal"] for d in worn7.values())),
        "observed_level": (observed or {}).get("level"),
        "workouts_7d": len(recent),
        "workout_minutes_7d": round(sum(w["minutes"] for w in recent)),
        "workout_types_28d": dict(
            Counter(w["type"] for w in workouts if w["day"] > today - timedelta(days=28))
        ),
    }


def _clock(moment):
    return moment.astimezone(LOCAL).strftime("%H:%M")


def _sleep(sessions, today, age):
    main = [
        s
        for s in sessions
        if not s["nap"] and s["minutes_asleep"] and s["day"] > today - timedelta(days=28)
    ]
    if not main:
        return None
    recent = [s for s in main if s["day"] > today - timedelta(days=7)]
    low, high = recommended_sleep_hours(age)
    staged = [s for s in recent if s["deep_minutes"] is not None and s["rem_minutes"] is not None]
    staged_total = sum(
        (s["deep_minutes"] or 0) + (s["light_minutes"] or 0) + (s["rem_minutes"] or 0)
        for s in staged
    )
    # Số phút tính từ giữa trưa, để 23:30 và 00:30 cách nhau một giờ chứ không phải 23 giờ.
    bedtimes = [
        (s["start"].astimezone(LOCAL).hour * 60 + s["start"].astimezone(LOCAL).minute + 720) % 1440
        for s in recent
    ]
    last = main[-1]
    return {
        "nights_7d": len(recent),
        "avg_minutes_7d": _avg(s["minutes_asleep"] for s in recent),
        "avg_minutes_28d": _avg(s["minutes_asleep"] for s in main),
        "recommended_hours": [low, high],
        "short_nights_7d": sum(1 for s in recent if s["minutes_asleep"] < low * 60),
        "deep_pct": round(100 * sum(s["deep_minutes"] for s in staged) / staged_total)
        if staged_total
        else None,
        "rem_pct": round(100 * sum(s["rem_minutes"] for s in staged) / staged_total)
        if staged_total
        else None,
        "bedtime_stdev_min": round(pstdev(bedtimes)) if len(bedtimes) >= 3 else None,
        "last": {
            "date": last["day"].isoformat(),
            "minutes": round(last["minutes_asleep"]),
            "bedtime": _clock(last["start"]),
            "wake": _clock(last["end"]),
        },
    }


def _recovery(days, today):
    recent = [d for day, d in days.items() if today - timedelta(days=7) < day <= today]
    base = [
        d
        for day, d in days.items()
        if today - timedelta(days=28) < day <= today - timedelta(days=7)
    ]

    def pair(key, digits=None):
        now, before = [d[key] for d in recent if d[key]], [d[key] for d in base if d[key]]
        return (_avg(now, digits) if len(now) >= 3 else None), (
            _avg(before, digits) if len(before) >= 7 else None
        )

    rhr, rhr_base = pair("resting_hr_bpm")
    hrv, hrv_base = pair("hrv_ms", 1)
    spo2 = _avg((d["spo2_avg_pct"] for d in recent), 1)
    if rhr is None and hrv is None and spo2 is None:
        return None
    signals = []
    if rhr is not None and rhr_base is not None and rhr - rhr_base >= RHR_ELEVATION_BPM:
        signals.append("nhịp tim nghỉ cao hơn nền")
    if hrv is not None and hrv_base and 100 * (hrv_base - hrv) / hrv_base >= HRV_DROP_PCT:
        signals.append("HRV thấp hơn nền")
    return {
        "resting_hr_7d": rhr,
        "resting_hr_base": rhr_base,
        "hrv_7d": hrv,
        "hrv_base": hrv_base,
        "spo2_7d": spo2,
        "respiratory_rate_7d": _avg((d["respiratory_rate"] for d in recent), 1),
        "signals": signals,
    }


def _energy(meal_facts, days, weights, today):
    """Lượng ăn đã ghi so với mức tiêu hao của thiết bị trong các ngày trọn của 28 ngày gần nhất.

    `weights` là chuỗi cân nhất quán (_weight_series), nên một số đo sai không thể giả một thay đổi."""
    totals = defaultdict(lambda: {"kcal": 0.0, "meals": 0, "unknown": 0})
    for fact in meal_facts:
        data = fact.get("data") or {}
        at = parse_time(data.get("consumed_at"))
        if at:
            day = totals[local_day(at)]
            kcal = number(data.get("energy_kcal"))
            day["kcal"] += kcal or 0.0
            day["meals"] += 1
            day["unknown"] += kcal is None or bool(data.get("nutrition_incomplete"))
    start = today - timedelta(days=28)
    paired = sorted(
        (day, totals[day]["kcal"], days[day]["total_kcal"])
        for day in days
        if start <= day < today
        and days[day]["total_kcal"]
        and day in totals
        and totals[day]["meals"] >= 2
        and not totals[day]["unknown"]
    )
    if len(paired) < 3:
        return None
    intake, out = round(mean(p[1] for p in paired)), round(mean(p[2] for p in paired))
    weights = [m for m in weights if local_day(m["at"]) >= paired[0][0]]
    return {
        "days": len(paired),
        "start": paired[0][0].isoformat(),
        "end": paired[-1][0].isoformat(),
        "intake_kcal": intake,
        "expenditure_kcal": out,
        "balance_kcal": intake - out,
        "weight_change_kg": _round(weights[-1]["weight_kg"] - weights[0]["weight_kg"], 2)
        if len(weights) >= 2
        else None,
    }


def _plausible(a, b):
    days = abs((b["at"] - a["at"]).total_seconds()) / 86400
    return abs(b["weight_kg"] - a["weight_kg"]) <= WEIGHT_NOISE_KG + WEIGHT_RATE_KG_PER_DAY * days


def _weight_series(metrics):
    """Các lần cân mà một xu hướng được phép dùng.

    Một số đo đơn lẻ lệch với cả hai lần cân kề bên (trong khi hai lần đó khớp nhau) bị loại như
    điểm nhiễu. Một bước nhảy bất hợp lý mà vẫn duy trì (gõ nhầm, cân thứ hai hay thiết bị khác) không
    giải quyết được từ dữ liệu, nên chỉ chuỗi gần nhất các lần cân hợp lý với nhau mới nuôi
    thay đổi, tốc độ, tiến độ mục tiêu và cân bằng năng lượng, còn bước nhảy thì được báo lại."""
    weights = [m for m in metrics if m["weight_kg"] is not None]
    kept, spikes = [], 0
    for index, row in enumerate(weights):
        following = weights[index + 1] if index + 1 < len(weights) else None
        if (
            kept
            and following
            and not _plausible(kept[-1], row)
            and not _plausible(row, following)
            and _plausible(kept[-1], following)
        ):
            spikes += 1
            continue
        kept.append(row)
    start = len(kept) - 1
    while start > 0 and _plausible(kept[start - 1], kept[start]):
        start -= 1
    jump = None
    if start > 0:
        before, after = kept[start - 1], kept[start]
        jump = {
            "from_kg": before["weight_kg"],
            "from_date": local_day(before["at"]).isoformat(),
            "to_kg": after["weight_kg"],
            "to_date": local_day(after["at"]).isoformat(),
            "sources_differ": before["device"] != after["device"],
        }
    return {"all": weights, "segment": kept[start:] if kept else [], "jump": jump, "spikes": spikes}


def _trend(rate, span_days):
    if rate is None:
        return "chưa rõ"
    if abs(rate) < STABLE_KG_PER_WEEK or abs(rate) * span_days / 7 < STABLE_TOTAL_KG:
        return "ổn định"
    return "giảm" if rate < 0 else "tăng"


def _body(series, metrics):
    weights, segment = series["all"], series["segment"]
    if not weights:
        return None
    latest = weights[-1]  # không bao giờ là điểm nhiễu bị loại: điểm nhiễu cần một số đo sau đó
    changes = []
    for window in (7, 30):
        # Số đo gần nhất cách số đo mới nhất ít nhất ~80% độ dài cửa sổ.
        base = next(
            (m for m in reversed(segment[:-1]) if (latest["at"] - m["at"]).days >= window * 0.8),
            None,
        )
        if base and not any(
            change["since"] == local_day(base["at"]).isoformat() for change in changes
        ):
            changes.append(
                {
                    "window": window,
                    "delta_kg": _round(latest["weight_kg"] - base["weight_kg"]),
                    "since": local_day(base["at"]).isoformat(),
                    "days": round((latest["at"] - base["at"]).total_seconds() / 86400),
                }
            )
    longest = max(changes, key=lambda change: change["days"], default=None)
    rate = (
        round(longest["delta_kg"] / longest["days"] * 7, 2) if longest and longest["days"] else None
    )
    span = longest["days"] if longest else 0
    # Hệ số góc bình phương tối thiểu trên 30 ngày gần nhất: bền với nhiễu nước ngày qua ngày và,
    # khác trung bình trượt, không bị trễ khi các lần cân thưa. Xu hướng và tốc độ lấy
    # từ cùng một ước lượng này, nên thẻ không bao giờ nêu một hướng mà tốc độ của nó mâu thuẫn.
    recent = [m for m in segment if (latest["at"] - m["at"]).days <= 30]
    width = (recent[-1]["at"] - recent[0]["at"]).total_seconds() / 86400 if len(recent) >= 2 else 0
    if len(recent) >= 3 and width >= 7:
        xs = [(m["at"] - recent[0]["at"]).total_seconds() / 86400 for m in recent]
        ys = [m["weight_kg"] for m in recent]
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        denominator = sum((x - mx) ** 2 for x in xs)
        if denominator:
            rate, span = (
                round(sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denominator * 7, 2),
                width,
            )
    fats = [m for m in metrics if m["body_fat_pct"] is not None]
    fat = None
    if fats:
        base = next((m for m in fats if (fats[-1]["at"] - m["at"]).days <= 30), fats[0])
        fat = {
            "pct": fats[-1]["body_fat_pct"],
            "date": local_day(fats[-1]["at"]).isoformat(),
            "change_30d": _round(fats[-1]["body_fat_pct"] - base["body_fat_pct"])
            if base is not fats[-1]
            else None,
        }
    return {
        "latest": {"weight_kg": latest["weight_kg"], "date": local_day(latest["at"]).isoformat()},
        "body_fat": fat,
        "changes": changes,
        "rate_kg_per_week": rate,
        "trend": _trend(rate, span),
        # Bước nhảy bất hợp lý gần nhất và các điểm nhiễu đã loại: thẻ đề nghị cân lại thay vì tính xu hướng.
        "inconsistent": series["jump"],
        "outliers": series["spikes"],
        "series": [
            {"date": local_day(m["at"]).isoformat(), "weight_kg": m["weight_kg"]}
            for m in weights[-12:]
        ],
    }


def _target_from_text(*texts):
    for text in texts:
        found = re.findall(r"(\d+(?:[.,]\d+)?)\s*kg", str(text or "").lower())
        if found:
            return float(found[-1].replace(",", "."))
    return None


def _goal(facts, series, body, today):
    active = [
        fact.get("data") or {}
        for fact in facts
        if str((fact.get("data") or {}).get("status", "")).upper() == "IN_PROGRESS"
    ]
    if not active:
        return None
    goal = max(active, key=lambda data: str(data.get("start_date") or ""))
    start, end = parse_date(goal.get("start_date")), parse_date(goal.get("target_date"))
    target, source = number(goal.get("weight_kg_target")), "goal"
    if target is None:
        target, source = _target_from_text(goal.get("title"), goal.get("description")), "title"
    result = {
        "title": goal.get("title"),
        "goal_types": goal.get("goal_types") or [],
        "start_date": goal.get("start_date"),
        "target_date": goal.get("target_date"),
        "target_weight_kg": target,
        "target_source": source if target is not None else None,
    }
    if end:
        result["days_left"] = (end - today).days
        if start and end > start:
            result["time_pct"] = max(
                0, min(100, round(100 * (today - start).days / (end - start).days))
            )
    # Tiến độ được đo bên trong chuỗi cân nhất quán: một bước nhảy mà dữ liệu không giải thích được
    # không phải tiến bộ cũng không phải thụt lùi, và một số đo đơn lẻ sau đó không làm mốc được.
    weights = series["segment"]
    if target is None or not weights:
        return result
    if series["jump"] and len(weights) < 2:
        result.update(current_weight_kg=weights[-1]["weight_kg"], weights_inconsistent=True)
        return result
    cutoff = (
        datetime.combine(start + timedelta(days=3), datetime.max.time(), LOCAL) if start else None
    )
    baseline = next((m for m in reversed(weights) if cutoff and m["at"] <= cutoff), weights[0])
    current = weights[-1]
    losing = target < baseline["weight_kg"]
    total, done = baseline["weight_kg"] - target, baseline["weight_kg"] - current["weight_kg"]
    remaining = current["weight_kg"] - target if losing else target - current["weight_kg"]
    result.update(
        start_weight_kg=baseline["weight_kg"],
        start_weight_date=local_day(baseline["at"]).isoformat(),
        current_weight_kg=current["weight_kg"],
        direction="giảm" if losing else "tăng",
        remaining_kg=_round(max(0.0, remaining)),
        achieved=remaining <= 0,
        progress_pct=max(0, min(100, round(100 * done / total))) if total else None,
    )
    if result.get("days_left", 0) > 0 and remaining > 0:
        required = round((target - current["weight_kg"]) / (result["days_left"] / 7), 2)
        result["required_kg_per_week"] = required
        rate = (body or {}).get("rate_kg_per_week")
        if rate is not None:
            result["actual_kg_per_week"] = rate
            result["on_track"] = rate <= required if losing else rate >= required
    return result


def _nutrition(facts, today):
    meals = []
    for fact in facts:
        data = fact.get("data") or {}
        at = parse_time(data.get("consumed_at"))
        if at:
            # Chưa biết thì giữ là chưa biết: bữa ăn không có dữ liệu năng lượng được đếm, không cộng là 0 kcal.
            meals.append(
                {
                    "day": local_day(at),
                    "at": at,
                    "kcal": number(data.get("energy_kcal")),
                    "protein": number(data.get("protein_g")),
                    "items": data.get("items") or [],
                    "incomplete": bool(data.get("nutrition_incomplete"))
                    or number(data.get("energy_kcal")) is None,
                }
            )
    if not meals:
        return None
    days = defaultdict(lambda: {"kcal": 0.0, "protein_g": 0.0, "meals": 0, "unknown": 0})
    for meal in meals:
        totals = days[meal["day"]]
        totals["kcal"] += meal["kcal"] or 0.0
        totals["protein_g"] += meal["protein"] or 0.0
        totals["meals"] += 1
        totals["unknown"] += meal["kcal"] is None
    # Bảy ngày trọn trước hôm nay; hôm nay vẫn đang được ghi.
    window = [today - timedelta(days=offset) for offset in range(1, 8)]
    logged = [day for day in window if day in days]
    foods = {}
    for meal in sorted(meals, key=lambda meal: meal["at"]):
        for item in meal["items"]:
            snapshot = item.get("food_snapshot") or {}
            name = snapshot.get("name_vi") or snapshot.get("name_en")
            if not name:
                continue
            food_id = item.get("food_id") or snapshot.get("id")
            entry = foods.setdefault(
                food_id or name,
                {
                    "key": "backend:Food:" + str(food_id) if food_id else None,
                    "name": name,
                    "count": 0,
                },
            )
            entry["count"] += 1
            entry["last_date"] = meal["day"].isoformat()

    def day_totals(day):
        totals = days.get(day)
        return (
            {
                "date": day.isoformat(),
                "kcal": _round(totals["kcal"]),
                "protein_g": _round(totals["protein_g"]),
                "meals": totals["meals"],
            }
            if totals
            else None
        )

    known_days = [day for day in logged if not days[day]["unknown"]]
    meals_per_day = (
        round(sum(days[day]["meals"] for day in logged) / len(logged), 1) if logged else None
    )
    return {
        "window_days": len(window),
        "logged_days": len(logged),
        "known_days": len(known_days),
        "avg_meals_per_logged_day": meals_per_day,
        # Ít hơn hai bữa mỗi ngày có ghi thường nghĩa là các ngày chưa được ghi đầy đủ,
        # nên mức trung bình thấp hơn thực tế; thẻ nói rõ điều đó thay vì giấu đi.
        "likely_incomplete_logging": meals_per_day is not None and meals_per_day < 2,
        "window_start": window[-1].isoformat(),
        "window_end": window[0].isoformat(),
        "avg_kcal": round(sum(days[day]["kcal"] for day in known_days) / len(known_days))
        if known_days
        else None,
        "avg_protein_g": _round(sum(days[day]["protein_g"] for day in known_days) / len(known_days))
        if known_days
        else None,
        "today": day_totals(today),
        "yesterday": day_totals(today - timedelta(days=1)),
        # Cũ nhất trước, cho biểu đồ: bảy ngày trọn cộng hôm nay.
        "daily": [
            {"date": day.isoformat(), "kcal": _round(days[day]["kcal"]) if day in days else None}
            for day in [*reversed(window), today]
        ],
        "meals_14d": sum(1 for meal in meals if meal["day"] > today - timedelta(days=14)),
        "incomplete": any(meal["incomplete"] for meal in meals),
        "top_foods": sorted(
            foods.values(), key=lambda food: (food["count"], food["last_date"]), reverse=True
        )[:6],
    }


def _sessions(facts):
    sessions = []
    for fact in facts:
        data = fact.get("data") or {}
        at = parse_time(data.get("started_at"))
        if at:
            sessions.append(
                {
                    "day": local_day(at),
                    "at": at,
                    "name": data.get("name"),
                    "discipline": data.get("discipline"),
                    "minutes": (number(data.get("duration_seconds")) or 0) / 60,
                    "load": number(data.get("training_load")) or 0.0,
                    "items": data.get("items") or [],
                }
            )
    return sorted(sessions, key=lambda session: session["at"])


def _exercises(sessions):
    stats = {}
    for session in sessions:
        for item in session["items"]:
            exercise = item.get("exercise") or {}
            name = exercise.get("name_vi") or exercise.get("name_en")
            if not name:
                continue
            exercise_id = item.get("exercise_id") or exercise.get("id")
            entry = stats.setdefault(
                exercise_id or name,
                {
                    "key": "backend:Exercise:" + str(exercise_id) if exercise_id else None,
                    "name": name,
                    "kind": item.get("kind") or exercise.get("kind"),
                    "sessions": 0,
                    "distance_km": 0.0,
                    "seconds": 0.0,
                },
            )
            entry["sessions"] += 1
            entry["last_date"] = session["day"].isoformat()
            e1rm = number(item.get("best_e1rm_kg"))
            if e1rm:
                entry.setdefault("first_e1rm_kg", _round(e1rm))
                entry["best_e1rm_kg"] = max(entry.get("best_e1rm_kg") or 0, _round(e1rm))
                entry["last_e1rm_kg"] = _round(e1rm)
            distance = number(item.get("distance_meters"))
            if distance:
                entry["distance_km"] += distance / 1000
                entry["longest_km"] = max(entry.get("longest_km") or 0, _round(distance / 1000))
                entry["seconds"] += number(item.get("duration_seconds")) or 0
    result = []
    for entry in stats.values():
        if entry["distance_km"] and entry["seconds"]:
            entry["pace_s_per_km"] = round(entry["seconds"] / entry["distance_km"])
        entry["distance_km"] = _round(entry["distance_km"]) or None
        entry.pop("seconds")
        result.append({key: value for key, value in entry.items() if value is not None})
    return sorted(result, key=lambda entry: (entry["sessions"], entry["last_date"]), reverse=True)[
        :6
    ]


def _running(sessions, today):
    month_start = today.replace(day=1)
    runs = [
        (session, item)
        for session in sessions
        for item in session["items"]
        if number(item.get("distance_meters"))
    ]

    def summary(selected):
        meters = sum(number(item["distance_meters"]) for _, item in selected)
        seconds = sum(number(item.get("duration_seconds")) or 0 for _, item in selected)
        return (
            {
                "runs": len(selected),
                "distance_km": _round(meters / 1000),
                "longest_km": _round(
                    max(number(item["distance_meters"]) for _, item in selected) / 1000
                ),
                "pace_s_per_km": round(seconds / (meters / 1000)) if seconds else None,
            }
            if selected
            else None
        )

    month = summary([run for run in runs if run[0]["day"] >= month_start])
    recent = summary([run for run in runs if run[0]["day"] > today - timedelta(days=30)])
    if not month and not recent:
        return None
    return {"month": today.strftime("%Y-%m"), "this_month": month, "last_30d": recent}


def _training(facts, today, user):
    sessions = _sessions(facts)
    if not sessions:
        return None
    week_start = today - timedelta(days=today.weekday())
    last7 = [s for s in sessions if today - timedelta(days=6) <= s["day"] <= today]
    last28 = [s for s in sessions if s["day"] > today - timedelta(days=28)]
    latest = sessions[-1]
    return {
        "sessions_week": sum(1 for s in sessions if week_start <= s["day"] <= today),
        "week_start": week_start.isoformat(),
        "planned_days": (user.get("training_profile") or {}).get("available_days"),
        "sessions_7d": len(last7),
        "minutes_7d": round(sum(s["minutes"] for s in last7)),
        "load_7d": round(sum(s["load"] for s in last7)),
        "sessions_28d": len(last28),
        "disciplines_28d": dict(Counter(s["discipline"] for s in last28 if s["discipline"])),
        # Cũ nhất trước: số buổi và khối lượng tập trong mỗi tuần của bốn tuần lịch gần nhất.
        "weeks": [
            {
                "week_start": start.isoformat(),
                "sessions": sum(
                    1 for s in sessions if start <= s["day"] < start + timedelta(days=7)
                ),
                "load": round(
                    sum(
                        s["load"] for s in sessions if start <= s["day"] < start + timedelta(days=7)
                    )
                ),
            }
            for start in (week_start - timedelta(weeks=offset) for offset in range(3, -1, -1))
        ],
        "last": {
            "name": latest["name"],
            "discipline": latest["discipline"],
            "at": latest["at"].astimezone(LOCAL).strftime("%Y-%m-%d %H:%M"),
        },
        "exercises": _exercises(sessions),
        "running": _running(sessions, today),
    }


def build_user_model(facts, now=None):
    now = now or datetime.now(timezone.utc)
    today = local_day(now)
    groups = defaultdict(list)
    for fact in facts:
        groups[fact.get("kind")].append(fact)
    user = next((fact.get("data") or {} for fact in groups["User"]), {})
    metrics = _metrics(groups["BodyMetric"])
    series = _weight_series(metrics)
    body = _body(series, metrics)
    days = _days(groups["DailyHealth"])
    workouts = _workouts(groups["DeviceWorkout"])
    observed = _observed_level(
        days, _exercise_week(_sessions(groups["Training"]), workouts, today), today
    )
    profile = _profile(user, metrics, days, today, observed)
    return {
        "version": MODEL_VERSION,
        "computed_at": now.isoformat(),
        "today": today.isoformat(),
        "profile": profile,
        "body": body,
        "goal": _goal(groups["Goal"], series, body, today),
        "nutrition": _nutrition(groups["Meal"], today),
        "training": _training(groups["Training"], today, user),
        "activity": _activity(days, workouts, today, observed),
        "sleep": _sleep(_sleeps(groups["SleepSession"]), today, user.get("age")),
        "recovery": _recovery(days, today),
        "energy": _energy(groups["Meal"], days, series["segment"], today),
        "conflicts": _conflicts(profile, observed),
    }


def model_links(model):
    """Thói quen gốc của graph: những thực phẩm và bài tập trong catalog định hình người dùng này."""
    foods = [
        {"key": f["key"], "count": f["count"], "last_date": f["last_date"]}
        for f in ((model.get("nutrition") or {}).get("top_foods") or [])
        if f.get("key")
    ]
    exercises = [
        {
            "key": e["key"],
            "sessions": e["sessions"],
            "last_date": e["last_date"],
            "best_e1rm_kg": e.get("best_e1rm_kg"),
            "distance_km": e.get("distance_km"),
        }
        for e in ((model.get("training") or {}).get("exercises") or [])
        if e.get("key")
    ]
    return foods, exercises
