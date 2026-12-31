"""公開された規則（mhrise-qurious-predictor の docs/RESEARCH.md。MIT）の版のシミュレーター。

https://github.com/Gustavo-Ragazzi/mhrise-qurious-predictor
sim2.py との違い: 1つ目の抽選は防御力、2つ目はスキルに固定。引き直しは枠ごとではなく1回の練成全体で52回まで。
6項目付いたら、7つ目は残りコストに収まる最大の防御力（確率 0 の行も候補。同じコストなら表の先の行。値だけ引く）。同じ種類の合計が0になったら、その種類を
まとめて取り消してコストを戻す。残りが0以下で終わる。カテゴリの確率は表のまま（40・30・10・20）で、合わせ直さない。

V: forced=最初の2つを固定するか / lots=抽選の上限 / cat=カテゴリの確率 / defs=防御力の項目 [(コスト, 値, 値の重み, 重み)]
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _paths  # noqa: E402  リポジトリと作業フォルダの場所（作業フォルダに移動する）
import collections, pickle, random
from concurrent.futures import ProcessPoolExecutor
import sim
from sim import RES, SLOT, SKILL, SKILLS_BY_COST, MAXLV, ARMORS, to_row


def choose(u, weights):
    """u % 重みの合計 で選ぶ（ゲームと同じ）。スキル数 2 と 4 の防具で、マイナスの番目の偶奇が揃うのはこのため"""
    t = u % sum(weights)
    for i, w in enumerate(weights):
        t -= w
        if t < 0:
            return i


class Stream:
    """32bit の整数の乱数の列"""
    def __init__(self, seed, n):
        r = random.Random(seed); self.u = [r.getrandbits(32) for _ in range(n)]


CATS = ("def", "res", "slot", "skill")
W3 = (30, 50, 20)
# hyperWiki のテーブル 6 の防御力の 10 行（表の順。確率 0 の行は普段は出ないが、7 つ目の候補になる）。確率の合計は 80
DEFS80 = [(10, (8, 10, 12), W3, 10), (7, (6, 7, 8), W3, 10), (5, (4, 5, 6), W3, 20), (4, (2,), (1,), 0),
          (3, (2,), (1,), 0), (2, (1,), (1,), 0), (1, (1,), (1,), 20), (0, (-25,), (1,), 0),
          (-3, (-6,), (1,), 10), (-5, (-12,), (1,), 10)]
# 欠けた 20% は、表に無い行「コスト 3・値 2〜4」とみなす（推定）。全体の防御力の分布が合うのはこの形だけ。
# 確率 0 のコスト 3 の行より後に置く: 7 つ目でコストが同じなら表の先の行を使うので、7 つ目は +2 になる
# （前に置くと 6 枠の回に +3 が出るが、実データでは 456 件中 0 件）。docs/crafting_sync.md の「7 つ目の防御力の照合」
DEFS = DEFS80 + [(3, (2, 3, 4), W3, 20)]
BASE = dict(forced=True, lots=52, cat=(40, 30, 10, 20), defs=DEFS)


def craft(S, pos, init, V):
    u = S.u; base = list(init); rem = 10
    ent = []                                   # (種類, 値, コスト)。種類は ("def",) / ("res", 属性) / ("slot",) / ("skill", 名前)
    defs = V["defs"]

    def value(vals, w):
        nonlocal pos
        if len(vals) == 1:
            return vals[0]
        pos += 1
        return vals[choose(u[pos - 1], w)]

    def cancel(g):                             # 合計が0になった種類を取り消して、コストを戻す
        nonlocal ent, rem
        if g != ("slot",) and sum(v for k, v, _ in ent if k == g) == 0:
            rem += sum(c for k, _, c in ent if k == g)
            ent = [e for e in ent if e[0] != g]
            return True
        return False

    k = 0
    while k < V["lots"]:
        if len(ent) == 6:
            fits = [d for d in defs if 0 < d[0] <= rem]
            if not fits:
                break
            cost, vals, w, _ = max(fits, key=lambda d: d[0])
            ent.append((("def",), value(vals, w), cost)); rem -= cost
            if cancel(("def",)):
                continue
            break
        if V["forced"] and k < 2:
            cat = ("def", "skill")[k]
        else:
            cat = CATS[choose(u[pos], V["cat"])]; pos += 1
        k += 1
        if cat == "def":
            cost, vals, w, _ = defs[choose(u[pos], [d[3] for d in defs])]; pos += 1
            v = value(vals, w); g = ("def",)
        elif cat == "res":                     # コストと属性の組が1つの項目なので、乱数は1個
            i = choose(u[pos], [r[3] for r in RES for _ in range(5)]); pos += 1
            cost, vals, w, _ = RES[i // 5]
            v = value(vals, w); g = ("res", i % 5)
        elif cat == "slot":
            cost, v, _ = SLOT[choose(u[pos], [s[2] for s in SLOT])]; pos += 1
            g = ("slot",)
        else:
            cost = SKILL[choose(u[pos], [s[1] for s in SKILL])][0]; pos += 1
            pool = base if cost < 0 else SKILLS_BY_COST[cost]
            x = pool[choose(u[pos], (1,) * len(pool))]; pos += 1
            v = -1 if cost < 0 else 1; g = ("skill", x)
        if cost > rem:
            continue
        if cat == "skill":
            same = sum(1 for e in ent if e[0] == g and e[1] == v)
            if v < 0 and same >= init[x]:
                continue
            if v > 0:
                new = [e[0][1] for e in ent if e[0][0] == "skill" and e[1] > 0 and e[0][1] not in init]
                if x not in init and x not in new and len(init) + len(new) >= 5:
                    continue
                if init.get(x, 0) + same + 1 > MAXLV.get(x, 3):
                    continue
        ent.append((g, v, cost)); rem -= cost
        cancel(g)
        if rem <= 0:
            break
    net = collections.Counter(); res = [0] * 5
    for g, v, _ in ent:
        if g[0] == "skill": net[g[1]] += v
        elif g[0] == "res": res[g[1]] += v
    return dict(slot=sum(v for g, v, _ in ent if g[0] == "slot"), net=dict(net), res=tuple(res),
                deff=sum(v for g, v, _ in ent if g[0] == "def"), n=len(ent), rem=rem), pos


def rows(side, n, S, V):
    pos = 0; out = []
    for _ in range(n):
        r, pos = craft(S, pos, ARMORS[side], V)
        out.append(to_row(r, ARMORS[side]))
    return out


def real_defense():
    det = pickle.load(open("detail.pkl", "rb")); c = {}
    for side, bs in (("ギ", (33, 34, 48, 53, 55, 66)), ("ク", (32, 35, 49, 54, 56, 65))):
        x = collections.Counter(v["defense"] for b in bs for v in det[b].values() if v["defense"] is not None)
        t = sum(x.values()); c[side] = {k: n / t for k, n in x.items()}
    return c


def dist(a, b):
    """2つの分布の食い違い（0=同じ、1=まったく別）"""
    return sum(abs(a.get(k, 0) - b.get(k, 0)) for k in set(a) | set(b)) / 2


N = 8000
CONFIGS = [("公開規則", {}), ("公開規則・欠けを割り直す", dict(defs=DEFS80)),
           ("公開規則・欠け=コスト6", dict(defs=DEFS80 + [(6, (5,), (1,), 20)])), ("固定なし", dict(forced=False))]


def job(a):
    from sync import metrics
    i, seed = a; V = dict(BASE, **CONFIGS[i][1])
    S = Stream(seed, N * 60)
    r = {s: rows(s, N, S, V) for s in ("ギ", "ク")}
    return i, r, metrics(r["ギ"], r["ク"])


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    from fitcat import stats, real, loss, NAMES
    rd = real_defense()
    jobs = [(i, seed) for i in range(len(CONFIGS)) for seed in range(7, 19 if i == 0 else 11)]
    got = collections.defaultdict(list)
    with ProcessPoolExecutor(4) as ex:
        for i, r, m in ex.map(job, jobs):
            got[i].append((r, m))
    for i, (name, _) in enumerate(CONFIGS):
        allr = {s: [x for r, _ in got[i] for x in r[s]] for s in ("ギ", "ク")}
        ms = [m for _, m in got[i]]
        st = {s: stats(allr[s], ARMORS[s]) for s in allr}
        L = sum(loss(st[s], real[s]) for s in st)
        dd = [dist({k: n / len(allr[s]) for k, n in collections.Counter(x["deff"] for x in allr[s]).items()}, rd[s]) for s in allr]
        print(f"{name}（{len(ms)}本）  中身の合わなさ{L:6.3f}  防御力の食い違い ギ{dd[0]:.3f} ク{dd[1]:.3f}")
        for k in ms[0]:
            v = [m[k] for m in ms]
            print(f"    {k:<12} 平均 {sum(v)/len(v):7.3f}  範囲 {min(v):7.3f}〜{max(v):7.3f}")
        if i == 0:
            for j, nm in enumerate(NAMES):
                print(f"    {nm:<10} 実ギ {real['ギ'][j]:7.3f} 模ギ {st['ギ'][j]:7.3f} | 実ク {real['ク'][j]:7.3f} 模ク {st['ク'][j]:7.3f}")
