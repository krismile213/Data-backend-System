# -*- coding: utf-8 -*-
"""
shipment_arrival.py — 货件「真实到货日期」人工登记 + 日期异常识别
================================================================
背景（2026-12-10 用户拍板）：
    货件 80666909（美客多墨西哥）Part8 表单「渠道仓到货时间」被填成 **2026-12-30**
    （未来日期，填报当日才 11-02；到货通知 audit 反而早在 12-01），真实到货 11-30。
    系统把 12-30 当真到货 → 60 天/假超期，还污染了环节耗时统计与预估完成。
    同批 79402478 同样倒挂 -28.5 天 —— 不是孤例，是**系统性填报错误**。

两条能力，互不冒充：
  1. **异常识别**（audit 轨只对照，不判定）：`date_issue()` 用 audit − 填报差 + 未来
     日期识别「填报日期存疑」，给标记供前端/日报高亮。判定仍只有系统轨一票。
  2. **人工登记真源**（改系统轨的**数据**，不是拿 audit 顶替）：
     `资产文件\\货件到货日期登记.xlsx` 的 `到货登记` 子表登记真实到货日期，
     命中货件号 → 覆盖填报日期参与所有计算；原填报值保留对照（arrReported）。

⚠️ 与 sku_note / sku_hold 一致：登记表是生成器之外的持久文件，日报每天幂等覆盖，
   手填内容不能写在日报里。读不到 → 空 dict + 提示，**绝不抛异常**。
   只认人工登记 —— 单据里没有可推导的结构化痕迹（已实测）。

表结构（表头从第 1 行起、最多扫 6 行；列名按**包含**匹配，容忍全角空格/大小写）：
    | 货件号 | 真实到货日期 | 登记人 | 登记日期 | 备注 |
  · 同一货件号多行 → 以最后一行为准（与换号表同口径）；
  · 真实到货日期支持 YYYY-MM-DD / YYYY/MM/DD / 日期单元格；
  · 日期为空的行跳过（只登记货件号不算数）。
"""
from __future__ import annotations

import os
import re
from datetime import date, datetime
from pathlib import Path

from .sku_alias import cell_str, pick_col

#: 登记表默认路径（env `SHIP_ARRIVAL_XLSX` 可覆盖：测试/多机部署用）
ARRIVAL_XLSX_DEFAULT = r"C:\Users\dell\Desktop\work-main\资产文件\货件到货日期登记.xlsx"
ARRIVAL_SHEET = "到货登记"
HDR_TRK_KEYS = ("货件号", "运单号", "tracking")
HDR_ARR_KEYS = ("真实到货", "实际到货", "到货日期", "到货时间")
HDR_BY_KEYS = ("登记人", "填报人", "经办人")
HDR_DATE_KEYS = ("登记日期", "登记时间")
HDR_NOTE_KEYS = ("备注", "说明", "原因")
MAX_HDR_SCAN = 6

TRK_RE = re.compile(r"^[A-Za-z0-9\-_]{4,}$")

DEFINITION = {
    "source": "货件到货日期登记.xlsx · 到货登记 子表",
    "effect": "命中货件号的真实到货日期覆盖 Part8 填报值，参与运输天数/判定/统计；原填报值保留对照",
    "why": "Part8 表单到货日期存在人工填错（未来日期/倒挂）——单据无可推导痕迹，只认人工登记真实值",
    "warning": "异常识别（audit 倒挂/未来日期）只做标注不参与判定；覆盖值是登记的真实业务日期，不是 audit 上报时间",
}


def resolve_arrival_path() -> Path:
    env = os.environ.get("SHIP_ARRIVAL_XLSX")
    return Path(env) if env else Path(ARRIVAL_XLSX_DEFAULT)


