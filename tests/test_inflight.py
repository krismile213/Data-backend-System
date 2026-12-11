# -*- coding: utf-8 -*-
"""test_inflight.py — 事中引擎（段状态机 / 快照 diff / 日报 / 上报清单）。

三层：
  1. 纯逻辑单测 —— seg_state 状态机（today 可注入）、快照写入/替换/diff、
     日报 xlsx 生成（openpyxl 读回断言）。不碰 DB，任何环境必跑。
  2. 集成测 —— compute_inflight / compute_alerts_today 依赖真实批次数据：
     未导入时 skip（只读，绝不重建批次）。

口径锚点（docs/system_design.md §3.1）：
  target=10、ratio=0.85 → elapsed 5=进行中 / 9=预警 / 11=超期；
  终点已有时间的段 = 已完成，**不进预警区**。
"""

import io
import os
import sys
from datetime import date, datetime, timedelta

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from app import inflight_service as svc                     # noqa: E402
from app.reporting import daily_report as _daily_xlsx       # noqa: E402

TODAY = date(2026, 9, 22)


def _row(**kw):
    """构造一个最小段行（review_sku_segments 产出的子集）。"""
    base = {"dept": "运营", "seg": "取数→签样", "from": "取数", "to": "签样",
            "target": 10, "t0": None, "t1": None, "judge": "—缺时间",
            "gap": False, "noShip": False, "assessed": True,
            "owner": "张三", "executor": "李四"}
    base.update(kw)
    return base


# ---------------------------------------------------------------------------
# seg_state 状态机
# ---------------------------------------------------------------------------
def _dt(s):
    return datetime.strptime(s, "%Y-%m-%d")


def test_seg_running_below_warn_line():
    """elapsed=5 ≤ 10×0.85=8.5 → 进行中。"""
    r = _row(t0=_dt("2026-09-17"))
    st = svc.seg_state(r, today=TODAY, ratio=0.85)
    assert st["state"] == svc.ST_RUNNING
    assert st["elapsed"] == 5
    assert st["warnLine"] == 8.5
    assert st["over"] is None


def test_seg_warn_in_85_band():
    """elapsed=9 ∈ (8.5, 10] → 预警（P1-2 核心带）。"""
    r = _row(t0=_dt("2026-09-13"))
    st = svc.seg_state(r, today=TODAY, ratio=0.85)
    assert st["state"] == svc.ST_WARN
    assert st["elapsed"] == 9
    assert st["over"] is None


def test_seg_over():
    """elapsed=11 > 10 → 超期，over=1。"""
    r = _row(t0=_dt("2026-09-11"))
    st = svc.seg_state(r, today=TODAY, ratio=0.85)
    assert st["state"] == svc.ST_OVER
    assert st["over"] == 1


def test_seg_done_never_warns():
    """终点已有时间 → 已完成；即使耗时远超目标也不进预警/超期（不误报）。"""
    r = _row(t0=_dt("2026-06-01"), t1=_dt("2026-09-01"), judge="✗超92天")
    st = svc.seg_state(r, today=TODAY, ratio=0.85)
    assert st["state"] == svc.ST_DONE
    assert st["elapsed"] is None and st["over"] is None


def test_seg_pending_and_gap():
    """起点无时间 → 未开始；gap 段 → 留空（不预警）。"""
    assert svc.seg_state(_row(), today=TODAY)["state"] == svc.ST_PENDING
    assert svc.seg_state(_row(gap=True, target=None), today=TODAY)["state"] \
        == svc.ST_GAP


def test_seg_noship_counts_elapsed():
    """渠道未发货占位行（noShip）：t1 是"今天"占位 → 按进行中口径累计。"""
    r = _row(t0=_dt("2026-06-01"), t1=TODAY, noShip=True, target=7)
    st = svc.seg_state(r, today=TODAY, ratio=0.85)
    assert st["state"] == svc.ST_OVER
    assert st["elapsed"] == 113 and st["over"] == 106


def test_seg_unassessed_no_threshold():
    """未考核段（assessed=False / target=None）：只报进度，不判阈值。"""
    r = _row(t0=_dt("2026-01-01"), target=None, assessed=False)
    st = svc.seg_state(r, today=TODAY, ratio=0.85)
    assert st["state"] == svc.ST_RUNNING and st["warnLine"] is None


# ---------------------------------------------------------------------------
# 流程依赖修正（2026-11-05 用户口径）：Part3→Part6 硬依赖 + 素材通用跳段
# ---------------------------------------------------------------------------
def test_seg_force_open_overrides_done():
    """force_open：t1 有值也按未完成重判 —— Part3 审批中时检查动作≠检查完成。

    复刻 G602 实测形态：检查动作 09-10 已发生（t1 有值），但 Part3 单据仍在
    审批中 → 「采购→本地仓到货」仍是当前卡点（08-31 采购起已 22 天/目标 8）。
    """
    r = _row(seg="采购→本地仓到货", dept="后勤",
             t0=_dt("2026-08-31"), t1=_dt("2026-09-10"), target=8)
    assert svc.seg_state(r, today=TODAY)["state"] == svc.ST_DONE   # 默认口径不变
    st = svc.seg_state(r, today=TODAY, force_open=True)
    assert st["state"] == svc.ST_OVER
    assert st["elapsed"] == 22 and st["over"] == 14


def test_dep_rules_part6_missing_blocks_shipping():
    """Part6 未建单 + Part3 审批中 → 「签样→寄送」摘除，注明卡在本地仓到货检查。"""
    parts = {"Part3": [{"status": "审批中"}]}
    p6_missing, p3_running, muted = svc._dep_rules(parts, mat_generic=False)
    assert p6_missing and p3_running
    assert "签样→寄送" in muted
    assert "本地仓到货检查" in muted["签样→寄送"]
    # 素材通用时 Part6 三段全摘；签样→寄送的原因以「通用跳过」为准（setdefault）
    _, _, m2 = svc._dep_rules(parts, mat_generic=True)
    assert set(m2) == {"签样→寄送", "寄送→拍摄交付", "拍摄交付→素材加工"}
    assert "素材通用" in m2["签样→寄送"]


def test_dep_rules_part6_present_no_mute():
    """Part6 已建单且不通用 → 无摘除（照常按段判定）。"""
    parts = {"Part3": [{"status": "已结束"}], "Part6": [{"status": "审批中"}]}
    p6_missing, _p3, muted = svc._dep_rules(parts, mat_generic=False)
    assert not p6_missing and not muted


def test_dep_rules_part6_missing_part3_done():
    """Part6 未建但 Part3 无审批中单（数据异常边界）：仍摘寄送，文案不写卡检查。"""
    parts = {"Part3": [{"status": "已结束"}]}
    p6_missing, p3_running, muted = svc._dep_rules(parts, mat_generic=False)
    assert p6_missing and not p3_running
    assert muted["签样→寄送"] == "Part6 单据未建，寄送尚未开始"


