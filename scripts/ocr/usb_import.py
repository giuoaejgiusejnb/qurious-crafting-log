"""USB（SD カード）の練成画像のフォルダを samples に移し、USB 側のフォルダを消す。

同じフォルダの usb_import.bat（またはそのショートカット）にフォルダをドラッグして使う（複数可。1 つずつ処理する）。

1. フォルダを確かめる（取り外せるドライブにある・中にフォルダが無い・画像がある）
2. 最初・中ほど・最後から 10 枚を選び、半分以上が結果画面で、画像の右上の防具名が 1 つに決まれば通す
   （防具名は armor_names/{移動先}.png の手本と比べる。移動先は base_slot3・base_slot6・kusha_base_slot6）
3. 同じ画像がすでに samples にあれば止める（最初と最後のファイル名で調べる）。空き容量も確かめる
4. {移動先}/{mmdd}_{n}_unchecked.partial にコピーし、枚数とサイズが USB 側と一致したら名前から .partial を外す
   （mmdd は実行した日。n はその日の番号で、3 つの移動先をまたいで数える）
5. USB 側のフォルダを消す（取り外せるドライブにはごみ箱が無いので、4 で一致したときだけ）
6. _unchecked のフォルダが 10 個以上、または空きが 50GB 未満なら、確認を勧める

使い方（リポジトリ直下で実行）:
  python scripts/ocr/usb_import.py D:/Nintendo/Album/2026/12/09
  python scripts/ocr/usb_import.py --dry-run D:/Nintendo/Album/2026/12/09   # 確かめるだけ（コピーも削除もしない）
"""

from __future__ import annotations

import argparse
import ctypes
import datetime
import os
import re
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import cv2
import numpy as np

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))   # リポジトリ直下（app パッケージ）を import できるようにする

from app.ocr import kuijin_ocr as ocr  # noqa: E402

SAMPLES = REPO.parent / "mhrise-skill-ocr" / "samples"
ARMOR_DIR = Path(__file__).with_name("armor_names")
DESTS = {"base_slot3": "ギルパレ脚", "base_slot6": "マッスル腕", "kusha_base_slot6": "クシャ胴"}

CHECK_COUNT = 10              # 結果画面かを調べる枚数
ARMOR_AREA = (830, 108, 1120, 142)   # 1280x720 の防具名（x0, y0, x1, y1）。結果画面２でも同じ位置
ARMOR_INK = 150               # 防具名の文字（白〜黄色）とみなす明るさ
# 手本との 1 - IoU。全バッチ 31 個から 30 枚ずつ調べて、正しい防具は最大 0.22（TV モード）、
# ほかの防具は最小 0.80 だった（2026-12-09）
ARMOR_THRESHOLD = 0.5
COPY_WORKERS = 8              # USB は 1 枚ずつ読むと遅いので並列にコピーする（docs/ocr.md「環境」）
FREE_MARGIN = 1 << 30         # コピーした後も残しておく空き（1GB）
NOTICE_UNCHECKED = 10         # _unchecked がこれだけたまったら確認を勧める
NOTICE_FREE = 50 << 30        # 空きがこれ未満になったら確認を勧める
DRIVE_REMOVABLE = 2


class Refused(Exception):
    """このフォルダは移さない（理由をユーザーに見せる）。"""


def gb(n: int) -> str:
    return f"{n / (1 << 30):.1f}GB"


def is_removable(path: Path) -> bool:
    root = path.anchor
    return ctypes.windll.kernel32.GetDriveTypeW(root) == DRIVE_REMOVABLE