def _parse_date(v):
    """单元格/字符串 → date。解析不出返回 None（不抛异常）。"""
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip().replace("/", "-").replace("年", "-").replace("月", "-").replace("日", "")
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def read_arrivals(path=None) -> tuple:
    """读登记表 → ({货件号: {arr, by, date, note}}, warnings)。

    path 为空 → `resolve_arrival_path()`。文件/子表不存在或读失败 → 空 dict + 提示，
    **绝不抛异常**（登记表读写不该中断日报/复盘）。重复货件号以最后一行为准。
    """
    src = Path(path) if path else resolve_arrival_path()
    if not src.is_file():
        return {}, [f"ℹ 货件到货日期登记文件不存在：{src}（异常标注仍生效，无人工覆盖）"]
    try:
        from openpyxl import load_workbook
        wb = load_workbook(src, read_only=True, data_only=True)
    except Exception as e:                                  # noqa: BLE001
        return {}, [f"⚠ 货件到货日期登记表读取失败：{type(e).__name__}: {e}"]
    out, warns, seen = {}, [], set()
    try:
        if ARRIVAL_SHEET not in wb.sheetnames:
            return {}, [f"ℹ 『{ARRIVAL_SHEET}』子表不存在于 {src}"
                        f"（现有：{wb.sheetnames}）→ 无人工覆盖"]
        ws = wb[ARRIVAL_SHEET]
        hdr_row, ci = None, {}
        for i, vals in enumerate(ws.iter_rows(values_only=True), start=1):
            if hdr_row is None:
                if i > MAX_HDR_SCAN:
                    break
                c_trk = pick_col(vals, HDR_TRK_KEYS)
                if not c_trk:
                    continue
                label = cell_str(vals[c_trk - 1]).replace(" ", "").replace("\u3000", "")
                if len(label) > 8 or sum(1 for v in vals if cell_str(v)) < 2:
                    continue
                hdr_row = i
                ci = {"trk": c_trk, "arr": pick_col(vals, HDR_ARR_KEYS),
                      "by": pick_col(vals, HDR_BY_KEYS),
                      "date": pick_col(vals, HDR_DATE_KEYS),
                      "note": pick_col(vals, HDR_NOTE_KEYS)}
                continue

            def _cell(key, _v=vals):
                idx = ci.get(key)
                return _v[idx - 1] if (idx and idx - 1 < len(_v)) else None

            trk = cell_str(_cell("trk")).strip()
            arr = _parse_date(_cell("arr"))
            if not trk or arr is None or not TRK_RE.match(trk):
                continue
            row = {"arr": arr, "by": cell_str(_cell("by")),
                   "date": cell_str(_cell("date")),
                   "note": cell_str(_cell("note"))}
            if trk in seen:
                warns.append(f"⚠ 货件 {trk} 重复登记，以最后一行为准")
            seen.add(trk)
            out[trk] = row
        if hdr_row is None:
            warns.append(f"⚠ 『{ARRIVAL_SHEET}』前 {MAX_HDR_SCAN} 行未找到含『货件号』的表头行")
    finally:
        try:
            wb.close()
        except Exception:                                   # noqa: BLE001
            pass
    return out, warns


def date_issue(arr, arr_audit, gap, today=None):
    """日期异常识别（audit 只对照，不改判定）。

    返回 (flag, reason)：
      flag   = ""（无异常）/ "倒挂存疑" / "未来日期" / "倒挂存疑+未来日期"
      reason = 给人看的短说明（含 audit 差与填报日）
    arr       : 系统填报的到货日期（date/datetime/None）
    arr_audit : audit 上报时间（date/datetime/None，仅用于说明，不参与判断分支）
    gap       : audit − 系统（天，dual_track.ship_gap 的产物）
    today     : 注入的今天（测试用），缺省本地今天
    """
    if arr is None:
        return "", ""
    today = today or date.today()
    if isinstance(today, datetime):
        today = today.date()
    flags, parts = [], []
    if isinstance(gap, (int, float)) and gap <= -1:
        flags.append("倒挂存疑")
        parts.append(f"audit 早于填报 {abs(gap):g} 天")
    arr_d = arr.date() if isinstance(arr, datetime) else arr
    if arr_d > today:
        flags.append("未来日期")
        parts.append(f"填报 {arr_d.isoformat()} 晚于今天")
    if not flags:
        return "", ""
    return "+".join(dict.fromkeys(flags)), "；".join(parts)


def arrival_count(overrides: dict | None) -> int:
    return len(overrides or {})


# ---------------------------------------------------------------------------
# 带指纹缓存的读取入口 —— build_shipments 多处调用，别每次都开一遍 xlsx
# ---------------------------------------------------------------------------
_CACHE: dict = {"path": None, "mtime": None, "data": {}, "warns": []}


def get_arrivals() -> tuple:
    """带 mtime 指纹缓存的 read_arrivals()。登记表一改，下次调用自动重读。

    返回 (overrides, warnings)。读失败也进缓存（空 dict），不反复刷同一条告警。
    """
    src = resolve_arrival_path()
    try:
        mtime = src.stat().st_mtime_ns if src.is_file() else None
    except OSError:
        mtime = None
    if _CACHE["path"] == str(src) and _CACHE["mtime"] == mtime:
        return _CACHE["data"], _CACHE["warns"]
    data, warns = read_arrivals()
    _CACHE.update({"path": str(src), "mtime": mtime, "data": data, "warns": warns})
    return data, warns
