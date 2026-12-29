import random

import pytest

from app.core.importer import import_block
from app.core.search import (
    SearchParams,
    count_results,
    explain_missing_craft,
    fetch_distinct_import_dates,
    fetch_distinct_labels,
    fetch_skill_breakdown,
    find_craft_position,
    search_results,
)
from app.core.skill_registry import SkillRegistry
from app.db.connection import get_connection
from tests.helpers import build_row


@pytest.fixture
def conn(tmp_path):
    connection = get_connection(tmp_path / "test.db")
    yield connection
    connection.close()


def _allowed_ids(conn, names=("攻撃", "見切り", "弱点特効")):
    registry = SkillRegistry(conn)
    return registry.get_ids(list(names))


def test_search_includes_result_reaching_threshold_via_two_different_skills(conn):
    import_block(conn, build_row(zeny_count=1, skills=[("攻撃", 1), ("見切り", 1)]))

    params = SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2)
    rows = search_results(conn, params)

    assert [r.zeny_count for r in rows] == [1]


def test_search_includes_result_reaching_threshold_via_single_skill_level(conn):
    # 「攻撃+2」は「攻撃+1が2個」と同じ扱いなので、しきい値2を満たす
    import_block(conn, build_row(zeny_count=1, skills=[("攻撃", 2)]))

    params = SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2)
    rows = search_results(conn, params)

    assert [r.zeny_count for r in rows] == [1]


def test_search_excludes_result_below_threshold(conn):
    import_block(conn, build_row(zeny_count=1, skills=[("攻撃", 1)]))

    params = SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2)
    rows = search_results(conn, params)

    assert rows == []


def test_search_ignores_negative_values_when_checking_threshold(conn):
    # マイナス値（スキル欠け）は合計に含めない。「ひるみ軽減+1」「火事場力-1」なら
    # 単純合計は0だが、マイナスを除いた「ひるみ軽減+1」だけでしきい値1を満たす。
    import_block(conn, build_row(zeny_count=1, skills=[("ひるみ軽減", 1), ("火事場力", -1)]))

    allowed = _allowed_ids(conn, names=("ひるみ軽減", "火事場力"))
    params = SearchParams(allowed_skill_ids=allowed, threshold=1)
    rows = search_results(conn, params)

    assert [r.zeny_count for r in rows] == [1]


def test_search_does_not_exclude_result_with_skill_outside_allowed_set(conn):
    # 現仕様: 許可集合外のスキル（爆破）を含んでいても、許可集合内の合計がしきい値を
    # 満たしていれば除外しない（旧仕様の「集合外を含むと除外」ルールは廃止）
    import_block(conn, build_row(zeny_count=1, skills=[("攻撃", 1), ("見切り", 1), ("爆破", 1)]))

    params = SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2)
    rows = search_results(conn, params)

    assert [r.zeny_count for r in rows] == [1]


def test_search_threshold_controls_how_many_matches_are_required(conn):
    text = "\n".join(
        [
            build_row(zeny_count=1, skills=[("攻撃", 2), ("見切り", 2)]),  # 許可集合内合計4
            build_row(zeny_count=2, skills=[("攻撃", 2), ("見切り", 1)]),  # 許可集合内合計3
            build_row(zeny_count=3, skills=[("攻撃", 1), ("見切り", 1)]),  # 許可集合内合計2
        ]
    )
    import_block(conn, text)
    allowed = _allowed_ids(conn)

    assert sorted(r.zeny_count for r in search_results(conn, SearchParams(allowed_skill_ids=allowed, threshold=4))) == [1]
    assert sorted(r.zeny_count for r in search_results(conn, SearchParams(allowed_skill_ids=allowed, threshold=3))) == [1, 2]
    assert sorted(r.zeny_count for r in search_results(conn, SearchParams(allowed_skill_ids=allowed, threshold=2))) == [1, 2, 3]


