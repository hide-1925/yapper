"""タスクトレイのアイコンと状態表示（pystray）。"""

from __future__ import annotations

import logging
import os
import sys
from typing import Callable, Dict, Optional

log = logging.getLogger(__name__)

STATE_LABELS = {
    "loading": "起動中（モデル読み込み）",
    "idle": "待機中",
    "recording": "録音中",
    "transcribing": "認識中",
    "error": "エラー",
}
STATE_COLORS = {
    "loading": (52, 152, 219),
    "idle": (127, 140, 141),
    "recording": (231, 76, 60),
    "transcribing": (243, 156, 18),
    "error": (60, 60, 60),
}


def make_icon_image(state: str, size: int = 64):
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    color = STATE_COLORS.get(state, STATE_COLORS["idle"])
    m = size // 10
    d.ellipse([m, m, size - m, size - m], fill=color + (255,))
    # 中央にマイク風の白い印
    cx, cy = size // 2, size // 2
    w, h = size // 7, size // 4
    d.rounded_rectangle([cx - w, cy - h, cx + w, cy + h // 3], radius=w, fill=(255, 255, 255, 255))
    d.rectangle([cx - 1, cy + h // 3, cx + 1, cy + h // 2 + 2], fill=(255, 255, 255, 255))
    if state == "error":
        d.line([m * 2, m * 2, size - m * 2, size - m * 2], fill=(255, 80, 80, 255), width=size // 12)
    return img


class TrayIcon:
    def __init__(
        self,
        hotkey_text: str,
        on_quit: Callable[[], None],
        sounds_enabled: Callable[[], bool],
        toggle_sounds: Callable[[], None],
        log_dir: Optional[str] = None,
        config_path: Optional[str] = None,
    ):
        import pystray

        self._pystray = pystray
        self.hotkey_text = hotkey_text
        self._on_quit = on_quit
        self._images: Dict[str, object] = {s: make_icon_image(s) for s in STATE_COLORS}
        self.state = "loading"
        self.detail = ""
        item = pystray.MenuItem
        menu_items = [
            item(lambda _i: f"状態: {STATE_LABELS.get(self.state, self.state)}", None, enabled=False),
            item(lambda _i: f"ホットキー: {self.hotkey_text}（押している間だけ録音）", None, enabled=False),
            pystray.Menu.SEPARATOR,
            item("フィードバック音", lambda _i, _x: toggle_sounds(), checked=lambda _i: sounds_enabled()),
        ]
        if log_dir:
            menu_items.append(item("ログフォルダを開く", lambda _i, _x: _open_path(log_dir)))
        if config_path:
            menu_items.append(item("設定ファイルを開く", lambda _i, _x: _open_path(config_path)))
        menu_items += [pystray.Menu.SEPARATOR, item("終了", lambda _i, _x: self._quit())]
        self.icon = pystray.Icon("yapper", self._images["loading"], self._title(), menu=pystray.Menu(*menu_items))

    def _title(self) -> str:
        t = f"yapper: {STATE_LABELS.get(self.state, self.state)}"
        if self.detail:
            t += f"\n{self.detail}"
        return t[:127]  # Windows の通知領域ツールチップは 128 文字まで

    def set_state(self, state: str, detail: str = "") -> None:
        self.state = state
        self.detail = detail
        try:
            self.icon.icon = self._images.get(state, self._images["idle"])
            self.icon.title = self._title()
            self.icon.update_menu()
        except Exception as e:  # noqa: BLE001
            log.debug("トレイの更新に失敗: %s", e)

    def notify(self, message: str) -> None:
        try:
            self.icon.notify(message, "yapper")
        except Exception as e:  # noqa: BLE001
            log.debug("通知に失敗: %s", e)

    def _quit(self) -> None:
        try:
            self._on_quit()
        finally:
            self.icon.stop()

    def run(self, setup: Callable[[], None]) -> None:
        """メインスレッドでトレイのメッセージループを回す。setup は別スレッドで呼ばれる。"""

        def _setup(icon):
            icon.visible = True
            setup()

        self.icon.run(setup=_setup)

    def stop(self) -> None:
        try:
            self.icon.stop()
        except Exception:  # noqa: BLE001
            pass


def _open_path(path: str) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(path)  # type: ignore[attr-defined]
        else:
            import subprocess

            subprocess.Popen(["xdg-open", path])
    except Exception as e:  # noqa: BLE001
        log.warning("開けませんでした: %s (%s)", path, e)
