#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qiangpiao.py — 12306 余票查询 / 抢票命令行工具。

查余票只用标准库（urllib + json），不需要装任何第三方包；
抢票（真下单）需要 selenium，是可选依赖。

用法：
    # 查余票（推荐先用这个看有没有票）
    python qiangpiao.py query --from 天津 --to 深圳 --date 2026-12-01
    python qiangpiao.py query --from TJP --to SZQ --date 2026-12-01 --json
    python qiangpiao.py query --from 天津 --to 深圳 --date 2026-12-01 --train G101

    # 查站点编码
    python qiangpiao.py stations --search 杭州

    # 抢票（会真的下单，默认只查不买）
    export QIANGPIAO_USERNAME=你的12306账号
    export QIANGPIAO_PASSWORD=你的密码
    python qiangpiao.py grab --from 天津 --to 深圳 --date 2026-12-01 \
        --users 张三 --seats 二等座,一等座 --place-order

    # 自检（离线，不联网）
    python qiangpiao.py --selftest
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = SKILL_ROOT / ".cache"
STATION_CACHE = CACHE_DIR / "stations.json"

# ── 12306 接口 ──────────────────────────────────────────────

TICKET_QUERY_URL = "https://kyfw.12306.cn/otn/leftTicket/query"
TICKET_INIT_URL = "https://kyfw.12306.cn/otn/leftTicket/init"
LOGIN_URL = "https://kyfw.12306.cn/otn/login/init"
ORDER_URL = "https://kyfw.12306.cn/otn/confirmPassenger/initDc"
STATION_LIST_URL = "https://kyfw.12306.cn/otn/resources/js/framework/station_name.js"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# 结果行是竖线分隔的字段，索引含义见 references/api-notes.md
FIELD = {
    "button": 1,       # 预订按钮文字：有 / 无 / 预订
    "train_no": 2,     # 车次内部号
    "train_code": 3,   # 车次，如 G101
    "from_code": 6,    # 出发站编码
    "to_code": 7,      # 到达站编码
    "start_time": 8,   # 出发时间
    "arrive_time": 9,  # 到达时间
    "duration": 10,    # 历时
    "can_buy": 11,     # 是否可买 Y/N
}

# 席位字段：字段索引 → (席位代码, 中文名)
SEAT_FIELDS = {
    20: ("gg", "其他"),
    21: ("gr", "高级软卧"),
    23: ("rw", "软卧"),
    24: ("rz", "软座"),
    25: ("tz", "特等座"),
    26: ("wz", "无座"),
    28: ("yw", "硬卧"),
    29: ("yz", "硬座"),
    30: ("ze", "二等座"),
    31: ("zy", "一等座"),
    32: ("swz", "商务座"),
    33: ("srrb", "动卧"),
}

# HTML 结果页里的席位代码 → 中文名（离线解析用）
HTML_SEATS = {
    "SWZ": "商务座", "TZ": "特等座", "ZY": "一等座", "ZE": "二等座",
    "GR": "高级软卧", "RW": "软卧", "DW": "动卧", "SWRB": "动卧",
    "YW": "硬卧", "RZ": "软座", "YZ": "硬座", "WZ": "无座", "GG": "其他",
}

# 席位代码 → 字段索引（抓票时按偏好顺序挑）
SEAT_CODE_TO_FIELD = {code: index for index, (code, _) in SEAT_FIELDS.items()}

# 内置常用站点编码：断网时至少能查这些站
BUILTIN_STATIONS = {
    "北京": "BJP", "北京南": "VNP", "北京西": "BXP", "北京北": "VAP",
    "上海": "SHH", "上海虹桥": "AOH", "上海南": "SNH",
    "广州": "IZQ", "广州南": "IZQ", "深圳": "SZQ", "深圳北": "IOQ",
    "杭州": "HZH", "杭州东": "HZH", "南京": "NKH", "南京南": "NKH",
    "武汉": "WHN", "武汉站": "WHN", "成都": "CDW", "成都东": "CDW",
    "重庆": "CUW", "重庆北": "CQY", "天津": "TJP", "天津南": "TIP",
    "西安": "XAY", "西安北": "EAY", "济南": "JNK", "济南西": "JGK",
    "青岛": "QDK", "青岛北": "QUK", "郑州": "ZZF", "石家庄": "SJP",
    "太原": "TYJ", "沈阳": "SYT", "哈尔滨": "HBB", "长春": "CQT",
    "南昌": "NCG", "桂林": "GLZ", "贵阳": "GYD", "昆明": "KMM",
    "南宁": "NNY", "兰州": "LHW", "西宁": "XNO", "银川": "YJR",
    "乌鲁木齐": "WMR", "呼和浩特": "HMC", "太原南": "TYF",
    "阜阳": "FYH", "蚌埠": "BBH", "徐州": "XZH", "无锡": "WXN",
    "苏州": "SZH", "常州": "CZH", "嘉兴": "JAH", "南通": "NTQ",
    "扬州": "YZW", "宁波": "NGH", "温州": "RZH", "福州": "FZS",
    "厦门": "XMS", "泉州": "QYS", "潮汕": "CBQ", "桂林北": "GKH",
    "北海": "BHP", "三亚": "SYQ", "海口": "HKB", "香港西九龙": "XKA",
}

