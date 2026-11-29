# 12306 接口与字段说明

这份文档记录本技能用到的接口、返回格式和字段含义，方便改代码时对照。

## 一、站点编码表

```
GET https://kyfw.12306.cn/otn/resources/js/framework/station_name.js
```

返回的是一个 JS 变量，不是 JSON：

```javascript
var station_names ='@bjb|北京北|VAP|beijingbei|bjb|0|0357|北京|||@bjd|北京东|BOP|...'
```

以 `@` 分隔每个站，每个站用 `|` 分字段：

| 字段 | 含义 |
|------|------|
| 0 | 中文站名（如 `北京北`） |
| 1 | 简拼（如 `bjb`） |
| 2 | **电报码**（如 `VAP`）——查票要用的就是这个 |
| 3 | 拼音全拼 |
| 4 | 拼音缩写 |
| 5 | 序号 |

查余票的 URL 参数要的是电报码，所以解析时取第 2 个字段。

本工具把全量表缓存在 `.cache/stations.json`（7 天过期），断网时用内置的常用城市表。

## 二、余票查询

```
GET https://kyfw.12306.cn/otn/leftTicket/query
    ?leftTicketDTO.train_date=2026-12-01
    &leftTicketDTO.from_station=TJP
    &leftTicketDTO.to_station=SZQ
    &purpose_codes=ADULT
```

**两个坑**：

1. **必须带 cookie**，否则返回的是 HTML 页面而不是 JSON（会 JSON 解析失败）：
   ```
   Cookie: _jc_save_fromStation=TJP;_jc_save_toStation=SZQ;_jc_save_fromDate=2026-12-01
   ```
2. **返回带 UTF-8 BOM**，要用 `utf-8-sig` 解码，否则 `json.loads` 报
   `Unexpected UTF-8 BOM`。

返回结构：

```json
{
  "httpstatus": 200,
  "data": {
    "map": {"TJP": "天津", "SZQ": "深圳"},
    "result": ["字段0|字段1|...|字段48", "..."]
  }
}
```

`result` 里每一行是用 `|` 分隔的字符串，关键字段的索引：

| 索引 | 含义 | 示例 |
|------|------|------|
| 0 | secretStr（下单要用，URL 编码） | `yPBUSfvgH0aaWCg9%2F%2F...` |
| 1 | 预订按钮文字 | `预订` / `有` / `无` |
| 2 | 车次内部号 | `240000G10109` |
| 3 | **车次号** | `G101` |
| 4 | 始发站编码 | `TJP` |
| 5 | 终到站编码 | `SZQ` |
| 6 | 出发站编码 | `TJP` |
| 7 | 到达站编码 | `SZQ` |
| 8 | **出发时间** | `11:05` |
| 9 | **到达时间** | `21:38` |
| 10 | **历时** | `10:33` |
| 11 | 是否可买 | `Y` / `N` |
| 20 | 其他 gg | |
| 21 | 高级软卧 gr | |
| 23 | 软卧 rw | |
| 24 | 软座 rz | |
| 25 | 特等座 tz | |
| 26 | 无座 wz | |
| 28 | 硬卧 yw | |
| 29 | 硬座 yz | |
| 30 | 二等座 ze | |
| 31 | 一等座 zy | |
| 32 | 商务座 swz | |
| 33 | 动卧 srrb | |

**到达时间是次日怎么办**：字段 9 的时间只有 `HH:MM`，没有日期。
如果到达时间比出发时间早，说明是第二天到——工具会自动标 `next_day: true`，
文本输出里到达时间后面加 `+1`。

### 席位字段的值

| 值 | 含义 |
|----|------|
| `有` | 有票，但不限张数 |
| `无` | 没票 |
| `11` | 剩 11 张 |
| `>=10` | 至少 10 张 |
| 空字符串 | 这趟车没有这种席位 |

工具统一归一化成 `{"label": "二等座", "available": true, "count": 11, "raw": "11"}`，
`count` 为 `None` 表示「有但不知道多少张」。

## 三、网页版结果页（离线解析用）

保存下来的余票结果页（`fixtures/123061.html`）是另一套结构：

```html
<tr id="ticket_4f0000G8200G" class="bgc">
  <td colspan="4" width="370">
    <a title="查看;车站站次信息" class="number">G820</a>
    <strong class="start-s">出发站</strong>
    <strong class="end-s">到达站</strong>
    <strong class="start-t">09:35</strong>
    <strong class="color999">19:18</strong>
    <div class="ls" id="4f0000G8200G_ls"><strong>09:43</strong><span>到达天数</span></div>
  </td>
  <td class="t-num" id="SWZ_4f0000G8200G"><div>18</div></td>
  ...
</tr>
```

- 车次：`<a class="number">`
- 站名：`<strong class="start-s">` / `<strong class="end-s">`
- 时间：`<strong class="start-t">` / `<strong class="color999">`
- 历时：`<div class="ls">` 里的 `<strong>`
- 席位：`<td class="t-num" id="<席位代码>_<车次号>">`，席位代码在 id 的前半段

`--selftest` 就是拿这个页面验证解析逻辑的。

## 四、下单相关

抢票部分走浏览器（登录、选乘客、选座都要页面交互），涉及这些地址：

| 用途 | 地址 |
|------|------|
| 登录 | `https://kyfw.12306.cn/otn/login/init` |
| 查询页 | `https://kyfw.12306.cn/otn/leftTicket/init` |
| 确认订单 | `https://kyfw.12306.cn/otn/confirmPassenger/initDc` |

页面上的关键元素 id：

| id | 是什么 |
|----|--------|
| `username` / `password` | 登录输入框 |
| `query_ticket` | 查询按钮 |
| `normal_passenger_id` | 乘车人列表 `<ul>` |
| `submitOrder_id` | 提交订单按钮 |
| `qr_submit_id` | 确认选座按钮 |

**验证码必须人工过**：脚本会停在登录页一直等，直到 URL 变成
`.../otn/view/index.html` 才继续。所以 `--headless` 基本没法用。
