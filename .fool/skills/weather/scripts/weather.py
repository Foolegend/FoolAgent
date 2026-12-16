#!/usr/bin/env python3
"""weather.py — 查天气（Open-Meteo 公共接口，只用标准库，不用 API key）。

用法：
    python weather.py                      # 今天 + 未来 3 天（自动按 IP 定位城市）
    python weather.py tomorrow             # 明天
    python weather.py today
    python weather.py 2026-12-20           # 指定日期
    python weather.py --city 深圳 tomorrow # 指定城市
    python weather.py --city Shenzhen --days 5 --json

定位：
    1) --city 给了就用它；
    2) 没给就用 IP 反查（ip-api.com），拿不到就退回默认城市（见 DEFAULT_CITY）。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

DEFAULT_CITY = "深圳"
GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
IP_API = "http://ip-api.com/json/?lang=zh-CN"

UA = {"User-Agent": "Mozilla/5.0 (compatible; foolagent-weather/1.0)"}

# WMO weather code -> 中文描述
WMO = {
    0: "晴",
    1: "晴间多云",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "雾凇",
    51: "小毛毛雨",
    53: "毛毛雨",
    55: "大毛毛雨",
    56: "冻毛毛雨",
    57: "强冻毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "冻雨",
    67: "强冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "米雪",
    80: "阵雨",
    81: "中等阵雨",
    82: "强阵雨",
    85: "阵雪",
    86: "强阵雪",
    95: "雷阵雨",
    96: "雷阵雨伴冰雹",
    99: "强雷阵雨伴冰雹",
}


def fetch(url: str, timeout: int = 20):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def ip_city() -> str:
    """按 IP 反查所在城市，失败返回空串。"""
    try:
        data = fetch(IP_API, timeout=8)
    except Exception:
        return ""
    if data.get("status") != "success":
        return ""
    city = (data.get("city") or "").strip()
    return city


def geocode(name: str):
    """城市名 -> (lat, lon, 显示名)。找不到返回 None。"""
    params = urllib.parse.urlencode(
        {"name": name, "count": 8, "language": "zh", "format": "json"}
    )
    try:
        data = fetch(f"{GEOCODE_URL}?{params}", timeout=15)
    except Exception:
        return None
    results = data.get("results") or []
    if not results:
        return None
    # 优先中国，其次行政区级别高的（PPLC 城市）
    cn = [r for r in results if r.get("country_code") == "CN"]
    pool = cn or results
    pick = None
    for feature in ("PPLC", "PPLA", "ADM1"):
        for item in pool:
            if item.get("feature_code") == feature:
                pick = item
                break
        if pick:
            break
    pick = pick or pool[0]
    label = pick.get("name") or name
    admin = pick.get("admin1") or ""
    country = pick.get("country") or ""
    if admin and admin != label:
        label = f"{label}, {admin}"
    if country and country != label:
        label = f"{label}, {country}"
    return float(pick["latitude"]), float(pick["longitude"]), label


def wind_dir(deg) -> str:
    if deg is None:
        return ""
    names = ["北", "东北偏北", "东北", "东北偏东", "东", "东南偏东", "东南", "东南偏南",
             "南", "西南偏南", "西南", "西南偏西", "西", "西北偏西", "西北", "西北偏北"]
    return names[int((float(deg) % 360) / 22.5 + 0.5) % 16]


def forecast(lat: float, lon: float, days: int, start_date: date):
    params = {
        "latitude": lat,
        "longitude": lon,
        "daily": ",".join([
            "weather_code",
            "temperature_2m_max",
            "temperature_2m_min",
            "apparent_temperature_max",
            "apparent_temperature_min",
            "precipitation_sum",
            "precipitation_probability_max",
            "wind_speed_10m_max",
            "wind_direction_10m_dominant",
            "sunrise",
            "sunset",
            "uv_index_max",
        ]),
        "hourly": "temperature_2m,precipitation_probability,weather_code",
        "timezone": "auto",
        "forecast_days": days,
    }
    url = f"{FORECAST_URL}?{urllib.parse.urlencode(params)}"
    return fetch(url, timeout=20)


def describe(code) -> str:
    if code is None:
        return "未知"
    return WMO.get(int(code), f"代码{code}")


def rain_windows(hourly: dict, day: str) -> str:
    """挑出降水概率 >= 40% 的连续时段。"""
    times = hourly.get("time") or []
    probs = hourly.get("precipitation_probability") or []
    codes = hourly.get("weather_code") or []
    hours = []
    for idx, stamp in enumerate(times):
        if not stamp.startswith(day):
            continue
        prob = probs[idx] if idx < len(probs) else None
        code = codes[idx] if idx < len(codes) else None
        hours.append((stamp[11:16], prob, code))
    segments = []
    current = []
    for hour, prob, code in hours:
        if prob is not None and prob >= 40:
            current.append((hour, prob, code))
        elif current:
            segments.append(current)
            current = []
    if current:
        segments.append(current)
    out = []
    for seg in segments:
        peak = max(seg, key=lambda x: x[1])
        kinds = {describe(c) for _, _, c in seg}
        start = seg[0][0]
        end_hour = int(seg[-1][0][:2]) + 1
        end = f"{end_hour:02d}:00" if end_hour < 24 else "24:00"
        out.append(f"{start}-{end} {peak[1]}% {'/'.join(sorted(kinds))}")
    return "；".join(out) if out else "无明显降水"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="查天气（Open-Meteo）")
    parser.add_argument("when", nargs="?", default="today",
                        help="today / tomorrow / YYYY-MM-DD")
    parser.add_argument("--city", help="城市名，默认按 IP 定位")
    parser.add_argument("--days", type=int, default=4, help="输出未来几天（含今天），默认 4")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)

    when = args.when.strip().lower()
    today = date.today()
    if when in ("today", "今天"):
        target = today
    elif when in ("tomorrow", "明天"):
        target = today + timedelta(days=1)
    else:
        try:
            target = datetime.strptime(when, "%Y-%m-%d").date()
        except ValueError:
            raise SystemExit(f"错误：看不懂的时间「{args.when}」，用 today / tomorrow / YYYY-MM-DD")

    ip_detected = ""
    if not args.city:
        ip_detected = ip_city()
    city = args.city or ip_detected or DEFAULT_CITY
    spot = geocode(city)
    if spot is None:
        raise SystemExit(f"错误：查不到城市「{city}」")
    lat, lon, label = spot

    days = max(args.days, 1 + (target - today).days)
    data = forecast(lat, lon, days, target)

    daily = data.get("daily") or {}
    hourly = data.get("hourly") or {}
    idx = None
    for i, day in enumerate(daily.get("time") or []):
        if day == target.isoformat():
            idx = i
            break
    if idx is None:
        raise SystemExit(f"错误：接口没返回 {target.isoformat()} 的数据")

    def val(key):
        seq = daily.get(key) or []
        return seq[idx] if idx < len(seq) else None

    code = val("weather_code")
    tmax, tmin = val("temperature_2m_max"), val("temperature_2m_min")
    app_max, app_min = val("apparent_temperature_max"), val("apparent_temperature_min")
    precip = val("precipitation_sum")
    pprob = val("precipitation_probability_max")
    wind = val("wind_speed_10m_max")
    wdir = wind_dir(val("wind_direction_10m_dominant"))
    uv = val("uv_index_max")
    sunrise = (val("sunrise") or "")[11:16]
    sunset = (val("sunset") or "")[11:16]

    day_str = "今天" if target == today else ("明天" if target == today + timedelta(days=1) else target.isoformat())
    location = f"{label}"
    if ip_detected and not args.city:
        location += f"（IP 定位：{ip_detected}）"

    result = {
        "location": location,
        "date": target.isoformat(),
        "label": day_str,
        "weather": describe(code),
        "temp_max": tmax,
        "temp_min": tmin,
        "feels_max": app_max,
        "feels_min": app_min,
        "precip_mm": precip,
        "precip_prob": pprob,
        "wind_max_kmh": wind,
        "wind_dir": wdir,
        "uv_index": uv,
        "sunrise": sunrise,
        "sunset": sunset,
        "rain_windows": rain_windows(hourly, target.isoformat()),
    }

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print(f"{location}  {day_str}（{target.isoformat()}）")
    print(f"  天气：{result['weather']}")
    print(f"  气温：{tmin}° ~ {tmax}°C（体感 {app_min}° ~ {app_max}°C）")
    print(f"  降水：{precip} mm，概率最高 {pprob}%")
    print(f"  降水时段：{result['rain_windows']}")
    print(f"  风：{wdir}风，最大 {wind} km/h")
    print(f"  紫外线指数：{uv}")
    print(f"  日出/日落：{sunrise} / {sunset}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