# ── 站点编码表 ──────────────────────────────────────────────

_STATION_CACHE_TTL = 7 * 24 * 3600


def load_builtin_stations() -> dict:
    """内置的常用站点编码表。"""
    return dict(BUILTIN_STATIONS)


def fetch_station_table(timeout: int = 20) -> dict:
    """从 12306 官方 station_name.js 拉全量站点表。

    拉不到就返回空字典（调用方会退回内置表）。
    """
    request = urllib.request.Request(
        STATION_LIST_URL, headers={"User-Agent": USER_AGENT}
    )
    try:
        raw = urllib.request.urlopen(request, timeout=timeout).read()
    except (urllib.error.URLError, urllib.error.HTTPError, OSError):
        return {}

    try:
        text = raw.decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return {}

    # 格式：var station_names ='@bjb|北京北|VAP|...|@bjd|北京东|BOP|...'
    match = re.search(r"=?'(.*)'", text, re.S)
    if not match:
        return {}
    body = match.group(1)

    stations = {}
    for entry in body.split("@"):
        if not entry.strip():
            continue
        fields = entry.split("|")
        if len(fields) < 3:
            continue
        name = fields[0]
        code = fields[2]
        if name and code:
            stations[name] = code
    return stations


def get_stations(use_cache: bool = True) -> dict:
    """站点编码表：先看缓存，再试联网拉官方表，最后退回内置表。

    返回的表一定非空——断网也能查常用城市。
    """
    stations = load_builtin_stations()

    if use_cache and STATION_CACHE.is_file():
        try:
            age = time.time() - STATION_CACHE.stat().st_mtime
            if age < _STATION_CACHE_TTL:
                cached = json.loads(STATION_CACHE.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and cached:
                    stations.update(cached)
                    return stations
        except (OSError, ValueError):
            pass

    fetched = fetch_station_table()
    if fetched:
        stations.update(fetched)
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            STATION_CACHE.write_text(
                json.dumps(fetched, ensure_ascii=False), encoding="utf-8"
            )
        except OSError:
            pass
    return stations


def resolve_station(name: str, stations: dict) -> str:
    """把站名解析成站点编码。已经是编码就原样返回。"""
    key = (name or "").strip()
    if not key:
        raise ValueError("站名不能为空")
    if key in stations:
        return stations[key]
    # 输入的就是编码
    if re.fullmatch(r"[A-Z]{3}", key):
        return key
    # 去掉"市""站"之类的后缀再试一次
    simplified = re.sub(r"[市站]$", "", key)
    if simplified in stations:
        return stations[simplified]
    raise ValueError(f"查不到车站「{name}」，用 stations --search 看看有哪些站")


# ── 余票查询 ────────────────────────────────────────────────

def query_tickets(from_station: str, to_station: str, date: str,
                  timeout: int = 20) -> list:
    """查某天某两站之间的余票，返回结构化列表。

    12306 的查询接口必须带上 _jc_save_* cookie，否则返回的是 HTML 页面而不是 JSON。
    """
    params = {
        "leftTicketDTO.train_date": date,
        "leftTicketDTO.from_station": from_station,
        "leftTicketDTO.to_station": to_station,
        "purpose_codes": "ADULT",
    }
    url = TICKET_QUERY_URL + "?" + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Referer": TICKET_INIT_URL,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Cookie": (
            f"_jc_save_fromStation={from_station};"
            f"_jc_save_toStation={to_station};"
            f"_jc_save_fromDate={date}"
        ),
    })
    try:
        raw = urllib.request.urlopen(request, timeout=timeout).read()
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", "replace")[:200]
        raise RuntimeError(f"12306 返回 HTTP {error.code}：{body}") from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"连不上 12306：{error.reason}") from error

    # 官方返回带 UTF-8 BOM，必须用 utf-8-sig 解
    text = raw.decode("utf-8-sig", "replace")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as error:
        raise RuntimeError(
            "12306 没返回 JSON（可能是被重定向到查询页，或触发了风控）"
        ) from error

    status = payload.get("httpstatus")
    if status is not None and int(status) != 200:
        message = (payload.get("messages") or ["未知错误"])[0]
        raise RuntimeError(f"12306 查询失败：{message}")

    data = payload.get("data") or {}
    name_map = data.get("map") or {}
    rows = data.get("result") or []
    return [_parse_row(row, name_map) for row in rows]