def armor_bits(img: np.ndarray) -> np.ndarray:
    x0, y0, x1, y1 = ARMOR_AREA
    gray = cv2.cvtColor(img[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
    return (gray > ARMOR_INK).reshape(-1)


def load_armor_bank() -> tuple[list[str], np.ndarray]:
    names = list(DESTS)
    bank = []
    for name in names:
        ref = ocr.imread(ARMOR_DIR / f"{name}.png", cv2.IMREAD_GRAYSCALE)
        if ref is None:
            raise SystemExit(f"防具名の手本がありません: {ARMOR_DIR / f'{name}.png'}")
        bank.append(ref.reshape(-1) > 0)
    return names, np.array(bank)


def pick_evenly(items: list, count: int) -> list:
    if len(items) <= count:
        return items
    return [items[round(i * (len(items) - 1) / (count - 1))] for i in range(count)]


def list_files(folder: Path) -> tuple[dict[str, int], list[str]]:
    """（ファイル名 → サイズ, 中のフォルダの名前）。

    os.scandir は一覧と一緒にサイズも返す（Windows）。Path.is_file や stat で 1 つずつ調べると、
    USB では 8,585 枚で 38 秒かかった。
    """
    files: dict[str, int] = {}
    subdirs: list[str] = []
    with os.scandir(folder) as it:
        for e in it:
            if e.is_dir():
                subdirs.append(e.name)
            elif e.is_file():
                files[e.name] = e.stat().st_size
    return dict(sorted(files.items())), subdirs


def check_folder(src: Path, armor: tuple[list[str], np.ndarray]) -> tuple[str, dict[str, int]]:
    """移してよいフォルダなら（移動先, ファイル名 → サイズ）を返す。だめなら Refused。"""
    if not src.is_dir():
        raise Refused("フォルダではありません")
    if src == Path(src.anchor):
        raise Refused("ドライブそのものは移せません。画像の入ったフォルダをドラッグしてください")
    if not is_removable(src):
        raise Refused("取り外せるドライブ（USB・SD カード）のフォルダではありません。消してしまわないよう止めました")
    files, subdirs = list_files(src)
    if subdirs:
        raise Refused(f"中にフォルダがあります（{'、'.join(subdirs[:5])}）。画像が直接入っているフォルダをドラッグしてください")
    jpgs = [src / n for n in files if n.lower().endswith(".jpg")]
    if not jpgs:
        raise Refused("画像（.jpg）がありません")

    names, bank = armor
    supported = ocr.supported_resolutions(ocr.BUNDLED_TEMPLATE_DIR)
    picked = pick_evenly(jpgs, CHECK_COUNT)
    results = 0
    found: dict[str, int] = {}
    unknown = 0
    for p in picked:
        loaded = ocr.load_image(str(p))
        if loaded is None:
            continue
        img, device = loaded
        if device not in supported:
            raise Refused(f"対応していない解像度の画像です（{device}。対応: {'、'.join(sorted(supported))}）: {p.name}")
        if ocr.detect_screen(img) is None:
            continue
        results += 1
        dist = ocr.iou_distance(bank, armor_bits(img))
        best = int(dist.argmin())
        if dist[best] < ARMOR_THRESHOLD:
            found[names[best]] = found.get(names[best], 0) + 1
        else:
            unknown += 1
    print(f"  調べた {len(picked)} 枚のうち、結果画面 {results} 枚")
    if results * 2 < len(picked):
        raise Refused(f"結果画面が半分未満です（{len(picked)} 枚中 {results} 枚）。練成の画像のフォルダではないようです")
    if unknown or len(found) != 1:
        seen = "、".join(f"{DESTS[k]} {v} 枚" for k, v in found.items())
        extra = f"、どれにも当たらない {unknown} 枚" if unknown else ""
        raise Refused(f"防具が 1 つに決まりません（{seen}{extra}）")
    return next(iter(found)), files


def find_existing(files: dict[str, int]) -> list[Path]:
    """最初と最後の画像と同じ名前のファイルが samples のどこかにあれば、その場所を返す。"""
    hits: list[Path] = []
    names = {next(iter(files)), next(reversed(files))}
    for dest in DESTS:
        for folder in (SAMPLES / dest).iterdir():
            if folder.is_dir():
                hits += [folder / n for n in names if (folder / n).exists()]
    return hits


def next_name(today: datetime.date) -> str:
    """{mmdd}_{n}_unchecked。n はその日に作ったフォルダの番号で、3 つの移動先をまたいで数える。"""
    mmdd = today.strftime("%m%d")
    pattern = re.compile(rf"^{mmdd}_(\d{{1,3}})(?:[_.]|$)")
    used = [int(m.group(1)) for dest in DESTS for p in (SAMPLES / dest).iterdir()
            if (m := pattern.match(p.name))]
    return f"{mmdd}_{max(used, default=0) + 1}_unchecked"


def copy_files(src: Path, files: dict[str, int], out: Path) -> None:
    out.mkdir()
    total = len(files)
    done = 0
    start = time.perf_counter()
    with ThreadPoolExecutor(COPY_WORKERS) as pool:
        futures = [pool.submit(shutil.copy2, src / n, out / n) for n in files]
        for future in as_completed(futures):
            future.result()
            done += 1
            if done % 200 == 0 or done == total:
                print(f"\r  コピー中 {done:,} / {total:,} 枚（{time.perf_counter() - start:.0f} 秒）", end="", flush=True)
    print()


def verify_copy(files: dict[str, int], out: Path) -> None:
    copied, _ = list_files(out)
    missing = [n for n, size in files.items() if copied.get(n) != size]
    if len(copied) != len(files) or missing:
        raise Refused(f"コピーした枚数かサイズが一致しません（USB {len(files)} 枚、コピー {len(copied)} 枚、"
                      f"不一致 {len(missing)} 枚）。USB 側は消していません。コピー先: {out}")


def import_folder(src: Path, armor: tuple[list[str], np.ndarray], dry_run: bool) -> None:
    print(f"\n■ {src}")
    dest, files = check_folder(src, armor)
    size = sum(files.values())
    print(f"  防具: {DESTS[dest]}（{dest}）  {len(files):,} ファイル、{gb(size)}")

    hits = find_existing(files)
    if hits:
        raise Refused("同じ名前の画像がすでに samples にあります（取り込み済みではありませんか）: "
                      + "、".join(str(h) for h in hits))
    free = shutil.disk_usage(SAMPLES).free
    if free < size + FREE_MARGIN:
        raise Refused(f"空き容量が足りません（空き {gb(free)}、必要 {gb(size + FREE_MARGIN)}）")

    name = next_name(datetime.date.today())
    final = SAMPLES / dest / name
    print(f"  移動先: {final}")
    if dry_run:
        print("  （確かめるだけなので、コピーも削除もしません）")
        return

    partial = final.with_name(name + ".partial")
    start = time.perf_counter()
    try:
        copy_files(src, files, partial)
    except OSError as e:
        print()
        raise Refused(f"コピーに失敗しました（{e}）。USB 側は消していません。途中までのコピー: {partial}") from e
    verify_copy(files, partial)
    partial.rename(final)
    print(f"  コピーして確かめました（{time.perf_counter() - start:.0f} 秒）")

    start = time.perf_counter()
    try:
        shutil.rmtree(src)
    except OSError as e:
        raise Refused(f"コピーは済みましたが、USB 側の削除に失敗しました（{e}）。手で消してください: {src}") from e
    print(f"  USB 側のフォルダを消しました（{time.perf_counter() - start:.0f} 秒）")


def notice_unchecked() -> None:
    unchecked = sorted(f"{dest}/{p.name}" for dest in DESTS for p in (SAMPLES / dest).iterdir()
                       if p.is_dir() and p.name.endswith("_unchecked"))
    free = shutil.disk_usage(SAMPLES).free
    print(f"\n未確認のフォルダ {len(unchecked)} 個、空き {gb(free)}")
    if len(unchecked) >= NOTICE_UNCHECKED or free < NOTICE_FREE:
        print("━" * 40)
        print(f"未確認のフォルダがたまっています（{len(unchecked)} 個、空き {gb(free)}）:")
        for name in unchecked:
            print(f"  {name}")
        print("Claude に「unchecked のフォルダを確認して」と頼んでください")
        print("（読み直して新しい見本を作り、_unchecked を外し、要らない画像を消します）")
        print("━" * 40)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folders", nargs="*", type=Path, help="USB の画像のフォルダ")
    parser.add_argument("--dry-run", action="store_true", help="確かめるだけで、コピーも削除もしない")
    args = parser.parse_args()
    if not args.folders:
        print("画像のフォルダを、usb_import.bat の上にドラッグしてください。")
        return 1

    if not all((SAMPLES / d).is_dir() for d in DESTS):
        print(f"移動先のフォルダがありません: {SAMPLES}")
        return 1
    ocr._init_worker(ocr.BUNDLED_TEMPLATE_DIR)   # 画面判定の見本を読み込む
    armor = load_armor_bank()

    failed = 0
    for folder in args.folders:
        try:
            import_folder(folder.resolve(), armor, args.dry_run)
        except Refused as e:
            failed += 1
            print(f"  × 移していません: {e}")
    notice_unchecked()
    done = len(args.folders) - failed
    print(f"\n{done} 個のフォルダを{'確かめました' if args.dry_run else '移しました'}" + (f"、{failed} 個は移していません" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
