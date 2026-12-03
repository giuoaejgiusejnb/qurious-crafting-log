import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

MIN_THRESHOLD = 1
MAX_THRESHOLD = 4

# 並び替え条件。値はSQLのORDER BY句（方向は固定）。
# 「練成順」は、取込バッチが新しい順（＝取込が新しいバッチが先）に並べ、
# 同一バッチ内では練成回数の昇順（1回目→最後）に並べる複合ソート。
# 「コストが高い順」の同じコストどうしは練成順に並べる（並びを決めておかないと、ページ送りと
# 練成回数での移動とで、同じコストの行の順番が食い違うことがある）。
SORT_OPTIONS: dict[str, str] = {
    "total_cost_desc": "r.total_cost DESC, r.batch_id DESC, r.zeny_count ASC",
    "craft_order": "r.batch_id DESC, r.zeny_count ASC",
}
DEFAULT_SORT = "craft_order"

# 検索UIのコスト/耐性ドロップダウンの選択肢。設定タブ（防具ごとの初期設定）
# でも同じ選択肢を使うため、ここに集約する。
COST_OPTIONS = [str(n) for n in range(0, 43, 3)]
RESISTANCE_OPTIONS = [str(n) for n in range(-9, 10)]
# 追加スロット（results.slot_add、+0〜+6）の選択肢
SLOT_OPTIONS = [str(n) for n in range(0, 7)]


@dataclass
class SearchParams:
    allowed_skill_ids: list[int] = field(default_factory=list)
    threshold: int = 1
    date_from: str | None = None
    date_to: str | None = None
    batch_id: int | None = None
    label: str | None = None
    min_total_cost: int | None = None
    max_total_cost: int | None = None
    has_deficiency: int | None = (
        None  # 0=無いもののみ, 1=有るもののみ, None=絞り込みなし
    )
    min_resistance: int | None = None
    max_resistance: int | None = None
    min_slot: int | None = None  # 追加スロット（slot_add）。None=絞り込みなし
    max_slot: int | None = None
    sort: str = DEFAULT_SORT
    limit: int = 200
    offset: int = 0

    def __post_init__(self) -> None:
        if not (MIN_THRESHOLD <= self.threshold <= MAX_THRESHOLD):
            raise ValueError(
                f"threshold must be between {MIN_THRESHOLD} and {MAX_THRESHOLD}, got {self.threshold}"
            )
        if self.sort not in SORT_OPTIONS:
            raise ValueError(
                f"sort must be one of {sorted(SORT_OPTIONS)}, got {self.sort!r}"
            )


@dataclass
class SearchResultRow:
    id: int
    batch_id: int
    imported_at: str
    label: str | None
    zeny_count: int
    zeny: int
    slot_add: int
    total_cost: int
    has_deficiency: int
    print_resistance: int
    skill_sum: int
    collected: int


_SELECT_COLUMNS = (
    "id, batch_id, imported_at, label, zeny_count, zeny, slot_add, total_cost, "
    "has_deficiency, print_resistance, skill_sum, collected"
)


def _build_filtered_from_and_where(params: SearchParams) -> tuple[str, list[object]]:
    """スキル集合・コスト・耐性などの絞り込み条件から、FROM句〜WHERE句を組み立てる。

    search_results（一覧取得）とcount_results（全件数取得）の両方で同じ絞り込み
    条件を使うため、共通部分をここに切り出している。戻り値のqueryは
    "FROM ... WHERE 1 = 1 AND ..." までを含み、SELECT句・ORDER BY・
    LIMIT/OFFSETは呼び出し側で付け足す。
    """
    query_args: list[object] = []

    if params.allowed_skill_ids:
        placeholders = ",".join("?" * len(params.allowed_skill_ids))
        query_args.extend(params.allowed_skill_ids)
        query = f"""
            FROM (
                SELECT result_id
                FROM result_skills
                WHERE skill_id IN ({placeholders})
                GROUP BY result_id
                HAVING SUM(CASE WHEN value > 0 THEN value ELSE 0 END) >= ?
            ) matched
            JOIN results r ON r.id = matched.result_id
            WHERE 1 = 1
        """
        query_args.append(params.threshold)
    else:
        query = """
            FROM results r
            WHERE 1 = 1
        """

    if params.date_from is not None:
        query += " AND r.imported_at >= ?"
        query_args.append(params.date_from)
    if params.date_to is not None:
        query += " AND r.imported_at <= ?"
        query_args.append(params.date_to)
    if params.batch_id is not None:
        query += " AND r.batch_id = ?"
        query_args.append(params.batch_id)
    if params.label is not None:
        query += " AND r.label = ?"
        query_args.append(params.label)
    if params.min_total_cost is not None:
        query += " AND r.total_cost >= ?"
        query_args.append(params.min_total_cost)
    if params.max_total_cost is not None:
        query += " AND r.total_cost <= ?"
        query_args.append(params.max_total_cost)
    if params.has_deficiency is not None:
        query += " AND r.has_deficiency = ?"
        query_args.append(params.has_deficiency)
    if params.min_resistance is not None:
        query += " AND r.print_resistance >= ?"
        query_args.append(params.min_resistance)
    if params.max_resistance is not None:
        query += " AND r.print_resistance <= ?"
        query_args.append(params.max_resistance)
    if params.min_slot is not None:
        query += " AND r.slot_add >= ?"
        query_args.append(params.min_slot)
    if params.max_slot is not None:
        query += " AND r.slot_add <= ?"
        query_args.append(params.max_slot)

    return query, query_args