def _parse_row(row: str, name_map: dict) -> dict:
    """把一行竖线分隔的结果解析成字典。"""
    fields = row.split("|")

    def at(key, default=""):
        index = FIELD.get(key)
        if index is None or index >= len(fields):
            return default
        return fields[index]

    seats = {}
    for index, (code, label) in SEAT_FIELDS.items():
        if index < len(fields):
            seats[code] = _normalize_seat(fields[index], label)

    start_time = at("start_time")
    arrive_time = at("arrive_time")
    # 到达时间比出发时间早 = 次日到达
    next_day = bool(
        start_time and arrive_time and arrive_time < start_time
    )

    return {
        "train_code": at("train_code"),
        "train_no": at("train_no"),
        "from_station": name_map.get(at("from_code"), at("from_code")),
        "to_station": name_map.get(at("to_code"), at("to_code")),
        "start_time": start_time,
        "arrive_time": arrive_time,
        "duration": at("duration"),
        "next_day": next_day,
        "can_buy": at("can_buy") == "Y",
        "button": at("button"),
        "seats": seats,
    }


def _normalize_seat(raw: str, label: str) -> dict:
    """把席位字段值归一化。

    官方返回的值有几种："有"（有票）、"无"（没票）、数字（剩多少张）、
    空字符串（该车次没有这种席位）、">=10"（至少十张）。
    """
    value = (raw or "").strip()
    if not value:
        return {"label": label, "available": False, "count": None, "raw": ""}
    if value == "有":
        return {"label": label, "available": True, "count": None, "raw": value}
    if value == "无":
        return {"label": label, "available": False, "count": 0, "raw": value}
    match = re.search(r"(\d+)", value)
    if match:
        count = int(match.group(1))
        return {
            "label": label,
            "available": count > 0,
            "count": count,
            "raw": value,
        }
    return {"label": label, "available": value != "无", "count": None, "raw": value}


# ── 离线解析（自检用）────────────────────────────────────────

def parse_offline_html(html: str) -> list:
    """解析保存下来的余票结果页（123061.html 那种）。

    网页版每趟车是一行 <tr id="ticket_xxx">，席位在 td.t-num 里，
    td 的 id 以席位代码开头。
    """
    trains = []
    for row_match in re.finditer(
        r'<tr[^>]*id="ticket_([^"]+)"[^>]*>(.*?)</tr>', html, re.S
    ):
        train_no, body = row_match.group(1), row_match.group(2)

        code_match = re.search(r'class="number"[^>]*>([^<]+)<', body)
        if not code_match:
            continue
        train_code = code_match.group(1).strip()

        start_station = _first_class_text(body, "start-s")
        end_station = _first_class_text(body, "end-s")
        start_time = _first_class_text(body, "start-t")
        arrive_time = _first_class_text(body, "color999")
        duration = ""
        duration_match = re.search(
            r'class="ls"[^>]*>.*?<strong>([^<]*)</strong>', body, re.S
        )
        if duration_match:
            duration = duration_match.group(1).strip()

        seats = {}
        for cell in re.finditer(
            r'<td[^>]*class="t-num"[^>]*id="([A-Z]+)_[^"]*"[^>]*>(.*?)</td>',
            body, re.S,
        ):
            seat_code, cell_body = cell.group(1), cell.group(2)
            text_match = re.search(r"<div>([^<]*)</div>", cell_body)
            raw = text_match.group(1).strip() if text_match else ""
            label = HTML_SEATS.get(seat_code, seat_code)
            seats[seat_code.lower()] = _normalize_seat(raw, label)

        trains.append({
            "train_code": train_code,
            "train_no": train_no,
            "from_station": start_station,
            "to_station": end_station,
            "start_time": start_time,
            "arrive_time": arrive_time,
            "duration": duration,
            "next_day": bool(start_time and arrive_time and arrive_time < start_time),
            "can_buy": True,
            "button": "预订",
            "seats": seats,
        })
    return trains