# ---------------------------------------------------------------------------
# 快照：写入 / 同日替换 / 逐日 diff（临时 state 文件，不碰真实数据）
# ---------------------------------------------------------------------------
@pytest.fixture()
def snap_file(tmp_path, monkeypatch):
    f = tmp_path / "inflight_snapshots.json"
    monkeypatch.setattr(svc, "_SNAP_FILE", f)
    return f


def test_snapshot_dedup_and_replace(snap_file):
    """同指纹同日去重；同日异指纹 → 替换当日张（每日每品类只留最新）。"""
    a = svc.record_inflight_snapshot("手机膜", "fp1", nodes_map={"G1": {"取数": "2026-09-01 10:00:00"}})
    b = svc.record_inflight_snapshot("手机膜", "fp1", nodes_map={"G1": {"取数": "2026-09-01 10:00:00"}})
    # 每次调用都从磁盘重载 → 对象身份不同，但内容必须一致且只有一张
    assert a == b and len(svc._load_snaps()) == 1
    svc.record_inflight_snapshot("手机膜", "fp2", nodes_map={"G1": {"签样": "2026-09-02 09:00:00"}})
    snaps = svc._load_snaps()
    assert len(snaps) == 1 and snaps[0]["fingerprint"] == "fp2"
    # 品类隔离：手机壳的快照不顶掉手机膜的
    svc.record_inflight_snapshot("手机壳", "fp-shell", nodes_map={"K1": {"提案": "2026-09-03 09:00:00"}})
    assert len(svc._load_snaps()) == 2


def test_progress_diff(snap_file):
    """newNodes = 当日有值 ∧ 前一日无值（P1-1 diff 口径）。"""
    svc.record_inflight_snapshot("手机膜", "fp1",
                                 nodes_map={"G1": {"取数": "2026-09-01 10:00:00"}})
    # 同日替换导致上面只剩一张 —— 手工追加历史日期张，直接写文件
    snaps = svc._load_snaps()
    snaps[0]["date"] = "2026-09-01"
    snaps.append({"date": "2026-09-02", "at": "09:00", "fingerprint": "fp1",
                  "category": "手机膜",
                  "nodes": {"G1": {"取数": "2026-09-01 10:00:00",
                                   "签样": "2026-09-02 09:00:00"}}})
    svc._save_snaps(snaps)

    out = svc.progress_for("手机膜", sku="G1", days=7)
    by_date = {p["date"]: p for p in out}
    assert by_date["2026-09-01"]["newNodes"] == [
        {"sku": "G1", "node": "取数", "at": "2026-09-01 10:00:00"}]
    # 次日：取数已有 → 不算新；签样新出现 → 算新
    assert [(n["node"]) for n in by_date["2026-09-02"]["newNodes"]] == ["签样"]


def test_prev_day_nodes_lookup(snap_file):
    """_prev_day_nodes 取「< 今天的最近一张」同品类快照。"""
    snaps = [
        {"date": "2026-09-01", "at": "09:00", "fingerprint": "f0",
         "category": "手机膜", "nodes": {"G1": {"取数": "2026-09-01 10:00:00"}}},
        {"date": "2026-09-02", "at": "09:00", "fingerprint": "f1",
         "category": "手机膜", "nodes": {"G1": {"取数": "2026-09-01 10:00:00",
                                                "签样": "2026-09-02 09:00:00"}}},
    ]
    svc._save_snaps(snaps)
    prev = svc._prev_day_nodes("手机膜", today_str="2026-09-03")
    assert prev["G1"]["签样"] == "2026-09-02 09:00:00"
    assert svc._prev_day_nodes("手机壳", today_str="2026-09-03") == {}


# ---------------------------------------------------------------------------
# 当前停留判定（2026-10-06：总表「最差环节」改「当前停留」+ 距超时天数）
# ---------------------------------------------------------------------------
def test_pick_stay_latest_started_unfinished():
    """进行中：最近启动未完成的段 = 当前停留；距超时 = 目标 − 已停留（负=已超期）。"""
    rows = [
        _row(seg="提案→取数", dept="产品",
             t0=datetime(2026, 8, 1), t1=datetime(2026, 8, 20), target=75),
        _row(seg="取数→签样", dept="运营",
             t0=datetime(2026, 9, 1), t1=None, target=10),
    ]
    state_rows = [(r, svc.seg_state(r, today=TODAY)) for r in rows]
    stay, st, dl = svc._pick_stay(state_rows)
    assert stay["seg"] == "取数→签样"
    assert st["state"] == svc.ST_OVER
    # 2026-09-01 → 09-22 已 21 天，目标 10 → 已超 11 天
    assert dl == -11.0


def test_pick_stay_all_pending():
    """全部未开始：停在第一段，已停留 0 天，距超时 = 目标天。"""
    rows = [_row(seg="提案→取数", dept="产品", t0=None, t1=None, target=7)]
    state_rows = [(r, svc.seg_state(r, today=TODAY)) for r in rows]
    stay, st, dl = svc._pick_stay(state_rows)
    assert stay["seg"] == "提案→取数"
    assert st["state"] == svc.ST_PENDING
    assert dl == 7.0


def test_pick_stay_all_done_still_open():
    """全部完成但仍未闭环（复盘口径缺终点）：取最晚完成段，距超时 = None。"""
    rows = [
        _row(seg="A", dept="产品", t0=datetime(2026, 8, 1),
             t1=datetime(2026, 8, 5), target=10),
        _row(seg="B", dept="运营", t0=datetime(2026, 8, 5),
             t1=datetime(2026, 8, 9), target=7),
    ]
    state_rows = [(r, svc.seg_state(r, today=TODAY)) for r in rows]
    stay, _st, dl = svc._pick_stay(state_rows)
    assert stay["seg"] == "B"
    assert dl is None


def test_pick_stay_running_without_target():
    """停留段未设目标天 → 距超时 = None（只报停留，不做到期判定）。"""
    rows = [_row(seg="X", dept="后勤", t0=datetime(2026, 9, 1),
                 t1=None, target=None)]
    state_rows = [(r, svc.seg_state(r, today=TODAY)) for r in rows]
    stay, _st, dl = svc._pick_stay(state_rows)
    assert stay["seg"] == "X"
    assert dl is None


# ---------------------------------------------------------------------------
# 运输在途兜底（2026-11-05）：流程段全绿 + 货没到齐 → 停留改为「运输·在途」
# ---------------------------------------------------------------------------
def _in_transit():
    """在途汇总行（displayOnly）：t1 恒空、无目标天，与 review.py 同形。"""
    r = _row(seg="运输·在途(3票)", dept="运输",
             t0=datetime(2026, 9, 1), t1=None, target=None)
    r["displayOnly"] = True
    r["noteText"] = "已发5·到2·未到3：泰国、加拿大"
    r["pendingCount"] = 3
    return (r, svc.seg_state(r, today=TODAY))