@pytest.mark.parametrize("threshold", [0, 5, -1])
def test_search_params_rejects_threshold_outside_1_to_4(threshold):
    with pytest.raises(ValueError):
        SearchParams(allowed_skill_ids=[0], threshold=threshold)


def test_search_with_no_skill_selected_returns_all_matching_other_filters(conn):
    # スキル未選択の場合は、スキル条件なしで他の条件のみで検索する
    import_block(conn, build_row(zeny_count=1, skills=[("攻撃", 2)]))
    import_block(conn, build_row(zeny_count=2))  # スキルなし

    params = SearchParams(allowed_skill_ids=[])
    rows = search_results(conn, params)

    assert sorted(r.zeny_count for r in rows) == [1, 2]


def test_search_with_no_skill_selected_still_applies_other_filters(conn):
    import_block(conn, build_row(zeny_count=1, total_cost=100))
    import_block(conn, build_row(zeny_count=2, total_cost=900))

    params = SearchParams(allowed_skill_ids=[], min_total_cost=500)
    rows = search_results(conn, params)

    assert [r.zeny_count for r in rows] == [2]


def test_search_default_sort_is_craft_order(conn):
    for i in range(1, 4):
        import_block(conn, build_row(zeny_count=i, skills=[("攻撃", 2)]))

    params = SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2)
    rows = search_results(conn, params)

    # 既定の並びは練成順（新しいバッチから、バッチ内は練成回数昇順）
    assert [r.zeny_count for r in rows] == [3, 2, 1]


def test_count_results_ignores_limit_and_offset(conn):
    text = "\n".join(build_row(zeny_count=i, skills=[("攻撃", 2)]) for i in range(10))
    import_block(conn, text)
    params = SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2, limit=3, offset=1)

    assert count_results(conn, params) == 10


def test_count_results_applies_the_same_filters_as_search_results(conn):
    text = "\n".join(
        [
            build_row(zeny_count=1, total_cost=100, skills=[("攻撃", 2)]),
            build_row(zeny_count=2, total_cost=900, skills=[("攻撃", 2)]),
            build_row(zeny_count=3, total_cost=900, skills=[("見切り", 1)]),  # しきい値未達
        ]
    )
    import_block(conn, text)
    params = SearchParams(
        allowed_skill_ids=_allowed_ids(conn), threshold=2, min_total_cost=500
    )

    assert count_results(conn, params) == 1
    assert len(search_results(conn, params)) == 1


def test_search_respects_limit(conn):
    text = "\n".join(build_row(zeny_count=i, skills=[("攻撃", 2)]) for i in range(10))
    import_block(conn, text)
    params = SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2, limit=3)

    rows = search_results(conn, params)

    assert len(rows) == 3


def test_search_respects_offset_for_pagination(conn):
    text = "\n".join(build_row(zeny_count=i, skills=[("攻撃", 2)]) for i in range(1, 11))
    import_block(conn, text)

    # craft_order（既定）は1バッチ内でzeny_count昇順になるため、ページングの確認に使う
    page1 = search_results(
        conn, SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2, limit=4, offset=0)
    )
    page2 = search_results(
        conn, SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2, limit=4, offset=4)
    )

    assert [r.zeny_count for r in page1] == [1, 2, 3, 4]
    assert [r.zeny_count for r in page2] == [5, 6, 7, 8]


def test_search_filters_by_batch_id(conn):
    summary1 = import_block(conn, build_row(zeny_count=1, skills=[("攻撃", 2)]))
    summary2 = import_block(conn, build_row(zeny_count=2, skills=[("攻撃", 2)]))

    params = SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2, batch_id=summary2.batch_id)
    rows = search_results(conn, params)

    assert [r.batch_id for r in rows] == [summary2.batch_id]
    assert summary1.batch_id != summary2.batch_id


def test_search_filters_by_min_total_cost(conn):
    text = "\n".join(
        [
            build_row(zeny_count=1, total_cost=100, skills=[("攻撃", 2)]),
            build_row(zeny_count=2, total_cost=900, skills=[("攻撃", 2)]),
        ]
    )
    import_block(conn, text)

    params = SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2, min_total_cost=500)
    rows = search_results(conn, params)

    assert [r.total_cost for r in rows] == [900]