def _first_class_text(html: str, class_name: str) -> str:
    match = re.search(
        r'class="' + re.escape(class_name) + r'"[^>]*>([^<]*)<', html
    )
    return match.group(1).strip() if match else ""


# ── 输出 ────────────────────────────────────────────────────

def format_table(trains: list, from_station: str, to_station: str, date: str) -> str:
    """人看的表格。"""
    lines = [f"{date}  {from_station} → {to_station}   共 {len(trains)} 趟"]
    if not trains:
        lines.append("（没有查到车次，试试换个日期，或者站名/编码写错了吗）")
        return "\n".join(lines)

    header = ["车次", "出发", "到达", "历时", "可买", "席位"]
    rows = []
    for train in trains:
        seats = " ".join(
            f"{seat['label']}:{_seat_text(seat)}"
            for seat in train["seats"].values()
            if seat["raw"]
        )
        arrive = train["arrive_time"] + ("+1" if train["next_day"] else "")
        rows.append([
            train["train_code"],
            train["start_time"],
            arrive,
            train["duration"],
            "可买" if train["can_buy"] else "不可买",
            seats,
        ])
    widths = [max(len(str(row[i])) for row in [header] + rows)
              for i in range(len(header))]
    for row in [header] + rows:
        cells = [str(row[i]).ljust(widths[i]) for i in range(len(header))]
        lines.append("  ".join(cells).rstrip())
    return "\n".join(lines)


def _seat_text(seat: dict) -> str:
    if seat["count"] is not None:
        return str(seat["count"])
    return "有" if seat["available"] else "无"


def format_json(trains: list, from_station: str, to_station: str, date: str) -> str:
    """给程序看的 JSON。"""
    return json.dumps({
        "date": date,
        "from": from_station,
        "to": to_station,
        "count": len(trains),
        "trains": trains,
    }, ensure_ascii=False, indent=2)


# ── 抢票（需要 selenium）────────────────────────────────────

class GrabError(Exception):
    """抢票过程中的错误。"""


def _load_selenium():
    try:
        from selenium import webdriver  # noqa: F401
        from selenium.webdriver.common.by import By  # noqa: F401
        from selenium.webdriver.firefox.service import Service  # noqa: F401
    except ImportError as error:
        raise GrabError(
            "抢票需要 selenium：pip install selenium；"
            "并且要准备好 chromedriver / geckodriver（--driver 指定路径）"
        ) from error
    return webdriver, By, Service


def grab(options: dict) -> int:
    """抢票主流程。

    默认只查到有票为止，**不下单**；确认无误后再加 --place-order 真下单。
    """
    webdriver, By, Service = _load_selenium()

    username = os.environ.get("QIANGPIAO_USERNAME", "")
    password = os.environ.get("QIANGPIAO_PASSWORD", "")
    if not username or not password:
        raise GrabError(
            "缺少账号密码：请先 export QIANGPIAO_USERNAME=... 和 "
            "QIANGPIAO_PASSWORD=...（不要把密码写进脚本）"
        )

    driver_path = options.get("driver")
    if driver_path:
        service = Service(executable_path=driver_path)
        driver = webdriver.Firefox(service=service)
    else:
        driver = webdriver.Firefox()

    try:
        driver.set_window_size(1400, 1000)
        if options.get("headless"):
            driver.add_argument("--headless=new")

        print(f"打开登录页：{LOGIN_URL}")
        driver.get(LOGIN_URL)
        driver.find_element(By.ID, "username").send_keys(username)
        driver.find_element(By.ID, "password").send_keys(password)
        print("请在浏览器里手动过验证码，登录成功后自动继续……")
        while True:
            time.sleep(2)
            if "view/index.html" in driver.current_url:
                break

        print("登录成功，开始查询余票……")
        while True:
            found = _grab_once(driver, By, options)
            if found:
                break
            print(f"这趟没抢到，{options['interval']} 秒后再试……")
            time.sleep(options["interval"])

        if not options.get("place_order"):
            print("\n已找到可订的车次，但**没有下单**（没加 --place-order）。")
            print("确认无误后加上 --place-order 再跑一次。")
            return 0

        print("提交订单……")
        time.sleep(1)
        driver.find_element(By.ID, "submitOrder_id").click()
        time.sleep(1.5)
        driver.find_element(By.ID, "qr_submit_id").click()
        print("已提交，请尽快在浏览器里完成付款。")
        return 0
    finally:
        try:
            driver.quit()
        except Exception:  # noqa: BLE001
            pass


