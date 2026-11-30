"""コスト9のスキルについて、練成確率の計算の前提（等確率・2枠の独立）を DB で確かめる。

使い方（DB は読み取り専用で開く。書き換えない）:
    python scripts/analysis/cost9_probability.py "%LOCALAPPDATA%/QuriousCraftingLog/qurious_crafting_log.db" out.txt

出力（防具ごと＋全防具）:
    1. 「コスト9×2＋スロット1」の回数 m と p̂ = m/n、Wilson 95% 区間（スキル欠け無し / 有り）
    2. 等確率の検定: コスト9のスキルが付いた全練成で、28 スキルの出現回数のカイ二乗検定
    3. 独立の検定: コスト9がちょうど2つ付いた練成のうち、同じスキルの重複の割合を二項検定

詳しくは docs/crafting_probability.md。scipy が無い環境でも動くよう、検定は自前で計算する。
"""

import collections
import math
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.core.skill_master import MARKER_SKILL_NAMES, SKILL_MASTER  # noqa: E402

UNDETECTED_SKILL_NAME = "未検出"
COST = {name: cost for cost, names in SKILL_MASTER for name in names}
NINE = next(names for cost, names in SKILL_MASTER if cost == 9)
K = len(NINE)


def chi2_sf(stat: float, df: int) -> float:
    """カイ二乗分布の上側確率（正則化不完全ガンマ関数 Q(df/2, stat/2)）。"""
    a, x = df / 2, stat / 2
    if x <= 0:
        return 1.0
    log_front = -x + a * math.log(x) - math.lgamma(a)
    if x < a + 1:
        term = total = 1 / a
        k = a
        while term > total * 1e-15:
            k += 1
            term *= x / k
            total += term
        return 1 - total * math.exp(log_front)
    b = x + 1 - a
    c, d = 1e300, 1 / b
    h, i = d, 1
    while True:
        an = -i * (i - a)
        b += 2
        d = an * d + b
        d = 1e-300 if abs(d) < 1e-300 else d
        c = b + an / c
        c = 1e-300 if abs(c) < 1e-300 else c
        d = 1 / d
        delta = d * c
        h *= delta
        i += 1
        if abs(delta - 1) < 1e-15:
            return math.exp(log_front) * h


def binom_two_sided(k: int, n: int, p: float) -> float:
    """二項検定の両側 p 値（観測以下の確率の和）。"""
    def pmf(i: int) -> float:
        return math.exp(
            math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1)
            + i * math.log(p) + (n - i) * math.log1p(-p)
        )
    pk = pmf(k)
    return min(1.0, sum(pmf(i) for i in range(n + 1) if pmf(i) <= pk * (1 + 1e-7)))


def wilson(m: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    ph = m / n
    den = 1 + z * z / n
    center = (ph + z * z / (2 * n)) / den
    half = z * math.sqrt(ph * (1 - ph) / n + z * z / (4 * n * n)) / den
    return center - half, center + half


def load(db: str) -> dict[int, list]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    results = {
        rid: [label, slot, []]
        for rid, label, slot in conn.execute(
            "SELECT r.id, b.label, r.slot_add FROM results r JOIN import_batches b ON b.id = r.batch_id"
        )
    }
    for rid, name, value in conn.execute(
        "SELECT rs.result_id, s.name, rs.value FROM result_skills rs JOIN skills s ON s.id = rs.skill_id"
    ):
        results[rid][2].append((name, value))
    return results


def main() -> None:
    db, out_path = sys.argv[1], sys.argv[2]
    results = load(db)
    out = open(out_path, "w", encoding="utf-8")

    def emit(*args: object) -> None:
        print(*args, file=out)

    labels = sorted({label for label, _, _ in results.values()}) + ["全防具"]
    for label in labels:
        n = 0
        events = {"欠け無し": 0, "欠け有り": 0}
        counts: collections.Counter[str] = collections.Counter()
        two = dup = 0
        for lab, slot, skills in results.values():
            if label != "全防具" and lab != label:
                continue
            n += 1
            if any(s in MARKER_SKILL_NAMES or s == UNDETECTED_SKILL_NAME for s, _ in skills):
                continue  # 写っていないスキルがある結果は数えない
            plus = [(s, v) for s, v in skills if v > 0]
            plus9 = [(s, v) for s, v in plus if COST.get(s) == 9]
            for s, v in plus9:
                counts[s] += v
            if sum(v for _, v in plus9) == 2:
                two += 1
                dup += len(plus9) == 1  # 同じスキルが2つなら1行（値2）になる
                if slot == 1 and len(plus9) == len(plus):
                    events["欠け有り" if any(v < 0 for _, v in skills) else "欠け無し"] += 1

        emit(f"\n--- {label}: n={n}")
        for kind, m in events.items():
            lo, hi = wilson(m, n)
            emit(f" コスト9×2＋スロット1（{kind}）: m={m} p̂={m / n:.3g} 95%区間[{lo:.3g}, {hi:.3g}]")
        obs = [counts[s] for s in NINE]
        total = sum(obs)
        expected = total / K
        stat = sum((o - expected) ** 2 / expected for o in obs)
        emit(f" 等確率: 出現{total}回 期待各{expected:.1f} chi2={stat:.1f} df={K - 1} p={chi2_sf(stat, K - 1):.3g}")
        emit("   " + " ".join(f"{s}:{counts[s]}" for s in sorted(NINE, key=lambda s: -counts[s])))
        if two:
            q2 = sum((o / total) ** 2 for o in obs)
            emit(
                f" 独立: コスト9がちょうど2つの練成{two}件中 重複{dup}（{dup / two:.2%}）"
                f" 独立なら{q2:.2%}（{two * q2:.1f}件） 二項p={binom_two_sided(dup, two, q2):.3g}"
            )


if __name__ == "__main__":
    main()