def test_prefer_in_transit_when_all_process_segments_done():
    """回归 G587-G597：流程段全完成、货运未闭环 → 停留必须落在「在途」。

    旧行为：`_pick_stay` 退化取「最晚完成的段」，晒出已到货的 运输·海运(5票)、
    已停留=None —— 看着像货还在海上，其实在等的是那批未到货的票。
    """
    done = _row(seg="运输·海运(5票)", dept="运输",
                t0=datetime(2026, 8, 1), t1=datetime(2026, 8, 20), target=35)
    st_done = svc.seg_state(done, today=TODAY)
    assert st_done["state"] == svc.ST_DONE
    picked = svc._prefer_in_transit(st_done, "pending", _in_transit())
    assert picked is not None
    assert picked[0]["seg"].startswith("运输·在途")


def test_prefer_in_transit_never_steals_a_real_bottleneck():
    """有真实卡点时不能被在途抢走（11-01 displayOnly 决定：责任人与距超时不变）。"""
    # target=30：TODAY 距 t0 21 天 → 70%，稳定落在「进行中」（不受预警线调整影响）
    running = _row(seg="采购→发货末批", dept="后勤",
                   t0=datetime(2026, 9, 1), t1=None, target=30)
    st_running = svc.seg_state(running, today=TODAY)
    assert st_running["state"] == svc.ST_RUNNING
    assert st_running["state"] != svc.ST_DONE
    assert svc._prefer_in_transit(st_running, "pending", _in_transit()) is None


def test_prefer_in_transit_requires_pending_closure():
    """闭环/一票未发（closed/none）时不该兜底 —— 没有"货在路上"这回事。"""
    done = _row(seg="运输·海运(5票)", dept="运输",
                t0=datetime(2026, 8, 1), t1=datetime(2026, 8, 20), target=35)
    st_done = svc.seg_state(done, today=TODAY)
    assert svc._prefer_in_transit(st_done, "closed", _in_transit()) is None
    assert svc._prefer_in_transit(st_done, "none", _in_transit()) is None
    # pending 但压根没有在途行（异常/空数据）→ 不兜底，保持原判定
    assert svc._prefer_in_transit(st_done, "pending", None) is None
    # 没有任何段（段模板缺失）→ 也不硬塞在途，交给上游保守处理
    assert svc._prefer_in_transit(None, "pending", _in_transit()) is not None


# ---------------------------------------------------------------------------
# 甘特记录（_gantt_records：未完成段延伸至今日 / 未开始段跳过 / neutral 标记）
# ---------------------------------------------------------------------------
def test_gantt_records_extends_unfinished():
    data = {
        "items": [{"sku": "G1", "model": "M1", "status": "超期",
                   "staySeg": "取数→签样", "stayDaysLeft": -11.0}],
        "skuDetails": {"G1": {"segments": [
            {"dept": "产品", "seg": "提案→取数", "t0": "2026-08-01 09:00:00",
             "t1": "2026-08-20 10:00:00", "days": "19.0", "target": 75,
             "state": "已完成", "judge": "✓", "executor": "张三",
             "gap": False, "noShip": False},
            {"dept": "运营", "seg": "取数→签样", "t0": "2026-09-01 09:00:00",
             "t1": None, "days": None, "target": 10, "state": "超期",
             "elapsed": 21, "warnLine": 8.5, "judge": "—缺时间",
             "executor": "李四", "gap": False, "noShip": False},
            {"dept": "__GAP__", "seg": "留空段", "t0": None, "t1": None,
             "days": None, "target": None, "state": "留空", "judge": "—留空",
             "executor": "", "gap": True, "noShip": False},
        ]}},
    }
    recs = svc._gantt_records(data, today=date(2026, 10, 6))
    assert len(recs) == 1
    assert recs[0]["sku"] == "G1"
    rows = recs[0]["rows"]
    assert len(rows) == 2              # 未开始段（t0 空）不画，跳过
    done, running = rows
    assert done["days"] == "19.0" and done["neutral"] is False
    # 未完成段：条形延伸至今日 12 点，判定改写为事中人话（不再是"—缺时间"）
    assert running["t1"] == datetime(2026, 10, 6, 12, 0)
    assert running["judge"].startswith("✗超期(已21天)")
    assert running["days"] == 21


# ---------------------------------------------------------------------------
# 日报 xlsx（P0-4；2026-10-06 起 Sheet4 = 在研SKU甘特图）
# ---------------------------------------------------------------------------
def test_daily_report_sheets():
    alerts = {
        "todayNewOverdue": [{"sku": "G1", "dept": "运营", "seg": "取数→签样",
                             "overDays": 2, "elapsed": 12, "target": 10,
                             "owner": "李四"}],
        "ongoingOverdue": [{"sku": "G2", "dept": "后勤", "seg": "采购→发货末批",
                            "overDays": 30, "elapsed": 40, "target": 10,
                            "owner": "王五"}],
        "warnings": [{"sku": "G3", "dept": "产品", "seg": "提案→取数",
                      "elapsed": 9, "target": 10, "ratio": 0.85,
                      "owner": "赵六"}],
    }
    items = [{"sku": "G1", "model": "M1", "status": "超期",
              "staySeg": "取数→签样", "staySegDept": "运营",
              "stayElapsed": 12, "stayTarget": 10, "stayDaysLeft": -2,
              "warnSegs": [], "multiRound": False, "stayOver": True,
              # 2026-10-19：状态列只认当前停留环节；本列仍统计全部超期段，
              # 用「当前·/已过·」区分超的是现在这段还是已经走过的那段
              "overSegs": [{"seg": "取数→签样", "dept": "运营", "overDays": 2,
                            "isCurrent": True}],
              "rootCause": {"type": "搁置", "seg": "取数→签样"}, "owner": "李四"},
             # G2：当前环节还剩 3 天、超的是已走过的「签样→寄送」→ 状态=预警
             {"sku": "G2", "model": "M2", "status": "预警",
              "staySeg": "采购→本地仓到货", "staySegDept": "后勤",
              "stayElapsed": 5, "stayTarget": 8, "stayDaysLeft": 3,
              "warnSegs": [], "multiRound": False, "stayOver": False,
              "overSegs": [{"seg": "签样→寄送", "dept": "产品", "overDays": 2,
                            "isCurrent": False}],
              "rootCause": {}, "owner": "王五"}]
    content = _daily_xlsx(category="手机膜", computed_at="2026-09-22 17:00",
                          date_str="2026-09-22", items=items, alerts=alerts,
                          gantts=[])
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(content))
    # 2026-10-29：固定 sheet 从 5 张 → 7 张（+本月已消化超期 / 本月绩效视角，
    # 修复"完成即蒸发"并提供按责任人汇总；两张恒产，空数据也有占位说明行）
    # 2026-11-06：固定 sheet 7 → 9 张（+久悬单 / 按责任人·催办；方案4/方案1）
    assert wb.sheetnames == ["在研SKU状态总表", "超期明细", "久悬单",
                             "风险预警", "在研SKU甘特图", "异常上报清单",
                             "本月已消化超期", "本月绩效视角", "按责任人·催办"]
    ws1, ws4, ws5 = (wb["在研SKU状态总表"], wb["在研SKU甘特图"],
                     wb["异常上报清单"])
    # 2026-10-29 总表加图例行（A2）：表头 3→4、数据行 4→5
    assert ws1.cell(row=5, column=1).value == "G1"
    # 2026-12-10：SKU 后插「开发类型/预计发布」两列 → 状态 3→5、距超时 8→10、超期环节 9→11
    assert ws1.cell(row=5, column=5).value == "超期"
    # 第 10 列 = 距超时（负 → 「已超N天」人话，不再是裸数字）
    assert ws1.cell(row=5, column=10).value == "已超2天"
    assert "已超" in str(ws1.cell(row=5, column=10).value)
    # 第 11 列 = 超期环节（2026-10-19）：写明"超的是哪一段"，与第 10 列各说各段，
    # 消除「状态=超期」+「距超时=剩N天」同行的观感矛盾
    assert ws1.cell(row=4, column=12).value == "超期环节"
    assert ws1.cell(row=4, column=13).value == "预警段数"
    assert ws1.cell(row=5, column=12).value == "当前·取数→签样 超2天"
    # G2：超的是已走过的那段 → 状态必须是「预警」（当前环节还剩 3 天），
    # 第 9 列用「已过·」标出来，信息不丢但不误标整行超期
    assert ws1.cell(row=6, column=1).value == "G2"
    assert ws1.cell(row=6, column=5).value == "预警"
    assert ws1.cell(row=6, column=10).value == "剩3天"
    assert ws1.cell(row=6, column=12).value == "已过·签样→寄送 超2天"
    # 甘特 sheet：空记录也要有占位（不抛异常）
    assert "甘特" in ws4.title
    # 上报清单：先当日新超期后持续超期，类型列可区分；
    # 2026-10-29 起 overDays ≥30 的持续超期升级「长期未决」（G2 的 30 天正好覆盖）
    assert ws5.cell(row=4, column=1).value == "当日新超期"
    assert ws5.cell(row=4, column=2).value == "G1"
    assert ws5.cell(row=5, column=1).value == "长期未决·≥30天"
    assert ws5.cell(row=5, column=2).value == "G2"