def _grab_once(driver, By, options) -> bool:
    """查询 + 选乘客 + 点预订一轮。抢到返回 True。"""
    driver.get(TICKET_INIT_URL)
    for name, value in (
        ("_jc_save_fromStation", options["from_code"]),
        ("_jc_save_toStation", options["to_code"]),
        ("_jc_save_fromDate", options["date"]),
    ):
        driver.add_cookie({"name": name, "value": value})
    driver.get(TICKET_INIT_URL)

    driver.find_element(By.ID, "query_ticket").click()
    time.sleep(1.5)

    wanted = options["seats"]
    for row in driver.find_elements(
        By.XPATH, "//div[@id='t-list']/table/tbody/tr[starts-with(@id,'ticket')]"
    ):
        try:
            train_code = row.find_element(
                By.XPATH, ".//td[1]/div/div/div/a"
            ).text.strip()
        except Exception:  # noqa: BLE001
            continue
        if options.get("train") and train_code != options["train"]:
            continue

        if not _has_seat(row, wanted):
            continue

        try:
            book = row.find_element(By.XPATH, ".//td/a[@class='btn72']")
            driver.execute_script("arguments[0].click();", book)
        except Exception as error:  # noqa: BLE001
            print(f"  {train_code} 预订按钮点不了：{error}")
            continue

        print(f"  选中 {train_code}，选择乘车人……")
        time.sleep(1)
        for user in options["users"]:
            for label in driver.find_elements(
                By.XPATH,
                "//ul[@id='normal_passenger_id']//label",
            ):
                if label.text.strip() == user:
                    label.find_element(By.XPATH, "./input").click()
                    break
        return True
    return False


def _has_seat(row, wanted: list) -> bool:
    """这一行有没有想要的席位还有票。"""
    for seat in wanted:
        code = seat.get("code")
        try:
            cell = row.find_element(
                By.XPATH, f".//td[@class='t-num'][starts-with(@id,'{code}_')]"
            )
        except Exception:  # noqa: BLE001
            continue
        text = cell.text.strip()
        if text and text not in ("无", "--"):
            return True
    return False


# ── 自检 ────────────────────────────────────────────────────

def selftest() -> int:
    """离线自检：解析随包带的样例页面，检查站点表和字段解析。

    不联网，不碰真实账号。
    """
    failures = []

    # 1. 站点表
    stations = get_stations(use_cache=False)
    if not stations:
        failures.append("站点表是空的")
    for name in ("北京", "上海", "广州", "深圳"):
        if name not in stations:
            failures.append(f"内置站点表少了「{name}」")

    # 2. 离线解析样例页面
    fixture = SKILL_ROOT / "fixtures" / "123061.html"
    trains = []
    if fixture.is_file():
        trains = parse_offline_html(fixture.read_text(encoding="utf-8", errors="replace"))
    else:
        failures.append(f"缺少样例页面：{fixture}")

    if not trains:
        failures.append("样例页面没解析出车次")
    else:
        first = trains[0]
        if not first["train_code"]:
            failures.append("车次号没解析出来")
        if not first["seats"]:
            failures.append("席位没解析出来")

    # 3. 席位值归一化
    cases = [
        ("有", True, None),
        ("无", False, 0),
        ("11", True, 11),
        ("", False, None),
        (">=10", True, 10),
    ]
    for raw, want_available, want_count in cases:
        seat = _normalize_seat(raw, "测试")
        if seat["available"] != want_available or seat["count"] != want_count:
            failures.append(
                f"席位「{raw}」归一化不对：{seat}，期望 available={want_available} "
                f"count={want_count}"
            )

    # 4. 站名解析
    try:
        if resolve_station("北京", stations) != "BJP":
            failures.append("「北京」解析出的编码不对")
    except ValueError as error:
        failures.append(f"站名解析报错：{error}")

    if failures:
        print("自检失败：")
        for item in failures:
            print("  -", item)
        return 1
    print("自检通过：站点表、离线解析、席位归一化、站名解析都正常。")
    if trains:
        print(f"样例页面解析出 {len(trains)} 趟车，第一趟：{trains[0]['train_code']}")
    return 0


# ── 命令行 ──────────────────────────────────────────────────

