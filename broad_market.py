# -*- coding: utf-8 -*-
"""沪深交易所指定宽基ETF份额采集与系列聚合。

仅追踪固定代码白名单中的35只ETF。
保留两所原始份额及其单位，按亿份汇总。
分类完全依据ETF代码，不依赖基金简称或关键词。
"""

import io
import json
import math
import os
import re
import tempfile
import time
import xml.etree.ElementTree as ET
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
import zipfile

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
CACHE_PATH = os.path.join(DATA_DIR, "broad_etf_cache.json")

START_DATE = "2024-06-03"
MARKET_TZ = ZoneInfo("Asia/Shanghai")
EXCHANGE_UNITS = {"SSE": ("万份", 10_000), "SZSE": ("份", 100_000_000)}

# 历史基线采用仓库中各基金首次披露日，避免将尚未纳入的 ETF 计为缺失。
FIRST_DISCLOSURE = {
    "530000": "2024-09-13",
    "159338": "2024-10-14",
    "159351": "2024-10-14",
    "159352": "2024-10-14",
    "563220": "2024-10-15",
    "563360": "2024-10-15",
    "512050": "2024-11-15",
    "159361": "2024-11-18",
    "563800": "2024-11-18",
}

# 白名单或口径更新后递增版本号，触发历史数据重新采集
CLASSIFICATION_VERSION = 6
HISTORY_BATCH_SIZE = 20

# 四只深市 ETF 在上市前一日已出现在交易所份额报表中。
LISTING_DATES = {
    "159338": "2024-10-15",
    "159351": "2024-10-15",
    "159352": "2024-10-15",
    "159361": "2024-11-19",
}

SZSE_CALENDAR_URL = "https://www.szse.cn/api/report/exchange/onepersistenthour/monthList"
SSE_URL = "https://query.sse.com.cn/commonQuery.do"
SZSE_URL = "https://www.szse.cn/api/report/ShowReport"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.sse.com.cn/",
}

GROUPS = [
    {"id": "50", "name": "上证50", "color": "#f08c00"},
    {"id": "300", "name": "沪深300", "color": "#1098ad"},
    {"id": "500", "name": "中证500", "color": "#7950f2"},
    {"id": "1000", "name": "中证1000", "color": "#40a02b"},
    {"id": "A500", "name": "中证A500", "color": "#d6336c"},
    {"id": "STAR", "name": "科创宽基", "color": "#1c7ed6"},
    {"id": "CHINEXT", "name": "创业板", "color": "#e03131"},
]

GROUP_IDS = {g["id"] for g in GROUPS}


# ============================================================
# 一、固定代码白名单：共35只
# ============================================================

CODE_LISTS = {
    # 上证50：3只
    "50": [
        "510100",
        "510050",
        "530000",
    ],
    # 沪深300：6只
    "300": [
        "510300",
        "510330",
        "159919",
        "510310",
        "515330",
        "510360",
    ],
    # 中证500：3只
    "500": [
        "510500",
        "159922",
        "512500",
    ],
    # 中证1000：5只
    "1000": [
        "512100",
        "159845",
        "560010",
        "159629",
        "159633",
    ],
    # 中证A500：8只
    "A500": [
        "563360",
        "159352",
        "159361",
        "159338",
        "512050",
        "563800",
        "159351",
        "563220",
    ],
    # 科创宽基：5只
    "STAR": [
        "588080",
        "588050",
        "588000",
        "588060",
        "588220",
    ],
    # 创业板：5只
    "CHINEXT": [
        "159915",
        "159949",
        "159952",
        "159977",
        "159682",
    ],
}

EXPECTED_COUNTS = {
    "50": 3,
    "300": 6,
    "500": 3,
    "1000": 5,
    "A500": 8,
    "STAR": 5,
    "CHINEXT": 5,
}

EXPECTED_TOTAL = 35