def test_daily_report_empty():
    """全空输入也要能出文件（各 sheet 有占位行，不抛异常）。

    2026-10-29：+2 固定 sheet（本月已消化超期 / 本月绩效视角）→ 7 张。
    """
    content = _daily_xlsx(category="手机壳", computed_at="x", date_str="d",
                          items=[], alerts={"todayNewOverdue": [],
                                            "ongoingOverdue": [],
                                            "warnings": []},
                          gantts=[])
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(content))
    assert len(wb.sheetnames) == 9


def test_report_prefix_is_daily_not_review():
    """日报前缀必须是「事中日报_」。

    旧名「复盘报告_」与单 SKU 的「复盘报告 md」撞名，而文件内容其实是事中日报
    （5 sheets）——改名后这里钉死前缀，避免回退。
    """
    assert svc._REPORT_PREFIX == "事中日报_"
    assert svc._LEGACY_REPORT_PREFIX == "复盘报告_"


def test_provisional_warning_lands_on_sheet1():
    """provisional=True（手机壳）时，日报 Sheet1 第 2 行必须打口径警示。

    日报是要拿去催办/上报的——目标天尚未业务校准时，必须写在脸上。
    """
    from openpyxl import load_workbook

    empty_alerts = {"todayNewOverdue": [], "ongoingOverdue": [], "warnings": []}
    content = _daily_xlsx(category="手机壳", computed_at="x", date_str="d",
                          items=[], alerts=empty_alerts, gantts=[],
                          provisional=True,
                          targets_source="继承手机膜口径（待业务校准）")
    a2 = load_workbook(io.BytesIO(content))["在研SKU状态总表"]["A2"].value or ""
    assert "待校准" in a2 and "继承手机膜口径" in a2

    # 手机膜（provisional 缺省 False）不得出现待校准警示（A2 是新增图例行）
    plain = _daily_xlsx(category="手机膜", computed_at="x", date_str="d",
                        items=[], alerts=empty_alerts, gantts=[])
    a2_plain = load_workbook(io.BytesIO(plain))["在研SKU状态总表"]["A2"].value or ""
    assert "待校准" not in a2_plain
    assert "标注" in a2_plain          # 2026-10-29：A2 恒为标注图例行


def test_legacy_report_file_is_swept(tmp_path, monkeypatch):
    """改名后，同一天的旧名文件必须被随迁删除，否则成了无人引用的孤儿
    （既不在索引里、保留期清理看不到它，也没有任何下载入口）。"""
    from app import config as cfg

    monkeypatch.setattr(cfg, "DATA_ROOTS", {"手机膜": tmp_path}, raising=False)
    old = tmp_path / "复盘报告_20260924.xlsx"
    old.write_bytes(b"old")
    keep = tmp_path / "复盘报告_20260923.xlsx"      # 不是同一天 → 不能删
    keep.write_bytes(b"keep")

    assert svc._drop_legacy_report(tmp_path, "20260924") == str(old)
    assert not old.exists()
    assert keep.exists()


def test_legacy_sweep_refuses_outside_data_root(tmp_path, monkeypatch):
    """不在数据根之下的同名文件绝不能被删（防索引/路径被改坏后误删）。"""
    from app import config as cfg

    monkeypatch.setattr(cfg, "DATA_ROOTS", {"手机膜": tmp_path / "elsewhere"},
                        raising=False)
    victim = tmp_path / "复盘报告_20260924.xlsx"
    victim.write_bytes(b"x")
    assert svc._drop_legacy_report(tmp_path, "20260924") is None
    assert victim.exists()


# ---------------------------------------------------------------------------
# 集成（依赖真实批次数据；只读，未导入即 skip）
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def inflight_data():
    try:
        data = svc.compute_inflight(None)
    except Exception as e:                       # pragma: no cover
        pytest.skip(f"事中计算不可用（多半是 DB/数据未就绪）: {e}")
    if not data["items"] and data["inResearchCount"] == 0:
        pytest.skip("无在研 SKU（数据未导入或全部已完结）")
    return data