def _add_json_flag(parser) -> None:
    """给子命令加 --json。

    默认值用 SUPPRESS：不写这个参数时不去覆盖顶层的同名选项，
    否则 `qiangpiao.py --json query ...` 会被子命令的默认值盖掉。
    """
    parser.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS,
        help="输出 JSON",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qiangpiao.py",
        description="12306 余票查询 / 抢票（查余票只用标准库，抢票需 selenium）",
    )
    parser.add_argument("--selftest", action="store_true", help="离线自检，不联网")
    parser.add_argument("--json", action="store_true", help="输出 JSON")

    sub = parser.add_subparsers(dest="command")

    query = sub.add_parser("query", help="查余票")
    query.add_argument("--from", dest="from_station", required=True, help="出发站（站名或编码）")
    query.add_argument("--to", dest="to_station", required=True, help="到达站（站名或编码）")
    query.add_argument("--date", required=True, help="乘车日期，格式 2026-12-01")
    query.add_argument("--train", help="只看这个车次，如 G101")
    _add_json_flag(query)

    stations = sub.add_parser("stations", help="查站点编码")
    stations.add_argument("--search", help="按名字过滤")
    _add_json_flag(stations)

    grab = sub.add_parser("grab", help="抢票（会真的下单）")
    grab.add_argument("--from", dest="from_station", required=True, help="出发站")
    grab.add_argument("--to", dest="to_station", required=True, help="到达站")
    grab.add_argument("--date", required=True, help="乘车日期，格式 2026-12-01")
    grab.add_argument("--users", required=True, help="乘车人姓名，逗号分隔")
    grab.add_argument("--seats", default="二等座,一等座", help="想要的席位，逗号分隔")
    grab.add_argument("--train", help="只抢这个车次")
    grab.add_argument("--driver", help="chromedriver / geckodriver 路径")
    grab.add_argument("--headless", action="store_true", help="无头浏览器")
    grab.add_argument("--interval", type=int, default=10, help="没抢到时隔多少秒重试")
    grab.add_argument(
        "--place-order", action="store_true",
        help="真的下单。不加这个只查到票就停。",
    )
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    options = parser.parse_args(argv)

    if options.selftest:
        return selftest()

    if options.command == "query":
        stations_map = get_stations()
        try:
            from_code = resolve_station(options.from_station, stations_map)
            to_code = resolve_station(options.to_station, stations_map)
        except ValueError as error:
            print(f"错误：{error}")
            return 2
        try:
            trains = query_tickets(from_code, to_code, options.date)
        except RuntimeError as error:
            print(f"错误：{error}")
            return 1
        if options.train:
            trains = [t for t in trains if t["train_code"] == options.train]
        if options.json:
            print(format_json(trains, from_code, to_code, options.date))
        else:
            print(format_table(trains, from_code, to_code, options.date))
        return 0

    if options.command == "stations":
        stations_map = get_stations()
        items = sorted(stations_map.items())
        if options.search:
            needle = options.search.strip()
            items = [item for item in items if needle in item[0]]
        if options.json:
            print(json.dumps(dict(items), ensure_ascii=False, indent=2))
        else:
            for name, code in items:
                print(f"{name}\t{code}")
        print(f"共 {len(items)} 个站", file=sys.stderr)
        return 0

    if options.command == "grab":
        stations_map = get_stations()
        try:
            from_code = resolve_station(options.from_station, stations_map)
            to_code = resolve_station(options.to_station, stations_map)
        except ValueError as error:
            print(f"错误：{error}")
            return 2

        seat_list = []
        for name in [s.strip() for s in options.seats.split(",") if s.strip()]:
            matched = [
                (code, label) for code, label in SEAT_FIELDS.values()
                if label == name or code == name.lower()
            ]
            if not matched:
                print(f"错误：不认识的席位「{name}」，可选："
                      f"{'、'.join(label for _, label in SEAT_FIELDS.values())}")
                return 2
            seat_list.append({"code": matched[0][0], "label": matched[0][1]})

        if options.place_order:
            print("⚠ 接下来会真的下单并占用席位！")
            print("   确认无误再继续。")

        try:
            return grab({
                "from_code": from_code,
                "to_code": to_code,
                "date": options.date,
                "users": [u.strip() for u in options.users.split(",") if u.strip()],
                "seats": seat_list,
                "train": options.train,
                "driver": options.driver,
                "headless": options.headless,
                "interval": max(3, options.interval),
                "place_order": options.place_order,
            })
        except GrabError as error:
            print(f"错误：{error}")
            return 1

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