def _build_code_map():
    """构建代码到系列的映射，并验证白名单。"""
    code_map = {}

    for group_id, codes in CODE_LISTS.items():
        if group_id not in GROUP_IDS:
            raise ValueError(f"白名单包含未知系列：{group_id}")

        if len(codes) != EXPECTED_COUNTS[group_id]:
            raise ValueError(
                f"{group_id}白名单数量错误："
                f"预期{EXPECTED_COUNTS[group_id]}，实际{len(codes)}"
            )

        for code in codes:
            norm_code = str(code).strip().zfill(6)
            if len(norm_code) != 6 or not norm_code.isdigit():
                raise ValueError(f"ETF代码格式错误：{code}")
            if norm_code in code_map:
                raise ValueError(f"ETF代码重复：{norm_code}")
            code_map[norm_code] = group_id

    if len(code_map) != EXPECTED_TOTAL:
        raise ValueError(
            f"白名单总数错误：预期{EXPECTED_TOTAL}，实际{len(code_map)}"
        )

    return code_map


CODE_TO_GROUP = _build_code_map()
ALL_CODES = set(CODE_TO_GROUP)


# ============================================================
# 二、ETF分类函数
# ============================================================

def classify(name=None, code=None):
    """仅根据ETF代码确定所属系列；白名单外返回 None。"""
    norm_code = str(code or "").strip().zfill(6)
    if len(norm_code) != 6 or not norm_code.isdigit():
        return None
    return CODE_TO_GROUP.get(norm_code)


# ============================================================
# 三、通用数据处理
# ============================================================

def _num(v):
    if v is None:
        return None
    try:
        value = float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def latest_closed_date():
    now = datetime.now(MARKET_TZ)
    return now.date() - timedelta(days=now.hour < 15)


def load_exchange_calendar(start, end, cached_months):
    """按深交所官方日历识别沪深共同交易日，缓存校验通过的月份。"""
    first_month = date.fromisoformat(start).replace(day=1)
    month = first_month
    months = []
    while month <= end:
        months.append(month)
        month += timedelta(days=monthrange(month.year, month.month)[1])

    def load_month(month):
        key = month.isoformat()[:7]
        try:
            response = requests.get(
                SZSE_CALENDAR_URL,
                params={"month": key},
                headers={**HEADERS, "Referer": "https://www.szse.cn/"},
                timeout=10,
            )
            response.raise_for_status()
            data = response.json()["data"]
            flags = {row["jyrq"]: str(row["jybz"]) for row in data}
            expected_dates = {f"{key}-{day:02d}" for day in range(1, monthrange(month.year, month.month)[1] + 1)}
            if len(data) != len(flags) or flags.keys() != expected_dates or set(flags.values()) - {"0", "1"}:
                raise ValueError("日期重复、不完整或交易标志无效")
            return key, sorted(day for day, flag in flags.items() if flag == "1"), None
        except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
            return key, None, str(exc)

    result = dict(cached_months)
    errors = []
    refresh = [month for month in months
               if month.isoformat()[:7] not in result or month == months[-1]]
    if refresh:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for key, days, error in pool.map(load_month, refresh):
                if error is None:
                    result[key] = days
                else:
                    errors.append(key)
                    print(f"[日历] {key}: {error}", flush=True)
    return result, errors


def _exchange(code):
    return "SZSE" if code.startswith("159") else "SSE"


def _share_record(code, name, exchange, day, value, fetched_at):
    unit, divisor = EXCHANGE_UNITS[exchange]
    return {
        "code": code,
        "name": name,
        "exchange": exchange,
        "group": CODE_TO_GROUP[code],
        "data_date": day,
        "fetched_at": fetched_at,
        "raw_shares": value,
        "raw_unit": unit,
        "shares_yi": value / divisor,
    }


def write_text_atomic(path, content):
    path = Path(path)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as temp:
        temp_path = Path(temp.name)
        try:
            temp.write(content)
            temp.close()
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)