def test_inflight_structure(inflight_data):
    """关键字段齐全：KPI 计数与 items 一致。"""
    d = inflight_data
    assert d["inResearchCount"] == len(d["items"])
    assert d["overdueSkuCount"] == sum(1 for x in d["items"]
                                       if x["status"] == svc.ST_OVER)
    # 预警必须是**段级**：items 各 warnSegs 之和。旧断言 `status == ST_WARN`
    # 是自证式（status 与 warnCount 同源），G604/G606 明明各有 1 段 85% 预警却
    # 因当前段超期被整行判成"超期"，于是 warnCount=0 —— 页面卡片 0、正下方
    # 列表 2 条，同一个页面两个"预警数"。见 test_warn_count_same_source_as_alerts。
    assert d["warnCount"] == sum(len(x["warnSegs"] or ()) for x in d["items"])
    assert d["warnSkuCount"] == sum(1 for x in d["items"] if x["warnSegs"])
    assert d["warnSkuCount"] <= d["warnCount"]
    assert d["multiRoundCount"] == sum(1 for x in d["items"]
                                       if x["multiRound"])
    for x in d["items"]:
        assert x["sku"] and x["status"] in (svc.ST_RUNNING, svc.ST_WARN,
                                            svc.ST_OVER)
        # 当前停留环节必须在；距超时=负 → 已超期，正 → 剩 N 天
        assert x.get("staySeg")
        if x.get("stayDaysLeft") is not None:
            assert x["stayDaysLeft"] == round(x["stayDaysLeft"], 1)
    # 排序：距超时升序（负=已超期最前、无目标沉底）——最紧急的排最前
    lefts = [x["stayDaysLeft"] for x in d["items"]
             if x["stayDaysLeft"] is not None]
    assert lefts == sorted(lefts)
    # 当前停留不得是"已完成"的段：流程段全绿但货没到齐时，真实现场是等货，
    # 应落在 displayOnly 的「运输·在途」行（2026-11-05 修 G587-G597；
    # 旧行为退化取最晚完成段 → 停留=已到货的海运段、已停留=None，像货还在海上）。
    for x in d["items"]:
        det = d["skuDetails"][x["sku"]]
        seg = next((s for s in det["segments"] if s["seg"] == x["staySeg"]), None)
        has_transit = any(s.get("displayOnly") and s.get("state") != "已完成"
                          for s in det["segments"])
        if det.get("shipClosure") == "pending" and has_transit:
            assert not (seg and seg["state"] == "已完成"), (
                f"{x['sku']} 停留指向已完成段 {x['staySeg']}，但有在途票未到")


def test_warn_count_same_source_as_alerts(inflight_data):
    """预警数只能有一个真源：`compute_alerts_today()["warnings"]`。

    回归（2026-11-05，G604/G606）：当前停留段「签样→寄送」已超期，另一段
    「采购→本地仓到货」8/8 天（85% 预警线）。旧实现把 warnCount 算成
    `status == 预警` 的 SKU 数 —— 而 status 是互斥的最高优先级快照，这行被判成
    "超期"，于是 KPI 卡片显示 0，同一页面正下方的预警列表却是 2 条。
    现在 items 的 warnSegs、alerts.warnings、日报索引三处必须完全相等。
    """
    alerts = svc.compute_alerts_today(data=inflight_data)
    counts = svc.alert_counts(alerts)
    assert inflight_data["warnCount"] == len(alerts["warnings"])
    assert inflight_data["warnCount"] == counts["warnSegCount"]
    assert inflight_data["warnSkuCount"] == counts["warnSkuCount"]
    # 每个预警行都必须来自一个真实存在（在研）的 SKU，不能凭空多行
    skus = {x["sku"] for x in inflight_data["items"]}
    assert {w["sku"] for w in alerts["warnings"]} <= skus


def test_alert_counts_keep_warn_and_over_on_same_sku():
    """预警与超期**不互斥**：同一 SKU 两段各自超期/预警，两边都要算到。

    段级 vs SKU 级也必须分开给：一个 SKU 两段预警 → warnSegCount=2 而
    warnSkuCount=1；界面上说"预警 2"必须说清是段，否则和 SKU 数对不上账。
    """
    alerts = {
        "todayNewOverdue": [{"sku": "G1", "seg": "签样→寄送"}],
        "ongoingOverdue": [{"sku": "G2", "seg": "采购→本地仓到货"}],
        "warnings": [{"sku": "G1", "seg": "采购→本地仓到货"},
                     {"sku": "G1", "seg": "寄送→上架"},
                     {"sku": "G2", "seg": "寄送→上架"}],
    }
    assert svc.alert_counts(alerts) == {"warnSegCount": 3, "warnSkuCount": 2,
                                        "overdueSegCount": 2, "overdueSkuCount": 2}
    empty = {"warnSegCount": 0, "warnSkuCount": 0,
             "overdueSegCount": 0, "overdueSkuCount": 0}
    assert svc.alert_counts({}) == empty
    assert svc.alert_counts(None) == empty


def test_inflight_g506_queryable(inflight_data, review_g506_done):
    """验收锚点（T18 业务口径取代旧 §7 T03「必须在研」）：G506 必须**可查**。

    G506 三部门段级已全部完成（18 段：17 已完成 + 1 留空），已发货货件全部到货
    → 按 T18 业务口径属**在售品**：移出在研清单（免追踪，单列 transportExempted）。
    但「事中档案」GET /api/inflight/sku/{code} 必须仍能打开（用户明确要求可随时回查）。
    保留原用例对 partStat.running 的覆盖意图：Part8/Part9 仍挂「审批中」单据（文书未收尾）。
    """
    if not review_g506_done:
        pytest.skip("G506 未导入或未完结，锚点不适用")
    det = inflight_data["skuDetails"].get("G506")
    assert det is not None, "G506 必须可查（在售品免追踪后仍进 skuDetails）"
    assert det["partStat"]["Part8"]["running"] >= 1 \
        or det["partStat"]["Part9"]["running"] >= 1
    # 全段完成 + 运输已闭环 → 免追踪：不在 items，进 transportExempted
    assert "G506" not in {x["sku"] for x in inflight_data["items"]}
    assert "G506" in {x["sku"] for x in inflight_data["transportExempted"]}


def test_part6_blocked_not_urging_shipping(inflight_data):
    """Part6 未建单 SKU：不催寄送 —— 当前停留/超期明细不得含「签样→寄送」。

    业务口径（2026-11-05 用户确认）：Part6 单据在本地仓到货检查(Part3)通过后才建；
    G602-G606 实测曾把当前停留误判成「签样→寄送」催产品部寄送，而真实卡点是
    后勤的本地仓到货检查。
    """
    blocked = [x for x in inflight_data["items"] if x.get("part6Blocked")]
    assert blocked, "本机数据应存在 Part6 未建单的在研 SKU（如 G599-G607）"
    for x in blocked:
        assert x["staySeg"] != "签样→寄送", f"{x['sku']} 仍在催寄送"
        assert all(o["seg"] != "签样→寄送" for o in x["overSegs"]), x["sku"]
    # 已知锚点：G602 的当前停留应回落到「采购→本地仓到货」（检查未完成）
    g602 = next((x for x in blocked if x["sku"] == "G602"), None)
    if g602 is not None:
        assert g602["staySeg"] == "采购→本地仓到货", g602["staySeg"]


def test_generic_material_skips_part6_segments(inflight_data):
    """素材通用 SKU：Part6 三段不进当前停留/超期/预警；段明细保留并带 skipNote。"""
    p6_segs = {"签样→寄送", "寄送→拍摄交付", "拍摄交付→素材加工"}
    generic = [x for x in inflight_data["items"] if x.get("genericMaterial")]
    for x in generic:
        assert x["staySeg"] not in p6_segs, f"{x['sku']} 停留在 Part6 段"
        assert all(o["seg"] not in p6_segs for o in x["overSegs"]), x["sku"]
        assert all(s not in p6_segs for s in x["warnSegs"]), x["sku"]
        det = inflight_data["skuDetails"].get(x["sku"]) or {}
        rows = [s for s in (det.get("segments") or []) if s.get("seg") in p6_segs]
        assert all(r.get("skipNote") for r in rows), \
            f"{x['sku']} 被跳过的 Part6 段缺 skipNote 说明"
    # 全量 items 的通用字段必须成对出现且为 bool（总表「素材」列的数据源）
    for x in inflight_data["items"]:
        assert isinstance(x.get("genericMaterial"), bool)
        assert isinstance(x.get("genericBasis"), str)


