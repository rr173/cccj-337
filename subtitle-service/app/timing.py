"""稿钟(script clock) → 节目钟(program clock) 的映射与调整合法性。

规则汇总
--------
* 锚点 (s_time, p_time)：从该稿钟点起 1ms 稿钟兑 1ms 节目钟；对任一稿钟点 s，
  取 s_time <= s 的**最晚**锚点为有效锚点（初始锚点由节目指定）。
* 跳过段 [s_start, s_end)：该段稿钟不占节目时间。位于有效锚点之前的跳过不
  重复扣减（其效果已折进锚点的 p_time）。
* 调整（新锚点 / 新跳过）只允许作用于仍可更正的拆段（status=FREE）。任何
  会改变已冻结/已确认拆段时刻、让未播段倒序或互相重叠、或进入已锁定播出窗
  （ISSUED/CONFIRMED 窗口）的调整一律拒绝。
"""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException

from .db import Database

# 拆段/窗口状态
ST_FREE, ST_FROZEN, ST_CONFIRMED = "FREE", "FROZEN", "CONFIRMED"
W_ISSUED, W_CONFIRMED, W_RETURNED = "ISSUED", "CONFIRMED", "RETURNED"
LOCKED_WINDOW_STATES = (W_ISSUED, W_CONFIRMED)


@dataclass(frozen=True)
class Skip:
    s_start: int
    s_end: int
    note: str = ""


@dataclass(frozen=True)
class Anchor:
    s_time: int
    p_time: int
    note: str = ""


@dataclass(frozen=True)
class Split:
    id: int
    line_id: int
    idx: int
    s_start: int
    s_end: int
    text: str
    status: str
    window_id: int | None
    batch_id: int | None


@dataclass(frozen=True)
class Window:
    id: int
    p_start: int
    p_end: int
    status: str


def load_program(db: Database, pid: int) -> dict:
    row = db.conn.execute("SELECT * FROM programs WHERE id=?", (pid,)).fetchone()
    if row is None:
        raise HTTPException(404, f"节目 {pid} 不存在")
    return dict(row)


def load_anchors(db: Database, pid: int, program: dict | None = None) -> list[Anchor]:
    program = program or load_program(db, pid)
    rows = db.conn.execute(
        "SELECT s_time, p_time, note FROM anchors WHERE program_id=? ORDER BY s_time",
        (pid,),
    ).fetchall()
    out = [Anchor(program["anchor_script"], program["anchor_program"], "初始锚点")]
    out.extend(Anchor(r["s_time"], r["p_time"], r["note"]) for r in rows)
    out.sort(key=lambda a: a.s_time)
    return out


def load_skips(db: Database, pid: int) -> list[Skip]:
    rows = db.conn.execute(
        "SELECT s_start, s_end, note FROM skips WHERE program_id=? ORDER BY s_start",
        (pid,),
    ).fetchall()
    return [Skip(r["s_start"], r["s_end"], r["note"]) for r in rows]


def load_splits(db: Database, pid: int) -> list[Split]:
    rows = db.conn.execute(
        """SELECT id, line_id, idx, s_start, s_end, text, status, window_id, batch_id
           FROM splits WHERE program_id=? ORDER BY s_start, id""",
        (pid,),
    ).fetchall()
    return [Split(**dict(r)) for r in rows]


def load_windows(db: Database, pid: int) -> list[Window]:
    rows = db.conn.execute(
        "SELECT id, p_start, p_end, status FROM windows WHERE program_id=? ORDER BY p_start",
        (pid,),
    ).fetchall()
    return [Window(r["id"], r["p_start"], r["p_end"], r["status"]) for r in rows]


def effective_anchor(anchors: list[Anchor], s: int) -> Anchor:
    """s 点上的有效锚点：s_time <= s 的最晚一个；否则用最早（初始）锚点。"""
    chosen = anchors[0]
    for a in anchors:
        if a.s_time <= s:
            chosen = a
        else:
            break
    return chosen


