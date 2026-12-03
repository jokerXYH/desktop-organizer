# -*- coding: utf-8 -*-
"""v2.15.0 八项体验与人性化改进测试覆盖。"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import QEvent, Qt  # noqa: E402
from PySide6.QtGui import QKeyEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import config as cfg  # noqa: E402
import hotkeys  # noqa: E402
import organizer as org  # noqa: E402
import shell_menu  # noqa: E402
import widgets as widgets_mod  # noqa: E402
from control_panel import HotkeyEdit  # noqa: E402
from main import AppContext  # noqa: E402
from widgets import (DesktopToast, FileWidget, SearchWidget,
                     format_entry_tooltip, format_file_size,
                     read_system_file_clipboard, reveal_in_shell,
                     set_system_file_clipboard)  # noqa: E402

_APP = QApplication.instance() or QApplication(sys.argv)


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(cfg, "CONFIG_PATH", str(tmp_path / "settings.json"))
    monkeypatch.setattr(cfg, "HISTORY_PATH", str(tmp_path / "history.json"))
    cfg.save_config(dict(cfg.DEFAULT_CONFIG, storageRoot=str(tmp_path / "收纳库")))
    monkeypatch.setattr(shell_menu, "is_registered", lambda: False)
    context = AppContext()
    context.rebuild_widgets()
    yield context
    context.search_service.pool.clear()
    context.search_service.pool.waitForDone(1000)
    context.panel.update_service.pool.clear()
    context.panel.update_service.pool.waitForDone(1000)
    for w in context.widgets:
        w.close()
    if context._toast is not None:
        context._toast.close()
    context.unregister_hotkeys()
    context.panel.close()


# ---------- #01 桌面轻量浮层（Toast）+ 一键撤销 ----------

def test_desktop_toast_shows_and_triggers_undo():
    toast = DesktopToast()
    undone = []
    toast.show_toast("已整理 3 项", action_text="撤销",
                     on_action=lambda: undone.append(1))
    assert toast.isVisible()
    assert toast.message_label.text() == "已整理 3 项"
    assert not toast.action_btn.isHidden()
    assert toast.action_btn.text() == "撤销"

    toast.action_btn.click()
    assert undone == [1]
    assert toast.isHidden()
    toast.close()


def test_app_toast_respects_toggle_and_game_mode(ctx):
    ctx.config["toastEnabled"] = False
    ctx.show_toast("不应显示")
    assert ctx._toast is None

    ctx.config["toastEnabled"] = True
    ctx.set_game_mode(True, notify=False)
    ctx.show_toast("游戏模式不打扰")
    assert ctx._toast is None

    ctx.set_game_mode(False)
    ctx.show_toast("正常提示")
    assert ctx._toast is not None and ctx._toast.isVisible()


# ---------- #02 系统剪贴板互通与键盘流 ----------

def test_copy_into_file_and_dir_and_self_guard(tmp_path):
    src_file = tmp_path / "demo.txt"
    src_file.write_text("hello", encoding="utf-8")
    target_dir = tmp_path / "target"
    target_dir.mkdir()

    dst1 = org.copy_into(str(src_file), str(target_dir))
    assert os.path.exists(dst1) and src_file.exists()
    dst2 = org.copy_into(str(src_file), str(target_dir))
    assert dst2 != dst1 and os.path.exists(dst2)

    folder = tmp_path / "proj"
    inner = folder / "sub"
    inner.mkdir(parents=True)
    with pytest.raises(ValueError):
        org.copy_into(str(folder), str(inner))


def test_system_clipboard_copy_and_cut_roundtrip(tmp_path):
    f1 = tmp_path / "a.txt"
    f1.write_text("a", encoding="utf-8")

    assert set_system_file_clipboard([str(f1)], cut=False) is True
    paths, is_cut = read_system_file_clipboard()
    assert [os.path.abspath(p) for p in paths] == [os.path.abspath(str(f1))]
    assert is_cut is False

    assert set_system_file_clipboard([str(f1)], cut=True) is True
    paths2, is_cut2 = read_system_file_clipboard()
    assert [os.path.abspath(p) for p in paths2] == [os.path.abspath(str(f1))]
    assert is_cut2 is True


def test_grid_keyboard_shortcuts_and_paste_copy(ctx, tmp_path):
    doc = next(w for w in ctx.widgets if w.title == "文档")
    pic = next(w for w in ctx.widgets if w.title == "图片")
    f1 = os.path.join(doc.folder, "notes.txt")
    with open(f1, "w", encoding="utf-8") as handle:
        handle.write("content")
    doc.refresh()

    # Ctrl+A 选中真实条目
    ev_a = QKeyEvent(QEvent.KeyPress, Qt.Key_A, Qt.ControlModifier)
    doc.list_widget.keyPressEvent(ev_a)
    assert doc.list_widget.selected_paths() == [f1]

    # Enter 触发 open_cb
    opened = []
    doc.list_widget.open_cb = opened.extend
    ev_enter = QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier)
    doc.list_widget.keyPressEvent(ev_enter)
    assert opened == [f1]

    # Ctrl+C 复制后在图片格子 Ctrl+V 粘贴（源文件保留）
    ev_c = QKeyEvent(QEvent.KeyPress, Qt.Key_C, Qt.ControlModifier)
    doc.list_widget.keyPressEvent(ev_c)
    ev_v = QKeyEvent(QEvent.KeyPress, Qt.Key_V, Qt.ControlModifier)
    pic.list_widget.keyPressEvent(ev_v)
    assert os.path.exists(f1)
    assert os.path.exists(os.path.join(pic.folder, "notes.txt"))


# ---------- #03 文件悬停信息卡片 ----------

def test_format_file_size_and_entry_tooltip(tmp_path):
    assert format_file_size(512) == "512 B"
    assert format_file_size(2048) == "2.0 KB"
    assert format_file_size(3 * 1024 * 1024) == "3.0 MB"

    sample = tmp_path / "超长文件名测试文档.pdf"
    sample.write_bytes(b"a" * 4096)
    info = os.stat(sample)
    tip = format_entry_tooltip(sample.name, str(sample), info=info, is_dir=False)
    assert "超长文件名测试文档.pdf" in tip
    assert "PDF 文件" in tip
    assert "4.0 KB" in tip
    assert "修改时间：" in tip
    assert "位置：" in tip

    dir_tip = format_entry_tooltip("项目目录", str(tmp_path / "项目目录"), is_dir=True)
    assert "类型：文件夹" in dir_tip


# ---------- #04 轻量化一键整理 ----------

def test_lightweight_organize_does_not_force_panel_open(ctx, tmp_path, monkeypatch):
    desktop = tmp_path / "desktop"
    desktop.mkdir()
    (desktop / "报告.pdf").write_text("hi", encoding="utf-8")
    monkeypatch.setattr(org, "get_desktop_path", lambda: str(desktop))
    ctx.config["confirmOrganize"] = False
    ctx.panel.hide()

    ctx.panel.run_organize(lightweight=True)

    assert not ctx.panel.isVisible()
    assert os.path.exists(os.path.join(ctx.config["storageRoot"], "文档", "报告.pdf"))
    assert ctx._toast is not None and ctx._toast.isVisible()
    assert ctx._toast.action_btn.text() == "撤销"


# ---------- #05 搜索支持文件夹 + 高亮定位 ----------

def test_search_storage_matches_folders(tmp_path):
    storage = tmp_path / "storage"
    folder = storage / "文件夹" / "客户项目资料"
    folder.mkdir(parents=True)
    (folder / "说明.txt").write_text("x", encoding="utf-8")

    results = org.search_storage(str(storage), "客户项目")
    assert any(os.path.normpath(p) == os.path.normpath(str(folder))
               for _c, p in results)


@pytest.mark.skipif(os.name != "nt", reason="explorer /select 仅 Windows")
def test_reveal_in_shell_uses_explorer_select(tmp_path, monkeypatch):
    target = tmp_path / "测试 文件.txt"
    target.write_text("x", encoding="utf-8")
    launched = []
    monkeypatch.setattr(widgets_mod.subprocess, "Popen", launched.append)

    assert reveal_in_shell(str(target)) is True
    assert launched and "/select," in launched[0]
    assert str(target) in launched[0]


# ---------- #06 桌面搜索条键盘直达与快捷唤起 ----------

def test_search_widget_keyboard_navigation_open_reveal_escape(tmp_path, monkeypatch):
    f1 = tmp_path / "报告A.pdf"
    f1.write_text("1", encoding="utf-8")
    d1 = tmp_path / "报告合集"
    d1.mkdir()

    widget = SearchWidget(
        lambda _kw: [("文档", str(f1)), ("文件夹", str(d1))],
        "搜索", str(tmp_path), None)
    widget.search_edit.setText("报告")
    widget._run_search()

    assert widget.list_widget.count() == 2
    assert widget.list_widget.currentRow() == 0
    assert "[文件夹]" in widget.list_widget.item(1).text()

    # 下方向键切到第 2 项
    ev_down = QKeyEvent(QEvent.KeyPress, Qt.Key_Down, Qt.NoModifier)
    assert widget.eventFilter(widget.search_edit, ev_down) is True
    assert widget.list_widget.currentRow() == 1

    # Enter 打开当前项
    opened = []
    monkeypatch.setattr(widgets_mod, "open_in_shell", lambda p: (opened.append(p), True)[1])
    ev_enter = QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.NoModifier)
    assert widget.eventFilter(widget.search_edit, ev_enter) is True
    assert opened == [str(d1)]

    # Ctrl+Enter 高亮定位当前项
    revealed = []
    monkeypatch.setattr(widgets_mod, "reveal_in_shell", lambda p: (revealed.append(p), True)[1])
    ev_ctrl_enter = QKeyEvent(QEvent.KeyPress, Qt.Key_Return, Qt.ControlModifier)
    assert widget.eventFilter(widget.search_edit, ev_ctrl_enter) is True
    assert revealed == [str(d1)]

    # Esc 清空并收起
    ev_esc = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
    assert widget.eventFilter(widget.search_edit, ev_esc) is True
    assert widget.search_edit.text() == ""
    assert widget.list_widget.isHidden()
    widget.close()


# ---------- #08 全局热键自定义与禁用 ----------

def test_hotkeys_parse_normalize_and_sanitize():
    assert hotkeys.normalize_hotkey("f7") == "F7"
    assert hotkeys.normalize_hotkey("alt + ctrl + f") == "Ctrl+Alt+F"
    assert hotkeys.normalize_hotkey("") == ""
    assert hotkeys.normalize_hotkey("A") is None             # 裸字母拒绝
    assert hotkeys.normalize_hotkey("Ctrl+A+B") is None      # 双主键拒绝

    mod, vk = hotkeys.parse_hotkey("Ctrl+Alt+F")
    assert mod == (hotkeys.MOD_NOREPEAT | hotkeys.MOD_CONTROL | hotkeys.MOD_ALT)
    assert vk == ord("F")
    assert hotkeys.parse_hotkey("") is None

    clean = hotkeys.sanitize_hotkeys({
        "toggleWidgets": "Alt+F7",
        "showPanel": "",
        "toggleGameMode": "INVALID",
    })
    assert clean["toggleWidgets"] == "Alt+F7"
    assert clean["showPanel"] == ""
    assert clean["toggleGameMode"] == "F9"                   # 非法回退默认
    assert clean["focusSearch"] == "Ctrl+Alt+F"

    dups = hotkeys.find_duplicate_hotkeys({
        "toggleWidgets": "F7",
        "showPanel": "F7",
        "toggleGameMode": "",
        "focusSearch": "",
    })
    assert "F7" in dups


def test_hotkey_edit_records_and_clears():
    edit = HotkeyEdit("F8")
    captured = []
    edit.hotkey_changed.connect(captured.append)

    ev = QKeyEvent(QEvent.KeyPress, Qt.Key_D, Qt.ControlModifier | Qt.AltModifier)
    edit.keyPressEvent(ev)
    assert edit.hotkey() == "Ctrl+Alt+D"
    assert captured[-1] == "Ctrl+Alt+D"

    ev_clear = QKeyEvent(QEvent.KeyPress, Qt.Key_Backspace, Qt.NoModifier)
    edit.keyPressEvent(ev_clear)
    assert edit.hotkey() == ""
    assert captured[-1] == ""


def test_ctx_set_hotkeys_updates_config_and_hints(ctx, monkeypatch):
    # 测试中不碰真实系统全局热键注册
    monkeypatch.setattr(sys, "platform", "linux")
    failed = ctx.set_hotkeys({
        "toggleWidgets": "Alt+F7",
        "showPanel": "Alt+F8",
        "toggleGameMode": "",
        "focusSearch": "Ctrl+Alt+S",
    })
    assert failed == []
    assert cfg.load_config()["hotkeys"]["showPanel"] == "Alt+F8"
    assert "Alt+F8" in ctx.panel.header_hint.text()


# ---------- #14 控制面板格子管理页同步显示名与映射 ----------

def test_grids_page_shows_renamed_title_and_mapped_info(ctx, tmp_path):
    external = tmp_path / "工作目录"
    external.mkdir()
    (external / "plan.md").write_text("hi", encoding="utf-8")

    assert ctx.rename_grid("文档", "资料") == ""
    ctx.create_grid("工作", folder=str(external))

    assert ctx.panel.category_checks["文档"].text() == "资料"
    assert ctx.panel.category_checks["工作"].text() == "工作"
    assert "文档" in ctx.panel.grid_rows
    assert "工作" in ctx.panel.grid_rows