def test_search_filters_by_max_total_cost(conn):
    text = "\n".join(
        [
            build_row(zeny_count=1, total_cost=100, skills=[("攻撃", 2)]),
            build_row(zeny_count=2, total_cost=900, skills=[("攻撃", 2)]),
        ]
    )
    import_block(conn, text)

    params = SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2, max_total_cost=500)
    rows = search_results(conn, params)

    assert [r.total_cost for r in rows] == [100]


def test_search_filters_by_cost_range(conn):
    text = "\n".join(
        [
            build_row(zeny_count=1, total_cost=100, skills=[("攻撃", 2)]),
            build_row(zeny_count=2, total_cost=500, skills=[("攻撃", 2)]),
            build_row(zeny_count=3, total_cost=900, skills=[("攻撃", 2)]),
        ]
    )
    import_block(conn, text)

    params = SearchParams(
        allowed_skill_ids=_allowed_ids(conn), threshold=2, min_total_cost=200, max_total_cost=700
    )
    rows = search_results(conn, params)

    assert [r.total_cost for r in rows] == [500]


def test_search_filters_by_has_deficiency(conn):
    text = "\n".join(
        [
            build_row(zeny_count=1, deficiency="無", skills=[("攻撃", 2)]),
            build_row(zeny_count=2, deficiency="有", skills=[("攻撃", 2)]),
        ]
    )
    import_block(conn, text)

    params_no = SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2, has_deficiency=0)
    params_yes = SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2, has_deficiency=1)

    assert [r.zeny_count for r in search_results(conn, params_no)] == [1]
    assert [r.zeny_count for r in search_results(conn, params_yes)] == [2]


def test_search_filters_by_resistance_range(conn):
    text = "\n".join(
        [
            build_row(zeny_count=1, resistance=-8, skills=[("攻撃", 2)]),
            build_row(zeny_count=2, resistance=0, skills=[("攻撃", 2)]),
            build_row(zeny_count=3, resistance=5, skills=[("攻撃", 2)]),
        ]
    )
    import_block(conn, text)

    params = SearchParams(
        allowed_skill_ids=_allowed_ids(conn), threshold=2, min_resistance=-3, max_resistance=3
    )
    rows = search_results(conn, params)

    assert [r.zeny_count for r in rows] == [2]


def test_search_filters_by_slot_range(conn):
    text = "\n".join(
        build_row(zeny_count=n + 1, slot_add=n, skills=[("攻撃", 2)]) for n in range(7)
    )
    import_block(conn, text)

    params = SearchParams(min_slot=2, max_slot=4)
    assert [r.zeny_count for r in search_results(conn, params)] == [3, 4, 5]
    assert count_results(conn, params) == 3


def test_search_filters_by_slot_with_only_one_side(conn):
    text = "\n".join(
        build_row(zeny_count=n + 1, slot_add=n, skills=[("攻撃", 2)]) for n in range(4)
    )
    import_block(conn, text)

    assert [r.zeny_count for r in search_results(conn, SearchParams(min_slot=2))] == [3, 4]
    assert [r.zeny_count for r in search_results(conn, SearchParams(max_slot=1))] == [1, 2]
    # 未選択（None）ならスロットでは絞り込まない
    assert len(search_results(conn, SearchParams())) == 4


def test_search_filters_by_date_range(conn):
    summary1 = import_block(conn, build_row(zeny_count=1, skills=[("攻撃", 2)]))
    conn.execute(
        "UPDATE results SET imported_at = ? WHERE batch_id = ?",
        ("2026-01-01T00:00:00", summary1.batch_id),
    )

    summary2 = import_block(conn, build_row(zeny_count=2, skills=[("攻撃", 2)]))
    conn.execute(
        "UPDATE results SET imported_at = ? WHERE batch_id = ?",
        ("2026-06-01T00:00:00", summary2.batch_id),
    )
    conn.commit()

    params = SearchParams(
        allowed_skill_ids=_allowed_ids(conn), threshold=2, date_from="2026-03-01T00:00:00"
    )
    rows = search_results(conn, params)

    assert [r.zeny_count for r in rows] == [2]


