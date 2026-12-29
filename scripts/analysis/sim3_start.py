"""sim3.py（公開された規則）で、食い違いの始まりの中身を実データと比べる。抽選の上限（52 と 300）の影響も見る。"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _paths  # noqa: E402  リポジトリと作業フォルダの場所（作業フォルダに移動する）
import collections, pickle
from concurrent.futures import ProcessPoolExecutor
import sim3
from aheadcmp import tally, show


def job(seed):
    S = sim3.Stream(seed, sim3.N * 60)
    r = {s: sim3.rows(s, sim3.N, S, sim3.BASE) for s in ("ギ", "ク")}
    r300 = {s: sim3.rows(s, sim3.N, S, dict(sim3.BASE, lots=300)) for s in r}
    C = collections.defaultdict(collections.Counter)
    tally(r["ギ"], r["ク"], C)
    return {k: dict(v) for k, v in C.items()}, r == r300


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    def slot_share(C):
        t = collections.Counter()
        for c in C.values(): t.update(c)
        return sum(n for k, n in t.items() if "ギ追加" in k and "slot違い" in k) / sum(t.values())
    R = collections.defaultdict(collections.Counter)
    for (g, k), (G, K, _) in pickle.load(open("pairs.pkl", "rb")).items():
        if g != 36: tally(G, K, R)
    M = collections.defaultdict(collections.Counter); same = []
    with ProcessPoolExecutor(4) as ex:
        for C, eq in ex.map(job, range(7, 19)):
            same.append(eq)
            for k, v in C.items(): M[k].update(v)
    for name, C in (("実データ", R), ("公開規則", M)):
        show(name, C); print(f"  ギ追加とスロット違いが一緒: {slot_share(C):.1%}")
    print("上限52回と300回で結果が同じ:", sum(same), "/", len(same))
