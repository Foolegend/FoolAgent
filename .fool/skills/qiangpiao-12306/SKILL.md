---
name: qiangpiao-12306
description: 查询 12306 火车票余票、站点编码，并在有余票时自动抢票下单。当用户要查高铁/动车/火车票有没有票、查某天某两站之间的车次和票价、问某个车站的编码，或者要抢票订票时使用。关键词：12306、抢票、余票、火车票、高铁、动车、火车、车次、车站、订票、购票、候补。
---

# 12306 抢票（qiangpiao-12306）

基于官方 12306 接口的命令行工具。**查余票只用标准库**，不需要装任何包；
抢票（真下单）才需要 selenium。

技能目录自带全部内容，不依赖本仓库的其它脚本。

## 何时使用

- 「12 月 1 号天津到深圳还有票吗」——查余票，纯查询，不碰账号。
- 「G101 这趟车商务座还有几张」——按车次过滤看席位。
- 「帮我抢 12 月 1 号北京到上海的车票」——抢票，**会真的下单**。
- 「南京南的站点编码是什么」——查站点编码。

**不适用**：改签、退票、查订单状态、乘车人管理——这些都要登录态，
本工具不做。

## 环境要求

| 功能 | 依赖 |
|------|------|
| `query`（查余票） | Python 3.8+，只用标准库 |
| `stations`（查站点编码） | 同上 |
| `grab`（抢票下单） | 额外需要 `pip install selenium` + chromedriver/geckodriver |
| `--selftest`（自检） | 同上，且不联网 |

## 快速使用

技能就是单个脚本 `.fool/skills/qiangpiao-12306/scripts/qiangpiao.py`，直接用 Python 调用：

```bash
# 查余票（最常用）
python .fool/skills/qiangpiao-12306/scripts/qiangpiao.py query \
    --from 天津 --to 深圳 --date 2026-12-01

# 输出 JSON（程序解析用）
python .fool/skills/qiangpiao-12306/scripts/qiangpiao.py query \
    --from TJP --to SZQ --date 2026-12-01 --json

# 只看某趟车
python .fool/skills/qiangpiao-12306/scripts/qiangpiao.py query \
    --from 天津 --to 深圳 --date 2026-12-01 --train G101

# 查站点编码（--search 模糊匹配，不带就是全部）
python .fool/skills/qiangpiao-12306/scripts/qiangpiao.py stations --search 杭州

# 离线自检（不联网，不碰账号）
python .fool/skills/qiangpiao-12306/scripts/qiangpiao.py --selftest
```

`--from` / `--to` 写站名（`天津`）或编码（`TJP`）都行，编码直接透传。

输出长这样：

```
2026-12-01  TJP → SZQ   共 4 趟
车次   出发   到达      历时    可买   席位
Z188   03:09  05:00     25:51   可买   软卧:2 无座:有 硬卧:11
G903   11:05  21:38     10:33   可买   二等座:有 一等座:有 商务座:7
```

到达时间比出发时间早时，到达时间后面会带 `+1`，表示次日到达。

## 抢票（会真的下单）

**抢票要走浏览器**（登录要人工过验证码），而且**会真的下单占席位**。
所以默认只查到票就停，要真下单必须显式加 `--place-order`。

```bash
# 账号密码从环境变量读，不要写进脚本
export QIANGPIAO_USERNAME=你的12306账号
export QIANGPIAO_PASSWORD=你的密码

# 先跑一次不加 --place-order：只看能买到哪趟，什么都不下单
python .fool/skills/qiangpiao-12306/scripts/qiangpiao.py grab \
    --from 天津 --to 深圳 --date 2026-12-01 \
    --users 张三 --seats 二等座,一等座 --driver /path/to/geckodriver

# 确认没问题了，再加 --place-order 真下单
python .fool/skills/qiangpiao-12306/scripts/qiangpiao.py grab \
    --from 天津 --to 深圳 --date 2026-12-01 \
    --users 张三 --seats 二等座,一等座 --driver /path/to/geckodriver \
    --place-order
```

跑起来会弹出 Firefox 窗口，**验证码要人工过**，登录成功后脚本自动继续。
下单后浏览器会停在付款页，得自己点付款。

可选参数：

| 参数 | 说明 |
|------|------|
| `--driver` | chromedriver / geckodriver 的路径。不给就用系统 PATH 里的 |
| `--headless` | 无头浏览器（**过不了验证码**，基本没法用） |
| `--train` | 只抢这一趟车 |
| `--interval` | 没抢到时隔多少秒重试，默认 10 |
| `--seats` | 想要的席位，逗号分隔，默认 `二等座,一等座` |

席位可以用中文名（`二等座`）或代码（`ze`）。

## 给 agent 的注意事项

1. **先查后抢**：用户问「有没有票」就用 `query`，不要直接上 `grab`。
2. **`grab` 之前要问用户**：抢票会占用席位、花真钱。
   跑 `grab` 前先用工具调用确认那一步的确认卡片，让用户点头。
3. **不要把账号密码写进任何文件**。原项目里硬编码的账号密码**没有**带进来，
   只能用环境变量 `QIANGPIAO_USERNAME` / `QIANGPIAO_PASSWORD`。
4. **查询不用登录**，别为了查余票去要用户的账号密码。
5. 查询失败常见原因：日期太远（12306 一般只放 15 天内的票）、
   站名写错（用 `stations --search` 确认）、网络不通。

## 目录结构

```
.fool/skills/qiangpiao-12306/
  SKILL.md                 # 本文件
  scripts/
    qiangpiao.py           # 实现（单文件）
  fixtures/
    123061.html            # 余票结果页样本，用于离线自检
    12306.html             # 同上
  references/
    api-notes.md           # 接口、字段索引、席位类型对照
    grab-flow.md           # 抢票流程逐步说明 + 原代码到新代码的映射
```

站点编码表会缓存到 `.cache/stations.json`（不入库），断网时退回内置的常用城市表。

## 更多细节

- 接口和字段怎么对应的 → [references/api-notes.md](references/api-notes.md)
- 抢票每一步在干什么、原来的代码怎么改的 → [references/grab-flow.md](references/grab-flow.md)
