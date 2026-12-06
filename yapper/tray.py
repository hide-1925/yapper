"""タスクトレイのアイコンと状態表示（pystray）。"""

from __future__ import annotations

import logging
import os
import sys
import threading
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
    """トレイアイコン。

    pystray のアイコン差し替え・ツールチップ更新はスレッドセーフではないため、
    set_state() は最新の状態を記録するだけにして、専用スレッド 1 本で反映する。
    メニューの作り直し (update_menu) は、メニュー操作と同じメインスレッドでのみ行う。
    """

    def __init__(
        self,
        hotkey_text: str,
        sounds_enabled: Callable[[], bool],
        toggle_sounds: Callable[[], None],
        log_dir: Optional[str] = None,
        config_path: Optional[str] = None,
    ):
        import pystray

        self._pystray = pystray
        self.hotkey_text = hotkey_text
        self._images: Dict[str, object] = {s: make_icon_image(s) for s in STATE_COLORS}
        self.state = "loading"
        self.detail = ""
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._closed = False
        item = pystray.MenuItem

        def on_toggle_sounds(icon, _item):
            toggle_sounds()
            icon.update_menu()  # メニューの操作はメインスレッドで呼ばれる

        menu_items = [
            item(f"ホットキー: {self.hotkey_text}（押している間だけ録音）", None, enabled=False),
            pystray.Menu.SEPARATOR,
            item("フィードバック音", on_toggle_sounds, checked=lambda _i: sounds_enabled()),
        ]
        if log_dir:
            menu_items.append(item("ログフォルダを開く", lambda _i, _x: _open_path(log_dir)))
        if config_path:
            menu_items.append(item("設定ファイルを開く", lambda _i, _x: _open_path(config_path)))
        menu_items += [pystray.Menu.SEPARATOR, item("終了", lambda icon, _x: icon.stop())]
        self.icon = pystray.Icon("yapper", self._images["loading"], self._title("loading", ""),
                                 menu=pystray.Menu(*menu_items))
        self._updater = threading.Thread(target=self._update_loop, name="yapper-tray", daemon=True)

    @staticmethod
    def _title(state: str, detail: str) -> str:
        t = f"yapper: {STATE_LABELS.get(state, state)}"
        if detail:
            t += f"\n{detail}"
        return t[:127]  # Windows の通知領域ツールチップは 128 文字まで

    def set_state(self, state: str, detail: str = "") -> None:
        """どのスレッドから呼んでもよい。最新の状態だけが反映される。"""
        with self._lock:
            self.state = state
            self.detail = detail
        self._wake.set()

    def _update_loop(self) -> None:
        shown = None
        while not self._closed:
            self._wake.wait()
            self._wake.clear()
            if self._closed:
                return
            with self._lock:
                want = (self.state, self.detail)
            if want == shown:
                continue
            try:
                self.icon.icon = self._images.get(want[0], self._images["idle"])
                self.icon.title = self._title(*want)
                shown = want
            except Exception as e:  # noqa: BLE001
                log.debug("トレイの更新に失敗: %s", e)

    def notify(self, message: str) -> None:
        try:
            self.icon.notify(message, "yapper")
        except Exception as e:  # noqa: BLE001
            log.debug("通知に失敗: %s", e)

    def run(self, setup: Callable[[], None]) -> None:
        """メインスレッドでトレイのメッセージループを回す。setup は別スレッドで呼ばれる。"""

        def _setup(icon):
            icon.visible = True
            self._updater.start()
            setup()

        self.icon.run(setup=_setup)

    def stop(self) -> None:
        self._closed = True
        self._wake.set()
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
