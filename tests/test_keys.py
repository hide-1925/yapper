import ctypes

from yapper.hotkey import VK_LCONTROL, VK_LMENU, VK_LSHIFT, VK_LWIN
from yapper.win32.keys import INPUT, KEYBDINPUT, MASK_VK, build_paste_events, parse_shortcut

V = 0x56
INSERT = 0x2D


def test_struct_layout_matches_windows_abi():
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(KEYBDINPUT) == 24
        assert ctypes.sizeof(INPUT) == 40
    else:
        assert ctypes.sizeof(INPUT) == 28


def test_parse_shortcut():
    assert parse_shortcut("ctrl+v") == [VK_LCONTROL, V]
    assert parse_shortcut("shift+insert") == [VK_LSHIFT, INSERT]


def test_plain_paste_when_nothing_held():
    ev = build_paste_events([VK_LCONTROL, V], [], [])
    assert ev == [(VK_LCONTROL, False), (V, False), (V, True), (VK_LCONTROL, True)]


def test_paste_while_ctrl_win_held():
    ev = build_paste_events([VK_LCONTROL, V], [VK_LCONTROL, VK_LWIN], [VK_LCONTROL, VK_LWIN])
    assert ev == [
        (MASK_VK, False), (MASK_VK, True),        # Win を離してもスタートメニューを開かせない
        (VK_LCONTROL, True), (VK_LWIN, True),     # 押されている修飾キーを離す
        (VK_LCONTROL, False), (V, False), (V, True), (VK_LCONTROL, True),  # Ctrl+V
        (VK_LCONTROL, False), (VK_LWIN, False),   # 物理的に押されたままのキーを押し直す
        (MASK_VK, False), (MASK_VK, True),        # 後で Win を離したときのため
    ]
    # Ctrl+V の最中に Win が押された状態になっていないこと
    down = set()
    for vk, up in ev:
        if vk == V and not up:
            assert down == {VK_LCONTROL}
        if up:
            down.discard(vk)
        else:
            down.add(vk)


def test_only_physically_held_keys_are_restored():
    ev = build_paste_events([VK_LCONTROL, V], [VK_LCONTROL, VK_LWIN], [VK_LCONTROL])
    assert ev[-1] == (VK_LCONTROL, False)
    assert (VK_LWIN, False) not in ev


def test_no_mask_for_ctrl_only():
    ev = build_paste_events([VK_LCONTROL, V], [VK_LCONTROL], [VK_LCONTROL])
    assert (MASK_VK, False) not in ev


def test_mask_for_alt():
    ev = build_paste_events([VK_LCONTROL, V], [VK_LMENU], [VK_LMENU])
    assert ev[0] == (MASK_VK, False)
    assert ev[-1] == (MASK_VK, True)


def test_clipboard_snapshot_plan():
    from yapper.win32.clipboard import plan_snapshot

    # Excel のセル範囲コピーを模したもの: テキストがあるので画像・OLE 内部形式は退避しない
    excel = [(0xC123, "DataObject"), (13, ""), (1, ""), (0xC200, "HTML Format"), (0xC201, "Rich Text Format"),
             (0xC202, "Ole Private Data"), (8, ""), (17, ""), (2, ""), (14, ""), (0xC300, "PNG"), (0xC400, "Csv")]
    assert plan_snapshot(excel) == [13, 1, 0xC200, 0xC201, 0xC400]
    # 画像だけのコピー（スクリーンショット等）は画像を退避する
    image = [(8, ""), (17, ""), (2, ""), (0xC300, "PNG")]
    assert plan_snapshot(image) == [8, 17, 0xC300]
    # ファイルのコピー（CF_HDROP）
    files = [(15, ""), (0xC500, "Shell IDList Array"), (0xC501, "FileName")]
    assert plan_snapshot(files) == [15, 0xC500, 0xC501]
    assert plan_snapshot([]) == []
