"""Seed 30 ngày dữ liệu giả lập một vận động viên marathon chuyên nghiệp cho MỘT tài khoản dev.

Mục đích: test các tính năng phân tích sức khoẻ chuyên sâu (độ sẵn sàng, giấc ngủ, ACWR, cảnh báo, insight tập
luyện, mục tiêu dinh dưỡng, knowledge graph) bằng dữ liệu đủ dày và có kịch bản. Không dùng cho production.

Kịch bản (D = hôm nay theo giờ Asia/Ho_Chi_Minh lúc chạy): nền (D-29..D-21) → tăng tải (D-20..D-14) → hồi phục
(D-13..D-7) → tuần quá tải trước giải (D-6..D): ngủ ít và thất thường, HRV giảm, nhịp tim nghỉ tăng, tải gym tăng
vọt, km chạy +~90%, ăn thiếu so với tiêu hao. Giải marathon mục tiêu ở D+24.

Dữ liệu thiết bị (giấc ngủ, nhịp tim, HRV, SpO2, bước chân, buổi chạy, nước uống) ghi thẳng vào health_points theo
đúng định dạng Google Health. Buổi gym, bữa ăn, số đo, mục tiêu và giáo án đi qua code domain để các trường suy ra
(e1RM, volume, tải sRPE, dinh dưỡng theo catalog) được tính như dữ liệu thật. Tài khoản có một kết nối Google giả
không token: mọi lần đồng bộ dừng ở bước làm mới token nên không xoá gì và không đẩy gì lên Google. Đừng bấm
"Kết nối lại Google" trên tài khoản này: OAuth sẽ đọc lại 90 ngày từ Google và thay toàn bộ dữ liệu giả.

Dữ liệu tính theo "hôm nay" lúc chạy (nên chạy sau ~06:30 để có giấc ngủ đêm qua). Sau 24 giờ đánh giá bị coi là
dữ liệu cũ; chạy lại với --reset để làm mới (xoá cả những gì đã ghi thêm khi test).

    docker exec hercfit-backend-api python -m scripts.seed_athlete_demo --email <email> --reset
"""
from __future__ import annotations

import argparse
import asyncio
import math
import random
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, text

import domains.registry  # noqa: F401  (đăng ký mọi model ORM)
from core.database import close_crud_db_pool, get_db_session
from domains.analytics import daily_health, health_rules
from domains.body.models import BodyMetric
from domains.catalog.models import Exercise, FoodItem
from domains.goals_plans.models import Goal, Plan, TrainingPlan
from domains.health_records import types as health_types
from domains.health_records.models import HealthPoint
from domains.identity import consent
from domains.identity.models import User
from domains.notifications.schemas import NotificationPreferences
from domains.nutrition.models import Meal
from domains.nutrition.services import NutritionTargetService, mifflin_st_jeor
from domains.shared.models import uuid7
from domains.training import services as training
from domains.training.models import Training
from domains.training.schemas import AnalyticsQuery, InsightQuery, TrainingProfile
from integrations.google_health.models import HealthConnection

ZONE = "Asia/Ho_Chi_Minh"
TZ = ZoneInfo(ZONE)
UTC_OFFSET = "25200s"
DAYS = 30
RACE_IN_DAYS = 24
SEED = 20261126

AGE, SEX, HEIGHT_CM, WEIGHT_KG = 26, "MALE", 172.0, 61.5
BMR = mifflin_st_jeor(WEIGHT_KG, HEIGHT_CM, AGE, SEX)
GYM_KCAL_PER_HOUR = 3.5 * WEIGHT_KG  # MET sức mạnh của hệ thống (training.metrics.STRENGTH_MET)

# Bảng xoá theo user_id, theo thứ tự an toàn với khoá ngoại (plans phải đi trước goals).
RESET_TABLES = ("health_points", "health_push_cleanup", "google_pushes", "health_connections", "user_notifications",
                "trainings", "meals", "plans", "goals", "body_metrics", "consent_events", "user_consents")
SEEDED_TYPES = ("sleep", "exercise", "hydration-log", "steps", "distance", "floors", "active-minutes",
                "active-zone-minutes", "active-energy-burned", "total-calories", "heart-rate", "heart-rate-hourly",
                "daily-resting-heart-rate", "daily-heart-rate-variability", "daily-oxygen-saturation",
                "daily-respiratory-rate", "daily-sleep-temperature-derivations", "daily-vo2-max")


# ------------------------------------------------------------------------------------------- lịch tập
@dataclass(frozen=True)
class RunType:
    name: str
    pace: float          # giây/km
    hr_avg: int
    hr_max: int
    zones: tuple[float, float, float, float]  # tỉ lệ thời gian vùng nhẹ / vừa / mạnh / đỉnh
    workout: str         # WorkoutType của giáo án
    zone: str            # vùng pace của giáo án


RUN_TYPES = {
    "EASY": RunType("Chạy easy", 265, 142, 158, (0.10, 0.75, 0.15, 0.0), "EASY", "E"),
    "RECOVERY": RunType("Chạy hồi phục", 292, 131, 145, (0.45, 0.55, 0.0, 0.0), "RECOVERY", "E"),
    "LONG": RunType("Chạy dài", 256, 149, 166, (0.05, 0.65, 0.30, 0.0), "LONG", "E"),
    "INTERVAL": RunType("Interval", 248, 158, 184, (0.10, 0.30, 0.35, 0.25), "INTERVAL", "I"),
    "TEMPO": RunType("Tempo", 191, 171, 182, (0.0, 0.10, 0.60, 0.30), "TEMPO", "T"),
    "RACE_PACE": RunType("Half marathon race pace", 200.5, 168, 179, (0.0, 0.10, 0.70, 0.20), "TEMPO", "M"),
    "FARTLEK": RunType("Fartlek", 252, 151, 176, (0.10, 0.45, 0.30, 0.15), "FARTLEK", "I"),
    "RACE": RunType("Marathon mục tiêu", 206, 170, 185, (0.0, 0.10, 0.75, 0.15), "RACE", "M"),
}


@dataclass(frozen=True)
class Run:
    start: float         # giờ địa phương trong ngày
    km: float
    kind: str
    reps: int = 0        # số lặp của interval/fartlek
    done: bool = True    # False = có trong giáo án nhưng bỏ buổi


@dataclass(frozen=True)
class Lift:
    name: str            # mã bài trong catalog
    sets: int
    reps: int
    kg: float | None = None
    hold: float | None = None
    bodyweight: bool = False
    warmup_kg: float | None = None


@dataclass(frozen=True)
class Gym:
    template: str        # A hoặc B
    rpe: float
    minutes: int
    lifts: tuple[Lift, ...]
    start: float = 15.0
    done: bool = True


