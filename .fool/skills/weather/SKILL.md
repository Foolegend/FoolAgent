---
name: weather
description: 查询指定城市某天/未来几天的天气预报（天气状况、最高最低气温、体感温度、降水量与降水概率、降水时段、风力、紫外线、日出日落）。当用户要查天气、天气预报、气温多少、下不下雨、要不要带伞、穿什么衣服时使用。关键词：天气、预报、气温、温度、下雨、降水、台风、紫外线、带伞、weather、forecast。
---

# 天气查询（weather）

基于 Open-Meteo 公共接口的命令行工具，**只用标准库**，不需要 API key、不需要装包。

## 何时使用

- 「明天天气怎么样」——查明天的预报。
- 「深圳这周末会下雨吗」——查未来几天降水概率。
- 「现在多少度」——查今天的天气（默认按 IP 定位所在城市）。
- 「杭州明天带伞吗」——指定城市 + 降水时段判断。

**不适用**：历史天气实测、台风路径、空气质量、海洋预报——这些接口本工具没接。

## 快速使用

技能就是单个脚本 `.fool/skills/weather/scripts/weather.py`：

```bash
# 今天 + 未来几天（城市按 IP 自动定位）
python .fool/skills/weather/scripts/weather.py

# 明天
python .fool/skills/weather/scripts/weather.py tomorrow

# 今天
python .fool/skills/weather/scripts/weather.py today

# 指定日期
python .fool/skills/weather/scripts/weather.py 2026-12-20

# 指定城市
python .fool/skills/weather/scripts/weather.py --city 深圳 tomorrow
python .fool/skills/weather/scripts/weather.py --city 杭州 --days 5

# 输出 JSON（程序解析用）
python .fool/skills/weather/scripts/weather.py tomorrow --city 北京 --json
```

## 输出示例

```
深圳, 广东, 中国（IP 定位：深圳）  明天（2026-12-17）
  天气：阴
  气温：13.1° ~ 20.5°C（体感 11.7° ~ 21.0°C）
  降水：0.0 mm，概率最高 19%
  降水时段：无明显降水
  风：东北风，最大 15.6 km/h
  紫外线指数：3.7
  日出/日落：06:56 / 17:42
```

JSON 字段：`location` `date` `label` `weather` `temp_max` `temp_min` `feels_max`
`feels_min` `precip_mm` `precip_prob` `wind_max_kmh` `wind_dir` `uv_index`
`sunrise` `sunset` `rain_windows`。

## 参数说明

| 参数 | 说明 |
|------|------|
| 位置参数 | `today` / `tomorrow` / `YYYY-MM-DD`，默认 `today` |
| `--city` | 城市名，支持中英文（`深圳` / `Shenzhen`）；不给就按 IP 定位 |
| `--days` | 输出未来几天（含今天），默认 4 |
| `--json` | 输出 JSON 而不是可读文本 |

## 说明

- 城市定位顺序：`--city` → IP 反查（ip-api.com）→ 默认城市 `深圳`。
- IP 定位是按出口 IP 判断的，出差/代理时可能不准；用户没说城市时，回复里带上定位到的城市名，
  让用户能立刻纠正。
- 降水量单位 mm，概率是百分比；`rain_windows` 列出降水概率 ≥ 40% 的连续时段，
  判断「要不要带伞」看这个字段和 `precip_prob`。
- 数据来自 Open-Meteo（https://open-meteo.com），预报不是实测，重要决策前提醒用户核对官方预警。