def test_search_filters_by_label(conn):
    import_block(conn, build_row(zeny_count=1, skills=[("攻撃", 2)]), label="ギルパレ脚")
    import_block(conn, build_row(zeny_count=2, skills=[("攻撃", 2)]), label="クシャ胴")
    import_block(conn, build_row(zeny_count=3, skills=[("攻撃", 2)]))  # ラベルなし

    params = SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2, label="ギルパレ脚")
    rows = search_results(conn, params)

    assert [r.zeny_count for r in rows] == [1]
    assert rows[0].label == "ギルパレ脚"


def test_search_matches_reference_logic_on_random_data(conn):
    rng = random.Random(1)
    skill_pool = ["攻撃", "見切り", "弱点特効", "業物", "超会心", "痛撃", "回避性能", "納刀術"]
    allowed_names = skill_pool[:3]
    threshold = 2

    lines = []
    for i in range(300):
        skill_count = rng.choice([0, 1, 1, 2, 2, 3])
        names = rng.sample(skill_pool, k=skill_count)
        skills = [(name, rng.choice([1, 2, 3])) for name in names]
        lines.append(build_row(zeny_count=1, skills=skills))
    import_block(conn, "\n".join(lines))

    registry = SkillRegistry(conn)
    allowed_ids = set(registry.get_ids(allowed_names))
    params = SearchParams(allowed_skill_ids=list(allowed_ids), threshold=threshold, limit=10_000)
    matched_ids = {r.id for r in search_results(conn, params)}

    skill_rows = conn.execute("SELECT result_id, skill_id, value FROM result_skills").fetchall()
    matched_sum_by_result: dict[int, int] = {}
    for result_id, skill_id, value in skill_rows:
        if skill_id in allowed_ids:
            matched_sum_by_result[result_id] = matched_sum_by_result.get(result_id, 0) + value
    expected_ids = {rid for rid, total in matched_sum_by_result.items() if total >= threshold}

    assert matched_ids == expected_ids
    assert len(expected_ids) > 0  # テストが無意味にならないよう最低限ヒットがあることを確認


def test_fetch_skill_breakdown_groups_by_result_id(conn):
    text = "\n".join(
        [
            build_row(zeny_count=1, skills=[("攻撃", 1), ("見切り", 1)]),
            build_row(zeny_count=2, skills=[("攻撃", 2)]),
            build_row(zeny_count=3),
        ]
    )
    import_block(conn, text)
    rows = conn.execute("SELECT id FROM results ORDER BY id").fetchall()
    result_ids = [r[0] for r in rows]

    breakdown = fetch_skill_breakdown(conn, result_ids)

    assert breakdown[result_ids[0]] == [("攻撃", 1), ("見切り", 1)]
    assert breakdown[result_ids[1]] == [("攻撃", 2)]
    assert result_ids[2] not in breakdown  # スキルなしの行は内訳に含まれない


def test_fetch_skill_breakdown_empty_list_returns_empty_dict(conn):
    assert fetch_skill_breakdown(conn, []) == {}


def test_fetch_distinct_labels_returns_sorted_unique_labels(conn):
    import_block(conn, build_row(zeny_count=1, skills=[("攻撃", 2)]), label="クシャ胴")
    import_block(conn, build_row(zeny_count=2, skills=[("攻撃", 2)]), label="ギルパレ脚")
    import_block(conn, build_row(zeny_count=3, skills=[("攻撃", 2)]), label="クシャ胴")
    import_block(conn, build_row(zeny_count=4, skills=[("攻撃", 2)]))  # ラベルなしは除外される

    assert fetch_distinct_labels(conn) == ["ギルパレ脚", "クシャ胴"]