def gym_a(squat: tuple[int, int, float], rdl_kg: float, rpe: float, minutes: int) -> Gym:
    sets, reps, kg = squat
    return Gym("A", rpe, minutes, (
        Lift("bb_back_squat", sets, reps, kg, warmup_kg=40), Lift("romanian_deadlift", 3, 6, rdl_kg),
        Lift("standing_calf_raise", 3, 12, 60), Lift("plank", 3, 1, hold=60, bodyweight=True)))


def gym_b(hip_kg: float, rpe: float, minutes: int, *, start: float = 15.0, done: bool = True) -> Gym:
    return Gym("B", rpe, minutes, (
        Lift("bulgarian_split_squat", 3, 8, 20), Lift("hip_thrust", 3, 8, hip_kg),
        Lift("pull_up", 3, 8, 0, bodyweight=True), Lift("plank", 3, 1, hold=60, bodyweight=True)), start=start, done=done)


GYM_NAMES = {"A": "Gym A — squat, RDL, bắp chân, core", "B": "Gym B — một chân, hông, kéo xà, core"}

# Chỉ số i = 0..29 ứng với D-29..D. RDL giữ 90 kg suốt khối (để thấy chững lại), squat tăng dần rồi lập kỷ lục ở D-4.
SCHEDULE: list[tuple[str, tuple[Run, ...], Gym | None]] = [
    ("base", (Run(5.5, 14, "EASY"),), None),
    ("base", (Run(5.5, 12, "EASY"),), gym_a((4, 5, 80), 90, 6, 60)),
    ("base", (Run(5.5, 14, "INTERVAL", reps=8),), None),
    ("base", (Run(5.5, 16, "EASY"),), None),
    ("base", (Run(5.5, 12, "EASY"),), gym_b(115, 6, 60)),
    ("base", (Run(5.75, 10, "RECOVERY"),), None),
    ("base", (Run(5.25, 28, "LONG"),), None),
    ("base", (Run(5.5, 14, "EASY"),), None),
    ("base", (Run(5.5, 12, "EASY"),), gym_a((4, 5, 82.5), 90, 6, 60)),
    ("build", (Run(5.5, 16, "EASY"), Run(16.75, 8, "EASY")), None),
    ("build", (Run(5.5, 16, "INTERVAL", reps=10),), None),
    ("build", (Run(5.5, 14, "EASY"),), gym_b(120, 7, 65)),
    ("build", (Run(6.0, 10, "TEMPO"), Run(16.75, 6, "RECOVERY")), None),
    ("build", (Run(5.5, 12, "EASY"), Run(16.75, 6, "EASY")), None),
    ("build", (Run(5.5, 14, "EASY"),), gym_a((4, 5, 87.5), 90, 7, 65)),
    ("build", (Run(5.25, 32, "LONG"),), None),
    ("recovery", (), None),
    ("recovery", (Run(5.75, 14, "EASY"),), None),
    ("recovery", (Run(5.75, 10, "EASY"),), gym_a((3, 5, 75), 80, 5, 45)),
    ("recovery", (Run(5.75, 12, "FARTLEK", reps=8),), None),
    ("recovery", (Run(5.75, 14, "EASY"),), None),
    ("recovery", (Run(6.0, 8, "RECOVERY"),), None),
    ("recovery", (Run(6.0, 24, "LONG"),), None),
    ("overload", (Run(5.5, 18, "EASY"), Run(17.0, 8, "EASY")), gym_b(130, 8.5, 75)),
    ("overload", (Run(5.5, 20, "INTERVAL", reps=12), Run(17.0, 8, "EASY")), None),
    ("overload", (Run(5.5, 16, "EASY"),), gym_a((3, 3, 97.5), 90, 9, 75)),
    ("overload", (Run(5.8, 4, "EASY"), Run(6.5, 21.1, "RACE_PACE")), None),
    ("overload", (Run(5.5, 14, "EASY"), Run(16.75, 8, "EASY", done=False)), gym_a((4, 5, 85), 90, 9, 75)),
    ("overload", (Run(5.25, 36, "LONG"),), None),
    # Hôm nay: chạy hồi phục buổi sáng; buổi gym chiều còn chờ để thử tick checklist và đề xuất chỉnh lịch.
    ("overload", (Run(6.0, 10, "RECOVERY"),), gym_b(120, 7, 60, start=16.0, done=False)),
]

# Giáo án sau hôm nay: 3 tuần giảm tải rồi tuần đua (ngày i = 30..53, giải ở i = 53).
FUTURE: list[tuple[tuple[Run, ...], Gym | None]] = [
    ((Run(5.75, 12, "EASY"),), None),
    ((Run(5.5, 16, "INTERVAL", reps=10),), None),
    ((Run(5.5, 12, "EASY"),), gym_b(120, 7, 60)),
    ((Run(5.5, 14, "TEMPO"),), None),
    ((Run(6.0, 8, "RECOVERY"),), None),
    ((Run(5.25, 30, "LONG"),), None),
    ((), None),
    ((Run(5.5, 12, "EASY"),), None),
    ((Run(5.5, 14, "INTERVAL", reps=8),), None),
    ((Run(5.5, 10, "EASY"),), gym_a((3, 5, 80), 85, 6, 50)),
    ((Run(5.5, 12, "TEMPO"),), None),
    ((Run(6.0, 8, "RECOVERY"),), None),
    ((Run(5.25, 24, "LONG"),), None),
    ((), None),
    ((Run(5.5, 10, "EASY"),), None),
    ((Run(5.5, 12, "INTERVAL", reps=6),), None),
    ((Run(5.5, 10, "EASY"),), None),
    ((Run(5.5, 14, "TEMPO"),), None),
    ((Run(6.0, 8, "RECOVERY"),), None),
    ((Run(5.5, 16, "LONG"),), None),
    ((), None),
    ((Run(6.0, 8, "EASY"),), None),
    ((Run(6.0, 5, "RECOVERY"),), None),
    ((Run(5.0, 42.195, "RACE"),), None),
]

# Giấc ngủ theo ngày thức dậy của tuần quá tải: (giờ đi ngủ so với 0h ngày thức dậy, giờ dậy, hiệu quả).
OVERLOAD_NIGHTS = [(-3.0, 5.0, 0.87), (-0.5, 5.083, 0.91), (-2.833, 5.083, 0.88), (-0.333, 5.5, 0.90),
                   (-2.5, 5.083, 0.87), (-1.0, 4.917, 0.88), (-2.833, 5.333, 0.80)]