def search_results(
    conn: sqlite3.Connection, params: SearchParams
) -> list[SearchResultRow]:
    """resultsを検索する（最大 params.limit 件）。並び順はparams.sort（SORT_OPTIONS参照、既定は新しい順）。

    許可スキル集合を指定した場合: そのうちresultが持つ正の値の合計（＋2は同じスキル2個分として
    加算）がparams.threshold以上のもののみを対象とする。マイナス値（スキル欠け）は合計に
    含めない（プラスのスキルと相殺されない）。許可集合に含まれないスキルを併せ持っていても
    除外しない（除外はしきい値のみで判定する）。
    result_skills.skill_id にインデックスを張っているため、許可スキル数が少数
    （〜10種類程度）であれば、全件走査ではなくインデックス経由の絞り込みになり高速。

    許可スキル集合を指定しない場合: スキル条件なしで、他の絞り込み条件のみでresultsを検索する。
    """
    select_columns = ", ".join(f"r.{c.strip()}" for c in _SELECT_COLUMNS.split(","))
    from_and_where, query_args = _build_filtered_from_and_where(params)

    query = f"SELECT {select_columns} {from_and_where}"
    query += f" ORDER BY {SORT_OPTIONS[params.sort]} LIMIT ? OFFSET ?"
    query_args = [*query_args, params.limit, params.offset]

    rows = conn.execute(query, query_args).fetchall()
    return [SearchResultRow(*row) for row in rows]


def count_results(conn: sqlite3.Connection, params: SearchParams) -> int:
    """paramsの絞り込み条件（sort/limit/offsetは無視）に合致する件数を返す。

    検索タブでの「全件数」表示や、件数を指定してのページ移動に使う。
    """
    from_and_where, query_args = _build_filtered_from_and_where(params)
    row = conn.execute(f"SELECT COUNT(*) {from_and_where}", query_args).fetchone()
    return row[0]


def find_craft_position(conn: sqlite3.Connection, params: SearchParams, zeny_count: int) -> int | None:
    """単一バッチの検索（params.batch_id）で、練成回数 zeny_count の行が検索結果の何件目か（1始まり）を返す。

    検索結果に無ければ None（理由は explain_missing_craft）。練成回数はバッチごとに 1 から数えるので、
    複数バッチの検索では同じ回数の行がいくつもあり、行が決まらない。そのため単一バッチに限る。
    """
    if params.batch_id is None:
        raise ValueError("find_craft_position needs params.batch_id")
    from_and_where, query_args = _build_filtered_from_and_where(params)
    row = conn.execute(
        f"""
        SELECT position FROM (
            SELECT r.zeny_count AS zeny_count, ROW_NUMBER() OVER (ORDER BY {SORT_OPTIONS[params.sort]}) AS position
            {from_and_where}
        )
        WHERE zeny_count = ?
        """,
        [*query_args, zeny_count],
    ).fetchone()
    return row[0] if row else None