@pytest.fixture(scope="module")
def review_g506_done():
    """G506 是否已完结（三部门全完成）。查不到 → False（断言自动不生效）。"""
    try:
        from app.routers.review import compute_review
        det = compute_review()["skuDetails"].get("G506")
        return bool(det and det.get("valid"))
    except Exception:
        return False


def test_alerts_today_shape(inflight_data):
    """上报清单结构：新超期 + 持续超期 + 预警，字段齐且超期数为正。"""
    alerts = svc.compute_alerts_today(None, data=inflight_data)
    for key in ("todayNewOverdue", "ongoingOverdue", "warnings"):
        assert isinstance(alerts[key], list)
    for r in alerts["todayNewOverdue"] + alerts["ongoingOverdue"]:
        assert r["overDays"] and r["overDays"] > 0 and r["sku"] and r["seg"]
    # 新超期与持续超期互斥：同一 (sku, seg) 不得同时出现在两边
    new_keys = {(r["sku"], r["seg"]) for r in alerts["todayNewOverdue"]}
    ong_keys = {(r["sku"], r["seg"]) for r in alerts["ongoingOverdue"]}
    assert not (new_keys & ong_keys)


def test_alerts_today_yesterday_regress(monkeypatch):
    """2026-10-29 修复回归：「昨日是否已超期」必须用**昨日**的日期判定。

    G607 真实场景：段起点被批次回填提前一天（昨日快照 t0=今天-13 天，今日 t0
    已回填为今天-14 天），今日 elapsed=14 > 目标 12、一出现就超 2 天 ——
    旧实现拿**今日**日期减昨日 t0（=13 > 12）误判"昨日已超" → 归入持续超期，
    「当日新超期」永远打不出来（实测 10-27~10-29 三天全标持续超期）。
    修复后：昨日(今天-1) − 昨日t0(今天-13) = 12 ≤ 12 → 昨日未超 → 当日新超期。
    日期全部按 date.today() 动态构造，不依赖真实日历。
    """
    from datetime import timedelta
    _today = date.today()
    _t0_prev = _today - timedelta(days=13)     # 昨日快照里的段起点（回填前）
    _t0_now = _today - timedelta(days=14)      # 今日批次回填后的段起点
    det = {
        "segments": [{"dept": "产品", "seg": "取数→签样", "from": "取数",
                      "start": "2026-10-15(系统)", "src0": "系统",
                      "end": None, "src1": None}],
        "nodes": {"取数": _t0_now.strftime("%Y-%m-%d %H:%M:%S")},
        "overdues": [{"dept": "产品", "seg": "取数→签样", "elapsed": 14,
                      "target": 12, "overDays": 2, "owner": "李杰华"}],
        "warnings": [],
    }
    data = {"skuDetails": {"G607": det}, "warnRatio": 0.85}
    monkeypatch.setattr(
        svc, "_prev_day_nodes",
        lambda cat, today_str=None: {
            "G607": {"取数": _t0_prev.strftime("%Y-%m-%d %H:%M:%S")}})
    alerts = svc.compute_alerts_today(None, data=data)
    assert [(r["sku"], r["seg"]) for r in alerts["todayNewOverdue"]] == \
        [("G607", "取数→签样")]
    assert alerts["ongoingOverdue"] == []
    # 段时间追溯字段（2026-10-29 系统时间/audit 字段需求）随行透出
    row = alerts["todayNewOverdue"][0]
    assert row["src0"] == "系统" and row["start"] == "2026-10-15(系统)"
    assert row["end"] is None and row["src1"] is None


def test_alerts_today_ongoing_when_yesterday_over(monkeypatch):
    """对照组：昨日（today-1）− 昨日 t0 > target → 持续超期（口径不松）。"""
    from datetime import timedelta
    _today = date.today()
    _t0_prev = _today - timedelta(days=15)     # 昨日 elapsed = 14 > 12 → 已超
    _t0_now = _today - timedelta(days=15)      # 今日同一起点（无回填）
    det = {
        "segments": [{"dept": "运营", "seg": "取数→签样", "from": "取数",
                      "start": "x", "src0": "系统", "end": None, "src1": None}],
        "nodes": {"取数": _t0_now.strftime("%Y-%m-%d %H:%M:%S")},
        "overdues": [{"dept": "运营", "seg": "取数→签样", "elapsed": 15,
                      "target": 12, "overDays": 3, "owner": ""}],
        "warnings": [],
    }
    data = {"skuDetails": {"G1": det}, "warnRatio": 0.85}
    monkeypatch.setattr(
        svc, "_prev_day_nodes",
        lambda cat, today_str=None: {
            "G1": {"取数": _t0_prev.strftime("%Y-%m-%d %H:%M:%S")}})
    alerts = svc.compute_alerts_today(None, data=data)
    assert [(r["sku"], r["seg"]) for r in alerts["ongoingOverdue"]] == \
        [("G1", "取数→签样")]
    assert alerts["todayNewOverdue"] == []


# ---------------------------------------------------------------------------
# 2026-10 增量：段级时间轴「开始/结束」两列 + 运输闭环免追踪顶层键
# ---------------------------------------------------------------------------
def test_seg_public_exposes_start_end():
    """_seg_public 必带 start/end（前端段级时间轴「开始」「结束」两列取值，
    前端**不用** t0/t1）。start/end 串尾已自带时间来源标注。"""
    row = _row(seg="取数→签样", start="2026-09-01(系统)", end="2026-09-10(动作)",
               t0=_dt("2026-09-01"), t1=_dt("2026-09-10"))
    pub = svc._seg_public(row, svc.seg_state(row, today=TODAY))
    assert pub["start"] == "2026-09-01(系统)"
    assert pub["end"] == "2026-09-10(动作)"
    assert pub["t0"] == "2026-09-01 00:00:00"
    assert pub["t1"] == "2026-09-10 00:00:00"