# Trung bình theo ngày của tuần quá tải (HRV ms, nhịp tim nghỉ, nhịp thở, chênh nhiệt độ da, SpO2).
OVERLOAD_HRV = [94, 90, 87, 85, 82, 80, 77]
OVERLOAD_RHR = [46, 47, 48, 49, 49, 50, 51]
OVERLOAD_RESP = [13.6, 13.7, 13.8, 13.9, 14.0, 14.0, 14.1]
OVERLOAD_SKIN = [0.12, 0.18, 0.2, 0.25, 0.28, 0.3, 0.33]
PHASE_MEANS = {  # hrv, rhr, resp, skin, spo2
    "base": (100, 45, 13.4, 0.0, 97.3), "build": (96, 46, 13.5, 0.05, 97.2),
    "recovery": (109, 44, 13.3, -0.05, 97.5), "overload": (None, None, None, None, 96.4),
}

# ------------------------------------------------------------------------------------------- bữa ăn
FOODS = {
    "com": "USDA-168878", "uc_ga": "USDA-171478", "trung": "USDA-173424", "chuoi": "5007", "cam": "5002",
    "banh_mi": "1012", "xoi_ga": "VPF-000353", "my_bo": "VPF-000264", "bun": "1020", "tom": "VPF-000110",
    "bo_nam": "VPF-000189", "bo_hanh": "VPF-000185", "dau_phu": "VPF-000072", "rau_muong": "VPF-000086",
    "bap_cai": "VPF-000084", "salad": "VPF-000213", "khoai_tay": "2014002", "bi_ngo": "4003002",
    "hanh_nhan": "3042011", "dua_hau": "5011", "com_nam": "VPF-000007", "ca_ngu": "VPF-000430",
}
PRE_RUN = ("Ăn nhẹ trước chạy", 5.0, ((("chuoi", 120), ("banh_mi", 60)),))
MEALS = (
    ("Bữa sáng", 7.75, (
        (("banh_mi", 160), ("trung", 120), ("chuoi", 120), ("cam", 250)),
        (("xoi_ga", 350), ("trung", 60), ("cam", 250)),
        (("my_bo", 650), ("trung", 60), ("chuoi", 120), ("cam", 200)),
        (("com_nam", 250), ("trung", 120), ("dua_hau", 300), ("cam", 150)))),
    ("Bữa trưa", 11.75, (
        (("com", 450), ("uc_ga", 120), ("rau_muong", 350), ("dau_phu", 100), ("bi_ngo", 150)),
        (("com", 450), ("bo_nam", 250), ("bap_cai", 350)),
        (("bun", 400), ("tom", 200), ("salad", 200), ("cam", 200)))),
    ("Ăn nhẹ buổi chiều", 14.5, (
        (("chuoi", 240), ("hanh_nhan", 40), ("cam", 200)),
        (("khoai_tay", 300), ("hanh_nhan", 35), ("cam", 200)),
        (("com_nam", 200), ("cam", 200), ("hanh_nhan", 30)))),
    ("Bữa tối", 19.0, (
        (("com", 400), ("bo_hanh", 250), ("bap_cai", 350)),
        (("com", 400), ("uc_ga", 130), ("bi_ngo", 250), ("rau_muong", 300)),
        (("khoai_tay", 400), ("ca_ngu", 150), ("salad", 250), ("com", 200)))),
)
# Rau và trái cây giữ nguyên khẩu phần; ngày ăn thiếu chỉ bớt cơm, tinh bột, đạm (như thực tế).
FIXED_PORTION = frozenset({"rau_muong", "bap_cai", "salad", "bi_ngo", "cam", "dua_hau"})


# ------------------------------------------------------------------------------------------- tiện ích
def at(day: date, hours: float) -> datetime:
    """Thời điểm địa phương `hours` giờ sau 0h của `day` (âm = tối hôm trước)."""
    return datetime.combine(day, datetime.min.time(), TZ) + timedelta(hours=hours)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def civil(moment: datetime) -> dict:
    local = moment.astimezone(TZ)
    return {"date": {"year": local.year, "month": local.month, "day": local.day},
            "time": {"hours": local.hour, "minutes": local.minute, "seconds": local.second}}


def interval(start: datetime, end: datetime, *, with_civil: bool = False) -> dict:
    value = {"startTime": iso(start), "endTime": iso(end), "startUtcOffset": UTC_OFFSET, "endUtcOffset": UTC_OFFSET}
    if with_civil:
        value |= {"civilStartTime": civil(start), "civilEndTime": civil(end)}
    return value


def ymd(day: date) -> dict:
    return {"year": day.year, "month": day.month, "day": day.day}


def overlap(a0: datetime, a1: datetime, b0: datetime, b1: datetime) -> float:
    return max(0.0, (min(a1, b1) - max(a0, b0)).total_seconds() / 60)


@dataclass
class Session:
    start: datetime
    end: datetime
    hr_avg: float
    hr_max: float
    kind: str            # sleep / run / gym


@dataclass
class Night:
    bed: datetime
    wake: datetime
    efficiency: float
    latency: int