def _overlap_len(a0: int, a1: int, b0: int, b1: int) -> int:
    """半开区间交集长度。"""
    return max(0, min(a1, b1) - max(a0, b0))


def map_s_to_p(s: int, anchors: list[Anchor], skips: list[Skip]) -> int:
    """把稿钟点 s 映射到节目钟。跳过段不占节目时间。"""
    anchor = effective_anchor(anchors, s)
    skipped = 0
    for k in skips:
        if k.s_end <= anchor.s_time:
            # 整段在锚点之前：已折进锚点 p_time，不重复扣
            continue
        skipped += _overlap_len(k.s_start, k.s_end, anchor.s_time, s)
    return anchor.p_time + (s - anchor.s_time) - skipped


def split_survives(sp: Split, skips: list[Skip]) -> bool:
    """拆段只有**完整**留在未跳过部分才保留；被切到一点即整体弃用，
    不允许把跳过内容的一半当完整字幕。"""
    for k in skips:
        if _overlap_len(k.s_start, k.s_end, sp.s_start, sp.s_end) > 0:
            return False
    return True


def validate_adjustment(
    current_anchors: list[Anchor],
    current_skips: list[Skip],
    candidate_anchors: list[Anchor],
    candidate_skips: list[Skip],
    splits: list[Split],
    windows: list[Window],
) -> None:
    """在"候选锚点集 + 候选跳过集"上校验调整，违规则抛 409。

    候选集 = 当前集 + 待加入条目。
    """
    # 1) 跳过之间不得重叠（相邻允许），否则跳过时长会重复扣减
    ordered_skips = sorted(candidate_skips, key=lambda k: k.s_start)
    for prev, cur in zip(ordered_skips, ordered_skips[1:]):
        if cur.s_start < prev.s_end:
            raise HTTPException(409, "跳过段与既有跳过段重叠")

    # 2) 已冻结/已确认拆段的映射时刻一个毫秒都不许变（已播字幕不可回写）
    for sp in splits:
        if sp.status == ST_FREE:
            continue
        old_p0 = map_s_to_p(sp.s_start, current_anchors, current_skips)
        old_p1 = map_s_to_p(sp.s_end, current_anchors, current_skips)
        new_p0 = map_s_to_p(sp.s_start, candidate_anchors, candidate_skips)
        new_p1 = map_s_to_p(sp.s_end, candidate_anchors, candidate_skips)
        if (old_p0, old_p1) != (new_p0, new_p1):
            raise HTTPException(
                409,
                f"调整会改动已发出/已播出拆段#{sp.id}的节目钟时刻，禁止回写",
            )

    # 3) 存活的可更正拆段映射到节目钟后，必须：
    #    正时长、不倒序、不互相重叠、不进入锁定播出窗（半开区间）
    intervals: list[tuple[int, int, str]] = [
        (w.p_start, w.p_end, f"播出窗#{w.id}")
        for w in windows
        if w.status in LOCKED_WINDOW_STATES
    ]
    for sp in splits:
        if sp.status != ST_FREE:
            continue
        if not split_survives(sp, candidate_skips):
            continue  # 被跳过切断 → 不排期（内容保留与否由制片查询呈现）
        p0 = map_s_to_p(sp.s_start, candidate_anchors, candidate_skips)
        p1 = map_s_to_p(sp.s_end, candidate_anchors, candidate_skips)
        if p0 < 0 or p1 < 0:
            raise HTTPException(409, "调整使字幕进入负节目钟时间")
        if p1 <= p0:
            raise HTTPException(409, f"调整使拆段#{sp.id} 失去正时长（倒序）")
        intervals.append((p0, p1, f"拆段#{sp.id}"))

    intervals.sort(key=lambda iv: iv[0])
    for prev, cur in zip(intervals, intervals[1:]):
        if cur[0] < prev[1]:
            raise HTTPException(
                409,
                f"调整导致节目钟冲突：{prev[2]} [{prev[0]},{prev[1]}) 与 "
                f"{cur[2]} [{cur[0]},{cur[1]}) 倒序/重叠/进入锁定窗",
            )
