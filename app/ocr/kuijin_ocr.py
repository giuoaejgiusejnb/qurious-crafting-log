"""傀異錬成結果画面のスクリーンショットから、強化後のステータスを高速に読み取る。

読み取る項目:
  防御力 / スロット / 火〜龍耐性 / スキル名とレベルの増減（最大 3 つ）
  あわせてコスト（6 × 追加スロット数 + レベルが上がったスキルのコスト × 上がったレベル）を出す

方針:
  各項目は固定フォント・固定位置で描画されるため、同じ値の切り出し画像はほぼ
  同一のピクセルになる。そこで
    1. 画面の種類を判定し、各項目を切り出して二値化（マルチプロセス）
    2. 既知テンプレートと照合し、一致しないものだけ新しいテンプレートにする
    3. 新しいテンプレートにラベルを付ける
         アプリ: 取込タブのダイアログで、画像を見てユーザーが選ぶ（start_reading → apply_labels → finish_reading）
         CLI   : templates/review/ の拡大画像を見て templates/*.json を手で編集する
         数値は符号を形で判定し、数字は 1 文字ずつ数字テンプレートと照合して組み立てる
                   （スロットは追加数 "+0"〜"+6"。追加部分の見た目は初期スロットごとに違うので、
                    テンプレートは実行時に --base-slot で指定した初期スロットごとに分けて持つ）
    4. テンプレートを templates/ に保存し、次回以降は照合だけで済ませる
  スキルのレベルの増減は "Lv +1" の文字ではなく、スキル名の下の四角の色を数えて求める
  （緑 1 個 = +1、赤 1 個 = -1）。"なし"（スキルが消えた）のときも減った量が分かる。

  テンプレートは本体ごと（解像度ごと）に分けて持つ。画像は 1280x720 に
  そろえてから処理するので、座標は 1 組で共通。
  レア演出（画面が赤く光る）や HDR の明るさ変化に備え、二値化は切り出し範囲の
  背景（中央値）との差で行う。

使い方（リポジトリ直下で実行）:
  python -m app.ocr.kuijin_ocr --base-slot 3 --zenny-step 4000 samples/base_slot3/1001_1 -o result.txt
  （--detail detail.csv を付けると、1 枚ごとの詳しい読み取り結果も CSV で出す）
  python -m app.ocr.kuijin_ocr --base-slot 6 samples/base_slot6/switch2 --slot-sheet slot_check.png   # スロットの名前を目で確認する
  python -m app.ocr.kuijin_ocr --save-signature screen1 <結果画面の画像>   # 画面判定用の見本を作る

アプリ（取込タブの「画像から取込」）からは read_images() を呼ぶ。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from collections import Counter
from concurrent.futures import Executor, ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import cv2
import numpy as np

from app.core.parser import repeated_skill_names
from app.core.skill_master import (
    HIDDEN_MINUS_SKILL_NAME,
    HIDDEN_SOME_MINUS_SKILL_NAME,
    SKILL_MASTER,
    UNKNOWN_SKILL_NAME,
)
from app.ocr.spec import (
    HIDDEN_ALL_MINUS,
    HIDDEN_SOME_MINUS,
    HIDDEN_UNKNOWN,
    HIDDEN_VIOLATION,
    RESISTS as SPEC_RESISTS,
    SpecChecker,
    classify_hidden,
)

BASE_SIZE = (1280, 720)   # (幅, 高さ) この大きさにそろえてから処理する
# 同梱の見本（確認済みのテンプレート）。CLI は既定でここを読み書きする。
# アプリもここを読む（読むだけ。新しい見本は保存しない。OcrSession.bank）
BUNDLED_TEMPLATE_DIR = Path(__file__).with_name("templates")

# 同一テンプレートとみなす条件: 全体の 1 - IoU と、文字 1 つ分（BLOCK_W 幅）ごとの 1 - IoU の最大値
# （全体だけだと「火属性攻撃強化」と「氷属性攻撃強化」のような 1 文字違いが一致してしまう）
MATCH_THRESHOLD = {"default": (0.15, 0.2),
                   # 二値化した「雷」と「龍」は、別の行の「龍」同士より近いことがあるため、
                   # スキル名はほぼ完全一致のときだけまとめる（違う見本になればラベル入力で見分ける）
                   "name": (0.03, 0.15),
                   # 文字は 1 文字ずつなので全体の IoU だけ。0.15 では、同じ数字の少し違う描かれ方（0.152 など）が
                   # 当たらず、バッチによっては数百枚が読めなかった。違うラベルの見本どうしでいちばん近いのは
                   # 「6」と「8」（0.214・0.221）なので、それより十分小さい 0.18 にした（2026-11-04。
                   # 同梱の見本を 1 つずつ抜いて残りに当てると、0.30 まで違うラベルに当たるものは 0）
                   "glyph": (0.18, 1.0),
                   "money_glyph": (0.18, 1.0)}
BLOCK_W = 16
SIGNATURE_THRESHOLD = 0.3
MIN_INK = 40              # スキル名行の画素数がこれ未満ならスキル無し
MIN_CONTRAST = 30         # 割合で決めるしきい値の下限（何も書かれていない欄でノイズを拾わないため）
DIGIT_SHAPE = (20, 14)    # 数値の 1 文字（符号・数字）の切り出しサイズ


@dataclass(frozen=True)
class Region:
    x0: int
    y0: int
    x1: int
    y1: int
    channel: str      # "min": 白文字用 / "max": 色付き文字用 / "gb": 灰色・緑のアイコン用（赤い演出光を無視）
    contrast: float   # 背景との差がこれ以上なら文字とみなす。1 未満なら「最も明るい画素と背景の差」に対する割合
    min_component: int = 3    # これ未満の画素数の点はノイズ（JPEG ノイズ・演出のきらめき）として捨てる
    right_aligned: bool = False   # 右寄せの数値の欄。値の文字から離れた成分を捨てる（drop_detached）

    @property
    def shape(self) -> tuple[int, int]:
        return self.y1 - self.y0, self.x1 - self.x0

    def threshold(self, img: np.ndarray, dy: int = 0) -> np.ndarray:
        """切り出し範囲を背景との差で二値化する（位置はそろえない）。"""
        crop = img[self.y0 + dy:self.y1 + dy, self.x0:self.x1]
        if self.channel == "min":
            ch = crop.min(axis=2)
        elif self.channel == "gb":
            ch = crop[..., :2].max(axis=2)   # BGR の B と G
        else:
            ch = crop.max(axis=2)
        diff = ch.astype(np.int16) - int(np.median(ch))
        thr = self.contrast if self.contrast >= 1 else max(self.contrast * diff.max(), MIN_CONTRAST)
        return diff > thr

    def ink(self, img: np.ndarray, dy: int = 0) -> np.ndarray:
        """二値化し、右寄せの数値の欄では値の一部でない成分を捨てる（位置はそろえない）。"""
        ink = self.threshold(img, dy)
        return drop_detached(ink) if self.right_aligned else ink

    def binarize(self, img: np.ndarray, dy: int = 0) -> np.ndarray:
        return align(self.ink(img, dy), self.min_component)


# 右寄せの数値の欄（幅 72）で、値の文字の右端は 63〜66 画素目に必ずある（別のユーザーの 1,850 枚で確認。
# 文字の右に光の粒があるときも 71 画素目まで）。文字どうしのすき間は 5 画素以下。
VALUE_ANCHOR_X = 60   # 右端がこれより右にある成分から、値の文字をたどり始める
DETACHED_GAP = 10     # 右にある文字との間がこれ以上空いている成分は、値の一部ではない


def drop_detached(ink: np.ndarray) -> np.ndarray:
    """右寄せの数値の欄の二値画像から、値の文字とつながらない成分（演出の光・火花）を消す。

    値の一部になりうる成分（数字・"+" の高さがあるものか、横長の "-" の形）を右端からたどり、右にある成分との間が
    DETACHED_GAP 以上空いたら、そこから左はすべて消す。右端（VALUE_ANCHOR_X より右）に届く成分が無ければ、
    値の文字は写っていない（灰色の "-" が、近くの明るい光のせいで二値化で消えた）ので、すべて消す
    （何も無ければ read_number は "-" と読む）。
    耐性が「+4」のとき、その値のまわりに出る赤い火花が 1 つ上の行の欄にかかり、読めない値になっていた。
    """
    n, _, stats, _ = cv2.connectedComponentsWithStats(ink.astype(np.uint8), connectivity=8)
    spans = sorted(((int(x), int(x + w)) for x, _, w, h, _ in stats[1:] if h > 5 or (h <= 4 and w >= max(3, 2 * h))),
                   key=lambda span: -span[1])
    left: int | None = None
    for x0, x1 in spans:
        if left is None:
            if x1 <= VALUE_ANCHOR_X:
                break
        elif left - x1 >= DETACHED_GAP:
            break
        left = x0 if left is None else min(left, x0)
    out = ink.copy()
    out[:, : ink.shape[1] if left is None else max(left - DETACHED_GAP, 0)] = False
    return out


def _keep_components(ink: np.ndarray, min_component: int) -> np.ndarray:
    n, labels, stats, _ = cv2.connectedComponentsWithStats(ink.astype(np.uint8), connectivity=8)
    return np.isin(labels, [i for i in range(1, n) if stats[i, cv2.CC_STAT_AREA] >= min_component])


def align_offset(ink: np.ndarray, min_component: int) -> tuple[int, int]:
    """align で左上にそろえるときのずらし量 (y, x)。文字が無ければ (0, 0)。"""
    ys, xs = np.nonzero(_keep_components(ink, min_component))
    return (int(ys.min()), int(xs.min())) if len(ys) else (0, 0)


def align(ink: np.ndarray, min_component: int) -> np.ndarray:
    """小さな点を除き、文字の左上を (0, 0) にそろえる。

    行の間隔が整数でなく、同じ文字でも 1〜2 画素ずれることがあるため。
    """
    keep = _keep_components(ink, min_component)
    ys, xs = np.nonzero(keep)
    out = np.zeros_like(ink)
    if len(ys):
        y0, x0 = ys.min(), xs.min()
        out[: ink.shape[0] - y0, : ink.shape[1] - x0] = keep[y0:, x0:]
    return out


def locate_glyph(img: np.ndarray, region: Region, dy: int, glyph: np.ndarray) -> tuple[int, int, int, int] | None:
    """region の中で、1 文字の見本 glyph（DIGIT_SHAPE）に最も近い文字の位置 (x, y, 幅, 高さ) を画像の座標で返す。

    ラベル入力の確認画像で、どの文字を切り取ったかを枠で示すために使う（読み取りには使わない）。
    """
    ink = region.ink(img, dy)
    oy, ox = align_offset(ink, region.min_component)
    bits = align(ink, region.min_component)
    n, labels, stats, _ = cv2.connectedComponentsWithStats(bits.astype(np.uint8), connectivity=8)
    best, best_dist = None, 1.0
    for c in range(1, n):
        x, y, w, h = (int(v) for v in stats[c, :4])
        part = (labels[y:y + h, x:x + w] == c)[: DIGIT_SHAPE[0], : DIGIT_SHAPE[1]]
        cand = np.zeros(DIGIT_SHAPE, dtype=bool)
        cand[: part.shape[0], : part.shape[1]] = part
        # "-" が隣の数字とつながっている形もあるので、右端をそろえた形とも比べる
        right = np.zeros(DIGIT_SHAPE, dtype=bool)
        tail = (labels[y:y + h, x:x + w] == c)[: DIGIT_SHAPE[0], -DIGIT_SHAPE[1]:]
        tail = tail[:, tail.any(axis=0).argmax():] if tail.any() else tail
        right[: tail.shape[0], : tail.shape[1]] = tail
        dist = min(iou_distance(glyph.reshape(1, -1), cand.reshape(-1))[0],
                   iou_distance(glyph.reshape(1, -1), right.reshape(-1))[0])
        if dist < best_dist:
            best, best_dist = (region.x0 + ox + x, region.y0 + dy + oy + y, w, h), dist
    return best


# 各項目の切り出し位置（1280x720 基準）。
NAME = Region(536, 366, 760, 389, "min", 100)
# レベルの四角（1 個 = 1 レベル）の中心。青 = 残ったレベル、赤 = 減った分、緑 = 増えた分、灰 = 空き
BAR_X0, BAR_PITCH, BAR_Y = 560, 16, 403
MAX_LEVEL = 8
ICON_X0, ICON_Y0, ICON_X1, ICON_Y1 = 521, 385, 539, 400   # スキル名の左のアイコン（1 行目）
VALUE_W, VALUE_H = 72, 22
SLOT = Region(660, 183, 762, 206, "gb", 50)
SKILL_DY = [0, 51, 101]    # 2・3 行目のずれ（間隔は約 50.5 画素）
MAX_SKILLS = len(SKILL_DY)
RESIST_NAMES = ["fire", "water", "thunder", "ice", "dragon"]
RESIST_Y = [207, 231, 256, 281, 303]


def value_region(y: int) -> Region:
    # 数値は色付き（緑・赤）と灰色（変化なしの "-"）があり、きらめき（薄いピンク）が重なることがある。
    # 最も明るい画素に対する割合で二値化すると、きらめきが消え、符号と数字の間のすき間も残る。
    return Region(690, y, 690 + VALUE_W, y + VALUE_H, "max", 0.6, min_component=3, right_aligned=True)


# 画面の種類。上から順に判定するので、見本が他の画面にも一致しうるもの（screen1 の見出しは
# screen2 にもある）は後ろに置く。dy は下の座標（screen1 基準）からの縦方向のずれ。
# 見本は --save-signature <名前> <画像> で作る（別の描かれ方の見本を足すときは <名前>_<描かれ方>）。
LAYOUTS: dict[str, dict] = {
    # 強化後のステータスの下に「◀ L 1/2 R ▶」の切り替えがあり、以下が 25 画素下がる画面
    "screen2": {"signature": Region(570, 156, 612, 178, "min", 100), "dy": 25},
    # 「傀異強化結果」の見出し（右の飾りは出たり消えたりするので含めない）
    "screen1": {"signature": Region(400, 90, 565, 114, "min", 100), "dy": 0},
}

# 右上の所持金（黄色の数字、右寄せ、最大 8 桁）。画面の種類によらず位置は同じ。
# 値は画像ごとに毎回違うので、数値全体のテンプレートは作らず 1 文字ずつ照合する（フォントが
# 他の数値と違うので、文字テンプレートも別に持つ）。
MONEY = Region(1138, 18, 1226, 44, "max", 0.6, min_component=3)

FIELDS: dict[str, tuple[str, Region]] = {
    "defense": ("value", value_region(158)),
    "slot": ("slot", SLOT),
    **{name: ("value", value_region(y)) for name, y in zip(RESIST_NAMES, RESIST_Y)},
}

KIND_SHAPE = {"name": NAME.shape, "value": (VALUE_H, VALUE_W),
              "slot": SLOT.shape, "glyph": DIGIT_SHAPE, "money_glyph": DIGIT_SHAPE}

# slot_base は --base-slot で指定した初期スロット、slot_add はスロットのテンプレートのラベル（追加数）
OUTPUT_COLUMNS = ["defense", "slot_base", "slot_add", *RESIST_NAMES] + [
    c for i in range(MAX_SKILLS) for c in (f"skill{i + 1}", f"lv{i + 1}")
] + ["cost", "money_k"]
COLUMNS = ["defense", "slot", *RESIST_NAMES] + [
    c for i in range(MAX_SKILLS) for c in (f"skill{i + 1}", f"lv{i + 1}")
]


SKILL_COST = {name: cost for cost, names in SKILL_MASTER for name in names}
SLOT_COST = 6   # スロット 1 つ追加あたりのコスト


def calc_cost(values: dict[str, str]) -> str:
    """コスト = 6 × 追加スロット数 + Σ（レベルが上がったスキルのコスト × 上がったレベル）。

    レベルが下がったスキルはコストに含めない。値が読めていない（"?"）か、skill_master に
    無いスキルがあるときは "?"。

    属性耐性のコストは含めない。画面には属性ごとの合計しか出ないため、+2 が 1 回か +1 が 2 回か、
    プラスとマイナスが打ち消し合っていないかが分からず、画像から一意に決まらない
    （仕様の制約を使っても一意に決まるのは約 15%）。
    """
    if "?" in values["slot_add"]:
        return "?"
    cost = SLOT_COST * int(values["slot_add"])
    for i in range(1, MAX_SKILLS + 1):
        name, lv = values[f"skill{i}"], values[f"lv{i}"]
        if not name:
            continue
        if "?" in name or "?" in lv or name not in SKILL_COST:
            return "?"
        if int(lv) > 0:
            cost += SKILL_COST[name] * int(lv)
    return str(cost)


# ---------------------------------------------------------------- 切り出し

def imread(path: str | Path, flags: int = cv2.IMREAD_COLOR) -> np.ndarray | None:
    """画像を読み込む。読めなければ None。

    cv2.imread は、Windows では日本語などを含むパス（ユーザー名が日本語の PC の %LOCALAPPDATA%、
    日本語の名前のフォルダなど）を開けず None を返す。画面判定の見本が読めないと、すべての画像が
    「結果画面以外」になる。Python でファイルを読んでから展開すれば、パスの文字に左右されない。
    """
    try:
        data = np.fromfile(path, dtype=np.uint8)
    except OSError:
        return None
    return cv2.imdecode(data, flags) if data.size else None


def imwrite(path: str | Path, img: np.ndarray) -> None:
    """画像を保存する（cv2.imwrite も、日本語などを含むパスには書き込めない）。形式は拡張子で決まる。"""
    ok, buf = cv2.imencode(Path(path).suffix, img)
    if not ok:
        raise OSError(f"画像を保存できません: {path}")
    buf.tofile(path)


def load_image(path: str) -> tuple[np.ndarray, str] | None:
    img = imread(path)
    if img is None:
        return None
    device = f"{img.shape[1]}x{img.shape[0]}"
    if (img.shape[1], img.shape[0]) != BASE_SIZE:
        img = cv2.resize(img, BASE_SIZE, interpolation=cv2.INTER_AREA)
    return img, device


# 確認が必要な画像を見てもらうときに切り出す範囲（強化後のステータスの枠と、右の防具名。x0, y0, x1, y1）
RESULT_VIEW_AREA = (495, 88, 1140, 615)


def result_view_png(path: str) -> bytes | None:
    """結果画面の、強化後のステータスと防具名の部分を PNG で返す。画像を読めなければ None。"""
    loaded = load_image(path)
    if loaded is None:
        return None
    x0, y0, x1, y1 = RESULT_VIEW_AREA
    ok, buf = cv2.imencode(".png", loaded[0][y0:y1, x0:x1])
    return buf.tobytes() if ok else None


# 画面の種類ごとの見本（1 枚以上）。文字の描かれ方は本体とモードで違うので、描かれ方ごとに 1 枚ずつ持つ:
# {layout}.png（携帯モード。初代の Switch のドックもこれに当たる）と {layout}_{名前}.png（Switch 2 の TV モードなど）
_signatures: dict[str, np.ndarray] = {}


def signature_dir(template_dir: Path) -> Path:
    return template_dir / "screens"


def _init_worker(template_dir: Path) -> None:
    for layout in LAYOUTS:
        d = signature_dir(template_dir)
        sigs = [imread(p, cv2.IMREAD_GRAYSCALE) for p in [d / f"{layout}.png", *sorted(d.glob(f"{layout}_*.png"))]
                if p.exists()]
        sigs = [sig.reshape(-1) > 0 for sig in sigs if sig is not None]
        if sigs:
            _signatures[layout] = np.array(sigs)


def iou_distance(bank: np.ndarray, bits: np.ndarray) -> np.ndarray:
    inter = (bank & bits).sum(axis=1)
    union = (bank | bits).sum(axis=1)
    # 両方とも空（変化なしで何も描かれない欄）は一致とみなす。1 にすると毎回新規登録される
    return np.where(union > 0, 1.0 - inter / np.maximum(union, 1), 0.0)


def block_distance(bank: np.ndarray, bits: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
    """BLOCK_W 幅の区画ごとの 1 - IoU のうち、最も大きいもの（1 文字だけ違う、を見逃さないため）。"""
    h, w = shape
    nb = -(-w // BLOCK_W)
    pad = ((0, 0), (0, 0), (0, nb * BLOCK_W - w))
    a = np.pad(bank.reshape(-1, h, w), pad).reshape(-1, h, nb, BLOCK_W)
    b = np.pad(bits.reshape(1, h, w), pad).reshape(1, h, nb, BLOCK_W)
    inter = (a & b).sum(axis=(1, 3))
    union = (a | b).sum(axis=(1, 3))
    return np.where(union > 0, 1.0 - inter / np.maximum(union, 1), 0.0).max(axis=1)


def detect_screen(img: np.ndarray) -> str | None:
    for layout, sigs in _signatures.items():
        bits = LAYOUTS[layout]["signature"].binarize(img)
        if iou_distance(sigs, bits.reshape(-1)).min() < SIGNATURE_THRESHOLD:
            return layout
    return None


def extract(path: str) -> dict | None:
    """1 枚分の各項目を二値化して返す。読めない画像は None、結果画面でなければ screen=None。"""
    loaded = load_image(path)
    if loaded is None:
        return None
    img, device = loaded
    screen = detect_screen(img)
    out = {"device": device, "screen": screen, "crops": {}, "levels": {}, "money": [], "features": {},
           "value_colors": {}}
    if screen is None:
        return out
    base = LAYOUTS[screen]["dy"]
    for field, (kind, region) in FIELDS.items():
        ink = region.ink(img, base)
        out["crops"][field] = (kind, np.packbits(align(ink, region.min_component)))
        if kind == "value":
            out["value_colors"][field] = value_color(img, region, base, ink)
    for i in range(MAX_SKILLS):
        dy = base + SKILL_DY[i]
        name = NAME.binarize(img, dy)
        if name.sum() < MIN_INK:
            break
        out["crops"][f"skill{i + 1}"] = ("name", np.packbits(name))
        out["levels"][f"lv{i + 1}"] = read_level_bar(img, dy)
        out["features"][i + 1] = skill_features(img, dy)
    out["money"] = [np.packbits(g) for g in split_glyphs(MONEY.binarize(img))]
    return out


def split_glyphs(bits: np.ndarray) -> list[np.ndarray]:
    """二値画像を連結成分ごとに左から切り出し、DIGIT_SHAPE の左上にそろえて返す。"""
    n, labels, stats, _ = cv2.connectedComponentsWithStats(bits.astype(np.uint8), connectivity=8)
    glyphs = []
    for c in sorted(range(1, n), key=lambda i: stats[i, cv2.CC_STAT_LEFT]):
        x, y, w, h = stats[c, :4]
        part = (labels[y:y + h, x:x + w] == c)[: DIGIT_SHAPE[0], : DIGIT_SHAPE[1]]
        glyph = np.zeros(DIGIT_SHAPE, dtype=bool)
        glyph[: part.shape[0], : part.shape[1]] = part
        glyphs.append(glyph)
    return glyphs


def square_color(pixel: np.ndarray) -> str:
    """レベルの四角 1 個の色。明るい色付きのもの以外（灰色の空き・背景・赤い演出光）は ""。

    赤い四角は R≒180、レア演出で赤く光った背景は R≒100 なので、その間で区切る。
    """
    b, g, r = (int(v) for v in pixel)
    if max(b, g, r) < 130:
        return ""
    if g > r + 60 and g > b + 60:
        return "G"
    if r > g + 60 and r > b + 60:
        return "R"
    if b > r + 60:
        return "B"
    return "?"


def level_squares(img: np.ndarray, dy: int) -> str:
    """スキル名の下の四角の並び（G 緑 / R 赤 / B 青 / g 空きの灰色 / ? 不明）。長さ = そのスキルの最大レベル。

    左から 8 個分の位置を見て、四角でない所（背景。赤く光った背景も含む）で止める。
    """
    y = BAR_Y + dy
    bar = ""
    for x in range(BAR_X0, BAR_X0 + BAR_PITCH * MAX_LEVEL, BAR_PITCH):
        px = np.median(img[y - 1:y + 2, x - 1:x + 2].reshape(-1, 3), axis=0)
        c = square_color(px)
        if not c:
            b, g, r = (int(v) for v in px)
            if max(b, g, r) < 38 or max(b, g, r) - min(b, g, r) >= 12:   # 空きの灰色は差が 5 程度
                break                   # 四角の並びの終わり
            c = "g"
        bar += c
    return bar


def read_level_bar(img: np.ndarray, dy: int) -> str:
    """スキル名の下の四角を数え、レベルの増減を "+1" "-2" などで返す。

    数えるのは四角の並びの中だけ（level_squares）。以前は 8 個分の位置をすべて見ていて、並びより右の空いた所に
    レア演出の赤い光の粒が重なると、赤い四角として数えていた（火事場力 -1 を -2 と読んで、そのまま取り込まれた
    例がある。2026-10-17。docs/ocr_render_difference.md）。
    サンプル全体で、文字 "Lv +n" がオレンジになるのは空き（灰色）が無い＝最大レベルに
    達したとき、緑になるのは空きが残っているときだった。色は増減の判定には使わない。
    """
    colors = level_squares(img, dy)
    delta = colors.count("G") - colors.count("R")
    if "?" in colors or delta == 0:
        return "?"
    return f"{delta:+d}"


def skill_features(img: np.ndarray, dy: int) -> dict[str, str]:
    """整合性チェック用に、スキル 1 行分の見た目を記録する。

    bar   : 四角の並び（level_squares）。長さ = そのスキルの最大レベル
    color : "Lv ±n" の文字色（green / orange / red）
    icon  : スキル名の左のアイコンの色（明るい画素の BGR 中央値, "b:g:r"）
    """
    bar = level_squares(img, dy)
    text = img[392 + dy:414 + dy, 700:762].astype(int)
    ink = text.max(axis=2) > 150
    color = ""
    if ink.sum() >= 10:
        b, g, r = (text[..., k][ink].mean() for k in range(3))
        color = "green" if g > r + 60 else "orange" if (r > 150 and g > 90) else "red" if r > g + 60 else "?"
    icon = img[ICON_Y0 + dy:ICON_Y1 + dy, ICON_X0:ICON_X1].reshape(-1, 3).astype(int)
    bright = icon[icon.max(axis=1) > 110]
    icon_s = ":".join(str(int(v)) for v in np.median(bright, axis=0)) if len(bright) >= 8 else ""
    return {"bar": bar, "color": color, "icon": icon_s}


def extract_batch(paths: list[str]) -> list[dict | None]:
    return [extract(p) for p in paths]


# ---------------------------------------------------------------- テンプレート

class TemplateBank:
    """本体 × 項目種別ごとの、二値化画像とラベルの対応表。

    ラベルは templates/<本体>_<種別>.json に保存される。スロットと数字のラベルは
    templates/review/ の拡大画像を見ながら手で書き換える。
    """

    def __init__(self, template_dir: Path, device: str, kind: str, variant: str = "") -> None:
        self.template_dir = template_dir
        self.device, self.kind = device, kind
        self.shape = KIND_SHAPE[kind]
        self.bits = np.zeros((0, self.shape[0] * self.shape[1]), dtype=bool)
        self.labels: list[str | None] = []
        self.sources: list[tuple[str, str] | None] = []   # 新規テンプレートの元画像と項目（OCR 用）
        self.variant = variant   # 同じ種別でテンプレートを分けるときの接尾辞（スロットの "_base3" など）
        # False なら、新しい見本を保存せず、ラベルも聞かない（アプリで、同梱の見本だけで読むとき。OcrSession.bank）
        self.saved = True
        stem = template_dir / f"{device}_{kind}{variant}"
        self.npz_path, self.json_path = stem.with_suffix(".npz"), stem.with_suffix(".json")
        if self.npz_path.exists():
            self.bits = np.load(self.npz_path)["bits"]
            self.labels = json.loads(self.json_path.read_text(encoding="utf-8"))
            self.sources = [None] * len(self.labels)
        self.new_from = len(self.labels)
        self.cache: dict[bytes, int] = {}

    @property
    def name(self) -> str:
        return f"{self.device}_{self.kind}{self.variant}"

    def is_unlabeled(self, i: int) -> bool:
        """ラベルが確定していないか。未設定のほか、スロットの "?slot#n"（未設定の印）と、
        "?" を含むスキル名（以前の EasyOCR による自動ラベル付けで候補が僅差だったもの）も確定していないとみなす。"""
        label = self.labels[i]
        if label is None:
            return True
        return self.kind in ("name", "slot") and "?" in label

    def match(self, bits: np.ndarray, source: tuple[str, str] | None = None) -> int:
        """一致するテンプレート番号を返す。無ければ新規登録する。

        基準（MATCH_THRESHOLD）の外の近い見本に当てることはしない。スキル名とスロット欄でゆるい基準を
        試したが、見本に無い形が来たときに違うラベルの見本に当たる余地を否定できず、やめた
        （2026-10-11。docs/ocr_render_difference.md）。読めないものは、取り込まずに画像を見てもらう。
        文字（防御力・耐性・ゼニー）だけは、違う数字との差を測って基準を 0.18 にした（2026-11-04。docs/ocr.md）。
        """
        bits = bits.reshape(-1)
        if len(self.labels):
            whole, block = MATCH_THRESHOLD.get(self.kind, MATCH_THRESHOLD["default"])
            dist = iou_distance(self.bits, bits)
            dist = np.where(block_distance(self.bits, bits, self.shape) < block, dist, 1.0)
            best = int(dist.argmin())
            if dist[best] < whole:
                # 保存済みのテンプレートは元画像が分からないので、最初に当たった画像を覚えておく
                # （ラベルが確定していない見本の確認画像に使う）
                if self.sources[best] is None:
                    self.sources[best] = source
                return best
        self.bits = np.vstack([self.bits, bits])
        self.labels.append(None)
        self.sources.append(source)
        return len(self.labels) - 1

    def unpack(self, packed: np.ndarray) -> np.ndarray:
        return np.unpackbits(packed)[: self.bits.shape[1]].astype(bool)

    def save(self) -> None:
        self.template_dir.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(self.npz_path, bits=self.bits)
        self.json_path.write_text(json.dumps(self.labels, ensure_ascii=False, indent=1), encoding="utf-8")
        review = self.template_dir / "review" / self.name
        review.mkdir(parents=True, exist_ok=True)
        for i in range(self.new_from, len(self.labels)):
            img = self.bits[i].reshape(self.shape).astype(np.uint8) * 255
            imwrite(review / f"{i:04d}.png", cv2.resize(img, None, fx=4, fy=4, interpolation=cv2.INTER_NEAREST))


# ---------------------------------------------------------------- ラベル付け

def read_number(bits: np.ndarray, glyphs: TemplateBank, source: tuple[str, str] | None = None) -> str:
    """二値化済みの '+24' '-3' '-'（変化なし）などを 1 文字ずつ文字テンプレートと照合して読む。

    "-" は数画素しかなく
    テンプレート照合では揺れるので、横長の形かどうかで判定する。それ以外の文字は
    テンプレートにし、ラベル（"+" "0"〜"9"）は手で付ける。
    ラベルが空文字 "" の文字はノイズ（演出の粒など）として無視する。読めない文字は '?'。
    source（この数値の元画像と項目）は新しい文字テンプレートに記録し、ラベル入力の確認画像に使う。

    灰色の "-"（変化なし）は暗いため、近くに明るい演出の粒があると二値化で消える。
    色付きの数値は粒より明るく消えないので、何も残らなければ "-" とみなす。
    """
    n, labels, stats, _ = cv2.connectedComponentsWithStats(bits.astype(np.uint8), connectivity=8)
    text = ""
    # 数字・"+" の上下の範囲。"-" はその中央付近にあるので、上端・下端の横長の粒（演出）は除く
    tall = [c for c in range(1, n) if stats[c, cv2.CC_STAT_HEIGHT] > 5]
    top = bottom = 0   # tall が無いときは使わない
    if tall:
        top = min(stats[c, cv2.CC_STAT_TOP] for c in tall)
        bottom = max(stats[c, cv2.CC_STAT_TOP] + stats[c, cv2.CC_STAT_HEIGHT] for c in tall)
    for c in sorted(range(1, n), key=lambda i: stats[i, cv2.CC_STAT_LEFT]):
        x, y, w, h = stats[c, :4]
        part = labels[y:y + h, x:x + w] == c
        if h <= 4 and w >= max(3, 2 * h):
            margin = (bottom - top) * 0.2 if tall else 0
            if not tall or top + margin <= y + h / 2 <= bottom - margin:
                text += "-"
            continue
        if h <= 5:   # 横長でない小さな点は演出の粒（数字・"+" はもっと背が高い）
            continue
        # "-" が隣の数字とつながった場合は、左端の横棒部分（高さ 4 以下の列）を切り離す。
        # "7" の上辺と区別するため横棒が上下の中央付近にあるときだけ、
        # "+" と区別するため右端も横棒（高さ 4 以下）で終わる形は除く。
        heights = part.sum(axis=0)
        bar = int(np.argmax(heights > 4)) if (heights > 4).any() else w
        rows = np.nonzero(part[:, :bar].any(axis=1))[0] if bar else np.array([], dtype=np.intp)
        is_plus = heights[-1] <= 4 and (heights > 4).sum() <= 3
        if 3 <= bar < w and not is_plus and rows.max() - rows.min() < 4 and h * 0.3 <= rows.mean() <= h * 0.7:
            text += "-"
            part = part[:, bar:]
            part = part[part.any(axis=1)]
            if not part.any():
                continue
        glyph = np.zeros(DIGIT_SHAPE, dtype=bool)
        part = part[: DIGIT_SHAPE[0], : DIGIT_SHAPE[1]]
        glyph[: part.shape[0], : part.shape[1]] = part
        label = glyphs.labels[glyphs.match(glyph, source)]
        text += "?" if label is None else label
    # 灰色の "-" のそばに演出の粒（横長の小さな点）があると "--" になる。本物の値に "-" が
    # 2 つ続くことは無いので 1 つにまとめる
    while "--" in text:
        text = text.replace("--", "-")
    if text.isdigit():
        return NO_SIGN + text   # 符号が読めていない。数字の色が分かれば、それで符号を決める（with_sign_by_color）
    return checked_number(text or "-")


# 数字は読めたが符号が見つからなかった値の印（値の見本のラベルの先頭に付ける。"?" を含むので、
# そのまま外に出ても読めない値として扱われる）
NO_SIGN = "±?"


def value_color(img: np.ndarray, region: Region, dy: int, ink: np.ndarray) -> str:
    """数値の欄の文字（ink = region.ink(img, dy)）の色。増えた値は緑（"green"）、減った値は赤（"red"）。
    変化なしの灰色の "-" などは ""。"""
    px = img[region.y0 + dy:region.y1 + dy, region.x0:region.x1][ink].astype(int)
    if len(px) < 5:
        return ""
    b, g, r = np.median(px, axis=0)
    if g > r + 60 and g > b + 60:
        return "green"
    if r > g + 60 and r > b + 60:
        return "red"
    return ""


def with_sign_by_color(text: str, color: str) -> str:
    """符号が読めていない値（NO_SIGN）の符号を、数字の色で決める。色が分からなければ、読めない値（数字 + "?"）。

    Switch 2 の TV モードでは、雷耐性の行のマイナスの "-" が 2 行の画素にまたがって暗く描かれ、二値化で消える
    （数字は残る）。増えた値は緑、減った値は赤で描かれるので、符号は色でも分かる。符号が読めている値には使わない。
    """
    if not text.startswith(NO_SIGN):
        return text
    digits = text[len(NO_SIGN):]
    return {"green": "+", "red": "-"}.get(color, "") + digits + ("" if color in ("green", "red") else "?")


def checked_number(text: str) -> str:
    """読んだ数値が "-"（変化なし）か、符号と数字の形（"+24" "-3"）でなければ、読めない値の印 "?" を付けて返す。

    文字のラベルの選び間違い（演出の粒に "+" を付けたなど）や、文字が切れて 2 つに分かれたときに "+1+" の
    ような値になる。そのまま数値として扱うと取込全体がエラーで止まるので、その行だけを読めない行にする。
    """
    if "?" in text or re.fullmatch(r"-|[+-][0-9]+", text):
        return text
    return text + "?"


def read_money(glyphs: TemplateBank, ids: list[int]) -> str:
    """所持金の数字をそのまま返す（"58836017"）。ラベル "" の文字はノイズとして無視、未設定は "?"。"""
    labels = [glyphs.labels[i] for i in ids]
    if any(lab is None for lab in labels):
        return "?"
    digits = "".join(lab or "" for lab in labels)
    return digits if digits.isdigit() else "?"


def money_thousands(digits: str) -> str:
    """所持金（read_money）を 1000 単位にする（下 3 桁は捨てる）。4 桁に満たなければ "?"（check_money_tail）。"""
    return digits[:-3] if len(digits) > 3 else "?"


def check_money_tail(values: list[dict]) -> int | None:
    """所持ゼニーの下 3 桁を、記録の中でいちばん多い値と比べ、money_k を直す。その下 3 桁を返す（分からなければ None）。

    1 回の練成で減るのは千ゼニーの倍数なので、所持ゼニーの下 3 桁は 1 つの記録の中で変わらない。
    - 下 3 桁が違う画像は、読み間違いか別の記録の画像なので、ゼニーを読めない値（"?"）にし、理由を
      money_error に書く（何回目の練成かを決めず、確認が必要な画像になる）
    - 4 桁に満たないゼニー（ゼニーが尽きるまで練成した記録の最後の画像）は、値が下 3 桁と同じなら 0 千ゼニーと
      読む（数字が欠けて短くなっただけの読み間違いは、一致しないので "?" のまま）
    基準を最初の画像にしないのは、その 1 枚の読み間違いで、ほかの全部が食い違いになるため。
    """
    tails = Counter(v["money"][-3:] for v in values if v.get("money", "").isdigit() and len(v["money"]) > 3)
    if not tails:
        return None
    tail = tails.most_common(1)[0][0]
    for v in values:
        money = v.get("money", "")
        if not money.isdigit():
            continue
        if len(money) <= 3:
            if int(money) == int(tail):
                v["money_k"] = "0"
        elif money[-3:] != tail:
            v["money_k"] = "?"
            v["money_error"] = (f"所持ゼニー（{money}）の下 3 桁が、ほかの画像（{tail}）と違います"
                                f"（読み間違いか、別の記録の画像の疑い）")
    return int(tail)


# ---------------------------------------------------------------- 確認用

def write_slot_sheet(out: str, paths: list[str], results: list, screen_of: dict[str, str]) -> None:
    """スロットのテンプレートごとに、ラベル・枚数・実画像の例（最大 3 枚、カラー・2 倍）を 1 行に並べる。

    二値化したテンプレート画像では緑に塗られたアイコンが輪郭だけになり見分けにくいので、元画像で確認する。
    """
    from PIL import Image, ImageDraw, ImageFont  # pyright: ignore[reportMissingImports]

    members: dict[int, list[str]] = {}
    counts: dict[int, int] = {}
    bank = None
    for path, ids in zip(paths, results):
        if ids is None or "slot" not in ids:
            continue
        bank, tid = ids["slot"]
        counts[tid] = counts.get(tid, 0) + 1
        if len(members.setdefault(tid, [])) < 3:
            members[tid].append(path)
    if bank is None:
        return
    font = ImageFont.truetype("C:/Windows/Fonts/meiryo.ttc", 18)
    label_w, rows = 280, []
    for tid in sorted(members, key=lambda t: (str(bank.labels[t]), t)):
        crops = []
        for path in members[tid]:
            loaded = load_image(path)
            if loaded is None:
                continue
            img = loaded[0]
            dy = LAYOUTS[screen_of[path]]["dy"]
            crop = img[SLOT.y0 + dy - 8:SLOT.y1 + dy + 6, 505:SLOT.x1 + 10]   # 「スロット」の文字から右端まで
            crops.append(cv2.resize(crop, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC))
        if not crops:
            continue
        h, w = crops[0].shape[:2]
        row = Image.new("RGB", (label_w + 3 * (w + 8), h + 4), (30, 30, 60))
        for i, crop in enumerate(crops):
            row.paste(Image.fromarray(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)), (label_w + i * (w + 8), 2))
        ImageDraw.Draw(row).text((8, h // 2 - 12), f"#{tid}  {bank.labels[tid]}  ({counts[tid]}枚)", font=font, fill=(255, 255, 0))
        rows.append(row)
    sheet = Image.new("RGB", (rows[0].width, sum(r.height for r in rows)))
    y = 0
    for r in rows:
        sheet.paste(r, (0, y))
        y += r.height
    sheet.save(out)
    print(f"スロットの確認用画像 -> {out}")


# ---------------------------------------------------------------- 出力

REPORT_SKILLS = 6   # 出力形式の第 1〜6 スキル（画像から読めるのは 3 つまで）


def write_detail_csv(out: str, records: list) -> None:
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        feat_cols = [f"{k}{i}" for i in range(1, MAX_SKILLS + 1) for k in ("bar", "color", "icon")]
        writer.writerow(["file", "status", "screen", "device"] + OUTPUT_COLUMNS + feat_cols)
        for name, ex, values in records:
            if ex is None:
                writer.writerow([name, "read_error"])
            elif values is None:
                writer.writerow([name, "not_result", "", ex["device"]])
            else:
                row = [values[c] for c in OUTPUT_COLUMNS]
                status = "check" if any("?" in v for v in row) else "ok"
                feats = [ex["features"].get(i, {}).get(k, "") for i in range(1, MAX_SKILLS + 1)
                         for k in ("bar", "color", "icon")]
                writer.writerow([name, status, ex["screen"], ex["device"]] + row + feats)


# 結果画面２の写っていないスキルの判定結果 -> 取込形式に書く印と、マイナス（スキル欠け）が確定するか
HIDDEN_MARKERS = {
    HIDDEN_ALL_MINUS: (HIDDEN_MINUS_SKILL_NAME, True),
    HIDDEN_SOME_MINUS: (HIDDEN_SOME_MINUS_SKILL_NAME, True),
    HIDDEN_UNKNOWN: (UNKNOWN_SKILL_NAME, False),
    HIDDEN_VIOLATION: (UNKNOWN_SKILL_NAME, False),
}


def report_row(values: dict, screen: str, hidden: str = HIDDEN_UNKNOWN) -> list[str]:
    """回数・ゼニーを除いた 1 行分（スロ, コスト, マイナス, 耐性, 第1名, 第1値, …, 対象）。

    hidden は結果画面２の写っていないスキルの判定結果（spec.classify_hidden）。写っていないスキルの印を
    第 4 名に書き、マイナスが確定していればマイナスを「有」にする。
    """
    slot = values["slot_add"]
    levels = [values[f"lv{i}"] for i in range(1, MAX_SKILLS + 1) if values[f"skill{i}"]]
    if any("?" in lv for lv in levels):
        minus = "?"
    else:
        minus = "有" if any(int(lv) < 0 for lv in levels) else "無"
    resists = [values[r] for r in RESIST_NAMES]
    resist = "?" if any("?" in v for v in resists) else str(sum(0 if v == "-" else int(v) for v in resists))
    skills = []
    for i in range(1, MAX_SKILLS + 1):
        name, lv = values[f"skill{i}"], values[f"lv{i}"]
        if name:
            skills += [name, lv if "?" in lv else str(int(lv))]
    if screen == "screen2":
        # スキルが 4 つ以上あり 2 ページ目がある画面。4 つ目以降は写っていないので印を付ける
        marker, has_minus = HIDDEN_MARKERS[hidden]
        skills += [marker, ""]
        if has_minus:
            minus = "有"
    skills += [""] * (2 * REPORT_SKILLS - len(skills))
    return ["?" if "?" in slot else str(int(slot)), values["cost"], minus, resist, *skills, "0"]


@dataclass
class Report:
    text: str          # 「初期ゼニー / 回数,ゼニー,スロ,…」の形式（qurious-crafting-log の取込形式）
    errors: list[str]  # ゼニーの減り方・ゲームの仕様との矛盾（自己チェック）
    line_count: int
    duplicate_count: int   # 同じ回の重複として除いた枚数
    spec_errors: list[str] = field(default_factory=list)   # 抽選の仕様で作れない結果（読み間違いの疑い）
    # 確認が必要な行（アプリでは取り込まずに、画像を見てもらう）: 読めない値（"?"）がある行と、
    # その画像だけで分かる矛盾（check_consistency）・仕様違反（check_spec）のある行。
    # (text の行番号〔1 始まり〕, 回数〔分からなければ None〕, ゼニー〔千単位。読めなければ None〕, 画像のファイル名, 理由,
    #  ゼニー〔下 3 桁までの正確な値。読めなければ None〕)
    review: list[tuple[int, int | None, int | None, str, str, int | None]] = field(default_factory=list)
    # errors のうち、1 枚の画像の問題ではないもの（ゼニーの減り方の矛盾・同じ回の画像の食い違い）。
    # アプリでは、これだけを「画像読み取りの矛盾」として残す
    batch_errors: list[str] = field(default_factory=list)
    import_text: str = ""   # text から review の行を除いたもの（アプリが取り込むのはこちら）
    # import_text の行ごとの、読み取った画像のファイル名 {回数: ファイル名}（検索結果などから画像を見るために保存する）
    image_names: dict[int, str] = field(default_factory=dict)
    # 所持ゼニーの下 3 桁（記録の中でいちばん多い値。分からなければ None）。text のゼニーは千単位なので、
    # 画像の画面で正確な値を出すために保存する
    money_tail: int | None = None


def build_report(records: list, step_k: int, template_dir: Path,
                 minus_skills: dict[str, int] | None = None, table: int | None = None) -> Report:
    """結果を「初期ゼニー / 回数,ゼニー,スロ,…」の形式にする。

    回数は所持金から求める: (初期ゼニー - ゼニー) / 1 回の金額。初期ゼニーは 1 枚目のゼニー + 1 回分。
    同じ回を複数枚撮った画像は 1 枚だけ残す。読めていない値（"?"）の無い画像を優先し、
    どちらも同じ条件なら先の 1 枚。結果画面以外の画像はここに来る前に除かれている。
    ゼニーは千単位（下 3 桁は捨てる）。下 3 桁がほかの画像と違うゼニーは読めない値にし、4 桁に満たない
    ゼニーは下 3 桁と同じなら 0 と読む（check_money_tail。records の値の money_k を書き換える）。
    table（抽選テーブル）を渡したときは、残した行が抽選の仕様で作れるかも調べる（spec_errors）。
    """
    rows = [(name, ex["screen"], v) for name, ex, v in records if v is not None]
    money_tail = check_money_tail([v for _, _, v in rows])
    checker = SpecChecker(table, minus_skills) if table is not None else None
    first = next((v["money_k"] for _, _, v in rows if "?" not in v["money_k"]), None)
    init = int(first) + step_k if first is not None else None
    seen: dict[int, tuple[str, list[str]]] = {}
    lines: list[tuple[str, str, list[str]]] = []   # (回数, ゼニー, 残り)
    kept: list[tuple[str, str, dict]] = []         # lines と同じ並びの、残した画像 (ファイル名, 画面, 値)
    line_of: dict[int, int] = {}                   # 回数 -> lines の位置
    warnings, dup = [], 0
    conflicts: list[str] = []   # warnings のうち、同じ回の画像の食い違い（1 枚の画像の問題ではないもの）
    for name, screen, v in rows:
        hidden = classify_hidden(v, minus_skills, checker) if screen == "screen2" else HIDDEN_UNKNOWN
        body = report_row(v, screen, hidden)
        if init is None or "?" in v["money_k"]:
            count = "?"
            warnings.append(f"{name}: " + v.get("money_error", "所持ゼニーが読めないため、何回目の練成か分かりません"))
        else:
            spent = init - int(v["money_k"])
            if spent <= 0 or spent % step_k:
                count = "?"
                warnings.append(f"{name}: 所持ゼニー（{v['money_k']}千）が、1回 {step_k * 1000} ゼニーずつ減る計算と"
                                f"合いません（「1回のゼニー」の設定違いか、読み間違いの疑い）")
            else:
                count = spent // step_k
                if count in seen:
                    dup += 1
                    kept_name, kept_body = seen[count]
                    if "?" in "".join(kept_body) and "?" not in "".join(body):
                        seen[count] = (name, body)   # 前の画像は読めていない値があるので、こちらに差し替える
                        lines[line_of[count]] = (str(count), v["money_k"], body)
                        kept[line_of[count]] = (name, screen, v)
                    elif kept_body != body and "?" not in "".join(body):
                        warnings.append(f"{name}: {count}回目の画像が {kept_name} と重なっていますが、読み取った内容が"
                                        f"違います（{kept_name} の方を取り込みました）")
                        conflicts.append(warnings[-1])
                    continue
                seen[count] = (name, body)
                line_of[count] = len(lines)
        lines.append((str(count), v["money_k"], body))
        kept.append((name, screen, v))
    header = ["回数", "ゼニー", "スロ", "コスト", "マイナス", "耐性"]
    header += [f"第{i}{k}" for i in range(1, REPORT_SKILLS + 1) for k in ("名", "値")] + ["対象"]
    head = f"初期ゼニー,{init if init is not None else '?'}\n" + ",".join(header) + "\n"
    text = head + "\n".join(",".join([c, z, *b]) for c, z, b in lines) + "\n"
    sequence = check_sequence(rows, step_k)
    consistency = check_consistency(records, template_dir, minus_skills)
    errors = warnings + sequence + [f"{name}: {message}" for name, message in consistency]
    spec = check_spec(lines, kept, table, minus_skills) if table is not None else []
    # 確認が必要な行と、その理由（lines の位置ごと）
    reasons: dict[int, list[str]] = {}
    for i, (c, z, b) in enumerate(lines):
        if "money_error" in kept[i][2]:
            reasons.setdefault(i, []).append(kept[i][2]["money_error"])
        elif "?" in c + z + "".join(b):
            reasons.setdefault(i, []).append("読み取れない値があります")
        # b は スロ, コスト, マイナス, 耐性, 第1名, 第1値, …, 対象。同じスキルは結果画面で 1 行にまとまるので、
        # 2 回あるのは読み間違い（読めていない名前は上で回しているので数えない）
        repeated = repeated_skill_names([name for name in b[4:-1:2] if "?" not in name])
        if repeated:
            reasons.setdefault(i, []).append(f"同じスキルが2回あります（{'、'.join(repeated)}）")
    index_of = {name: i for i, (name, _, _) in enumerate(kept)}
    for name, message in consistency:
        if name in index_of:   # 同じ回の重複として除いた画像の分は、取り込まないので対象外
            reasons.setdefault(index_of[name], []).append(message)
    for i, message in spec:
        reasons.setdefault(i, []).append(message)
    # text の先頭 2 行は初期ゼニーと見出しなので、lines の i 番目は i + 3 行目
    def exact_money(i: int) -> int | None:
        money = kept[i][2].get("money", "")
        return int(money) if money.isdigit() and "?" not in lines[i][1] else None

    review = [(i + 3, None if lines[i][0] == "?" else int(lines[i][0]), None if "?" in lines[i][1] else int(lines[i][1]),
               kept[i][0], " / ".join(reasons[i]), exact_money(i)) for i in sorted(reasons)]
    import_text = head + "".join(",".join([c, z, *b]) + "\n" for i, (c, z, b) in enumerate(lines) if i not in reasons)
    image_names = {int(c): kept[i][0] for i, (c, _, _) in enumerate(lines) if i not in reasons}
    return Report(text, errors, len(lines), dup, [message for _, message in spec], review, conflicts + sequence,
                  import_text, image_names, money_tail)


def describe_values(v: dict) -> str:
    """エラーの表示用に、読み取った値を短くまとめる（例: 防御 -6 / スロ +1 / 火 +2 / 奮闘 +1・激昂 +2）。"""
    names = {"fire": "火", "water": "水", "thunder": "雷", "ice": "氷", "dragon": "龍"}
    parts = [f"防御力 {v['defense']}", f"スロット {v['slot_add']}"]
    parts += [f"{names[r]} {v[r]}" for r in SPEC_RESISTS if v[r] not in ("-", "")]
    skills = [f"{v[f'skill{i}']} {v[f'lv{i}']}" for i in range(1, MAX_SKILLS + 1) if v[f"skill{i}"]]
    return " / ".join(parts + (["・".join(skills)] if skills else []))


def check_spec(lines: list, kept: list, table: int, minus_skills: dict[str, int] | None) -> list[tuple[int, str]]:
    """取込形式に残した行のうち、抽選の仕様で作れないもの（読み間違いの疑い）を、(lines の位置, 内容) で返す。

    結果画面２は 4 つ目以降が写っていないので、写っていない分をどう仮定しても作れないときだけ違反にする。
    """
    checker = SpecChecker(table, minus_skills)
    errors = []
    for i, ((count, _, _), (name, screen, v)) in enumerate(zip(lines, kept)):
        if screen == "screen1":
            reason = checker.violation(v)
        elif classify_hidden(v, minus_skills, checker) == HIDDEN_VIOLATION:
            reason = "写っている 3 つのスキルと、写っていない 4 つ目以降をどう仮定しても抽選で作れない"
        else:
            reason = None
        if reason:
            where = f"{count}回目（{name}）" if count != "?" else name
            errors.append((i, f"{where}: {reason}（読み取り: {describe_values(v)}）"))
    return errors


def write_report(out: str, report: Report) -> None:
    """build_report の結果を out と「out の名前_errors.txt」に書く（CLI 用）。"""
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write(report.text)
    errors = report.errors + [f"仕様違反: {e}" for e in report.spec_errors]
    err_path = Path(out).with_name(Path(out).stem + "_errors.txt")
    with open(err_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(errors) + ("\n" if errors else ""))
    print(f"出力 {report.line_count} 回分 -> {out}（同じ回の重複を除いた枚数 {report.duplicate_count}）",
          file=sys.stderr)
    if errors:
        print(f"エラー {len(errors)} 件 -> {err_path}", file=sys.stderr)
        for e in errors[:10]:
            print("  " + e, file=sys.stderr)
        if len(errors) > 10:
            print(f"  ほか {len(errors) - 10} 件", file=sys.stderr)
    else:
        print("エラーなし（ゼニーの減り方・ゲームの仕様との矛盾なし）", file=sys.stderr)


SKILL_PROPS_FILE = "skill_props.json"
ICON_TOLERANCE = 45          # アイコンの色の差（BGR の距離）。同じスキルの揺れは最大 25 程度、雷と龍は約 135
VALUE_LIMITS = {"defense": 50, "resist": 12}   # これを超える増減はあり得ないとみなす


def level_change_error(skill: str, lv: int, max_level: int, minus_skills: dict[str, int] | None) -> str | None:
    """レベルの増減 lv が、スキルの最大レベル max_level から見てあり得なければ、その理由を返す。

    増える分は「最大レベル − 防具が元から持つレベル」まで。減る分は元のレベルまでで、元から持つスキルが
    分かっているとき（minus_skills）は check_consistency が別に調べるので、ここでは分からないときだけ
    最大レベルと比べる。以前はスキルに関係なく ±4 までとしていたが、最大レベルが 5・7 のスキルの +5 以上を
    誤って矛盾とし、最大レベル 3 のスキルの +4 を見逃していた。
    """
    if lv > 0:
        base = (minus_skills or {}).get(skill, 0)
        if lv > max_level - base:
            origin = f"、防具の元のレベル Lv{base}" if base else ""
            return f"{skill} の最大レベル（Lv{max_level}{origin}）を超えて上がっています"
    elif minus_skills is None and -lv > max_level:
        return f"{skill} の最大レベル（Lv{max_level}）より多く下がっています"
    return None


def check_consistency(records: list, template_dir: Path,
                      minus_skills: dict[str, int] | None = None) -> list[tuple[str, str]]:
    """ゲームの仕様から、読み取り結果の矛盾を探し、(画像のファイル名, 内容) で返す。

      - 四角の総数（そのスキルの最大レベル）がスキルごとに決まった数か
      - スキル名の左のアイコンの色が、そのスキルの色か（「雷」と「龍」の取り違えなどに気付ける）
      - "Lv ±n" の文字色: 減った = 赤、増えて空きが残る = 緑、増えて最大に達した = オレンジ
      - 防御力・耐性の増減が、あり得る範囲か
      - レベルの増減が、そのスキルの最大レベルから見てあり得るか（level_change_error）
      - minus_skills（防具が元から持つスキル -> 元のレベル）を渡したとき、下がったスキルがその中にあり、
        元のレベルより多く下がっていないか（レベルが下がるのは防具が元から持つスキルだけ）
    スキルの最大レベルとアイコンの色は templates/skill_props.json（確認済みのデータから作った表）と比べる。
    表に無いスキルは、この回の値で登録し、その旨を知らせる。
    """
    field_names = {"defense": "防御力", "fire": "火耐性", "water": "水耐性", "thunder": "雷耐性",
                   "ice": "氷耐性", "dragon": "龍耐性"}
    color_names = {"green": "緑", "orange": "オレンジ", "red": "赤", "": "なし", "?": "不明"}
    props_path = template_dir / SKILL_PROPS_FILE
    props = json.loads(props_path.read_text(encoding="utf-8")) if props_path.exists() else {}
    errors, added = [], {}
    for name, ex, v in records:
        if v is None:
            continue
        for key in ["defense", *RESIST_NAMES]:
            limit = VALUE_LIMITS["defense" if key == "defense" else "resist"]
            if v[key] not in ("-", "") and "?" not in v[key] and abs(int(v[key])) > limit:
                errors.append((name, f"{field_names[key]}の増減 {v[key]} が、ありえる範囲（±{limit}）を超えています"
                                     "（読み間違いの疑い）"))
        for i in range(1, MAX_SKILLS + 1):
            skill, lv, feat = v[f"skill{i}"], v[f"lv{i}"], ex["features"].get(i)
            if not skill or feat is None or "?" in skill + lv:
                continue
            where = f"{i}つ目のスキル「{skill} {lv}」"
            # 最大レベルは確認済みの表の値を使う。表に無いスキルは、この画像の四角の数で代用する
            max_level = props[skill]["max"] if skill in props else len(feat["bar"])
            reason = level_change_error(skill, int(lv), max_level, minus_skills)
            if reason:
                errors.append((name, f"{where}: {reason}（読み間違いか「防具が元から持つスキル」の入力違いの疑い）"))
            expected = "red" if int(lv) < 0 else "green" if "g" in feat["bar"] else "orange"
            if feat["color"] != expected:
                errors.append((name, f"{where} の「Lv」の文字の色（{color_names.get(feat['color'], feat['color'])}）が、"
                                     f"レベルのマス目から予想される色（{color_names[expected]}）と違います（読み間違いの疑い）"))
            if minus_skills is not None and int(lv) < 0:
                if skill not in minus_skills:
                    errors.append((name, f"{where}: 防具が元から持っていないスキルが下がっています（下がるのは "
                                         f"{'・'.join(minus_skills)} だけのはず。読み間違いか「防具が元から持つスキル」の入力違いの疑い）"))
                elif -int(lv) > minus_skills[skill]:
                    errors.append((name, f"{where}: 元のレベル（Lv{minus_skills[skill]}）より多く下がっています"
                                         "（読み間違いか「防具が元から持つスキル」の入力違いの疑い）"))
            if skill not in props:
                added.setdefault(skill, (len(feat["bar"]), feat["icon"], name))
                continue
            if len(feat["bar"]) != props[skill]["max"]:
                errors.append((name, f"{where}: レベルのマス目が {len(feat['bar'])} 個で、{skill} の最大レベル"
                                     f"（{props[skill]['max']}）と合いません（スキル名かレベルの読み間違いの疑い）"))
            if feat["icon"]:
                icon = np.array([int(x) for x in feat["icon"].split(":")])
                if np.linalg.norm(icon - np.array(props[skill]["icon"])) > ICON_TOLERANCE:
                    errors.append((name, f"{where}: スキルのアイコンの色が {skill} の色と違います（スキル名の読み間違いの疑い）"))
    for skill, (mx, icon, name) in added.items():
        props[skill] = {"max": mx, "icon": [int(x) for x in icon.split(":")] if icon else [], "unverified": name}
        print(f"新しいスキル {skill} の性質（最大レベル {mx}、アイコンの色 {icon}）を {name} から登録しました。"
              "画像で確認してください", file=sys.stderr)
    if added:
        props_path.write_text(json.dumps(props, ensure_ascii=False, indent=1), encoding="utf-8")
    return errors


def check_sequence(rows: list, step_k: int) -> list[str]:
    """撮影順に並べた結果画面について、ゼニーが「正常に 1 回分減っている」かを調べ、そうでない所を返す。

    正常とみなすのは、直前の結果画面（ゼニーが読めたもの）と比べて
      - ちょうど 1 回分（step_k）減っている
      - 減っていない（同じ回を撮り直した）うえで、読み取った内容も同じ
    のどちらか。ファイル名はスイッチの撮影日時なので、名前順を撮影順とする。
    """
    errors = []
    prev = None   # (ファイル名, ゼニー, 内容)
    for name, screen, v in rows:
        if "?" in v["money_k"]:
            continue   # ゼニーが読めない画像は write_report 側でエラーにしている
        money, body = int(v["money_k"]), report_row(v, screen)
        if prev is not None:
            p_name, p_money, p_body = prev
            diff = p_money - money
            where = f"{p_name}（{p_money}千ゼニー）→ {name}（{money}千ゼニー）"
            if diff == step_k:
                pass
            elif diff == 0:
                if p_body != body:
                    errors.append(f"所持ゼニーが同じなのに、読み取った内容が違います（読み間違いの疑い）: {where}")
            elif diff > 0 and diff % step_k == 0:
                errors.append(f"{diff // step_k - 1}回分の画像がありません（撮り忘れの疑い）: {where}")
            elif diff < 0:
                errors.append(f"所持ゼニーが増えています（別の記録の画像が混ざっているか、読み間違いの疑い）: {where}")
            else:
                errors.append(f"所持ゼニーの減り方が 1回 {step_k * 1000} ゼニーの倍数になっていません"
                              f"（読み間違いか「1回のゼニー」の設定違いの疑い）: {where}")
        prev = (name, money, body)
    return errors


# ---------------------------------------------------------------- 実行

# 進捗を (段階, 済み, 全体) で渡す。段階は "extract"（画像の切り出し）と "match"（見本との照合）
ProgressCallback = Callable[[str, int, int], None]
MATCH_PROGRESS_STEP = 50    # 見本との照合の進捗を知らせる間隔（枚）
# 切り出しの 1 まとまりの枚数。プロセス・スレッドとも本数が多く、同じ大きさのまとまりがほぼ同時に終わって
# 進捗がまとめて進むので、小さく分ける（プロセスで 64 枚ずつだと USB から 9,742 枚で数秒おきにしか進まなかった。
# 8 枚にしても全体の時間は変わらない: 5,974 枚で 6.2 秒 → 5.7 秒）
EXTRACT_CHUNK = 8


def parse_minus_skills(text: str) -> dict[str, int] | None:
    """「攻撃:2,火事場力:3」を {"攻撃": 2, "火事場力": 3} にする。空なら None。形式が違えば ValueError。"""
    text = text.strip()
    if not text:
        return None
    return {s.strip(): int(lv) for s, lv in (x.rsplit(":", 1) for x in text.replace("，", ",").split(","))}


def list_images(inputs: list[str | Path]) -> list[str]:
    """フォルダは中の *.jpg を名前順（= Switch の撮影日時順）に、ファイルはそのまま並べる。"""
    paths: list[str] = []
    for item in inputs:
        p = Path(item)
        paths += sorted(str(f) for f in p.glob("*.jpg")) if p.is_dir() else [str(p)]
    return paths


def supported_resolutions(template_dir: Path) -> set[str]:
    """見本がある解像度（"1280x720" など）。スキル名の見本のファイル（{解像度}_name.json）で判断する。"""
    return {p.name.split("_", 1)[0] for p in template_dir.glob("*_name.json")}


class UnsupportedResolutionError(Exception):
    """見本の無い解像度の画像が含まれている。取込は行わない。"""

    def __init__(self, files: list[tuple[str, str]], supported: set[str]) -> None:
        self.files = files            # [(画像のパス, 解像度), ...]
        self.supported = supported
        sizes = sorted({size for _, size in files})
        super().__init__(
            f"対応していない解像度（{'、'.join(sizes)}）の画像が {len(files)} 枚あります"
            f"（対応: {'、'.join(sorted(supported)) or 'なし'}）。取込は行っていません"
        )


def check_resolutions(paths: list[str], extracted: list[dict | None], template_dir: Path) -> None:
    """切り出した画像に見本の無い解像度のものが 1 枚でもあれば UnsupportedResolutionError にする。

    解像度は切り出しで画像を開いたときに調べる（extract の "device"）。以前は切り出しの前にヘッダーだけ
    読んで調べていたが、USB（SD カードリーダー）ではファイルを開くたびに待たされ、同じファイルを 2 回開くことになり
    14,883 枚で 61.8 秒余分にかかっていた。見本を保存するのはラベル入力の後（finish_reading）なので、
    切り出しの後に止めても何も残らない。読めない画像はここでは問題にしない（「読込失敗」として数える）。
    """
    supported = supported_resolutions(template_dir)
    bad = [(path, ex["device"]) for path, ex in zip(paths, extracted)
           if ex is not None and ex["device"] not in supported]
    if bad:
        raise UnsupportedResolutionError(bad, supported)


@dataclass
class OcrRun:
    report: Report
    records: list                  # [(ファイル名, 切り出し結果, 読み取った値)]
    paths: list[str]
    results: list                  # 画像ごとの (テンプレート, 番号)。write_slot_sheet 用
    screen_of: dict[str, str]
    banks: list[TemplateBank]
    template_dir: Path
    timings: dict[str, float] = field(default_factory=dict)

    @property
    def screen_counts(self) -> dict[str, int]:
        return {k: sum(ex is not None and ex["screen"] == k for _, ex, _ in self.records) for k in LAYOUTS}

    @property
    def not_result_count(self) -> int:
        return sum(ex is not None and ex["screen"] is None for _, ex, _ in self.records)

    @property
    def read_error_count(self) -> int:
        return sum(ex is None for _, ex, _ in self.records)

    @property
    def new_template_count(self) -> int:
        return sum(len(b.labels) - b.new_from for b in self.banks)

    @property
    def unlabeled(self) -> dict[str, int]:
        """ラベルが確定していない見本の数（見本の種類ごと）。読み取り結果の "?" の原因になる。"""
        out = {}
        for b in self.banks:
            if b.kind == "value":
                continue   # 数値は glyph から組み立てる
            n = sum(b.is_unlabeled(i) for i in range(len(b.labels)))
            if n:
                out[b.name] = n
        return out


# ラベル入力の選択肢（名前以外）。"" はノイズ（演出の粒など）として無視する文字
LABEL_CHOICES: dict[str, list[str]] = {
    "glyph": [*"0123456789", "+", ""],
    "money_glyph": [*"0123456789", ""],
    "slot": [f"+{n}" for n in range(7)],
}
KIND_TITLES = {"name": "スキル名", "glyph": "防御力・耐性の文字", "money_glyph": "所持ゼニーの文字",
               "slot": "追加スロット数"}


def label_choices(kind: str) -> list[str]:
    """見本の種類ごとの、付けられるラベルの一覧。"""
    if kind == "name":
        return [name for _, names in SKILL_MASTER for name in names]
    return LABEL_CHOICES[kind]


@dataclass
class PendingLabel:
    """ラベルが確定していない見本 1 つ。アプリではユーザーに正しいラベルを選んでもらう。"""
    bank: TemplateBank
    index: int
    image_png: bytes   # 確認用の画像（元画像が分かればカラーの切り出し、無ければ二値化した見本の拡大）
    glyph_png: bytes   # 文字の見本だけ: 二値化した 1 文字の拡大（image_png はその文字を含む欄）
    guess: str         # 候補（"?" 付きの古いラベルから "?" を除いたもの。無ければ ""）
    count: int         # この回の画像で当たった枚数（文字の見本は数えていないので 0）

    @property
    def kind(self) -> str:
        return self.bank.kind

    @property
    def key(self) -> tuple[str, int]:
        return self.bank.name, self.index


def _png(img: np.ndarray, scale: int) -> bytes:
    img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)
    ok, buf = cv2.imencode(".png", img)
    return buf.tobytes() if ok else b""


BOX_COLOR = (0, 0, 255)   # 確認画像で切り取った文字を囲む枠の色（BGR の赤）


def _png_with_box(img: np.ndarray, area: tuple[int, int, int, int],
                  box: tuple[int, int, int, int] | None, scale: int) -> bytes:
    """img の area (y0, y1, x0, x1) を scale 倍にし、box (x, y, 幅, 高さ) を赤枠で囲んだ PNG。"""
    y0, y1, x0, x1 = area
    out = cv2.resize(img[y0:y1, x0:x1], None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)
    if box is not None:
        x, y, w, h = box
        cv2.rectangle(out, ((x - x0) * scale - 3, (y - y0) * scale - 3),
                      ((x - x0 + w) * scale + 2, (y - y0 + h) * scale + 2), BOX_COLOR, 2)
    ok, buf = cv2.imencode(".png", out)
    return buf.tobytes() if ok else b""


@dataclass
class OcrSession:
    """画像の切り出しと見本との照合まで済ませた途中の状態。

    ラベルが確定していない見本があれば pending_labels() で取り出し、apply_labels() で
    ラベルを付けてから finish_reading() で結果を作る。
    """
    paths: list[str]
    extracted: list[dict | None]
    base_slot: int
    zenny_step: int
    minus_skills: dict[str, int] | None
    template_dir: Path
    table: int | None = None   # 抽選テーブル（仕様のチェックに使う。None ならチェックしない）
    # アプリでは、ユーザーがラベルを付けた見本の置き場所。None（CLI）なら、すべての見本を template_dir に保存する
    label_dir: Path | None = None
    banks: dict[tuple[str, str], TemplateBank] = field(default_factory=dict)
    results: list[dict | None] = field(default_factory=list)
    screen_of: dict[str, str] = field(default_factory=dict)
    timings: dict[str, float] = field(default_factory=dict)

    def bank(self, device: str, kind: str) -> TemplateBank:
        """見本を返す。

        アプリ（label_dir あり）では、同梱の見本（template_dir）だけで読み、新しい見本は保存せず、ラベルも聞かない
        （読めない値のある行は取り込まず、画像を見てもらう）。ユーザーにラベルを選んでもらうと、1 個の選び間違いが
        その後の取込すべてに残るため（2026-10-10。docs/ocr_render_difference.md）。
        例外は、同梱の見本が無い初期スロットのスロット欄。見本が 1 つも無いと全部の行が読めないので、
        label_dir に置いてラベルを聞く。
        """
        if (device, kind) not in self.banks:
            variant = f"_base{self.base_slot}" if kind == "slot" else ""
            directory, saved = self.template_dir, self.label_dir is None
            if (self.label_dir is not None and kind == "slot"
                    and not (self.template_dir / f"{device}_slot{variant}.npz").exists()):
                directory, saved = self.label_dir, True
            self.banks[device, kind] = TemplateBank(directory, device, kind, variant)
            self.banks[device, kind].saved = saved
        return self.banks[device, kind]

    def build_values(self) -> None:
        """数値は数字テンプレートのラベルから毎回組み立てる（数字のラベルを直せば反映される）。

        組み立ての途中で、まだ無い形の文字は数字テンプレートに新規登録される。
        """
        for b in list(self.banks.values()):
            if b.kind == "value":
                glyphs = self.bank(b.device, "glyph")
                b.labels = [read_number(bits.reshape(b.shape), glyphs, b.sources[i]) for i, bits in enumerate(b.bits)]

    def hit_counts(self) -> dict[tuple[str, int], int]:
        counts: dict[tuple[str, int], int] = {}
        for ids in self.results:
            for fld, entry in (ids or {}).items():
                if fld == "money":
                    continue
                b, i = entry
                counts[b.name, i] = counts.get((b.name, i), 0) + 1
        return counts

    def pending_labels(self) -> list[PendingLabel]:
        """ラベルを聞く見本: ラベルが確定していないもののうち、保存する見本のもの
        （数値は文字の見本から組み立てるので除く。アプリでは、同梱の見本が無い初期スロットのスロット欄だけ）。"""
        counts = self.hit_counts()
        pending = []
        for b in self.banks.values():
            if b.kind == "value" or not b.saved:
                continue
            for i in range(len(b.labels)):
                if b.is_unlabeled(i):
                    guess = (b.labels[i] or "").rstrip("?")
                    if b.kind == "slot" and guess.startswith("?"):
                        guess = ""
                    glyph = (_png(b.bits[i].reshape(b.shape).astype(np.uint8) * 255, 4)
                             if b.kind in ("glyph", "money_glyph") else b"")
                    pending.append(PendingLabel(b, i, self._label_image(b, i), glyph, guess,
                                                counts.get((b.name, i), 0)))
        return pending

    def _label_image(self, b: TemplateBank, i: int) -> bytes:
        source = b.sources[i]
        loaded = load_image(source[0]) if source is not None and source[0] in self.screen_of else None
        if source is not None and loaded is not None:
            path, fld = source
            img = loaded[0]
            dy = LAYOUTS[self.screen_of[path]]["dy"]
            if b.kind == "name":
                dy += SKILL_DY[int(fld[-1]) - 1]
                return _png(img[NAME.y0 + dy - 4:NAME.y1 + dy + 4, NAME.x0 - 24:NAME.x1], 2)
            if b.kind == "slot":
                return _png(img[SLOT.y0 + dy - 8:SLOT.y1 + dy + 6, 505:SLOT.x1 + 10], 2)
            glyph = b.bits[i].reshape(b.shape)
            if b.kind == "money_glyph":
                box = locate_glyph(img, MONEY, 0, glyph)
                return _png_with_box(img, (MONEY.y0 - 6, MONEY.y1 + 6, MONEY.x0 - 40, MONEY.x1 + 6), box, 2)
            if b.kind == "glyph" and fld in FIELDS:
                region = FIELDS[fld][1]   # 項目名（防御力・火耐性など）から数値の右端まで
                box = locate_glyph(img, region, dy, glyph)
                return _png_with_box(img, (region.y0 + dy - 2, region.y1 + dy + 2, 505, region.x1 + 10), box, 2)
        bits = b.bits[i].reshape(b.shape).astype(np.uint8) * 255
        return _png(bits, 4 if b.kind in ("glyph", "money_glyph") else 2)

    def apply_labels(self, labels: dict[tuple[str, int], str]) -> None:
        """{(見本の名前, 番号): ラベル} を付ける。保存は finish_reading() で行う。"""
        by_name = {b.name: b for b in self.banks.values()}
        for (bank_name, i), label in labels.items():
            by_name[bank_name].labels[i] = label


def _extract_all(paths: list[str], template_dir: Path, jobs: int | None, use_processes: bool,
                 progress_callback: ProgressCallback | None) -> list[dict | None]:
    batches = [paths[i:i + EXTRACT_CHUNK] for i in range(0, len(paths), EXTRACT_CHUNK)]
    pool: Executor
    if use_processes:
        pool = ProcessPoolExecutor(jobs, initializer=_init_worker, initargs=(template_dir,))
    else:
        _init_worker(template_dir)
        pool = ThreadPoolExecutor(jobs)
    # 終わったまとまりから順番に関係なく数えて進捗を知らせ、結果は元の順番に並べ直す
    # （順番どおりに待つと、先のまとまりが遅いときに進捗が止まって見える）
    results: list[list[dict | None]] = [[] for _ in batches]
    done = 0
    with pool:
        futures = {pool.submit(extract_batch, batch): i for i, batch in enumerate(batches)}
        for future in as_completed(futures):
            results[futures[future]] = future.result()
            done += len(batches[futures[future]])
            if progress_callback:
                progress_callback("extract", done, len(paths))
    return [ex for batch in results for ex in batch]


def start_reading(
    paths: list[str],
    base_slot: int,
    zenny_step: int,
    minus_skills: dict[str, int] | None = None,
    template_dir: Path = BUNDLED_TEMPLATE_DIR,
    jobs: int | None = None,
    use_processes: bool = True,
    progress_callback: ProgressCallback | None = None,
    table: int | None = None,
    label_dir: Path | None = None,
) -> OcrSession:
    """画像を切り出して見本と照合する（結果はまだ作らない）。

    label_dir を渡すと（アプリ）、template_dir の見本は読むだけで保存しない（OcrSession.bank）。
    use_processes=False ではスレッドで切り出す（exe 化したアプリではプロセスを起こせないことがあるため）。
    progress_callback には (段階, 済んだ枚数, 全枚数) を渡す（段階は "extract" と "match"）。
    """
    signatures = list(signature_dir(template_dir).glob("*.png"))
    if not signatures:
        raise FileNotFoundError(f"画面判定用の見本がありません: {signature_dir(template_dir)}")
    # 見本があっても読めなければ、すべての画像が「結果画面以外」になってしまう。黙って進めずに止める
    if all(imread(p, cv2.IMREAD_GRAYSCALE) is None for p in signatures):
        raise OSError(f"画面判定用の見本を読み込めません: {signature_dir(template_dir)}")
    start = time.perf_counter()
    try:
        extracted = _extract_all(paths, template_dir, jobs, use_processes, progress_callback)
    except BrokenProcessPool:
        # 子プロセスを起こせない環境（__main__ を読み直せない起動のしかたなど）ではスレッドでやり直す
        extracted = _extract_all(paths, template_dir, jobs, False, progress_callback)
    t_extract = time.perf_counter() - start
    # 見本の無い解像度の画像は、照合すると見本がすべて新しくなってしまうので、照合の前に止める
    check_resolutions(paths, extracted, template_dir)

    session = OcrSession(paths, extracted, base_slot, zenny_step, minus_skills, template_dir, table, label_dir)
    for n, (path, ex) in enumerate(zip(paths, extracted), start=1):
        if progress_callback and (n % MATCH_PROGRESS_STEP == 0 or n == len(paths)):
            progress_callback("match", n, len(paths))
        if ex is None or ex["screen"] is None:
            session.results.append(None)
            continue
        session.screen_of[path] = ex["screen"]
        ids: dict = {}
        for fld, (kind, packed) in ex["crops"].items():
            b = session.bank(ex["device"], kind)
            key = packed.tobytes()   # 全く同じ切り出しは多いので、照合結果を使い回す
            if key not in b.cache:
                b.cache[key] = b.match(b.unpack(packed), (path, fld))
            ids[fld] = (b, b.cache[key])
        mb = session.bank(ex["device"], "money_glyph")
        ids["money"] = (mb, [mb.cache.setdefault(g.tobytes(), mb.match(mb.unpack(g), (path, "money")))
                             if g.tobytes() not in mb.cache
                             else mb.cache[g.tobytes()] for g in ex["money"]])
        session.results.append(ids)
    t_match = time.perf_counter() - start - t_extract

    session.build_values()   # 新しい形の文字をここで見つけておく（pending_labels に出すため）
    # "started" は start_reading にかかった時間。finish_reading までの間にラベル入力のダイアログで
    # ユーザーが見本を選ぶので、開始からの経過時間で測るとその待ち時間まで含んでしまう
    session.timings = {"extract": t_extract, "match": t_match, "started": time.perf_counter() - start}
    return session


def save_templates(session: OcrSession) -> None:
    """保存する見本（OcrSession.bank）を保存する。"""
    for b in session.banks.values():
        if b.saved:
            b.save()


def finish_reading(session: OcrSession, save: bool = True) -> OcrRun:
    """付いているラベルで結果を作り、見本を保存する。

    save=False では見本を保存しない（結果を見てから取込をやめることがあるアプリ用。続けるなら save_templates を呼ぶ）。
    """
    start = time.perf_counter()
    session.build_values()
    for b in session.banks.values():
        if b.kind == "slot":
            # 追加されたスロット数（"+0"〜"+6"）を手で付ける。未設定のものは要確認にする
            b.labels = [lab or f"?slot#{i}" for i, lab in enumerate(b.labels)]
    if save:
        save_templates(session)

    # 1 枚ごとの値。ex が None なら読み込み失敗、values が None なら結果画面以外。
    # ラベルが付いていない見本は "?"（要確認）
    records: list[tuple[str, dict | None, dict | None]] = []
    for path, ex, ids in zip(session.paths, session.extracted, session.results):
        values = None
        if ex is not None and ids is not None:
            values = {}
            for c in COLUMNS:
                if c in ids:
                    b, i = ids[c]
                    lab = b.labels[i]
                    values[c] = "?" if lab is None else with_sign_by_color(lab, ex.get("value_colors", {}).get(c, ""))
                else:
                    values[c] = ex["levels"].get(c, "")
            values["slot_base"], values["slot_add"] = str(session.base_slot), values.pop("slot")
            values["cost"] = calc_cost(values)
            money_bank, money_ids = ids["money"]
            values["money"] = read_money(money_bank, money_ids)
            values["money_k"] = money_thousands(values["money"])
        records.append((Path(path).name, ex, values))

    report = build_report(records, session.zenny_step // 1000, session.template_dir, session.minus_skills,
                          session.table)
    t = session.timings
    timings = {"extract": t["extract"], "match": t["match"],
               "total": t["started"] + time.perf_counter() - start}
    return OcrRun(report, records, session.paths, session.results, session.screen_of,
                  list(session.banks.values()), session.template_dir, timings)


def read_images(
    paths: list[str],
    base_slot: int,
    zenny_step: int,
    minus_skills: dict[str, int] | None = None,
    template_dir: Path = BUNDLED_TEMPLATE_DIR,
    jobs: int | None = None,
    use_processes: bool = True,
    progress_callback: ProgressCallback | None = None,
    table: int | None = None,
) -> OcrRun:
    """画像を読み取り、qurious-crafting-log の取込形式のテキストと自己チェックの結果を返す。

    ラベルが確定していない見本はそのまま（"?"）にする。途中でラベルを付けるときは
    start_reading → apply_labels → finish_reading を使う。新しい見本は template_dir に保存する。
    """
    return finish_reading(start_reading(paths, base_slot, zenny_step, minus_skills, template_dir, jobs,
                                        use_processes, progress_callback, table))


# ---------------------------------------------------------------- main

def save_signature(layout: str, path: str, template_dir: Path) -> None:
    loaded = load_image(path)
    if loaded is None:
        sys.exit(f"画像を読み込めません: {path}")
    # layout は "screen1" か、描かれ方の名前を付けた "screen1_switch2_tv" など（_init_worker）
    bits = LAYOUTS[layout.split("_", 1)[0]]["signature"].binarize(loaded[0])
    sig_dir = signature_dir(template_dir)
    sig_dir.mkdir(parents=True, exist_ok=True)
    imwrite(sig_dir / f"{layout}.png", bits.astype(np.uint8) * 255)
    print(f"saved {sig_dir / f'{layout}.png'} ({bits.sum()} px)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("inputs", nargs="*", help="画像ファイルまたはフォルダ")
    parser.add_argument("-o", "--output", default="result.txt", help="出力（回数・ゼニー・スロ・コスト…の形式のテキスト）")
    parser.add_argument("--zenny-step", type=int, choices=(4000, 6000), help="1 回の強化で減るゼニー（使う防具で決まる）")
    parser.add_argument("--detail", metavar="CSV", help="1 枚ごとの詳しい読み取り結果（防御力・画面の種類なども含む）を CSV で出す")
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count())
    parser.add_argument("--base-slot", type=int, help="防具の初期スロット（スロット欄のテンプレートをこの値ごとに分ける）")
    parser.add_argument("--slot-sheet", metavar="PNG", help="スロットのテンプレートごとに、ラベル・枚数・実画像の例を並べた確認用画像を書き出す")
    parser.add_argument("--save-signature", nargs=2, metavar=("LAYOUT", "IMAGE"))
    parser.add_argument("--minus-skills", metavar="スキル:元のLv,…",
                        help="防具が元から持つスキルと元のレベル（例: 攻撃:2,火事場力:3）。"
                             "これ以外のスキルが下がった・元のレベルより多く下がったらエラーにする")
    parser.add_argument("--table", type=int, choices=(5, 6),
                        help="防具の抽選テーブル（マッスル = 5、ギルパレ・クシャ = 6）。指定すると仕様違反も調べる")
    parser.add_argument("--templates", type=Path, default=BUNDLED_TEMPLATE_DIR,
                        help="見本（テンプレート）のフォルダ（既定: 同梱の app/ocr/templates）")
    args = parser.parse_args()

    if args.save_signature:
        layout, image = args.save_signature
        save_signature(layout, image, args.templates)
        return
    if args.base_slot is None:
        parser.error("--base-slot（防具の初期スロット）を指定してください")
    if args.zenny_step is None:
        parser.error("--zenny-step（1 回の強化で減るゼニー: 4000 または 6000）を指定してください")
    try:
        minus_skills = parse_minus_skills(args.minus_skills or "")
    except ValueError:
        parser.error("--minus-skills は「スキル名:元のレベル」をカンマで区切って指定してください（例: 攻撃:2,火事場力:3）")
    if not list(signature_dir(args.templates).glob("*.png")):
        sys.exit("画面判定用の見本がありません。先に --save-signature screen1 <結果画面の画像> を実行してください。")

    try:
        run = read_images(list_images(args.inputs), args.base_slot, args.zenny_step, minus_skills,
                          args.templates, args.jobs, table=args.table)
    except UnsupportedResolutionError as exc:
        sys.exit(f"{exc}\n" + "\n".join(f"  {size}: {path}" for path, size in exc.files))

    if args.detail:
        write_detail_csv(args.detail, run.records)
    write_report(args.output, run.report)

    if args.slot_sheet:
        write_slot_sheet(args.slot_sheet, run.paths, run.results, run.screen_of)

    for b in run.banks:
        if b.kind in ("name", "slot", "glyph", "money_glyph") and len(b.labels) > b.new_from:
            print(f"新しい{b.kind}テンプレート {len(b.labels) - b.new_from} 個: "
                  f"{run.template_dir / 'review' / b.name} を見て {b.json_path.name} にラベルを書いてください")
    t = run.timings
    print(
        f"\n{len(run.paths)} 枚 / 画面別 {run.screen_counts} / 結果画面以外 {run.not_result_count}"
        f" / 読込失敗 {run.read_error_count} / 新規テンプレート {run.new_template_count}\n"
        f"切り出し {t['extract']:.1f}s, 照合 {t['match']:.1f}s, "
        f"合計 {t['total']:.1f}s -> {args.output}",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
