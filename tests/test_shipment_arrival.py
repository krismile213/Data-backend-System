# -*- coding: utf-8 -*-
"""test_shipment_arrival.py — 货件到货日期异常识别 + 人工登记（2026-12-10）

覆盖三件事：
  1. 运输方式口径（用户 2026-12-10 拍板）：墨西哥/美客多从海运改空运；
     seg_rules / seg_rules_shell / alerts 三处同源。
  2. date_issue()：audit 倒挂 / 未来日期 的识别（只标注不判定）。
  3. read_arrivals()：登记表读取（重复取最后、空日期跳过、缺文件不抛异常）；
     build_shipments 集成：命中登记 → 覆盖 arr 参与天数与判定，原填报保留对照。
"""
from datetime import date, datetime
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.category_rules import rules_for
from app.seg_rules import transport_mode as film_transport_mode
from app.seg_rules_shell import transport_mode as shell_transport_mode
from app.routers.alerts import transport_mode as alerts_transport_mode
from app.shipment_arrival import date_issue, read_arrivals
from app.shipment_arrival import _parse_date as parse_date


# ---------------------------------------------------------------------------
# 1) 运输方式口径（三处同源）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("fn", [film_transport_mode, shell_transport_mode, alerts_transport_mode])
@pytest.mark.parametrize("hub,exp_mode,exp_tgt,exp_cls", [
    ("东南亚菲律宾", "海运", 35, "海运"),
    ("亚马逊欧洲", "空运/卡航", 15, "空运"),
    ("亚马逊美国", "空运+海运", 35, "海运"),
    ("亚马逊加拿大", "海运", 35, "海运"),
    ("美客多墨西哥", "空运", 15, "空运"),   # 2026-12-10 改：旧版=海运35
    ("美客多巴西", "空运", 15, "空运"),
    ("亚马逊日本", "空运", 15, "空运"),
])
def test_transport_mode_20261210(fn, hub, exp_mode, exp_tgt, exp_cls):
    mode, tgt = fn(hub)
    assert (mode, tgt) == (exp_mode, exp_tgt), f"{fn.__module__} {hub}"


def test_transport_mode_sources_agree():
    hubs = ["东南亚菲律宾", "亚马逊欧洲", "亚马逊美国", "亚马逊加拿大",
            "美客多墨西哥", "亚马逊日本"]
    for h in hubs:
        assert film_transport_mode(h) == shell_transport_mode(h) == alerts_transport_mode(h), h


# ---------------------------------------------------------------------------
# 2) 日期异常识别
# ---------------------------------------------------------------------------
def test_date_issue_inverted_and_future():
    flag, reason = date_issue(date(2026, 12, 30), datetime(2026, 12, 1, 10, 58),
                              -28.5, today=date(2026, 12, 10))
    assert flag == "倒挂存疑+未来日期"
    assert "28.5" in reason and "12-30" in reason


def test_date_issue_normal():
    assert date_issue(date(2026, 11, 30), datetime(2026, 12, 1, 10, 58),
                      0.1, today=date(2026, 12, 10)) == ("", "")


def test_date_issue_no_arr():
    assert date_issue(None, None, None, today=date(2026, 12, 10)) == ("", "")


def test_date_issue_future_only():
    flag, _ = date_issue(date(2026, 12, 30), None, None, today=date(2026, 12, 10))
    assert flag == "未来日期"


# ---------------------------------------------------------------------------
# 3) 登记表读取
# ---------------------------------------------------------------------------
def test_parse_date_formats():
    assert parse_date("2026-11-30") == date(2026, 11, 30)
    assert parse_date("2026/11/30") == date(2026, 11, 30)
    assert parse_date(datetime(2026, 11, 30, 12, 0)) == date(2026, 11, 30)
    assert parse_date("not-a-date") is None


def test_read_arrivals_missing_file_no_raise(tmp_path):
    data, warns = read_arrivals(tmp_path / "missing.xlsx")
    assert data == {} and warns and "不存在" in warns[0]


def test_read_arrivals_dedupe_and_skip_empty(tmp_path):
    from openpyxl import Workbook
    p = tmp_path / "reg.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "到货登记"
    ws.append(["货件号", "真实到货日期", "登记人", "登记日期", "备注"])
    ws.append(["80666909", "2026-12-01", "甲", "2026-12-02", "旧值"])
    ws.append(["79402478", "", "", "", "空日期应跳过"])
    ws.append(["80666909", "2026-11-30", "乙", "2026-12-10", "新值覆盖"])
    wb.save(p)
    data, warns = read_arrivals(p)
    assert data["80666909"]["arr"] == date(2026, 11, 30)
    assert data["80666909"]["by"] == "乙"
    assert "79402478" not in data
    assert any("重复" in w for w in warns)


# ---------------------------------------------------------------------------
# 4) build_shipments 集成（合成最小 parts_docs，不依赖真实批次）
# ---------------------------------------------------------------------------
def _doc(raw, nodes=None):
    return {"raw": raw, "nodes": nodes or []}


def test_build_shipments_arrival_override(tmp_path):
    from app.routers.review import build_shipments
    parts = {
        "Part5": [_doc({"货件号": "80666909", "发往渠道仓库": "美客多墨西哥",
                        "发货日期": "2026-10-31"})],
        "Part8": [_doc({"货件号": "80666909", "渠道仓到货时间": "2026-12-30"})],
    }
    rs = rules_for("手机膜")
    # 不覆盖：填报 12-30 → 空运 15 天目标，60 天假超期
    base = build_shipments(parts, rs, arrivals={})
    it = base[0]
    assert it["arr"].date() == date(2026, 12, 30)
    assert "未来日期" in it["dateFlag"]   # 12-30 晚于今天 12-10 → 标存疑
    # 覆盖：登记 11-30 → 30 天，仍超空运 15 天，但假超期消失
    reg = {"80666909": {"arr": date(2026, 11, 30), "by": "用户"}}
    fixed = build_shipments(parts, rs, arrivals=reg)[0]
    assert fixed["arr"].date() == date(2026, 11, 30)
    assert fixed["arrReported"].date() == date(2026, 12, 30)
    assert fixed["arrRegistered"].date() == date(2026, 11, 30)
    assert fixed["days"] == 30
    assert fixed["mode"] == "空运" and fixed["target"] == 15
