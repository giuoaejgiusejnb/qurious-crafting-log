"""画面のメッセージ欄（ft.Text）に、エラーとお知らせを出し分ける。

エラーとお知らせを同じ欄に出す画面では、エラーの赤がその後のお知らせに残らないよう、
欄に文字を出すときは必ずどちらかを通す（色を毎回決め直す）。
"""

import flet as ft

# エラー専用の欄（取込タブの入力の誤りなど）と同じ色
ERROR_COLOR = ft.Colors.RED_700


def show_error(text: ft.Text, message: str) -> None:
    """エラーを赤字で出す。"""
    text.value = message
    text.color = ERROR_COLOR


def show_info(text: ft.Text, message: str) -> None:
    """お知らせ（完了・進み具合など）を既定の色で出す。"""
    text.value = message
    text.color = None