def _request_json(url, params, referer=None):
    headers = dict(HEADERS)
    if referer:
        headers["Referer"] = referer

    last_err = None
    for attempt in range(4):
        try:
            resp = requests.get(
                url,
                params=params,
                headers=headers,
                timeout=25,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            last_err = exc
            time.sleep(0.6 * (attempt + 1))

    raise RuntimeError(str(last_err))


# ============================================================
# 四、上海证券交易所数据
# ============================================================

def _sse_date(day):
    js = _request_json(
        SSE_URL,
        {
            "isPagination": "true",
            "pageHelp.pageSize": "10000",
            "pageHelp.pageNo": "1",
            "STAT_DATE": day,
            "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L",
        },
        "https://www.sse.com.cn/",
    )

    rows = js.get("result") if isinstance(js, dict) else None
    if not isinstance(rows, list) or js.get("actionErrors") or js.get("fieldErrors"):
        raise ValueError("上交所报表缺少有效结果")
    page = js.get("pageHelp") or {}
    if int(page.get("total") or 0) > len(rows):
        raise ValueError("上交所报表分页未取全")

    out = {}
    fetched_at = datetime.now(MARKET_TZ).isoformat(timespec="seconds")
    for row in rows:
        if not isinstance(row, dict) or not {"SEC_CODE", "STAT_DATE", "TOT_VOL"} <= row.keys():
            raise ValueError("上交所报表缺少代码、数据日期或总份额字段")
        if _record_date(row["STAT_DATE"]) != day:
            raise ValueError(f"上交所报表数据日期与请求不一致：{row['STAT_DATE']}")
        code = str(row["SEC_CODE"]).strip()
        if code not in ALL_CODES or _exchange(code) != "SSE":
            continue
        shares = _num(row["TOT_VOL"])
        if code in out or shares is None:
            raise ValueError(f"上交所 {day} {code} 代码重复或份额无效")
        name = row.get("FUND_EXPANSION_ABBR") or row.get("SEC_NAME") or row.get("FUND_ABBR") or ""
        out[code] = _share_record(code, name, "SSE", day, shares, fetched_at)

    return out


# ============================================================
# 五、深圳证券交易所数据
# ============================================================

def _xlsx_column_index(cell_ref):
    letters = re.match(r"[A-Z]+", str(cell_ref or "").upper())
    if not letters:
        return 0
    value = 0
    for ch in letters.group(0):
        value = value * 26 + ord(ch) - ord("A") + 1
    return value - 1


def _xlsx_cell_value(cell, shared_strings):
    cell_type = cell.attrib.get("t", "")
    value_node = cell.find("{*}v")

    if cell_type == "inlineStr":
        node = cell.find(".//{*}t")
        return node.text.strip() if node is not None and node.text else ""

    if value_node is None or value_node.text is None:
        return ""

    value = value_node.text
    if cell_type == "s":
        try:
            return shared_strings[int(value)]
        except (ValueError, IndexError):
            return ""

    return str(value).strip()


def _read_szse_xlsx(content):
    if not content or not content.startswith(b"PK"):
        preview = (content or b"")[:160].decode("utf-8", errors="replace")
        raise RuntimeError("深交所返回内容不是有效XLSX文件：" + preview)

    ns = {"a": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}

    try:
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            names = set(zf.namelist())
            shared_strings = []
            if "xl/sharedStrings.xml" in names:
                root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for item in root.findall("a:si", ns):
                    shared_strings.append(
                        "".join(
                            node.text or ""
                            for node in item.findall(".//a:t", ns)
                        )
                    )

            sheet_path = "xl/worksheets/sheet1.xml"
            if sheet_path not in names:
                candidates = sorted(
                    n
                    for n in names
                    if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
                )
                if not candidates:
                    raise RuntimeError("XLSX中没有工作表")
                sheet_path = candidates[0]

            root = ET.fromstring(zf.read(sheet_path))
            rows = []

            for row_node in root.findall(".//a:sheetData/a:row", ns):
                cells = {}
                for cell in row_node.findall("a:c", ns):
                    idx = _xlsx_column_index(cell.attrib.get("r", ""))
                    cells[idx] = _xlsx_cell_value(cell, shared_strings)

                if cells:
                    max_idx = max(cells)
                    rows.append([cells.get(i, "") for i in range(max_idx + 1)])

            return rows

    except zipfile.BadZipFile as exc:
        raise RuntimeError("深交所XLSX文件损坏：" + str(exc))
    except ET.ParseError as exc:
        raise RuntimeError("深交所XLSX XML解析失败：" + str(exc))


def _szse_window(start, end):
    params = {
        "SHOWTYPE": "xlsx",
        "CATALOGID": "scsj_fund_jjgm",
        "TABKEY": "tab1",
        "txtStart": start,
        "txtEnd": end,
        "jjlb": "ETF",
        "random": str(time.time()),
    }

    headers = dict(HEADERS)
    headers["Referer"] = "https://www.szse.cn/market/fund/volume/etf/index.html"

    last_err = None
    for attempt in range(4):
        try:
            response = requests.get(
                SZSE_URL,
                params=params,
                headers=headers,
                timeout=45,
            )
            response.raise_for_status()

            rows = _read_szse_xlsx(response.content)
            if not rows:
                return []

            header = [
                re.sub(r"\s+", "", str(x)).replace("（", "(").replace("）", ")")
                for x in rows[0]
            ]
            columns = ("日期", "基金代码", "基金简称", "基金规模(份)")
            if any(header.count(column) != 1 for column in columns):
                raise ValueError(f"深交所报表表头或单位已变化：{header!r}")

            indices = [header.index(column) for column in columns]
            return [
                [row[i] if i < len(row) else "" for i in indices]
                for row in rows[1:] if any(row)
            ]

        except Exception as exc:
            last_err = exc
            if attempt < 3:
                time.sleep(0.8 * (attempt + 1))

    raise RuntimeError(str(last_err))


def _record_date(value):
    value = str(value).strip().replace("/", "-").replace(".", "-")
    if re.fullmatch(r"\d{8}", value):
        value = f"{value[:4]}-{value[4:6]}-{value[6:8]}"
    if value.isdigit() and 30000 <= int(value) <= 80000:
        return (date(1899, 12, 30) + timedelta(days=int(value))).isoformat()
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _szse_history(start, end):
    by_date = {}
    failed_ranges = []
    cur = date.fromisoformat(start)
    end_date = date.fromisoformat(end)
    while cur <= end_date:
        stop = min(cur + timedelta(days=89), end_date)
        first, last = cur.isoformat(), stop.isoformat()
        try:
            rows = _szse_window(first, last)
            fetched_at = datetime.now(MARKET_TZ).isoformat(timespec="seconds")
            window = {}
            invalid_days = {}
            for value_date, value_code, name, raw_shares in rows:
                code = str(value_code).strip().removesuffix(".0")
                day = _record_date(value_date)
                if not day or not first <= day <= last:
                    raise ValueError(f"深交所报表包含窗口外或无效日期：{value_date}")
                if code not in ALL_CODES or _exchange(code) != "SZSE":
                    continue
                day_rows = window.setdefault(day, {})
                shares = _num(raw_shares)
                if code in day_rows or shares is None:
                    invalid_days[day] = f"{code} 代码重复或份额无效"
                else:
                    day_rows[code] = _share_record(code, name, "SZSE", day, shares, fetched_at)
            by_date.update({day: rows for day, rows in window.items() if day not in invalid_days})
            failed_ranges.extend([day, day, reason] for day, reason in invalid_days.items())
        except Exception as exc:
            failed_ranges.append([first, last, str(exc)])

        cur = stop + timedelta(days=1)
        if cur <= end_date:
            time.sleep(0.35)

    return by_date, failed_ranges


def _expected_codes(day):
    return {code for code in ALL_CODES if day >= FIRST_DISCLOSURE.get(code, START_DATE)}


def _reclassify_cache(old_by_date):
    result = {}
    for day, rows in old_by_date.items():
        selected = {}
        for code, rec in rows.items():
            if code not in ALL_CODES or rec.get("exchange") != _exchange(code):
                continue
            if "shares_yi" in rec:
                selected[code] = {**rec, "group": CODE_TO_GROUP[code]}
                continue

            # 旧缓存字段名为 shares_10k，深市实际写入的是原始份数。
            value = _num(rec.get("shares_10k"))
            if value is not None:
                selected[code] = _share_record(
                    code, rec.get("name", ""), rec["exchange"], day, value, None
                )
        result[day] = selected
    return result


def history_backfill(dates, missing, queued, refresh):
    available = set(dates)
    ordered = list(dict.fromkeys([*(day for day in queued if day in available), *missing,
                                  *(dates if refresh else [])]))
    if not ordered:
        return ordered, []
    start = ordered[0]
    end = (date.fromisoformat(start) + timedelta(days=89)).isoformat()
    batch = [day for day in ordered if start <= day <= end][:HISTORY_BATCH_SIZE]
    return ordered, batch


def _fetch_share_batch(days, staged, by_date, errors):
    def sse_job(day):
        try:
            return day, _sse_date(day), None
        except Exception as exc:
            return day, {}, str(exc)

    print(f"开始采集宽基ETF份额，共 {len(days)} 个交易日。", flush=True)
    with ThreadPoolExecutor(max_workers=8 if len(days) > 8 else 4) as pool:
        for day, rows, error in pool.map(sse_job, days):
            staged.setdefault(day, {}).update(_reclassify_cache({day: rows})[day])
            if error:
                errors.append(f"SSE {day}: {error}")

    rows, failures = _szse_history(min(days), max(days))
    errors.extend(f"SZSE {start}~{end}: {reason}" for start, end, reason in failures)
    requested = set(days)
    for day, records in _reclassify_cache(rows).items():
        if day in requested:
            staged[day].update(records)

    for day in days:
        if _expected_codes(day) <= staged[day].keys():
            by_date[day] = staged.pop(day)


def sync_broad_market(force_full=False, trading_dates=()):
    os.makedirs(DATA_DIR, exist_ok=True)
    path = Path(CACHE_PATH)
    cache = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    by_date = _reclassify_cache(cache.get("by_date", {}))
    staged = _reclassify_cache(cache.get("pending_rows", {}))

    for day, rows in list(by_date.items()):
        if not _expected_codes(day) <= rows.keys():
            staged[day] = {**by_date.pop(day), **staged.get(day, {})}

    today = latest_closed_date()
    recent = (today - timedelta(days=8)).isoformat()
    calendar = sorted(
        day for day in set(trading_dates) | set(by_date) | set(staged) | set(cache.get("trading_dates", []))
        if START_DATE <= day <= today.isoformat()
    )
    recent_days = [day for day in calendar if day >= recent]
    older_days = [day for day in calendar if day < recent]
    full_in_progress = cache.get("history_full", False)
    start_full = cache.get("classification_version") != CLASSIFICATION_VERSION or (force_full and not full_in_progress)
    queue, batch = history_backfill(
        older_days, [day for day in older_days if day in staged or day not in by_date],
        cache.get("history_queue", []), start_full,
    )
    errors = []
    updated_at = datetime.now(MARKET_TZ).isoformat(timespec="seconds")

    def save_snapshot():
        result = {
            "classification_version": CLASSIFICATION_VERSION,
            "updated_at": updated_at,
            "start_date": min(by_date, default=START_DATE),
            "end_date": max(by_date, default=""),
            "by_date": dict(sorted(by_date.items())),
            "pending_rows": dict(sorted(staged.items())),
            "partial_dates": sorted(staged),
            "trading_dates": calendar,
            "history_queue": queue,
            "history_full": bool(queue and (start_full or full_in_progress)),
            "last_attempt": updated_at,
            "groups": GROUPS,
            "errors": errors[-30:],
            "source": "上海证券交易所、深圳证券交易所公开ETF份额披露",
        }
        write_text_atomic(path, json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return result

    if recent_days:
        _fetch_share_batch(recent_days, staged, by_date, errors)

    snapshot = save_snapshot()
    if batch:
        _fetch_share_batch(batch, staged, by_date, errors)
        attempted = set(batch)
        queue = [day for day in queue if day not in attempted] + [day for day in batch if day in staged]
        snapshot = save_snapshot()

    print(f"份额完整 {len(by_date)} 个交易日，待补 {len(staged)} 个交易日，"
          f"历史队列剩余 {len(queue)} 日。", flush=True)
    return snapshot


def _daily_changes(series):
    return [
        round(current - previous, 4) if current is not None and previous is not None else None
        for previous, current in zip([None] + series, series)
    ]


def build_broad_payload(cache, closes=None, trading_dates=()):
    closes = closes or {}
    published = _reclassify_cache(cache.get("by_date", {}))
    staged = cache.get("pending_rows", {})
    calendar = sorted(day for day in set(published) | set(staged) | set(trading_dates)
                      | set(cache.get("trading_dates", [])) if day >= START_DATE)
    shares_by_day = {}
    value_by_day = {}
    pending = []
    for day in calendar:
        expected = _expected_codes(day)
        rows = published.get(day, {})
        received = expected & staged.get(day, rows).keys()
        missing_shares = sorted(expected - received)
        listed = {code for code in expected if day >= LISTING_DATES.get(code, START_DATE)}
        prices = {code: _num(closes.get(code, {}).get(day)) for code in listed}
        missing_closes = sorted(code for code, price in prices.items() if not price)
        if expected <= rows.keys():
            shares_by_day[day] = {code: rows[code]["shares_yi"] for code in sorted(expected)}
            if not missing_closes:
                value_by_day[day] = {
                    code: shares_by_day[day][code] * prices[code] for code in sorted(listed)
                }
        if missing_shares or missing_closes:
            pending.append({
                "date": day,
                "expected_count": len(expected),
                "share_count": len(received),
                "missing_shares": missing_shares,
                "expected_close_count": len(listed),
                "close_count": len(listed) - len(missing_closes),
                "missing_closes": missing_closes,
            })

    latest = max(shares_by_day, default="")
    dates = [day for day in calendar if day <= latest]

    def totals(by_day, codes):
        values = [
            sum(by_day[day][code] for code in sorted(codes & by_day[day].keys()))
            if day in by_day and codes & by_day[day].keys() else None
            for day in dates
        ]
        return [round(value, 4) if value is not None else None for value in values]

    groups = []
    for group in GROUPS:
        codes = set(CODE_LISTS[group["id"]])
        series = totals(shares_by_day, codes)
        values = totals(value_by_day, codes)
        changes = _daily_changes(series)
        details = [
            {
                "code": code,
                "name": published[latest][code].get("name", ""),
                "exchange": published[latest][code]["exchange"],
                "shares": round(shares, 4),
            }
            for code, shares in shares_by_day.get(latest, {}).items() if code in codes
        ]
        groups.append({
            **group,
            "count": len(details),
            "series": series,
            "changes": changes,
            "latest": series[-1] if series else None,
            "change1": changes[-1] if changes else None,
            "market_value_series": values,
            "market_value_changes": _daily_changes(values),
            "details": sorted(details, key=lambda item: item["shares"], reverse=True),
        })

    total_series = totals(shares_by_day, ALL_CODES)
    total_changes = _daily_changes(total_series)
    values = totals(value_by_day, ALL_CODES)
    return {
        "dates": dates,
        "groups": groups,
        "total_series": total_series,
        "total_changes": total_changes,
        "total_latest": total_series[-1] if total_series else None,
        "total_change1": total_changes[-1] if total_changes else None,
        "market_value_series": values,
        "market_value_changes": _daily_changes(values),
        "market_value_date": max(value_by_day, default=""),
        "expected_total": EXPECTED_TOTAL,
        "observed_total": len(shares_by_day.get(latest, {})),
        "updated_at": cache.get("updated_at"),
        "source": cache.get("source"),
        "errors": cache.get("errors", []),
        "pending": pending,
        "backfill_remaining": len(cache.get("history_queue", [])),
        "start_date": dates[0] if dates else "",
        "end_date": latest,
        "note": "统计固定白名单中的宽基ETF。份额单位为亿份，场内市值单位为亿元。",
    }
