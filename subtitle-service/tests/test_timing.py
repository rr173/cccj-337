"""锚点/跳过的映射与调整合法性测试。"""
from app import timing


def _anchors(*pairs):
    return [timing.Anchor(s, p, "n") for s, p in pairs]


def test_identity_mapping_with_initial_anchor():
    anchors = _anchors((0, 0))
    assert timing.map_s_to_p(0, anchors, []) == 0
    assert timing.map_s_to_p(1500, anchors, []) == 1500


def test_anchor_shifts_later_script_time_1to1():
    # 稿钟 1000 起平移到节目钟 2500
    anchors = _anchors((0, 0), (1000, 2500))
    assert timing.map_s_to_p(1000, anchors, []) == 2500
    assert timing.map_s_to_p(2000, anchors, []) == 3500
    assert timing.map_s_to_p(500, anchors, []) == 500  # 初始锚点仍有效


def test_later_anchor_wins_for_its_script_time():
    anchors = _anchors((0, 0), (1000, 2000), (2000, 3000))
    assert timing.map_s_to_p(2500, anchors, []) == 3500
    assert timing.map_s_to_p(1500, anchors, []) == 2500


def test_skip_consumes_no_program_time():
    anchors = _anchors((0, 0))
    skips = [timing.Skip(1000, 2000)]
    assert timing.map_s_to_p(500, anchors, skips) == 500
    assert timing.map_s_to_p(1000, anchors, skips) == 1000
    assert timing.map_s_to_p(2000, anchors, skips) == 1000
    assert timing.map_s_to_p(3000, anchors, skips) == 2000


def test_skip_before_anchor_not_double_counted():
    # 锚点已吸收跳过：1000~2000 跳过，锚点 (2000,1000)
    anchors = _anchors((0, 0), (2000, 1000))
    skips = [timing.Skip(1000, 2000)]
    # s=2000 应取锚点 p=1000，而不是再扣一次跳过
    assert timing.map_s_to_p(2000, anchors, skips) == 1000
    assert timing.map_s_to_p(3000, anchors, skips) == 2000


def test_anchor_inside_skip_region():
    anchors = _anchors((0, 0), (1500, 1000))
    skips = [timing.Skip(1000, 2000)]
    # s=1500 在跳过区内，锚点直接给定 1000；其后 [1500,2000) 仍跳过
    assert timing.map_s_to_p(2000, anchors, skips) == 1000
    assert timing.map_s_to_p(3000, anchors, skips) == 2000


def test_split_survives_only_when_entirely_unskipped():
    sp = timing.Split(1, 1, 0, 100, 200, "x", "FREE", None, None)
    assert timing.split_survives(sp, []) is True
    assert timing.split_survives(sp, [timing.Skip(0, 100)]) is True   # 相邻
    assert timing.split_survives(sp, [timing.Skip(200, 300)]) is True  # 相邻
    assert timing.split_survives(sp, [timing.Skip(150, 160)]) is False  # 切中
    assert timing.split_survives(sp, [timing.Skip(199, 201)]) is False  # 咬尾
    assert timing.split_survives(sp, [timing.Skip(99, 101)]) is False   # 咬头


def test_validate_rejects_change_to_frozen_split():
    anchors = _anchors((0, 0))
    skips = []
    frozen = timing.Split(1, 1, 0, 100, 200, "x", "FROZEN", None, None)
    free = timing.Split(2, 1, 1, 300, 400, "y", "FREE", None, None)
    new_anchors = _anchors((0, 0), (50, 999))
    import pytest
    with pytest.raises(Exception) as ei:
        timing.validate_adjustment(
            anchors, skips, new_anchors, skips, [frozen, free], []
        )
    assert ei.value.status_code == 409
    assert "禁止回写" in ei.value.detail


def test_validate_rejects_overlap_into_locked_window():
    anchors = _anchors((0, 0))
    skips = []
    win = timing.Window(7, 500, 600, "ISSUED")
    sp = timing.Split(1, 1, 0, 550, 580, "x", "FREE", None, None)
    import pytest
    # 锚点把稿钟 [550,580) 平移到节目钟 [500,530)，落入锁定窗
    new_anchors = _anchors((0, 0), (500, 450))
    with pytest.raises(Exception) as ei:
        timing.validate_adjustment(
            anchors, skips, new_anchors, skips, [sp], [win]
        )
    assert ei.value.status_code == 409
    assert "锁定窗" in ei.value.detail


def test_validate_adjacent_half_open_intervals_are_fine():
    anchors = _anchors((0, 0))
    skips = []
    win = timing.Window(7, 200, 300, "ISSUED")
    sp = timing.Split(1, 1, 0, 300, 400, "x", "FREE", None, None)
    timing.validate_adjustment(anchors, skips, anchors, skips, [sp], [win])


def test_validate_rejects_overlapping_skips():
    anchors = _anchors((0, 0))
    skips = [timing.Skip(100, 200)]
    cand = skips + [timing.Skip(150, 250)]
    import pytest
    with pytest.raises(Exception):
        timing.validate_adjustment(anchors, skips, anchors, cand, [], [])


def test_validate_rejects_reverse_order():
    # 锚点让后面的稿钟映射到更早的节目钟
    anchors = _anchors((0, 0))
    sp1 = timing.Split(1, 1, 0, 100, 200, "a", "FREE", None, None)
    sp2 = timing.Split(2, 1, 1, 300, 400, "b", "FREE", None, None)
    new_anchors = _anchors((0, 0), (300, 50))
    import pytest
    with pytest.raises(Exception) as ei:
        timing.validate_adjustment(
            anchors, [], new_anchors, [], [sp1, sp2], []
        )
    assert ei.value.status_code == 409