def test_search_params_rejects_unknown_sort():
    with pytest.raises(ValueError):
        SearchParams(allowed_skill_ids=[0], sort="unknown")


def test_search_sorts_by_total_cost_descending(conn):
    text = "\n".join(
        [
            build_row(zeny_count=1, total_cost=100, skills=[("攻撃", 2)]),
            build_row(zeny_count=2, total_cost=900, skills=[("攻撃", 2)]),
            build_row(zeny_count=3, total_cost=500, skills=[("攻撃", 2)]),
        ]
    )
    import_block(conn, text)

    params = SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2, sort="total_cost_desc")
    rows = search_results(conn, params)

    assert [r.total_cost for r in rows] == [900, 500, 100]


def test_search_craft_order_sorts_by_zeny_count_ascending_within_a_batch(conn):
    text = "\n".join(
        [
            build_row(zeny_count=30, skills=[("攻撃", 2)]),
            build_row(zeny_count=10, skills=[("攻撃", 2)]),
            build_row(zeny_count=20, skills=[("攻撃", 2)]),
        ]
    )
    import_block(conn, text)

    params = SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2, sort="craft_order")
    rows = search_results(conn, params)

    assert [r.zeny_count for r in rows] == [10, 20, 30]


def test_search_craft_order_lists_newest_batch_first(conn):
    # バッチA(古い)→B→C(新しい)の順で取り込んだ場合、
    # 練成順ではC→B→Aの順に並び、各バッチ内は練成回数の昇順になる
    import_block(conn, "\n".join(build_row(zeny_count=i, skills=[("攻撃", 2)]) for i in [2, 1]))
    import_block(conn, "\n".join(build_row(zeny_count=i, skills=[("攻撃", 2)]) for i in [2, 1]))
    import_block(conn, "\n".join(build_row(zeny_count=i, skills=[("攻撃", 2)]) for i in [2, 1]))

    params = SearchParams(allowed_skill_ids=_allowed_ids(conn), threshold=2, sort="craft_order", limit=6)
    rows = search_results(conn, params)

    assert [(r.batch_id, r.zeny_count) for r in rows] == [
        (3, 1),
        (3, 2),
        (2, 1),
        (2, 2),
        (1, 1),
        (1, 2),
    ]


def test_fetch_distinct_import_dates_returns_sorted_unique_dates(conn):
    summary1 = import_block(conn, build_row(zeny_count=1, skills=[("攻撃", 2)]))
    conn.execute(
        "UPDATE import_batches SET imported_at = ? WHERE id = ?",
        ("2026-08-22T10:00:00", summary1.batch_id),
    )
    summary2 = import_block(conn, build_row(zeny_count=2, skills=[("攻撃", 2)]))
    conn.execute(
        "UPDATE import_batches SET imported_at = ? WHERE id = ?",
        ("2026-08-21T09:00:00", summary2.batch_id),
    )
    summary3 = import_block(conn, build_row(zeny_count=3, skills=[("攻撃", 2)]))
    conn.execute(
        "UPDATE import_batches SET imported_at = ? WHERE id = ?",
        ("2026-08-22T15:00:00", summary3.batch_id),  # 同じ日に2回取込
    )
    conn.commit()

    assert fetch_distinct_import_dates(conn) == ["2026-08-21", "2026-08-22"]


def test_unknown_skill_does_not_change_threshold_search(conn):
    """結果画面２の「不明」（値0）は、スキル集合検索のしきい値判定に影響しない。"""
    line = build_row(zeny_count=1, skills=[("攻撃", 1), ("見切り", 1), ("匠", 1), ("不明", 0)])
    summary = import_block(conn, line.replace("不明,0", "不明,"), source="8bit")
    registry = SkillRegistry(conn)
    attack, unknown = registry.get_or_create_id("攻撃"), registry.get_or_create_id("不明")

    hits = search_results(conn, SearchParams(allowed_skill_ids=[attack], threshold=1))
    assert [r.batch_id for r in hits] == [summary.batch_id]
    assert search_results(conn, SearchParams(allowed_skill_ids=[unknown], threshold=1)) == []
    assert ("不明", 0) in fetch_skill_breakdown(conn, [hits[0].id])[hits[0].id]


