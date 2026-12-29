from collections.abc import Callable
from pathlib import Path

import flet as ft

from app.core.collection import (
    CollectionLimitError,
    fetch_collected_in_batch,
    set_collected,
)
from app.core.search import fetch_result_images, fetch_skill_breakdown
from app.db.connection import get_connection
from app.ui.messages import show_error, show_info
from app.ui.skills_display import build_skills_wrap, signed_text
from app.ui.unread_viewer import image_button, show_result_image_viewer

_PANEL_WIDTH = 260
_SKILLS_WRAP_WIDTH = 220


def build_collection_panel(
    page: ft.Page, db_path: Path
) -> tuple[ft.Control, Callable[[int], None], Callable[[], None]]:
    """回収確認サイドパネルを構築する。

    タブの切り替えとは独立して画面の横に居座り、どのタブを表示していても
    回収状況を見比べられるようにするためのパネル（visibleの切り替えで開閉）。
    戻り値は (パネルのコントロール, 指定バッチを開く関数, 閉じる関数)。
    """
    status_text = ft.Text()
    results_list = ft.Column(spacing=2)
    current_batch_id: int | None = None

    def make_collected_checkbox(result_id: int, batch_id: int) -> ft.Checkbox:
        checkbox = ft.Checkbox(value=True)

        def on_change(e: ft.Event[ft.Checkbox]) -> None:
            conn = get_connection(db_path)
            try:
                try:
                    set_collected(conn, result_id, batch_id, bool(checkbox.value))
                except CollectionLimitError as exc:
                    checkbox.value = False
                    show_error(status_text, str(exc))
                    page.update()
                    return
            finally:
                conn.close()

            if not checkbox.value:
                render_batch(
                    batch_id
                )  # チェックを外したら一覧から消す（page.update()も内部で行う）
            else:
                page.update()

        checkbox.on_change = on_change
        return checkbox

    def render_batch(batch_id: int) -> None:
        nonlocal current_batch_id
        current_batch_id = batch_id

        conn = get_connection(db_path)
        try:
            rows = fetch_collected_in_batch(conn, batch_id)
            breakdown = fetch_skill_breakdown(conn, [r.id for r in rows])
            images = fetch_result_images(conn, [r.id for r in rows])
        finally:
            conn.close()

        # 画像のある行（画像読み取りで取り込んだ結果）には、画像を見るボタンを出す
        with_image = [r for r in rows if r.id in images]
        image_items = [(r.zeny_count, r.zeny, images[r.id].path, images[r.id].zeny_exact) for r in with_image]
        image_index = {r.id: i for i, r in enumerate(with_image)}

        def image_controls(result_id: int) -> list[ft.Control]:
            if result_id not in image_index:
                return []
            return [image_button(lambda: show_result_image_viewer(page, image_items, image_index[result_id]))]

        show_info(status_text, f"バッチ #{batch_id}: 回収予定{len(rows)}件")

        results_list.controls.clear()
        if not rows:
            results_list.controls.append(
                ft.Text("このバッチに回収予定の練成はありません")
            )
            page.update()
            return

        # パネルの幅が狭い（検索タブの回収列が隠れない程度）ため、表形式ではなく
        # 1件ずつカード状に積む表示にする。項目は検索結果一覧からバッチIDと
        # 取込日時を除いたすべて（練成回数・ゼニー・コスト・スキル・スロット・耐性・回収）。
        for index, row in enumerate(rows):
            results_list.controls.append(
                ft.Container(
                    content=ft.Column(
                        [
                            ft.Row(
                                [
                                    ft.Text(
                                        f"練成{row.zeny_count}回目",
                                        weight=ft.FontWeight.BOLD,
                                    ),
                                    ft.Row([*image_controls(row.id), make_collected_checkbox(row.id, batch_id)],
                                           spacing=0, tight=True),
                                ],
                                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                            ),
                            ft.Text(
                                f"ゼニー: {row.zeny}　コスト: {row.total_cost}", size=12
                            ),
                            ft.Text(
                                f"スロット: {row.slot_add}　耐性: {signed_text(row.print_resistance)}",
                                size=12,
                            ),
                            build_skills_wrap(
                                breakdown.get(row.id, []), width=_SKILLS_WRAP_WIDTH
                            ),
                        ],
                        spacing=2,
                    ),
                    bgcolor=ft.Colors.SURFACE_CONTAINER_HIGHEST
                    if index % 2 == 1
                    else None,
                    padding=ft.Padding.symmetric(vertical=4, horizontal=4),
                )
            )
            results_list.controls.append(ft.Divider(height=1))
        page.update()

    def close_panel(e: ft.Event[ft.IconButton] | None = None) -> None:
        panel.visible = False
        page.update()

    def clear_all_collected() -> None:
        if current_batch_id is None:
            return
        conn = get_connection(db_path)
        try:
            rows = fetch_collected_in_batch(conn, current_batch_id)
            for row in rows:
                set_collected(conn, row.id, current_batch_id, False)
        finally:
            conn.close()
        render_batch(current_batch_id)

    def confirm_clear_all(e: ft.Event[ft.TextButton]) -> None:
        if current_batch_id is None:
            return

        def do_clear(e: ft.Event[ft.Button]) -> None:
            page.pop_dialog()
            clear_all_collected()

        def cancel_clear(e: ft.Event[ft.TextButton]) -> None:
            page.pop_dialog()

        confirm_dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("全解除の確認"),
            content=ft.Text(
                f"バッチ #{current_batch_id} の回収チェックをすべて解除しますか？"
            ),
            actions=[
                ft.TextButton(content="キャンセル", on_click=cancel_clear),
                ft.Button(content="解除する", on_click=do_clear),
            ],
        )
        page.show_dialog(confirm_dialog)

    def open_panel(batch_id: int) -> None:
        panel.visible = True
        render_batch(batch_id)

    panel = ft.Container(
        content=ft.Column(
            [
                ft.Row(
                    [
                        ft.Text("回収確認", size=16, weight=ft.FontWeight.BOLD),
                        ft.IconButton(
                            icon=ft.Icons.CLOSE, tooltip="閉じる", on_click=close_panel
                        ),
                    ]
                ),
                ft.Row(
                    [
                        ft.TextButton(content="このバッチの回収を全解除", on_click=confirm_clear_all),
                    ]
                ),
                status_text,
                ft.Divider(),
                results_list,
            ],
            expand=True,
            scroll=ft.ScrollMode.AUTO,
        ),
        width=_PANEL_WIDTH,
        padding=12,
        bgcolor=ft.Colors.SURFACE_CONTAINER_LOW,
        visible=False,
    )

    return panel, open_panel, close_panel