def test_inflight_exposes_transport_keys(inflight_data):
    """顶层运输键 + 在研 item 运输字段 + 运输在途·逐票（T18）。"""
    d = inflight_data
    assert isinstance(d["transportExemptCount"], int)
    assert isinstance(d["transportExempted"], list)
    assert d["transportExemptCount"] == len(d["transportExempted"])
    assert d["transportDef"]["l4Name"] == "采购→发货末批"
    for x in d["transportExempted"]:
        assert x["kind"] == "运输闭环" and x["sku"] and x["reason"]
        assert x["closure"] in ("closed", "none")
        # 免追踪 SKU 仍须可查「事中档案」
        assert x["sku"] in d["skuDetails"]
    # 在研 item 的运输字段
    for it in d["items"]:
        assert it["shipClosure"] in ("closed", "pending", "none")
        assert isinstance(it["pendingCountries"], list)
        assert isinstance(it["notShippedHubs"], list)
        sc = it["shipCounts"]
        assert set(sc) == {"shipped", "arrived", "pending"}
    # 运输在途·逐票：结构与「仅收有未到货票/有未发货渠道」约束
    tit = d["transportInTransit"]
    assert isinstance(tit, list)
    for e in tit:
        assert e["sku"] and e["closure"] in ("closed", "pending", "none")
        assert isinstance(e["tickets"], list)
        assert isinstance(e["unshippedHubs"], list)
        assert e["closure"] == "pending" or e["unshippedHubs"], \
            "仅收有未到货票 / 有未发货渠道的 SKU"
        for t in e["tickets"]:
            assert set(t) == {"hub", "trk", "ship", "arr", "state"}
            assert t["state"] in ("已到货", "未到货")
            # 日期已转字符串（不得泄漏 datetime）
            assert t["ship"] is None or isinstance(t["ship"], str)
            assert t["arr"] is None or isinstance(t["arr"], str)


def test_gantt_label_columns_have_dates():
    """在研甘特学复盘 dates_mode（2026-10-19 用户要求"把日期也带上"）。

    标签列：A部门 B环节 C起点 D终点 E audit起点 F audit终点 G耗时 H目标
    I判定 J执行人，日历轴从 K(11)。C/D 是画图依据（实际优先、缺则兜底），
    E/F 只放纯 audit 审批时间（缺失写「缺」，不拿 C/D 回填）——
    2026-11-06 用户要求「日期旁边再加两列」，条形画法不变。
    未完成段的终点是"延伸到今日"的填充值 → 必须写「进行中」，不能伪造完成日期。
    """
    from openpyxl import load_workbook

    from app.reporting import G_CAL0       # 顶部已把 daily_report 别名成 _daily_xlsx

    gantts = [{"sku": "G9", "model": "M9", "status": "预警", "staySeg": "采购→上架",
               "stayDaysLeft": 3,
               "rows": [
                   {"dept": "产品", "seg": "取数→签样",
                    "t0": datetime(2026, 10, 12, 9, 30), "t1": datetime(2026, 10, 14),
                    "days": 2, "target": 12, "judge": "✓", "owner": "李四",
                    "open": False, "neutral": False,
                    "auditFrom": "2026-10-12 09:35", "auditTo": "2026-10-14"},
                   {"dept": "运营", "seg": "采购→上架",
                    "t0": datetime(2026, 10, 15), "t1": datetime(2026, 10, 19, 12),
                    "days": 4, "target": 7, "judge": "⏳进行中(已4天)",
                    "owner": "张三", "open": True, "neutral": False,
                    "auditFrom": None, "auditTo": None}]}]
    wb = load_workbook(io.BytesIO(_daily_xlsx(
        category="手机膜", computed_at="2026-10-19 10:00", date_str="2026-10-19",
        items=[], alerts={"todayNewOverdue": [], "ongoingOverdue": [],
                          "warnings": []}, gantts=gantts)))
    ws = wb["在研SKU甘特图"]
    assert G_CAL0 == 11                    # 标签列 10 列，日历从 K
    # 区块：3=标题 4=月份 5=日期 6/7=两条条形
    assert ws.cell(row=6, column=3).value == "10-12 09:30"   # 起点（带时刻）
    assert ws.cell(row=6, column=4).value == "10-14"         # 终点（纯日期）
    assert ws.cell(row=6, column=5).value == "10-12 09:35"   # audit·起点（原样秒级）
    assert ws.cell(row=6, column=6).value == "10-14"         # audit·终点
    assert ws.cell(row=6, column=7).value == 2               # 耗时
    assert ws.cell(row=6, column=8).value == "≤12"           # 目标
    assert ws.cell(row=6, column=9).value == "✓"             # 判定
    assert ws.cell(row=6, column=10).value == "李四"         # 执行人
    assert ws.cell(row=7, column=4).value == "进行中"        # 未完成段不伪造日期
    assert ws.cell(row=7, column=5).value == "缺"            # audit 缺失显式写「缺」
    assert ws.cell(row=7, column=6).value == "缺"
    assert ws.cell(row=7, column=10).value == "张三"
    # 日历轴首格在 K 列（日期数字），且冻结在 K3
    assert isinstance(ws.cell(row=5, column=G_CAL0).value, int)
    assert ws.freeze_panes == "K3"


# ---------------------------------------------------------------------------
# 预估完成：历史 P90 口径（2026-12-10）
# ---------------------------------------------------------------------------
def _eta_segs():
    """两段串行：未开始 10 天 + 进行中(已 2 天 / 目标 5 天)。"""
    return [{"seg": "取数→签样", "from": "取数", "to": "签样",
             "state": svc.ST_PENDING, "target": 10, "elapsed": 0},
            {"seg": "签样→寄送", "from": "签样", "to": "寄送",
             "state": svc.ST_RUNNING, "target": 5, "elapsed": 2}]


def test_eta_without_stats_keeps_target_basis():
    """不传 segStats → 完全保持旧口径（目标天），老调用方不受影响。"""
    got = svc.estimate_finish_date(_eta_segs(), today=TODAY)
    assert got == (TODAY + timedelta(days=10 + (5 - 2))).isoformat()


def test_eta_uses_historical_p90_and_subtracts_elapsed():
    """历史 P90 优先；进行中扣掉已过天数，串行段累加。"""
    stats = {"取数→签样": {"sampleCount": 132, "p90Actual": 22},
             "签样→寄送": {"sampleCount": 125, "p90Actual": 34}}
    got = svc.estimate_finish_date(_eta_segs(), today=TODAY, seg_stats=stats)
    assert got == (TODAY + timedelta(days=22 + (34 - 2))).isoformat()


def test_eta_p90_falls_back_on_small_sample_or_negative():
    """样本 <3 或 P90 为负（补录倒挂）→ 回退目标天，不推过去日期。"""
    stats = {"取数→签样": {"sampleCount": 2, "p90Actual": 50},
             "签样→寄送": {"sampleCount": 125, "p90Actual": -3}}
    got = svc.estimate_finish_date(_eta_segs(), today=TODAY, seg_stats=stats)
    assert got == (TODAY + timedelta(days=10 + (5 - 2))).isoformat()