def test_search_total_cost_sort_breaks_ties_in_craft_order(conn):
    import_block(conn, "\n".join(build_row(zeny_count=i, total_cost=c) for i, c in [(1, 6), (2, 9), (3, 6)]))
    import_block(conn, "\n".join(build_row(zeny_count=i, total_cost=6) for i in [1, 2]))

    rows = search_results(conn, SearchParams(sort="total_cost_desc"))

    assert [(r.batch_id, r.zeny_count) for r in rows] == [(1, 2), (2, 1), (2, 2), (1, 1), (1, 3)]


@pytest.mark.parametrize("sort", ["craft_order", "total_cost_desc"])
def test_find_craft_position_matches_the_row_order_of_search_results(conn, sort):
    # 練成回数 2・4 は取り込まれていない（欠番）ので、行の位置と回数はずれる
    import_block(conn, "\n".join(build_row(zeny_count=i, total_cost=i % 3 * 3) for i in [1, 3, 5, 6, 7]))
    import_block(conn, "\n".join(build_row(zeny_count=i) for i in [1, 2, 3]))

    params = SearchParams(sort=sort, batch_id=1)
    rows = search_results(conn, params)

    for position, row in enumerate(rows, start=1):
        assert find_craft_position(conn, params, row.zeny_count) == position
    assert find_craft_position(conn, params, 4) is None


def test_find_craft_position_applies_the_search_filters(conn):
    import_block(conn, "\n".join(build_row(zeny_count=i, total_cost=c) for i, c in [(1, 3), (2, 12), (3, 12)]))

    params = SearchParams(batch_id=1, min_total_cost=9)

    assert find_craft_position(conn, params, 3) == 2
    assert find_craft_position(conn, params, 1) is None


def test_find_craft_position_needs_a_single_batch(conn):
    with pytest.raises(ValueError):
        find_craft_position(conn, SearchParams(), 1)


def _add_issue(conn, kind, zeny_count, batch_id=1):
    conn.execute(
        "INSERT INTO import_issues (batch_id, kind, zeny_count, detail) VALUES (?, ?, ?, '')",
        (batch_id, kind, zeny_count),
    )


def test_explain_missing_craft_tells_why_the_row_is_not_shown(conn):
    # 取込で、欠番の 2〜4 回目は「飛ばされている練成」として記録される
    import_block(conn, "\n".join(build_row(zeny_count=i) for i in [1, 5, 6, 7, 8]))
    _add_issue(conn, "unread", 2)
    _add_issue(conn, "unparsable", 4)

    assert explain_missing_craft(conn, 1, 5) == "5回目は検索条件に合わないため、検索結果にありません。"
    assert explain_missing_craft(conn, 1, 2) == (
        "2回目は確認が必要な画像のため、取り込まれていません。画像は履歴タブの「エラー」欄から見られます。"
    )
    assert explain_missing_craft(conn, 1, 3) == (
        "3回目は記録が飛ばされているため、取り込まれていません（履歴タブの「エラー」欄の「飛ばされている練成」）。"
    )
    assert explain_missing_craft(conn, 1, 4) == (
        "4回目は読み込みできなかった行のため、取り込まれていません（履歴タブの「エラー」欄）。"
    )
    assert explain_missing_craft(conn, 1, 9) == "9回目はこのバッチにありません（このバッチは1〜8回目です）。"


def test_explain_missing_craft_without_any_record(conn):
    # エラー欄の追加前に取り込まれたバッチなど、欠番の記録が無い場合
    import_block(conn, "\n".join(build_row(zeny_count=i) for i in [1, 3]))
    conn.execute("DELETE FROM import_issues")

    assert explain_missing_craft(conn, 1, 2) == "2回目はこのバッチに記録がありません。"