def explain_missing_craft(conn: sqlite3.Connection, batch_id: int, zeny_count: int) -> str:
    """練成回数 zeny_count の行が、単一バッチの検索結果に無い理由を、検索タブに出す文で返す。"""
    if conn.execute(
        "SELECT 1 FROM results WHERE batch_id = ? AND zeny_count = ?", (batch_id, zeny_count)
    ).fetchone():
        return f"{zeny_count}回目は検索条件に合わないため、検索結果にありません。"
    kinds = {
        kind
        for (kind,) in conn.execute(
            "SELECT kind FROM import_issues WHERE batch_id = ? AND zeny_count = ?", (batch_id, zeny_count)
        )
    }
    if "unread" in kinds:
        return (
            f"{zeny_count}回目は確認が必要な画像のため、取り込まれていません。"
            "画像は履歴タブの「エラー」欄から見られます。"
        )
    # 読み込みできなかった行の回は、欠番（飛ばされている練成）としても記録されるので、先に見る
    if "unparsable" in kinds:
        return (
            f"{zeny_count}回目は読み込みできなかった行のため、取り込まれていません"
            "（履歴タブの「エラー」欄）。"
        )
    if "skipped" in kinds:
        return (
            f"{zeny_count}回目は記録が飛ばされているため、取り込まれていません"
            "（履歴タブの「エラー」欄の「飛ばされている練成」）。"
        )
    first, last = conn.execute(
        "SELECT MIN(zeny_count), MAX(zeny_count) FROM results WHERE batch_id = ?", (batch_id,)
    ).fetchone()
    if first is not None and not first <= zeny_count <= last:
        return f"{zeny_count}回目はこのバッチにありません（このバッチは{first}〜{last}回目です）。"
    return f"{zeny_count}回目はこのバッチに記録がありません。"


def fetch_skill_breakdown(
    conn: sqlite3.Connection, result_ids: list[int]
) -> dict[int, list[tuple[str, int]]]:
    """検索結果一覧の表示用に、result_idごとのスキル内訳（名前・値）を取得する。"""
    if not result_ids:
        return {}

    placeholders = ",".join("?" * len(result_ids))
    rows = conn.execute(
        f"""
        SELECT rs.result_id, s.name, rs.value
        FROM result_skills rs
        JOIN skills s ON s.id = rs.skill_id
        WHERE rs.result_id IN ({placeholders})
        ORDER BY rs.result_id, s.name
        """,
        result_ids,
    ).fetchall()

    breakdown: dict[int, list[tuple[str, int]]] = {}
    for result_id, name, value in rows:
        breakdown.setdefault(result_id, []).append((name, value))
    return breakdown


@dataclass
class ResultImage:
    """結果を読み取った画像。画像の画面（app/ui/unread_viewer.py）に渡す。"""

    path: str
    # 所持ゼニーの下3桁までの正確な値（results.zeny は千単位）。下3桁を保存していないバッチでは None
    zeny_exact: int | None


def fetch_result_images(conn: sqlite3.Connection, result_ids: list[int]) -> dict[int, ResultImage]:
    """result_idごとの、その結果を読み取った画像（画像のある結果だけ）。

    画像読み取り（8bit）で、画像のファイル名を保存するようになってから取り込んだ結果にだけある。
    パスは取り込んだときのフォルダのものなので、画像を移動・削除していると開けない。
    """
    if not result_ids:
        return {}
    placeholders = ",".join("?" * len(result_ids))
    rows = conn.execute(
        f"""
        SELECT r.id, b.image_dir, r.image_name, r.zeny, b.zeny_tail
        FROM results r
        JOIN import_batches b ON b.id = r.batch_id
        WHERE r.id IN ({placeholders}) AND r.image_name IS NOT NULL AND b.image_dir IS NOT NULL
        """,
        result_ids,
    ).fetchall()
    return {
        result_id: ResultImage(str(Path(image_dir) / name), None if tail is None else zeny * 1000 + tail)
        for result_id, image_dir, name, zeny, tail in rows
    }


def fetch_distinct_labels(conn: sqlite3.Connection) -> list[str]:
    """検索UIの防具フィルタ用に、これまで取込に使われたlabel（防具名）の一覧を取得する。"""
    rows = conn.execute(
        "SELECT DISTINCT label FROM results WHERE label IS NOT NULL ORDER BY label"
    ).fetchall()
    return [r[0] for r in rows]


def fetch_distinct_import_dates(conn: sqlite3.Connection) -> list[str]:
    """検索UIの取込日時フィルタ用に、実際に取込が行われた日付（YYYY-MM-DD）の一覧を取得する。"""
    rows = conn.execute(
        "SELECT DISTINCT substr(imported_at, 1, 10) FROM import_batches ORDER BY 1"
    ).fetchall()
    return [r[0] for r in rows]