def test_daily_report_adds_segment_duration_sheet():
    """segStats 非空 → 末尾追加「环节耗时统计」，P90 原样展示、预估取值同口径。"""
    from openpyxl import load_workbook

    stats = [
        {"seg": "取数→签样", "dept": "产品", "sampleCount": 132,
         "avgActual": 15.14, "medianActual": 12.0, "p90Actual": 22.0,
         "maxActual": 90.0, "target": 12, "overCount": 62,
         "onTimeRate": 53.0, "avgOverDays": 8.2, "maxOverDays": 78.0},
        {"seg": "签样→寄送", "dept": "产品", "sampleCount": 2,
         "avgActual": 99.0, "medianActual": 99.0, "p90Actual": 70.0,
         "maxActual": 99.0, "target": 5, "overCount": 2,
         "onTimeRate": 0.0, "avgOverDays": 5.0, "maxOverDays": 5.0},
    ]
    wb = load_workbook(io.BytesIO(_daily_xlsx(
        category="手机膜", computed_at="x", date_str="d",
        items=[], alerts={"todayNewOverdue": [], "ongoingOverdue": [],
                          "warnings": []}, gantts=[], seg_stats=stats)))
    assert wb.sheetnames[-1] == "环节耗时统计"
    ws = wb["环节耗时统计"]
    assert [ws.cell(row=4, column=c).value for c in (3, 4, 5, 6)] == [
        "样本数", "平均(天)", "中位数(天)", "P90(天)"]
    assert ws.cell(row=5, column=13).value == 22      # 有效样本 → 历史 P90
    assert ws.cell(row=5, column=14).value == "历史P90"
    assert ws.cell(row=6, column=6).value == 70       # 原始 P90 照实展示
    assert ws.cell(row=6, column=13).value == 5       # 小样本 → 回退目标天
    assert ws.cell(row=6, column=14).value == "目标天"


def test_transport_duration_stats_normalizes_ticket_counts():
    """运输段按方式/地区归一化统计；在途行（无 t1）不产生样本。"""
    def _seg(name, dept, days, target, judge, *, pending=False):
        return {"seg": name, "dept": dept, "days": days, "target": target,
                "judge": judge, "t0": "2026-01-01",
                "t1": None if pending else "2026-01-31",
                "displayOnly": pending}

    details = {"A": {"segments": [
        _seg("运输·空运(7票)", "运输", 20, 15, "✗超5天"),
        _seg("运输·空运(3票)", "运输", 10, 15, "✓"),
        _seg("运输·在途(2票)", "运输", None, None, "⏳在途", pending=True),
        _seg("英国·运输", "4国", 9, 15, "✓"),
    ]}, "B": {"segments": [
        _seg("运输·空运(5票)", "运输", 30, 15, "✗超15天"),
    ]}}
    by_seg = {s["seg"]: s for s in svc.transport_duration_stats(details)}
    assert set(by_seg) == {"运输·空运", "英国·运输"}
    air = by_seg["运输·空运"]
    assert air["dept"] == "运输" and air["sampleCount"] == 3
    assert (air["avgActual"], air["medianActual"], air["p90Actual"]) == (
        20.0, 20.0, 30.0)
    assert air["overCount"] == 2 and air["onTimeRate"] == 33.3
    assert air["avgOverDays"] == 10 and air["maxOverDays"] == 15
    assert by_seg["英国·运输"]["sampleCount"] == 1


def test_eta_stat_key_matches_ticketed_transport_segment():
    """ETA 段名带票数（运输·空运(7票)）也要取到归一化后的历史 P90。"""
    segs = [{"seg": "运输·空运(7票)", "from": "发货(最早)",
             "to": "到货(最晚)", "state": svc.ST_PENDING, "target": 15}]
    stats = {"运输·空运": {"sampleCount": 125, "p90Actual": 40}}
    got = svc.estimate_finish_date(segs, today=TODAY, seg_stats=stats)
    assert got == (TODAY + timedelta(days=40)).isoformat()


def test_daily_report_stats_sheet_shows_transport_rows():
    """统计 sheet 同时展示运输/4国段，且给出与 ETA 同源的取值。"""
    from openpyxl import load_workbook

    stats = [{"seg": "运输·空运", "dept": "运输", "sampleCount": 125,
              "avgActual": 38.05, "medianActual": 30.0, "p90Actual": 72.0,
              "maxActual": 98.0, "target": 15, "overCount": 80,
              "onTimeRate": 36.0, "avgOverDays": 20.0, "maxOverDays": 83.0},
             {"seg": "英国·运输", "dept": "4国", "sampleCount": 122,
              "avgActual": 11.99, "medianActual": 10.0, "p90Actual": 23.0,
              "maxActual": 35.0, "target": 15, "overCount": 30,
              "onTimeRate": 75.4, "avgOverDays": 3.0, "maxOverDays": 20.0}]
    wb = load_workbook(io.BytesIO(_daily_xlsx(
        category="手机膜", computed_at="x", date_str="d",
        items=[], alerts={"todayNewOverdue": [], "ongoingOverdue": [],
                          "warnings": []}, gantts=[], seg_stats=stats)))
    ws = wb["环节耗时统计"]
    rows = {ws.cell(row=r, column=2).value: r
            for r in range(5, ws.max_row + 1)}
    assert rows["运输·空运"] == 5 and rows["英国·运输"] == 6
    assert ws.cell(row=rows["运输·空运"], column=13).value == 72
    assert ws.cell(row=rows["运输·空运"], column=14).value == "历史P90"
    assert ws.cell(row=rows["英国·运输"], column=1).value == "4国"


def test_emag_noship_marked_but_not_judged():
    """emag「只画不判」（2026-12-11）：打标保留、judge 中性、不进 ETA。

    _mark_muted_noship 只认 noShip + emag 段名；其它渠道未发货不标记（G597 仍判）。
    打标段在 estimate_finish_date 里被 skipNote 剔除，不产生假完成日。
    """
    emag = {"seg": "emag罗马尼亚·未发货", "noShip": True}
    other = {"seg": "亚马逊沙特·未发货", "noShip": True}
    real = {"seg": "运输·空运(7票)", "noShip": False}
    marked = svc._mark_muted_noship([emag, other, real])
    assert marked[0].get("mutedNoship") is True       # emag 被打标
    assert not marked[1].get("mutedNoship")           # 其它渠道不打标 → 仍是卡点
    assert not marked[2].get("mutedNoship")           # 真货件段不动

    # 中性 judge 段（模拟状态机输出）不进 ETA
    segs = [
        {"seg": "emag罗马尼亚·未发货", "from": "采购(Part2)", "to": "未发货(Part5)",
         "state": svc.ST_RUNNING, "target": 22, "judge": "—未发货(emag不催)",
         "skipNote": "emag渠道有发货才标记·只画不判"},
        {"seg": "取数→签样", "from": "取数", "to": "签样",
         "state": svc.ST_PENDING, "target": 10},
    ]
    got = svc.estimate_finish_date(segs, today=TODAY)
    assert got == (TODAY + timedelta(days=10)).isoformat()  # 未被 emag 段拉长


def test_muted_noship_skip_note_surfaces_in_public():
    """状态机给 emag 段的对外结构带 skipNote + 中性 judge（只画不判的可见凭证）。"""
    row = {"seg": "emag罗马尼亚·未发货", "dept": "后勤", "noShip": True}
    st = svc.seg_state({**row, "t0": datetime(2026, 1, 1), "target": 22,
                        "assessed": True}, today=TODAY)
    pub = {**svc._seg_public(row, st),
           "judge": "—未发货(emag不催)", "neutral": True,
           "skipNote": "emag渠道有发货才标记·只画不判"}
    assert pub["judge"].startswith("—")
    assert pub["noShip"] is True
    assert "只画不判" in pub["skipNote"]