class Generator:
    def __init__(self, today: date, now: datetime) -> None:
        self.today, self.now = today, now
        self.start = today - timedelta(days=DAYS - 1)
        self.rng = random.Random(SEED)
        self.points: list[dict] = []
        self.serial = Counter()
        self.nights: dict[int, Night] = {}
        self.physio: dict[int, dict] = {}
        self.out_kcal: dict[int, float] = {}       # tiêu hao cả ngày (thiết bị + gym) để định lượng bữa ăn
        self.run_ends: dict[tuple[int, int], datetime] = {}
        self._plan_nights()

    def day(self, i: int) -> date:
        return self.start + timedelta(days=i)

    def past(self, moment: datetime) -> bool:
        return moment <= self.now

    def name(self, data_type: str, day: date) -> str:
        self.serial[(data_type, day)] += 1
        return f"users/me/dataTypes/{data_type}/dataPoints/seed{day:%Y%m%d}{self.serial[(data_type, day)]:02d}"

    def add(self, data_type: str, kind: str, day: date, value: dict, *, start: datetime | None = None,
            end: datetime | None = None, remote_name: str | None = None) -> None:
        self.points.append({"id": uuid7(), "data_type": data_type, "kind": kind, "start_at": start, "end_at": end,
                            "local_date": day, "value": value, "written_by_hercfit": False,
                            "remote_name": remote_name or self.name(data_type, day)})

    def daily(self, data_type: str, day: date, value: dict) -> None:
        self.add(data_type, "daily", day, value, remote_name=f"{data_type}:{day.isoformat()}")

    # --------------------------------------------------------------------- giấc ngủ và chỉ số đêm
    def _plan_nights(self) -> None:
        g = self.rng
        for i, (phase, runs, _gym) in enumerate(SCHEDULE):
            first_run = min((run.start for run in runs), default=6.5)
            if phase == "overload":
                bed, wake, efficiency = OVERLOAD_NIGHTS[i - 23]
            elif phase == "recovery":
                bed, wake, efficiency = -3.33 + g.gauss(0, 0.12), 5.45 + g.gauss(0, 0.05), g.uniform(0.93, 0.95)
            else:
                bed, wake, efficiency = -3.17 + g.gauss(0, 0.13), 5.03 + g.gauss(0, 0.06), g.uniform(0.905, 0.935)
            wake = min(wake, first_run - 0.15)
            self.nights[i] = Night(at(self.day(i), bed), at(self.day(i), wake), efficiency, g.randint(6, 14))
            if phase == "overload":
                j = i - 23
                hrv = OVERLOAD_HRV[j] * math.exp(g.gauss(0, 0.03))
                rhr, resp, skin = OVERLOAD_RHR[j] + g.gauss(0, 0.6), OVERLOAD_RESP[j] + g.gauss(0, 0.08), OVERLOAD_SKIN[j]
            else:
                hrv_mean, rhr_mean, resp_mean, skin, _ = PHASE_MEANS[phase]
                hrv, rhr = hrv_mean * math.exp(g.gauss(0, 0.08)), rhr_mean + g.gauss(0, 1.5)
                resp, skin = resp_mean + g.gauss(0, 0.2), skin + g.gauss(0, 0.08)
            self.physio[i] = {"hrv": round(hrv, 1), "rhr": max(42, round(rhr)), "resp": round(resp, 1),
                              "skin": round(skin, 2), "spo2": round(PHASE_MEANS[phase][4] + g.gauss(0, 0.35), 1),
                              "vo2": round(69.8 + 0.02 * i + g.gauss(0, 0.12), 1)}

    def sleep(self, i: int) -> None:
        night, day = self.nights[i], self.day(i)
        if not self.past(night.wake):
            return
        total = round((night.wake - night.bed).total_seconds() / 60)
        asleep = round(total * night.efficiency)
        awake_left = max(0, total - asleep - night.latency)
        cycles = max(3, round((total - night.latency) / 90))
        segments = [("AWAKE", night.latency)]
        span, deep_share, rem_share = total - night.latency, (0.30, 0.22, 0.12, 0.06, 0.04, 0.03), (0.12, 0.2, 0.25, 0.3, 0.32, 0.33)
        for k in range(cycles):
            last = k == cycles - 1
            length = span // cycles + (span % cycles if last else 0)
            woke = awake_left // cycles + (awake_left % cycles if last else 0)
            rest = length - woke
            deep, rem = round(rest * deep_share[min(k, 5)]), round(rest * rem_share[min(k, 5)])
            light = rest - deep - rem
            segments += [("LIGHT", light // 2), ("DEEP", deep), ("LIGHT", light - light // 2), ("REM", rem), ("AWAKE", woke)]
        stages, cursor, summary = [], night.bed, Counter()
        counts = Counter()
        for stage, minutes in segments:
            if minutes <= 0:
                continue
            end = cursor + timedelta(minutes=minutes)
            stages.append({"type": stage, **interval(cursor, end), "createTime": iso(night.wake + timedelta(minutes=40)),
                           "updateTime": iso(night.wake + timedelta(minutes=40))})
            summary[stage] += minutes
            counts[stage] += 1
            cursor = end
        minutes_asleep = sum(v for k, v in summary.items() if k != "AWAKE")
        value = {
            "type": "STAGES", "interval": interval(night.bed, night.wake),
            "metadata": {"mainSleep": True, "processed": True},
            "summary": {"minutesAsleep": str(minutes_asleep), "minutesAwake": str(summary["AWAKE"]),
                        "minutesInSleepPeriod": str(total), "minutesToFallAsleep": str(night.latency),
                        "minutesAfterWakeUp": "0",
                        "stagesSummary": [{"type": k, "count": str(counts[k]), "minutes": str(summary[k])}
                                          for k in ("AWAKE", "LIGHT", "DEEP", "REM")]},
            "stages": stages, "createTime": iso(night.wake + timedelta(minutes=40)),
            "updateTime": iso(night.wake + timedelta(minutes=40)),
        }
        self.add("sleep", "session", day, value, start=night.bed, end=night.wake)

        p = self.physio[i]
        self.daily("daily-resting-heart-rate", day, {"date": ymd(day), "beatsPerMinute": p["rhr"]})
        self.daily("daily-heart-rate-variability", day, {"date": ymd(day), "averageHeartRateVariabilityMilliseconds": p["hrv"]})
        self.daily("daily-oxygen-saturation", day, {"date": ymd(day), "averagePercentage": p["spo2"]})
        self.daily("daily-respiratory-rate", day, {"date": ymd(day), "breathsPerMinute": p["resp"]})
        self.daily("daily-sleep-temperature-derivations", day, {
            "date": ymd(day), "baselineTemperatureCelsius": 34.6, "nightlyTemperatureCelsius": round(34.6 + p["skin"], 2)})
        self.daily("daily-vo2-max", day, {"date": ymd(day), "vo2Max": p["vo2"]})

    # --------------------------------------------------------------------- buổi chạy
    def run(self, i: int, n: int, run: Run) -> Session | None:
        if not run.done:
            return None
        g, day, kind = self.rng, self.day(i), RUN_TYPES[run.kind]
        fatigue = 3 if SCHEDULE[i][0] == "overload" else 0
        seconds = round(run.km * kind.pace * (1 + g.gauss(0, 0.008)))
        start = at(day, run.start)
        end = start + timedelta(seconds=seconds + g.randint(20, 90))
        if not self.past(end):
            return None
        self.run_ends[(i, n)] = end
        hr_avg, hr_max = kind.hr_avg + fatigue + g.randint(-2, 2), kind.hr_max + g.randint(-2, 2)
        zones = [round(seconds * share) for share in kind.zones]
        kcal = round(1.02 * WEIGHT_KG * run.km, 1)
        steps = round(seconds / 60 * g.uniform(180, 186))
        label = f"{kind.name} {run.km:g} km" if not run.reps else f"{kind.name} {run.reps}×1 km ({run.km:g} km)"
        value = {
            "interval": interval(start, end), "createTime": iso(end + timedelta(minutes=5)),
            "updateTime": iso(end + timedelta(minutes=5)), "displayName": label,
            "exerciseType": "RUNNING", "activeDuration": f"{seconds}s",
            "metricsSummary": {
                "caloriesKcal": kcal, "distanceMillimeters": run.km * 1_000_000, "steps": str(steps),
                "averageHeartRateBeatsPerMinute": str(hr_avg),
                "activeZoneMinutes": str(round((zones[1] + 2 * (zones[2] + zones[3])) / 60)),
                "elevationGainMillimeters": round(run.km * g.uniform(4000, 9000)),
                "averageSpeedMillimetersPerSecond": round(run.km * 1_000_000 / seconds, 1),
                "averagePaceSecondsPerMeter": round(seconds / (run.km * 1000), 4),
                "runVo2Max": self.physio[i]["vo2"],
                "heartRateZoneDurations": {key: f"{value}s" for key, value in
                                           zip(("lightTime", "moderateTime", "vigorousTime", "peakTime"), zones)},
            },
            "exerciseMetadata": {"hasGps": True},
        }
        self.add("exercise", "session", day, value, start=start, end=end)
        return Session(start, end, hr_avg, hr_max, "run")

    # --------------------------------------------------------------------- nhịp tim, hoạt động, năng lượng
    def heart_and_activity(self, i: int, sessions: list[Session], gym: Gym | None) -> None:
        g, day, p = self.rng, self.day(i), self.physio[i]
        sleeps = []
        for j in (i, i + 1):
            night = self.nights.get(j)
            if night is not None:
                sleeps.append(Session(night.bed, night.wake, p["rhr"] + 5, p["rhr"] + 15, "sleep"))
        hours = []
        for h in range(24):
            h0, h1 = at(day, h), at(day, h + 1)
            if not self.past(h1):
                break
            parts, minimum = [], None
            for block in sleeps + sessions:
                minutes = overlap(h0, h1, block.start, block.end)
                if minutes:
                    parts.append((minutes, block.hr_avg + g.gauss(0, 1), block.hr_max + g.randint(-3, 3)))
                    # Giờ trọn trong buổi chạy/gym vẫn có nhịp thấp nhất (lúc khởi động, nghỉ giữa set).
                    low = p["rhr"] - 2 + g.randint(0, 2) if block.kind == "sleep" else round(block.hr_avg) - 35
                    minimum = low if minimum is None else min(minimum, low)
            rest = 60 - sum(minutes for minutes, _, _ in parts)
            if rest > 0:
                rest_avg = 61 + (4 if 13 <= h <= 20 else 0) + g.gauss(0, 2.5)
                parts.append((rest, rest_avg, g.randint(88, 104)))
                low = g.randint(50, 55)
                minimum = low if minimum is None else min(minimum, low)
            avg = sum(minutes * value for minutes, value, _ in parts) / 60
            peak = max(value for _, _, value in parts)
            hours.append((h0, h1, round(avg, 1), round(minimum), round(peak)))
            self.add("heart-rate-hourly", "interval", day,
                     {"beatsPerMinuteAvg": round(avg, 1), "beatsPerMinuteMin": round(minimum), "beatsPerMinuteMax": round(peak)},
                     start=h0, end=h1, remote_name=f"heart-rate-hourly:{iso(h0)}")
        if hours:
            self.daily("heart-rate", day, {"beatsPerMinuteAvg": round(sum(h[2] for h in hours) / len(hours), 2),
                                           "beatsPerMinuteMin": min(h[3] for h in hours),
                                           "beatsPerMinuteMax": max(h[4] for h in hours)})

        # Phần ngày đã trôi qua: 1 cho ngày cũ, theo giờ hiện tại cho hôm nay.
        fraction = min(1.0, max(0.0, (self.now - at(day, 0)).total_seconds() / 86400))
        awake = min(1.0, max(0.0, (self.now - at(day, 5.5)).total_seconds() / (15.5 * 3600)))
        runs = [s for s in sessions if s.kind == "run"]
        run_values = [pt["value"]["metricsSummary"] for pt in self.points
                      if pt["data_type"] == "exercise" and pt["local_date"] == day]
        run_steps = sum(int(v["steps"]) for v in run_values)
        run_km = sum(v["distanceMillimeters"] for v in run_values) / 1_000_000
        run_kcal = sum(v["caloriesKcal"] for v in run_values)
        run_minutes = sum((s.end - s.start).total_seconds() / 60 for s in runs)
        life_steps = round(g.gauss(6800 if SCHEDULE[i][0] == "overload" else 7600, 1100) * awake)
        total_kcal = round(BMR * 1.2 * fraction + run_kcal, 1)
        gym_minutes = gym.minutes if gym is not None and gym.done else 0
        self.out_kcal[i] = BMR * 1.2 + sum(1.02 * WEIGHT_KG * r.km for r in SCHEDULE[i][1] if r.done) \
            + GYM_KCAL_PER_HOUR * gym_minutes / 60
        zone_minutes = [0, 0, 0]
        for v in run_values:
            durations = v["heartRateZoneDurations"]
            zone_minutes[0] += int(durations["moderateTime"][:-1]) / 60
            zone_minutes[1] += int(durations["vigorousTime"][:-1]) / 60
            zone_minutes[2] += int(durations["peakTime"][:-1]) / 60
        if gym_minutes and fraction == 1.0:
            zone_minutes[0] += gym_minutes * 0.4
        self.daily("steps", day, {"countSum": str(run_steps + life_steps)})
        self.daily("distance", day, {"millimetersSum": str(round((run_km * 1000 + life_steps * 0.72) * 1000))})
        self.daily("floors", day, {"countSum": str(round(g.randint(6, 16) * awake))})
        self.daily("active-minutes", day, {"activeMinutesRollupByActivityLevel": [
            {"activityLevel": "LIGHT", "activeMinutesSum": str(round(g.randint(95, 135) * awake))},
            {"activityLevel": "MODERATE", "activeMinutesSum": str(round(g.randint(18, 32) * awake + gym_minutes * 0.5))},
            {"activityLevel": "VIGOROUS", "activeMinutesSum": str(round(run_minutes))}]})
        self.daily("active-zone-minutes", day, {"sumInFatBurnHeartZone": str(round(zone_minutes[0])),
                                                "sumInCardioHeartZone": str(round(zone_minutes[1])),
                                                "sumInPeakHeartZone": str(round(zone_minutes[2]))})
        self.daily("total-calories", day, {"kcalSum": total_kcal})
        self.daily("active-energy-burned", day, {"kcalSum": round(total_kcal - BMR * fraction, 1)})

    def hydration(self, i: int) -> None:
        g, day = self.rng, self.day(i)
        long_day = any(run.km >= 20 for run in SCHEDULE[i][1])
        times = sorted(g.uniform(6.0, 20.5) for _ in range(g.randint(7, 9) + (2 if long_day else 0)))
        for hour in times:
            start = at(day, hour)
            if not self.past(start + timedelta(minutes=1)):
                break
            ml = g.choice((250, 300, 350, 400, 500))
            self.add("hydration-log", "session", day, {
                "interval": interval(start, start + timedelta(minutes=1), with_civil=True),
                "amountConsumed": {"milliliters": ml, "userProvidedUnit": "MILLILITER"}},
                start=start, end=start + timedelta(minutes=1))

    def build(self) -> None:
        for i, (_phase, runs, gym) in enumerate(SCHEDULE):
            day = self.day(i)
            self.sleep(i)
            sessions = [s for n, run in enumerate(runs) if (s := self.run(i, n, run)) is not None]
            if gym is not None and gym.done and self.past(at(day, gym.start + gym.minutes / 60)):
                bump = 6 if gym.rpe >= 8 else 0
                sessions.append(Session(at(day, gym.start), at(day, gym.start + gym.minutes / 60), 112 + bump, 150 + bump, "gym"))
            self.heart_and_activity(i, sessions, gym)
            self.hydration(i)


# ------------------------------------------------------------------------------------------- giáo án
def endurance(run: Run) -> dict:
    kind = RUN_TYPES[run.kind]
    easy = lambda meters, step="WORK": {"step_type": step, "distance_meters": meters,  # noqa: E731
                                        "target": {"type": "PACE_ZONE", "zone": "E"}}
    if run.kind == "INTERVAL":
        cool = max(1000, run.km * 1000 - 3000 - run.reps * 1300)
        steps = [easy(3000, "WARMUP"),
                 {"repeat": run.reps, "steps": [{"distance_meters": 1000, "target": {"type": "PACE_ZONE", "zone": "I"}},
                                                {"step_type": "RECOVERY", "duration_seconds": 90}]},
                 easy(cool, "COOLDOWN")]
    elif run.kind == "FARTLEK":
        steps = [easy(3000, "WARMUP"),
                 {"repeat": run.reps, "steps": [{"duration_seconds": 60, "target": {"type": "PACE_ZONE", "zone": "I"}},
                                                {"step_type": "RECOVERY", "duration_seconds": 120}]},
                 easy(2000, "COOLDOWN")]
    elif run.kind in {"TEMPO", "RACE_PACE", "RACE"}:
        steps = [{"distance_meters": run.km * 1000, "target": {"type": "PACE_ZONE", "zone": kind.zone}}]
    else:
        steps = [easy(run.km * 1000)]
    return {"kind": "ENDURANCE", "workout_type": kind.workout, "steps": steps}


def strength(gym: Gym) -> list[tuple[str, dict]]:
    items = []
    for lift in gym.lifts:
        target = {"count": lift.sets, "rpe_target": gym.rpe, "rest_seconds": 120}
        if lift.hold:
            target |= {"hold_seconds": lift.hold, "load": {"mode": "BODYWEIGHT"}}
        else:
            target |= {"reps_min": lift.reps, "reps_max": lift.reps,
                       "load": {"mode": "BODYWEIGHT"} if lift.bodyweight else {"mode": "KG", "value": lift.kg}}
        items.append((lift.name, {"kind": "STRENGTH", "sets": [target]}))
    return items


def plan_entries(gen: Generator, ids: dict[str, object]) -> tuple[list[dict], list[tuple]]:
    """Các entry của lịch tập và khoá (i, loại, số thứ tự) tương ứng để đánh dấu hoàn thành sau khi tạo."""
    entries, keys = [], []
    days = [(i, runs, gym) for i, (_p, runs, gym) in enumerate(SCHEDULE)]
    days += [(DAYS + k, runs, gym) for k, (runs, gym) in enumerate(FUTURE)]
    for i, runs, gym in days:
        day = gen.day(i)
        if not runs and gym is None:
            entries.append({"scheduled_date": day, "label": "Nghỉ hoàn toàn", "is_rest": True})
            keys.append((i, "rest", 0))
            continue
        for n, run in enumerate(runs):
            kind = RUN_TYPES[run.kind]
            label = f"{kind.name} {run.km:g} km" if not run.reps else f"{kind.name} {run.reps}×1 km ({run.km:g} km)"
            entries.append({"scheduled_date": day, "scheduled_time": at(day, run.start).time().replace(second=0, microsecond=0),
                            "label": label, "items": [{"exercise_id": ids["run_road"], "prescription": endurance(run)}]})
            keys.append((i, "run", n))
        if gym is not None:
            entries.append({"scheduled_date": day, "scheduled_time": at(day, gym.start).time(), "label": GYM_NAMES[gym.template],
                            "items": [{"exercise_id": ids[code], "prescription": rx} for code, rx in strength(gym)]})
            keys.append((i, "gym", 0))
    return entries, keys


def training_payload(gen: Generator, i: int, gym: Gym, ids: dict[str, object], entry_id) -> dict:
    start = at(gen.day(i), gym.start)
    items = []
    for lift in gym.lifts:
        sets = []
        if lift.warmup_kg:
            sets.append({"set_type": "WARMUP", "reps": 5, "weight_kg": lift.warmup_kg, "rpe": 4, "rest_seconds": 90})
        for _ in range(lift.sets):
            work = {"rpe": gym.rpe, "rest_seconds": 120}
            if lift.hold:
                work |= {"load_mode": "BODYWEIGHT", "hold_seconds": lift.hold}
            elif lift.bodyweight:
                work |= {"load_mode": "BODYWEIGHT", "reps": lift.reps, "weight_kg": lift.kg or 0}
            else:
                work |= {"reps": lift.reps, "weight_kg": lift.kg}
            sets.append(work)
        items.append({"exercise_id": ids[lift.name], "performance": {"kind": "STRENGTH", "sets": sets}})
    return {"name": GYM_NAMES[gym.template], "started_at": start, "ended_at": start + timedelta(minutes=gym.minutes),
            "timezone": ZONE, "session_rpe": Decimal(str(gym.rpe)), "source_entry_id": entry_id, "items": items}


# ------------------------------------------------------------------------------------------- bữa ăn
def meal_payloads(gen: Generator, foods: dict[str, FoodItem]) -> list[dict]:
    g = random.Random(SEED + 1)
    kcal = {key: float(food.energy_kcal) / float(food.serving_size) for key, food in foods.items()}
    payloads = []
    for i, (phase, runs, _gym) in enumerate(SCHEDULE):
        day = gen.day(i)
        out = gen.out_kcal[i]
        if phase != "overload":
            target = out * g.uniform(0.96, 1.03)
        elif i <= 25:
            target = out - g.uniform(550, 750)
        else:
            target = out - g.uniform(1150, 1350)  # ăn thiếu trong những ngày tải nặng nhất (nguy cơ RED-S)
        slots = ([PRE_RUN] if runs and runs[0].start < 7 else []) + list(MEALS)
        chosen = [(name, hour, options[(i + k) % len(options)]) for k, (name, hour, options) in enumerate(slots)]
        portions = [(key, grams) for _n, _h, items in chosen for key, grams in items]
        fixed = sum(kcal[key] * grams for key, grams in portions if key in FIXED_PORTION)
        scalable = sum(kcal[key] * grams for key, grams in portions if key not in FIXED_PORTION)
        scale = max(0.5, min(1.8, (target - fixed) / scalable))
        for name, hour, items in chosen:
            consumed = at(day, hour + g.uniform(-0.15, 0.15))
            if consumed > gen.now:
                continue
            payloads.append({"name": name, "consumed_at": consumed, "timezone": ZONE, "items": [
                {"food_id": foods[key].id,
                 "quantity": Decimal(grams if key in FIXED_PORTION else max(5, round(grams * scale / 5) * 5)),
                 "unit": foods[key].serving_unit.value if hasattr(foods[key].serving_unit, "value") else foods[key].serving_unit}
                for key, grams in items]})
    return payloads


# ------------------------------------------------------------------------------------------- ghi DB
async def reset(session, user: User) -> None:
    if (await consent.load(session, user.id)).device:
        await consent.revoke(session, user.id, "device", actor="SYSTEM")  # trigger đổi dữ kiện thiết bị trên graph thành tombstone
    params = {"uid": user.id}
    for table in ("trainings", "meals"):
        await session.execute(text(f"UPDATE {table} SET replaces_id = NULL WHERE user_id = :uid AND replaces_id IS NOT NULL"), params)
    for table in RESET_TABLES:
        await session.execute(text(f"DELETE FROM {table} WHERE user_id = :uid"), params)
    await session.flush()
    session.expire_all()
    await session.refresh(user)


async def existing_rows(session, user_id) -> int:
    total = 0
    for table in ("health_points", "trainings", "meals", "goals", "body_metrics"):
        total += await session.scalar(text(f"SELECT count(*) FROM {table} WHERE user_id = :uid"), {"uid": user_id})
    return total


async def lookup(session, model, codes, *, field="code") -> dict:
    rows = (await session.execute(select(model).where(getattr(model, field).in_(list(codes)), model.owner_user_id.is_(None),
                                                      model.is_active.is_(True)))).scalars().all()
    found = {getattr(row, field): row for row in rows}
    missing = set(codes) - set(found)
    if missing:
        raise SystemExit(f"Catalog thiếu: {sorted(missing)}")
    return found


async def seed(session, user: User, today: date, now: datetime) -> dict:
    gen = Generator(today, now)
    gen.build()
    start, race_day = gen.start, today + timedelta(days=RACE_IN_DAYS)

    exercise_codes = {"run_road", *(lift.name for _p, _r, gym in SCHEDULE if gym for lift in gym.lifts)}
    exercises = await lookup(session, Exercise, exercise_codes)
    ids = {code: row.id for code, row in exercises.items()}
    food_rows = await lookup(session, FoodItem, set(FOODS.values()))
    foods = {key: food_rows[code] for key, code in FOODS.items()}
    incomplete = [f.name_vi for f in foods.values()
                  if None in (f.energy_kcal, f.protein_g, f.carbohydrate_g, f.fat_g, f.fiber_g, f.serving_size)]
    if incomplete:
        raise SystemExit(f"Món thiếu dinh dưỡng: {incomplete}")

    # Hồ sơ vận động viên.
    profile = TrainingProfile(
        experience_level="ADVANCED", primary_focus="RUNNING", available_days=7, session_minutes=120, max_hr=193,
        threshold_pace_s_per_km=198, recent_race={"distance_meters": 21097.5, "time_seconds": 4170,
                                                  "race_date": today - timedelta(days=60)},
        one_rep_max={"bb_back_squat": 100, "romanian_deadlift": 110, "hip_thrust": 150},
        injuries=["Viêm gân Achilles trái năm 2025, đã hồi phục"],
        equipment=["Đồng hồ GPS", "Đai đo nhịp tim ngực", "Phòng gym đầy đủ", "Máy chạy bộ"])
    user.age, user.sex = AGE, SEX
    user.personal_info = {**(user.personal_info or {}), "activity": {"level": "very_active"},
                          "training": profile.model_dump(mode="json"),
                          "notifications": NotificationPreferences().model_dump(mode="json", exclude={"enabled"})}
    await session.flush()

    # Kết nối Google giả (không token): readiness/coverage coi như đã đồng bộ tới hôm nay.
    await HealthConnection.create(session, {
        "user_id": user.id, "provider_subject": "seed-demo", "granted_scopes": list(health_types.CONNECT_SCOPES),
        "status": "ACTIVE", "share_with_assistant": True, "consented_at": now, "timezone": ZONE,
        "provider_profile": {"age": AGE}, "sync_frequency": "manual", "sync_groups": {},
        "sync_cursor": {t: {"from": start.isoformat(), "through": today.isoformat(), "error": None} for t in SEEDED_TYPES},
        "last_sync_at": now, "last_success_at": now})

    # Số đo cơ thể (ghi tay, cân lúc sáng trước khi chạy).
    for i in range(0, DAYS, 2):
        weight = 61.6 + gen.rng.gauss(0, 0.2) if i < 23 else 61.4 - (i - 23) * 0.13 + gen.rng.gauss(0, 0.1)
        row = {"user_id": user.id, "recorded_at": at(gen.day(i), 5.0 if i < 23 else 4.85), "source": "MANUAL",
               "weight_kg": Decimal(str(round(weight, 1)))}
        if i == 0:
            row |= {"height_cm": Decimal("172"), "body_fat_pct": Decimal("8.2"), "muscle_mass_kg": Decimal("52.0"),
                    "waist_cm": Decimal("70.5"), "hip_cm": Decimal("86.0"), "chest_cm": Decimal("90.0")}
        elif i in (14, 28):
            row |= {"body_fat_pct": Decimal("7.9" if i == 14 else "7.7"), "muscle_mass_kg": Decimal("52.2"),
                    "waist_cm": Decimal("70.0" if i == 14 else "69.5")}
        await BodyMetric.create(session, row)

    # Mục tiêu → kế hoạch → lịch tập từng ngày.
    goal = await Goal.create_for_user(session, user_id=user.id, payload={
        "title": "Marathon sub-2:25 tại giải mục tiêu", "start_date": start, "target_date": race_day,
        "description": "Chạy marathon dưới 2:25:00 (PB hiện tại 2:28:40), giữ cân nặng thi đấu 60.5–62 kg, "
                       "không chấn thương trong khối tập cuối.",
        "goal_types": ["fitness"],
        "targets": {"marathon_time_s": {"unit": "s", "operator": "lte", "value": 8700, "baseline": 8920},
                    "weekly_run_km": {"unit": "km", "operator": "range", "min": 130, "max": 160, "baseline": 115},
                    "weight_kg": {"unit": "kg", "operator": "range", "min": 60.5, "max": 62, "baseline": 61.6}},
        "context": {"sport": "marathon", "race_date": race_day.isoformat(), "personal_bests_s": {
            "marathon": 8920, "half_marathon": 4170, "10k": 1925}, "coach": "Khối tập đỉnh 4 tuần rồi giảm tải 3 tuần"}})
    plan = await Plan.create_for_user(session, user_id=user.id, payload={
        "goal_id": goal.id, "name": "Khối tập marathon sub-2:25", "start_date": start, "end_date": race_day,
        "timezone": ZONE, "calories_in_kcal": 3600, "exercise_calories_kcal": 1300, "protein_g": 125,
        "carbohydrate_g": 520, "fat_g": 90, "fiber_g": 35, "source": {"type": "SEED_DEMO"},
        "extra_metrics": {"weekly_run_km": {"value": 150, "unit": "km", "period": "WEEK"},
                          "sleep_hours": {"value": 8, "unit": "h", "period": "DAY"},
                          "hydration_ml": {"value": 3500, "unit": "ml", "period": "DAY"}}})
    entries, keys = plan_entries(gen, ids)
    schedule = await TrainingPlan.create_for_user(session, user_id=user.id, plan_id=plan.id, payload={
        "name": "Lịch chạy 8 tuần tới giải", "start_date": start, "end_date": race_day,
        "note": "Nền → tăng tải → hồi phục → quá tải → 3 tuần giảm tải → ngày đua", "entries": entries})
    by_key = dict(zip(keys, sorted(schedule.entries, key=lambda e: e.position)))

    # Dữ liệu thiết bị.
    await HealthPoint.upsert(session, [{**point, "user_id": user.id} for point in gen.points])

    # Buổi gym (code domain tính volume, e1RM, hard sets, kcal, tải sRPE) gắn với buổi trong lịch.
    for i, (_p, _runs, gym) in enumerate(SCHEDULE):
        if gym is None or not gym.done:
            continue
        entry = by_key[(i, "gym", 0)]
        training_row = await Training.create_snapshot(session, user_id=user.id,
                                                      payload=training_payload(gen, i, gym, ids, entry.id))
        entry.completed_at = training_row.ended_at
    for (i, kind, n), entry in by_key.items():
        if kind == "run" and i < DAYS - 1 and (i, n) in gen.run_ends:
            entry.completed_at = gen.run_ends[(i, n)]

    # Bữa ăn (dinh dưỡng tính từ catalog).
    for payload in meal_payloads(gen, foods):
        await Meal.create_snapshot(session, user_id=user.id, payload=payload)

    # Consent sau khi đã có health_points: grant tự phát lại dữ kiện thiết bị lên knowledge graph.
    await consent.grant(session, user.id, "device", actor="SYSTEM")
    await consent.set_proactive(session, user.id, True, actor="SYSTEM")
    await session.flush()
    return {"health_points": len(gen.points), "entries": len(entries)}


# ------------------------------------------------------------------------------------------- báo cáo
async def report(session, user: User, today: date) -> None:
    start = today - timedelta(days=DAYS - 1)
    print("\n== Số dòng health_points theo loại")
    rows = (await session.execute(select(HealthPoint.data_type, func.count()).where(HealthPoint.user_id == user.id)
                                  .group_by(HealthPoint.data_type).order_by(HealthPoint.data_type))).all()
    print(", ".join(f"{t}={n}" for t, n in rows))

    print("\n== Độ sẵn sàng từng ngày (state / điểm / độ tin cậy / tín hiệu)")
    states = Counter()
    for k in range(DAYS):
        day = start + timedelta(days=k)
        result = await daily_health.assess(session, user, day=day, zone=ZONE)
        states[result.state] += 1
        codes = ",".join(r.code for r in result.reasons if r.kind != "data")
        by = {m.metric: m for m in result.metrics}
        hrv, rhr = by["hrv_ms"], by["resting_hr_bpm"]
        print(f"{day} {result.state:<17} {str(result.score):>4} {result.confidence:<6} "
              f"hrv_z={hrv.z} rhr_z={rhr.z} acwr={result.load.acwr if result.load else None} {codes}")
    print("Tổng:", dict(states))

    print("\n== Insight tập luyện hôm nay")
    profile = TrainingProfile.model_validate(user.personal_info["training"])
    found = await training.insights(session, user.id, InsightQuery(end_date=today, timezone=ZONE),
                                    profile=profile, bodyweight_kg=WEIGHT_KG)
    for item in found["insights"]:
        print(f"{item['severity']:<8} {item['code']:<20} {item['message_vi']}")

    print("\n== Chạy bộ 30 ngày")
    running = await training.running_summary(session, user.id, AnalyticsQuery(start_date=start, end_date=today,
                                                                               timezone=ZONE), profile)
    print("km/tuần:", [round(float(w["distance_meters"]) / 1000, 1) for w in running["weeks"]])
    print("best efforts:", {k: v["time_seconds"] for k, v in running["best_efforts_seconds"].items()})
    print("dự đoán:", running["race_predictions_seconds"])

    print("\n== Mục tiêu dinh dưỡng")
    targets = await NutritionTargetService(session, user).targets(timezone=ZONE, today=today)
    print(f"status={targets.status} target={targets.target_kcal} adaptive={targets.adaptive.status} "
          f"({targets.adaptive.expenditure_kcal}) device={targets.device_expenditure_kcal}")

    print("\n== Cảnh báo sức khoẻ (bộ luật)")
    features, rule_profile = await health_rules.gather(session, user, today, ZONE)
    for signal in health_rules.evaluate(features, rule_profile):
        print(f"{signal.severity:<6} {signal.rule}: {signal.fact}")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--email", required=True, help="Email tài khoản cần seed")
    parser.add_argument("--reset", action="store_true", help="Xoá dữ liệu sức khoẻ/ăn/tập/mục tiêu hiện có của tài khoản")
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    today = now.astimezone(TZ).date()
    try:
        async with get_db_session() as session:
            user = (await session.execute(select(User).where(func.lower(User.email) == args.email.lower()))).scalar_one_or_none()
            if user is None:
                raise SystemExit(f"Không tìm thấy tài khoản {args.email}")
            if await existing_rows(session, user.id) and not args.reset:
                raise SystemExit("Tài khoản đã có dữ liệu; chạy lại với --reset để xoá và seed lại.")
            if args.reset:
                await reset(session, user)
            counts = await seed(session, user, today, now)
            print(f"Đã seed {args.email}: {counts['health_points']} health points, {counts['entries']} buổi trong lịch.")
        async with get_db_session() as session:
            user = await session.get(User, user.id)
            await report(session, user, today)
    finally:
        await close_crud_db_pool()


if __name__ == "__main__":
    asyncio.run(main())
