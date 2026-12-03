# -*- coding: utf-8 -*-
"""控制面板窗口：一键整理、撤销、恢复、设置项、搜索与各类开关。

面板不直接持有业务对象，通过 AppContext 回调与主程序交互，
保证逻辑层可独立测试。
v2：新增开机自启、游戏模式、预览方式切换、收纳库搜索与暗色美化。
"""
import html
import os
import subprocess
import sys
import tempfile
import webbrowser

from PySide6.QtCore import QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox,
                               QComboBox, QDialog, QFileDialog, QFrame,
                               QGridLayout, QHBoxLayout, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMessageBox,
                               QPushButton, QScrollArea, QSlider, QStackedWidget,
                               QTextBrowser, QVBoxLayout, QWidget)

import autostart
import config as cfg
import crash_guard
import hotkeys
import organizer as org
import shell_menu
import theme
import updater
from widgets import COLOR_ACCENT, COLOR_TEXT, open_in_shell, reveal_in_shell

PANEL_WIDTH = 1080   # 面板宽度（左侧导航 + 右侧内容）
PANEL_HEIGHT = 720   # 面板高度
SEARCH_DEBOUNCE_MS = 300          # 搜索输入防抖
SEARCH_RESULT_LIMIT = 100         # 搜索结果上限（与 organizer.search_storage 一致）

PANEL_QSS = theme.PANEL_QSS


class GlassCheckBox(QCheckBox):
    """玻璃拟态勾选框：自绘圆角指示器（选中=冷灰青填充 + 深色对勾）。

    为什么不用 QSS 直接改 ::indicator：QSS 只能替换指示器的底色/边框，
    画不出对勾（对勾需要外部图片资源）；为免引入图片依赖，这里用一个
    极轻量的自绘指示器替代，仅覆盖绘制，不影响 isChecked/toggled 等逻辑。
    """

    BOX = 16        # 指示器边长（像素）

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self.setAttribute(Qt.WA_Hover, True)   # 开启悬停事件以支持 hover 反馈
        self.setMinimumHeight(30)

    def paintEvent(self, event):
        """自绘：左侧圆角指示器 + 右侧文字（按勾选/悬停状态切换配色）。"""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        box = self.BOX
        rect = QRectF(0, (self.height() - box) / 2, box, box)
        hovered = self.underMouse()

        if self.isChecked():                    # 选中：冷灰青圆角块 + 深色对勾
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(COLOR_ACCENT))
            painter.drawRoundedRect(rect, 5, 5)
            pen = QPen(QColor("#08110D"), 2)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            painter.setPen(pen)
            left, top = rect.x(), rect.y()
            painter.drawPolyline([
                QPointF(left + box * 0.26, top + box * 0.53),
                QPointF(left + box * 0.43, top + box * 0.69),
                QPointF(left + box * 0.75, top + box * 0.32),
            ])
        else:                                   # 未选中：半透明玻璃小方块，悬停时提亮
            painter.setPen(QPen(
                QColor(230, 237, 241, 130 if hovered else 80), 1))
            painter.setBrush(QColor(255, 255, 255, 12))
            painter.drawRoundedRect(rect, 5, 5)

        painter.setPen(QColor(COLOR_TEXT))
        painter.setFont(self.font())
        painter.drawText(QRect(box + 8, 0, self.width() - box - 8, self.height()),
                         Qt.AlignLeft | Qt.AlignVCenter, self.text())
        if self.hasFocus():
            painter.setPen(QPen(QColor(COLOR_ACCENT), 1))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(rect.adjusted(0.5, -2, 2, 2), 5, 5)


class HotkeyEdit(QLineEdit):
    """快捷键录制输入框：聚焦后直接按键录入，Backspace/Delete 清空禁用。"""

    hotkey_changed = Signal(str)

    def __init__(self, initial: str = "", parent=None):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setPlaceholderText("已禁用（点击按快捷键录制）")
        self.setToolTip("点击此处直接按下想设置的快捷键组合；按 Backspace 清空禁用")
        self._value = ""
        self.set_hotkey(initial)

    def hotkey(self) -> str:
        return self._value

    def set_hotkey(self, spec: str):
        norm = hotkeys.normalize_hotkey(spec)
        self._value = norm if norm is not None else ""
        self.setText(self._value)

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key_Escape:
            self.clearFocus()
            event.accept()
            return
        if key in (Qt.Key_Backspace, Qt.Key_Delete):
            if self._value != "":
                self._value = ""
                self.setText("")
                self.hotkey_changed.emit("")
            event.accept()
            return
        formatted = hotkeys.format_qt_key(key, event.modifiers())
        if formatted:
            if formatted != self._value:
                self._value = formatted
                self.setText(formatted)
                self.hotkey_changed.emit(formatted)
            event.accept()
            return
        event.accept()


# ---------- 关于页（详情介绍 / 更新日志 / 免责声明） ----------

def latest_changelog_sections(text: str, count: int = 6) -> str:
    """从 CHANGELOG 全文截取最近 count 个版本段落（文件按"新版本在上"维护）。"""
    if not text.strip():
        return ""
    parts = text.split("\n## ")
    sections = [part.strip() for part in parts[1:count + 1] if part.strip()]
    if not sections:
        return text.strip()
    return "\n\n".join("## " + section for section in sections)


def read_changelog_text(count: int = 6) -> str:
    """读取程序目录下的 CHANGELOG.md 并截取最近若干版本；读取失败返回空串。"""
    try:
        path = os.path.join(cfg.app_dir(), "CHANGELOG.md")
        with open(path, "r", encoding="utf-8") as handle:
            return latest_changelog_sections(handle.read(), count)
    except OSError:
        return ""


def build_about_html(changelog_text: str, storage_root: str = "") -> str:
    """构造「关于」页 HTML：详情介绍 / 更新日志 / 免责声明（纯函数，便于测试）。"""
    storage = html.escape(storage_root) if storage_root else "（未设置）"
    config_dir = html.escape(str(cfg.CONFIG_DIR))
    if changelog_text.strip():
        log_html = f"<pre>{html.escape(changelog_text.strip())}</pre>"
    else:
        log_html = (
            "<p>未找到更新日志文件（CHANGELOG.md）。<br>"
            f"当前版本 v{html.escape(cfg.APP_VERSION)}；完整更新日志见项目目录或"
            "发行包中的 CHANGELOG.md。</p>")
    return f"""<html><body>
<h2>桌面分类助手 v{html.escape(cfg.APP_VERSION)}</h2>
<p>Windows 桌面文件整理工具 · 完全本地运行</p>

<h3>详情介绍</h3>
<ul>
<li>桌面悬浮分类格子：把桌面文件一键归入收纳库分类（分类可自定义、可映射任意文件夹）</li>
<li>一键整理桌面：整理前预览确认，所有移动可撤销；桌面右键 / 托盘菜单均可触发</li>
<li>收纳库搜索（拼音全拼与首字母）、拖动收纳与取出、格子整齐排列与收起</li>
<li>全局快捷键：默认 F7 显示/隐藏格子、F8 控制面板、F9 游戏模式、Ctrl+Alt+F 聚焦搜索条（可在设置页自定义或单独禁用）</li>
<li>版本更新：控制面板「检查更新」可检测新版本并一键升级（exe 形态自动替换并重启）</li>
<li>收纳库位置：{storage}</li>
<li>配置位置：{config_dir}</li>
<li>隐私：所有文件与配置都保存在本机；平时不联网、不上传、不收集任何数据（仅在你点击「检查更新」时访问你填写的更新源）</li>
</ul>

<h3>更新日志</h3>
{log_html}

<h3>免责声明</h3>
<p>本工具会移动、重命名您的文件：所有整理操作都会记录历史并可在面板中撤销或恢复，
删除操作均送往回收站。仍请在使用前自行备份重要数据，并确认整理结果。</p>
<p>本软件按“原样”提供，不附带任何明示或暗示的担保；因使用本软件造成的任何数据
丢失或损失，作者不承担责任。</p>
<p>隐私说明：本软件完全在本地运行，不会上传、收集或分享任何文件与使用数据；唯一
可能的联网行为是你主动点击「检查更新」时访问你自己填写的更新源。</p>
</body></html>"""


class AboutDialog(QDialog):
    """「关于」对话框：详情介绍 / 更新日志 / 免责声明（纯本地展示，无网络请求）。"""

    def __init__(self, parent=None, storage_root: str = ""):
        super().__init__(parent)
        self.setWindowTitle(f"关于 · 桌面分类助手 v{cfg.APP_VERSION}")
        self.resize(560, 620)
        layout = QVBoxLayout(self)

        browser = QTextBrowser(self)
        browser.setOpenExternalLinks(False)
        browser.setHtml(build_about_html(read_changelog_text(), storage_root))
        layout.addWidget(browser, 1)

        row = QHBoxLayout()
        open_storage = QPushButton("打开收纳库")
        open_storage.clicked.connect(
            lambda: open_in_shell(storage_root) if storage_root else None)
        open_config = QPushButton("打开配置目录")
        open_config.clicked.connect(lambda: open_in_shell(cfg.CONFIG_DIR))
        close_btn = QPushButton("关闭")
        close_btn.clicked.connect(self.accept)
        row.addWidget(open_storage)
        row.addWidget(open_config)
        row.addStretch()
        row.addWidget(close_btn)
        layout.addLayout(row)


class ControlPanel(QWidget):
    """主控制窗口，所有整理操作的入口。"""

    PAGE_SPECS = (
        ("整理", "桌面整理", "把散落在桌面的文件归入对应的收纳格子。"),
        ("格子", "格子", "决定桌面上显示哪些收纳格，以及它们的呈现方式。"),
        ("设置", "设置", "启动、整理规则与 Windows 集成。"),
        ("关于", "关于", "版本、配置与完整更新日志。"),
    )

    def __init__(self, ctx):
        """初始化面板。

        :param ctx: AppContext，需提供 on_organize/on_undo/on_widgets_rebuild/
                    set_autostart/create_shortcuts/set_game_mode/set_preview 回调与
                    refresh_status(text) 方法
        """
        super().__init__()
        self.ctx = ctx
        self.file_operation_active = False
        self.setWindowTitle(f"桌面分类助手 v{cfg.APP_VERSION} - 控制面板")
        # 控制面板保持原生边框与不透明深色背景：稳定、可缩放、可最小化；
        # 桌面格子才是半透明玻璃（见 widgets.FileWidget）。
        self.setObjectName("panel")
        self.setMinimumSize(480, 360)
        # 宽高都按屏幕可用空间钳制（小屏笔记本不会被截断；无显示器时用兜底尺寸）
        screen = QApplication.primaryScreen()
        available = screen.availableGeometry() if screen is not None else QRect(0, 0, 1280, 800)
        self.resize(min(PANEL_WIDTH, available.width() - 40),
                    min(PANEL_HEIGHT, available.height() - 80))
        self.setStyleSheet(PANEL_QSS)
        self._restore_geometry()          # 恢复上次关闭时的面板位置与大小

        root_layout = QHBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)
        root_layout.addWidget(self._build_rail())

        page = QWidget()
        page.setObjectName("page")
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(30, 24, 30, 18)
        page_layout.setSpacing(18)

        header = QHBoxLayout()
        header.setSpacing(8)
        title_block = QVBoxLayout()
        title_block.setSpacing(3)
        self.page_title_label = QLabel()
        self.page_title_label.setObjectName("pageTitle")
        self.page_subtitle_label = QLabel()
        self.page_subtitle_label.setObjectName("pageSubtitle")
        title_block.addWidget(self.page_title_label)
        title_block.addWidget(self.page_subtitle_label)
        header.addLayout(title_block)
        header.addStretch()
        self.header_hint = QLabel("F8 随时打开")
        self.header_hint.setObjectName("sectionHint")
        header.addWidget(self.header_hint)
        page_layout.addLayout(header)

        self.pages = QStackedWidget()
        self.pages.addWidget(self._build_overview_page())
        self.pages.addWidget(self._build_grids_page())
        self.pages.addWidget(self._build_settings_page())
        self.pages.addWidget(self._build_about_page())
        page_layout.addWidget(self.pages, 1)

        footer = QHBoxLayout()
        self.status_label = QLabel("就绪")
        self.status_label.setObjectName("statusLabel")
        self.status_label.setWordWrap(True)
        footer.addWidget(self.status_label, 1)
        self.open_storage_btn = QPushButton("打开收纳库")
        self.open_storage_btn.setToolTip("在资源管理器中打开收纳库目录")
        self.open_storage_btn.clicked.connect(self._open_storage)
        footer.addWidget(self.open_storage_btn)
        self.log_btn = QPushButton("日志")
        self.log_btn.setToolTip("打开崩溃/异常日志目录（排查问题时发给开发者）")
        self.log_btn.clicked.connect(self._open_logs)
        footer.addWidget(self.log_btn)
        self.exit_btn = QPushButton("退出助手")
        self.exit_btn.setObjectName("dangerBtn")
        self.exit_btn.setToolTip(
            "停止格子与文件监听并退出程序（收纳库、历史与设置都会保留）")
        self.exit_btn.clicked.connect(self._request_quit)
        footer.addWidget(self.exit_btn)
        page_layout.addLayout(footer)
        root_layout.addWidget(page, 1)

        # 搜索防抖：停止输入 300ms 后才提交请求
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.timeout.connect(self._run_search)
        self.search_edit.textChanged.connect(
            lambda _t: self._search_timer.start(SEARCH_DEBOUNCE_MS))

        # 搜索在后台线程执行（search_storage 全库遍历 + 拼音较慢）：
        # 提交时记下服务端序号，结果回填时校验序号与关键词，过期结果丢弃
        self._search_seq = 0
        self._search_pending = False
        if self.ctx.search_service is not None:
            self.ctx.search_service.results_ready.connect(
                self._on_search_results)

        # 检查更新：网络请求只在用户点击后发起（后台线程，同搜索服务模式）
        self.update_service = updater.UpdateService(self)
        self.update_service.checked.connect(self._on_update_checked)
        self.update_service.downloaded.connect(self._on_update_downloaded)
        self.update_service.progress.connect(self._on_update_progress)
        self._pending_manifest = None
        self.update_hotkey_hints(self.ctx.config.get("hotkeys", {}))
        self._switch_page(0)

    def _build_rail(self) -> QWidget:
        """左侧导航：深色窄栏承载品牌与四个页面入口。"""
        rail = QWidget()
        rail.setObjectName("rail")
        rail.setFixedWidth(208)
        layout = QVBoxLayout(rail)
        layout.setContentsMargins(22, 24, 18, 18)
        layout.setSpacing(6)

        brand = QLabel("桌面分类")
        brand.setObjectName("brand")
        brand_sub = QLabel("桌面文件收纳")
        brand_sub.setObjectName("brandSub")
        layout.addWidget(brand)
        layout.addWidget(brand_sub)
        layout.addSpacing(24)

        self.nav_buttons = []
        group = QButtonGroup(self)
        group.setExclusive(True)
        for index, (label, _title, _subtitle) in enumerate(self.PAGE_SPECS):
            button = QPushButton(label)
            button.setObjectName("navBtn")
            button.setCheckable(True)
            button.setCursor(Qt.PointingHandCursor)
            button.clicked.connect(
                lambda _checked=False, page_index=index:
                self._switch_page(page_index))
            group.addButton(button, index)
            layout.addWidget(button)
            self.nav_buttons.append(button)

        layout.addStretch()
        version = QLabel(f"v{cfg.APP_VERSION}")
        version.setObjectName("railVersion")
        layout.addWidget(version)
        hint = QLabel("关闭窗口不会退出")
        hint.setObjectName("railVersion")
        layout.addWidget(hint)
        return rail

    def _switch_page(self, index: int):
        """切换左侧导航页并同步标题（进入格子页/关于页时同步最新信息）。"""
        index = max(0, min(len(self.PAGE_SPECS) - 1, int(index)))
        self.pages.setCurrentIndex(index)
        _label, title, subtitle = self.PAGE_SPECS[index]
        self.page_title_label.setText(title)
        self.page_subtitle_label.setText(subtitle)
        for button_index, button in enumerate(self.nav_buttons):
            button.setChecked(button_index == index)
        if index == 1:
            self._rebuild_category_checks()
        elif index == 3:
            self._refresh_about_content()

    def update_hotkey_hints(self, mapping: dict):
        """根据当前快捷键配置更新顶栏提示与设置页输入框。"""
        clean = hotkeys.sanitize_hotkeys(mapping)
        panel_key = clean.get("showPanel", "")
        self.header_hint.setText(f"{panel_key} 随时打开" if panel_key else "托盘随时打开")
        if hasattr(self, "hotkey_edits"):
            for action_key, edit in self.hotkey_edits.items():
                edit.set_hotkey(clean.get(action_key, ""))

    @staticmethod
    def _scroll_page(content: QWidget) -> QScrollArea:
        """给页面加透明滚动容器，小屏/高 DPI 下内容不被截断。"""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setWidget(content)
        return scroll

    @staticmethod
    def _make_card(title: str = "", hint: str = ""):
        card = QFrame()
        card.setObjectName("card")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(11)
        if title:
            title_label = QLabel(title)
            title_label.setObjectName("sectionTitle")
            layout.addWidget(title_label)
        if hint:
            hint_label = QLabel(hint)
            hint_label.setObjectName("sectionHint")
            hint_label.setWordWrap(True)
            layout.addWidget(hint_label)
        return card, layout

    def _build_overview_page(self) -> QWidget:
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)

        hero, hero_layout = self._make_card(
            "整理桌面", "整理前可先预览，已记录的移动可撤销。")
        self.organize_btn = QPushButton("一键整理桌面")
        self.organize_btn.setObjectName("primaryBtn")
        self.organize_btn.setFont(
            QFont(theme.FONT_FAMILY, 10, QFont.DemiBold))
        self.organize_btn.clicked.connect(self._do_organize)
        hero_layout.addWidget(self.organize_btn)
        action_row = QHBoxLayout()
        self.undo_btn = QPushButton("撤销上次整理")
        self.undo_btn.clicked.connect(self._do_undo)
        self.restore_btn = QPushButton("恢复全部")
        self.restore_btn.clicked.connect(self._do_restore)
        action_row.addWidget(self.undo_btn)
        action_row.addWidget(self.restore_btn)
        action_row.addStretch()
        hero_layout.addLayout(action_row)

        storage, storage_layout = self._make_card(
            "收纳目录", "所有分类文件夹都保存在这里。")
        cfg_row = QHBoxLayout()
        self.root_edit = QLineEdit()
        self.root_edit.setText(self.ctx.config.get("storageRoot", ""))
        self.root_edit.setCursorPosition(0)
        self.root_edit.editingFinished.connect(self._save_root)
        browse_btn = QPushButton("浏览…")
        browse_btn.clicked.connect(self._browse_root)
        cfg_row.addWidget(self.root_edit, 1)
        cfg_row.addWidget(browse_btn)
        storage_layout.addLayout(cfg_row)

        search_card, search_layout = self._make_card(
            "搜索收纳库", "支持文件名、拼音全拼与首字母。")
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("输入文件名关键词，如：报告")
        self.search_edit.setClearButtonEnabled(True)   # 一键清空关键词与结果列表
        search_layout.addWidget(self.search_edit)
        self.search_list = QListWidget()
        self.search_list.setMinimumHeight(100)
        self.search_list.itemDoubleClicked.connect(self._open_search_item)
        search_layout.addWidget(self.search_list, 1)
        locate_row = QHBoxLayout()
        locate_btn = QPushButton("打开所在位置")
        locate_btn.clicked.connect(self._locate_search_item)
        locate_row.addStretch()
        locate_row.addWidget(locate_btn)
        search_layout.addLayout(locate_row)

        left_column = QVBoxLayout()
        left_column.setSpacing(16)
        left_column.addWidget(hero)
        left_column.addWidget(storage)
        left_column.addStretch()
        right_column = QVBoxLayout()
        right_column.setSpacing(16)
        right_column.addWidget(search_card, 1)
        columns = QHBoxLayout()
        columns.setSpacing(16)
        columns.addLayout(left_column, 1)
        columns.addLayout(right_column, 1)
        layout.addLayout(columns, 1)
        return self._scroll_page(content)

    def _build_grids_page(self) -> QWidget:
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)

        category_card, category_layout = self._make_card(
            "显示的格子",
            "勾选需要常驻桌面的分类；同步显示重命名后的标题、条目数与映射路径。")
        cat_row = QHBoxLayout()
        self.add_grid_btn = QPushButton("＋ 新建格子")
        self.add_grid_btn.clicked.connect(self._create_grid)
        self.map_folder_btn = QPushButton("映射文件夹…")
        self.map_folder_btn.clicked.connect(self.ctx.map_folder_interactive)
        cat_row.addWidget(self.add_grid_btn)
        cat_row.addWidget(self.map_folder_btn)
        cat_row.addStretch()
        category_layout.addLayout(cat_row)
        self._cat_list = QVBoxLayout()
        self._cat_list.setSpacing(6)
        category_layout.addLayout(self._cat_list)
        self._rebuild_category_checks()
        layout.addWidget(category_card)

        appearance, appearance_layout = self._make_card("外观与布局")
        preview_row = QHBoxLayout()
        preview_label = QLabel("默认预览")
        self.preview_combo = QComboBox()
        self.preview_combo.addItems(["图标视图", "紧凑列表"])
        self.preview_combo.setCurrentIndex(
            0 if self.ctx.config.get("previewIcons", True) else 1)
        self.preview_combo.currentIndexChanged.connect(self._change_preview)
        preview_row.addWidget(preview_label)
        preview_row.addWidget(self.preview_combo, 1)
        appearance_layout.addLayout(preview_row)
        appearance_layout.addLayout(self._build_grid_appearance_settings())
        self.search_grid_check = GlassCheckBox("显示桌面搜索条")
        self.search_grid_check.setChecked(
            bool(self.ctx.config.get("searchGrid", False)))
        self.search_grid_check.toggled.connect(
            lambda checked: self.ctx.set_search_grid(checked))
        appearance_layout.addWidget(self.search_grid_check)
        self.layout_lock_check = GlassCheckBox("锁定格子布局")
        self.layout_lock_check.setToolTip("暂停移动、缩放和整齐排列。仍可收起格子和操作文件。")
        self.layout_lock_check.setChecked(self.ctx.config["layoutLocked"])
        self.layout_lock_check.toggled.connect(self.ctx.set_layout_locked)
        appearance_layout.addWidget(self.layout_lock_check)
        layout_actions = QHBoxLayout()
        self.tidy_btn = QPushButton("整齐排列")
        self.tidy_btn.setEnabled(not self.ctx.config["layoutLocked"])
        self.tidy_btn.clicked.connect(self.ctx.tidy_layout)
        layout_actions.addWidget(self.tidy_btn)
        rescue_btn = QPushButton("把格子移回屏幕内")
        rescue_btn.setToolTip("显示器变化后找回格子。锁定布局时也可使用。")
        rescue_btn.clicked.connect(self.ctx.reclamp_widgets)
        layout_actions.addWidget(rescue_btn)
        appearance_layout.addLayout(layout_actions)
        layout.addWidget(appearance)
        layout.addStretch()
        return self._scroll_page(content)

    def _build_grid_appearance_settings(self):
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(1, 1)
        grid.addWidget(QLabel("底色透明度"), 0, 0)
        self.grid_transparency = QSlider(Qt.Horizontal)
        self.grid_transparency.setObjectName("gridTransparency")
        self.grid_transparency.setAccessibleName("格子底色透明度")
        self.grid_transparency.setRange(*cfg.GRID_TRANSPARENCY_RANGE)
        self.grid_transparency.setValue(self.ctx.config["gridTransparency"])
        grid.addWidget(self.grid_transparency, 0, 1)
        self.grid_transparency_value = QLabel(f"{self.grid_transparency.value()}%")
        self.grid_transparency_value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        grid.addWidget(self.grid_transparency_value, 0, 2)

        grid.addWidget(QLabel("边框"), 1, 0)
        self.grid_border_combo = QComboBox()
        self.grid_border_combo.setAccessibleName("格子边框")
        for label, value in zip(("无边框", "细边框", "清晰边框"), cfg.GRID_BORDER_LEVELS):
            self.grid_border_combo.addItem(label, value)
        self.grid_border_combo.setCurrentIndex(
            self.grid_border_combo.findData(self.ctx.config["gridBorder"]))
        grid.addWidget(self.grid_border_combo, 1, 1, 1, 2)

        grid.addWidget(QLabel("圆角"), 2, 0)
        self.grid_corner_combo = QComboBox()
        self.grid_corner_combo.setAccessibleName("格子圆角")
        for label, value in zip(("直角", "柔和圆角", "大圆角"), cfg.GRID_CORNER_RADII):
            self.grid_corner_combo.addItem(label, value)
        self.grid_corner_combo.setCurrentIndex(
            self.grid_corner_combo.findData(self.ctx.config["gridCornerRadius"]))
        grid.addWidget(self.grid_corner_combo, 2, 1, 1, 2)

        self.grid_transparency.valueChanged.connect(self._change_grid_appearance)
        self.grid_border_combo.currentIndexChanged.connect(self._change_grid_appearance)
        self.grid_corner_combo.currentIndexChanged.connect(self._change_grid_appearance)
        reset = QPushButton("恢复默认外观")
        reset.clicked.connect(self._reset_grid_appearance)
        grid.addWidget(reset, 3, 1, 1, 2, Qt.AlignRight)
        return grid

    def _change_grid_appearance(self):
        transparency = self.grid_transparency.value()
        self.grid_transparency_value.setText(f"{transparency}%")
        self.ctx.set_grid_appearance(transparency, self.grid_border_combo.currentData(),
                                     self.grid_corner_combo.currentData())

    def _reset_grid_appearance(self):
        self.grid_transparency.setValue(cfg.DEFAULT_CONFIG["gridTransparency"])
        self.grid_border_combo.setCurrentIndex(
            self.grid_border_combo.findData(cfg.DEFAULT_CONFIG["gridBorder"]))
        self.grid_corner_combo.setCurrentIndex(
            self.grid_corner_combo.findData(cfg.DEFAULT_CONFIG["gridCornerRadius"]))

    def _build_settings_page(self) -> QWidget:
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)

        startup, startup_layout = self._make_card(
            "启动与桌面", "Win10 登录后自动运行，并保持格子位置。")
        self.autostart_check = GlassCheckBox("开机自启（Win10 登录后运行）")
        self.autostart_check.setChecked(autostart.get_autostart_enabled())
        self.autostart_check.toggled.connect(self._toggle_autostart)
        startup_layout.addWidget(self.autostart_check)
        self.game_check = GlassCheckBox("游戏模式（隐藏格子并暂停监听）")
        self.game_check.setChecked(
            bool(self.ctx.config.get("gameMode", False)))
        self.game_check.toggled.connect(
            lambda checked: self.ctx.set_game_mode(checked))
        startup_layout.addWidget(self.game_check)
        self.shell_menu_check = GlassCheckBox("桌面右键菜单（一键整理）")
        self.shell_menu_check.setChecked(shell_menu.is_registered())
        self.shell_menu_check.setToolTip(shell_menu.platform_menu_hint())
        self.shell_menu_check.toggled.connect(self._toggle_shell_menu)
        startup_layout.addWidget(self.shell_menu_check)
        self.toast_check = GlassCheckBox("桌面轻浮层反馈（带一键撤销）")
        self.toast_check.setToolTip("整理、拖入、剪切或操作失败时在屏幕右下角弹出轻提示")
        self.toast_check.setChecked(
            bool(self.ctx.config.get("toastEnabled", True)))
        self.toast_check.toggled.connect(self._toggle_toast)
        startup_layout.addWidget(self.toast_check)
        startup_layout.addStretch()

        organize, organize_layout = self._make_card(
            "整理规则", "决定哪些桌面内容会被收走，以及自动整理的时机。")
        self.shortcut_check = GlassCheckBox("整理时收走快捷方式")
        self.shortcut_check.setChecked(
            bool(self.ctx.config.get("includeShortcuts", False)))
        self.shortcut_check.toggled.connect(self._save_shortcut_option)
        organize_layout.addWidget(self.shortcut_check)
        self.folder_check = GlassCheckBox("整理时收走文件夹")
        self.folder_check.setChecked(
            bool(self.ctx.config.get("includeFolders", True)))
        self.folder_check.toggled.connect(self._save_folder_option)
        organize_layout.addWidget(self.folder_check)
        self.confirm_check = GlassCheckBox("整理前先预览确认")
        self.confirm_check.setChecked(
            bool(self.ctx.config.get("confirmOrganize", True)))
        self.confirm_check.toggled.connect(self._save_confirm_option)
        organize_layout.addWidget(self.confirm_check)
        self.auto_check = GlassCheckBox("自动整理新桌面文件")
        self.auto_check.setChecked(
            bool(self.ctx.config.get("autoOrganize", False)))
        self.auto_check.toggled.connect(
            lambda checked: self.ctx.set_auto_organize(checked))
        organize_layout.addWidget(self.auto_check)
        self.auto_delay_combo = QComboBox()
        self.auto_delay_combo.addItems(
            ["静置 30 秒", "静置 5 分钟", "静置 30 分钟"])
        self._auto_delay_values = [30, 300, 1800]
        try:
            current_delay = int(self.ctx.config.get("autoOrganizeDelay", 300))
        except (TypeError, ValueError):
            current_delay = 300
        self.auto_delay_combo.setCurrentIndex(
            self._auto_delay_values.index(current_delay)
            if current_delay in self._auto_delay_values else 1)
        self.auto_delay_combo.currentIndexChanged.connect(
            lambda index: self.ctx.set_auto_organize_delay(
                self._auto_delay_values[index]))
        organize_layout.addWidget(self.auto_delay_combo)
        organize_layout.addStretch()

        launch, launch_layout = self._make_card(
            "快捷启动", "创建桌面与开始菜单快捷方式，随时唤起控制面板。")
        self.shortcut_btn = QPushButton("创建快捷方式（桌面 + 开始菜单）")
        self.shortcut_btn.clicked.connect(self._create_shortcuts)
        launch_layout.addWidget(self.shortcut_btn)
        launch_layout.addStretch()

        update_card, update_layout = self._make_card(
            "版本与更新", "只有点击「检查更新」时才会访问更新源。")
        update_row = QHBoxLayout()
        self.version_label = QLabel(f"当前版本 v{cfg.APP_VERSION}")
        self.version_label.setObjectName("sectionHint")
        update_row.addWidget(self.version_label)
        update_row.addStretch()
        self.update_btn = QPushButton("检查更新")
        self.update_btn.clicked.connect(self._check_update)
        update_row.addWidget(self.update_btn)
        update_layout.addLayout(update_row)
        self.update_url_edit = QLineEdit()
        self.update_url_edit.setPlaceholderText(
            "新版本清单 JSON 地址（留空=不可检查）")
        self.update_url_edit.setText(self.ctx.config.get("updateUrl", ""))
        self.update_url_edit.setCursorPosition(0)
        self.update_url_edit.editingFinished.connect(self._save_update_url)
        update_layout.addWidget(self.update_url_edit)
        update_layout.addStretch()

        hotkey_card, hotkey_layout = self._make_card(
            "全局快捷键",
            "点击输入框直接按键录制，按 Backspace 或点「禁用」可关闭单项热键（防软件冲突）。")
        hotkey_grid = QGridLayout()
        hotkey_grid.setHorizontalSpacing(10)
        hotkey_grid.setVerticalSpacing(8)
        hotkey_grid.setColumnStretch(1, 1)
        self.hotkey_edits = {}
        current_hotkeys = hotkeys.sanitize_hotkeys(self.ctx.config.get("hotkeys", {}))
        for row_idx, (action_key, default_key, label_text) in enumerate(hotkeys.HOTKEY_SPECS):
            lbl = QLabel(label_text)
            edit = HotkeyEdit(current_hotkeys.get(action_key, default_key))
            edit.hotkey_changed.connect(
                lambda val, key=action_key: self._on_hotkey_edited(key, val))
            clear_btn = QPushButton("禁用")
            clear_btn.setObjectName("ghostBtn")
            clear_btn.setFixedWidth(60)
            clear_btn.clicked.connect(
                lambda _checked=False, key=action_key: self._clear_hotkey(key))
            hotkey_grid.addWidget(lbl, row_idx, 0)
            hotkey_grid.addWidget(edit, row_idx, 1)
            hotkey_grid.addWidget(clear_btn, row_idx, 2)
            self.hotkey_edits[action_key] = edit
        hotkey_layout.addLayout(hotkey_grid)
        hotkey_actions = QHBoxLayout()
        hotkey_actions.addStretch()
        self.hotkey_reset_btn = QPushButton("恢复默认快捷键")
        self.hotkey_reset_btn.clicked.connect(self._reset_hotkeys)
        hotkey_actions.addWidget(self.hotkey_reset_btn)
        hotkey_layout.addLayout(hotkey_actions)

        columns = QHBoxLayout()
        columns.setSpacing(16)
        columns.addWidget(startup, 1)
        columns.addWidget(organize, 1)
        layout.addLayout(columns)
        layout.addWidget(hotkey_card)
        bottom = QHBoxLayout()
        bottom.setSpacing(16)
        bottom.addWidget(launch, 1)
        bottom.addWidget(update_card, 1)
        layout.addLayout(bottom)
        layout.addStretch()
        return self._scroll_page(content)

    def _build_about_page(self) -> QWidget:
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)

        paths, paths_layout = self._make_card("本机位置与快捷入口")
        self.about_storage_label = QLabel()
        self.about_storage_label.setObjectName("sectionHint")
        self.about_storage_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.about_storage_label.setWordWrap(True)
        paths_layout.addWidget(self.about_storage_label)
        config_label = QLabel(f"配置与历史：{cfg.CONFIG_DIR}")
        config_label.setObjectName("sectionHint")
        config_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        config_label.setWordWrap(True)
        paths_layout.addWidget(config_label)
        btn_row = QHBoxLayout()
        open_storage = QPushButton("打开收纳库")
        open_storage.clicked.connect(self._open_storage)
        self.open_config_btn = QPushButton("打开配置目录")
        self.open_config_btn.setToolTip(f"配置与整理历史都在这里：{cfg.CONFIG_DIR}")
        self.open_config_btn.clicked.connect(lambda: open_in_shell(cfg.CONFIG_DIR))
        btn_row.addWidget(open_storage)
        btn_row.addWidget(self.open_config_btn)
        btn_row.addStretch()
        paths_layout.addLayout(btn_row)
        layout.addWidget(paths)

        detail_card, detail_layout = self._make_card("详情介绍、更新日志与免责声明")
        self.about_browser = QTextBrowser()
        self.about_browser.setOpenExternalLinks(False)
        self.about_browser.setMinimumHeight(320)
        detail_layout.addWidget(self.about_browser, 1)
        layout.addWidget(detail_card, 1)

        self._refresh_about_content()
        return self._scroll_page(content)

    def _refresh_about_content(self):
        """同步关于页的收纳库路径与完整 HTML 说明。"""
        storage = self.ctx.config.get("storageRoot", "")
        if hasattr(self, "about_storage_label"):
            self.about_storage_label.setText(f"收纳库：{storage or '（未设置）'}")
        if hasattr(self, "about_browser"):
            self.about_browser.setHtml(build_about_html(read_changelog_text(), storage))

    # ---------- 操作回调 ----------

    def _run_file_action(self, action):
        if self.file_operation_active:
            return
        self.file_operation_active = True
        buttons = (self.organize_btn, self.undo_btn, self.restore_btn)
        for button in buttons:
            button.setEnabled(False)
        try:
            action()
        finally:
            self.file_operation_active = False
            for button in buttons:
                button.setEnabled(True)

    def _do_organize(self):
        self.run_organize(lightweight=False)

    def run_organize(self, lightweight: bool = False):
        """执行一键整理；lightweight=True 时不强弹控制面板，仅在需要预览时居中弹窗。"""
        self._run_file_action(lambda: self._organize(lightweight=lightweight))

    @staticmethod
    def _preview_identity(desktop, name):
        try:
            entry = os.lstat(os.path.join(desktop, name))
        except OSError:
            return None
        return entry.st_dev, entry.st_ino, entry.st_mode, entry.st_size, entry.st_mtime_ns

    def _organize(self, lightweight: bool = False):
        dialog_parent = self if (not lightweight or self.isVisible()) else None
        root = self.root_edit.text().strip()
        if not root:
            QMessageBox.warning(dialog_parent, "提示", "请先设置收纳目录")
            return
        desktop = org.get_desktop_path()
        include_shortcuts = self.shortcut_check.isChecked()
        include_folders = self.folder_check.isChecked()
        # 仅收纳"当前显示为格子"的分类：分类没有对应格子时把文件搬进收纳库
        # 会让用户找不到（旧行为是把视频类文件收进无格子的目录后凭空消失）
        enabled = set(self.ctx.config.get("categories", []))   # 搜索格子不在其中
        only_names = None
        changed = 0
        preview_skipped = []
        if self.ctx.config.get("confirmOrganize", True):
            try:
                preview = org.preview_organize(
                    desktop, root, include_shortcuts, include_folders,
                    enabled_categories=enabled, skipped_names=preview_skipped)
            except RuntimeError as exc:
                QMessageBox.critical(dialog_parent, "整理失败", str(exc))
                return
            identities = {name: self._preview_identity(desktop, name)
                          for _, name in preview}
            preview = [(category, name) for category, name in preview
                       if identities[name] is not None]
            if not preview:
                message = "桌面没有符合当前整理条件的项目"
                if preview_skipped:
                    message += f"，{len(preview_skipped)} 项留在桌面"
                self.ctx.refresh_status(message)
                if lightweight and hasattr(self.ctx, "show_toast"):
                    self.ctx.show_toast(message)
                return
            if not self._confirm_preview(preview, len(preview_skipped),
                                         parent=dialog_parent):
                self.ctx.refresh_status("已取消整理")
                return
            only_names = {name for _, name in preview
                          if self._preview_identity(desktop, name) == identities[name]}
            changed = len(preview) - len(only_names)
        try:
            records, failed, skipped = org.organize_desktop(
                desktop, root,
                include_shortcuts=include_shortcuts,
                include_folders=include_folders, return_failed=True,
                enabled_categories=enabled, only_names=only_names)
        except (RuntimeError, OSError) as exc:
            QMessageBox.critical(dialog_parent, "整理失败", str(exc))
            return
        history_error = None
        if records:
            try:
                cfg.append_records([r.to_dict() for r in records])
            except OSError as exc:
                history_error = exc
        status = [f"已整理 {len(records)} 项"]
        if failed:
            names = "、".join(failed[:3])
            suffix = "等" if len(failed) > 3 else ""
            status.append(f"{len(failed)} 项未完成（{names}{suffix}）")
        left_on_desktop = len(set(skipped).union(preview_skipped))
        if left_on_desktop:
            status.append(f"{left_on_desktop} 项按当前整理规则留在桌面")
        if changed:
            status.append(f"{changed} 项在确认期间发生变化，已跳过")
        if history_error:
            status.append("撤销记录保存失败")
        summary_text = "，".join(status)
        self.ctx.on_organize(len(records))
        self.ctx.refresh_status(summary_text)
        if hasattr(self.ctx, "show_toast"):
            if records:
                self.ctx.show_toast(
                    summary_text,
                    action_text="撤销",
                    on_action=self.ctx.undo_last_batch,
                    level="warn" if failed else "info")
            elif failed or lightweight:
                self.ctx.show_toast(
                    summary_text, level="warn" if failed else "info")
        if history_error:
            QMessageBox.warning(dialog_parent, "撤销记录保存失败", str(history_error))

    def _confirm_preview(self, preview, skipped_count=0, parent=None) -> bool:
        groups = {}
        for category, name in preview:
            groups.setdefault(category, []).append(name)
        order = [cat for cat in (*org.CATEGORY_RULES, org.FOLDER_CATEGORY) if cat in groups]
        summary = "、".join(f"{cat} {len(groups[cat])} 项" for cat in order)
        dialog = QDialog(parent)
        dialog.setObjectName("page")
        dialog.setWindowTitle("整理前预览")
        dialog.resize(560, 460)
        if parent is None:
            dialog.setStyleSheet(PANEL_QSS)
            screen = QApplication.primaryScreen()
            if screen is not None:
                area = screen.availableGeometry()
                dialog.move(area.center() - dialog.rect().center())
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        title = QLabel(f"将移动 {len(preview)} 项到收纳库")
        title.setObjectName("pageTitle")
        layout.addWidget(title)
        destination = QLabel(self.root_edit.text().strip())
        destination.setTextFormat(Qt.PlainText)
        destination.setTextInteractionFlags(Qt.TextSelectableByMouse)
        destination.setWordWrap(True)
        layout.addWidget(destination)
        if skipped_count:
            summary += f"，另有 {skipped_count} 项留在桌面"
        summary_label = QLabel(summary)
        summary_label.setWordWrap(True)
        layout.addWidget(summary_label)

        entries = QListWidget()
        entries.setAccessibleName("待整理项目，按目标分类排列")
        entries.setWordWrap(True)
        entries.addItems([f"{cat}    {name}" for cat in order
                          for name in sorted(groups[cat], key=str.casefold)])
        layout.addWidget(entries, 1)
        if org.FOLDER_CATEGORY in groups:
            warning = QLabel("同名文件夹会合并，经比对的重复文件可能移入回收站。")
            warning.setWordWrap(True)
            layout.addWidget(warning)

        actions = QHBoxLayout()
        actions.addStretch()
        cancel = QPushButton("取消")
        cancel.setDefault(True)
        cancel.clicked.connect(dialog.reject)
        actions.addWidget(cancel)
        confirm = QPushButton("开始整理")
        confirm.setObjectName("primaryBtn")
        confirm.clicked.connect(dialog.accept)
        actions.addWidget(confirm)
        layout.addLayout(actions)
        cancel.setFocus()
        return dialog.exec() == QDialog.Accepted

    def _do_undo(self):
        self._run_file_action(self._restore_history)

    def _do_restore(self):
        self._run_file_action(lambda: self._restore_history(restore_all=True))

    def _restore_history(self, restore_all=False):
        history = cfg.load_history()
        if not history:
            self.ctx.refresh_status("没有可恢复的整理记录")
            return
        records = [org.MoveRecord.from_dict(r) for r in history]
        if restore_all:
            answer = QMessageBox.question(
                self, "恢复全部",
                f"将尝试把 {len(history)} 条记录中的项目移回原位置。"
                "未恢复的记录会保留，可稍后重试。确定继续吗？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
            batch = records
        else:
            latest = records[-1]
            batch = ([record for record in records if record.batch == latest.batch]
                     if latest.batch else [latest])
        restored_paths = []
        restored = org.undo_moves(batch, restored_paths)
        history_error = None
        if restored:
            completed = {id(record) for record in restored}
            try:
                cfg.save_history([raw for record, raw in zip(records, history)
                                  if id(record) not in completed])
            except OSError as exc:
                history_error = exc
        self.ctx.on_undo(len(restored), len(batch) - len(restored), restored_paths)
        if history_error:
            QMessageBox.warning(self, "恢复记录更新失败", str(history_error))

    # ---------- 设置项 ----------

    def _browse_root(self):
        """弹出目录选择对话框设置收纳根目录。"""
        current = self.root_edit.text() or os.path.expanduser("~")
        chosen = QFileDialog.getExistingDirectory(self, "选择收纳目录", current)
        if chosen:
            self.root_edit.setText(chosen)
            self._save_root()

    def _save_root(self):
        """保存收纳根目录并重建格子；值未变化时直接跳过。

        editingFinished 在回车或"失焦"时都会触发，即使文本从未改动；
        不做守卫的话，用户每点一下别的控件都会全量重建一次格子。
        """
        old_root = os.path.normcase(os.path.normpath(
            str(self.ctx.config.get("storageRoot", ""))))
        text = self.root_edit.text().strip()
        if os.path.normcase(os.path.normpath(text)) == old_root:
            return                       # 未修改：不写配置、不重建格子
        self.ctx.config["storageRoot"] = text
        cfg.save_config(self.ctx.config)
        self.ctx.on_widgets_rebuild()

    def _save_categories(self):
        """保存分类开关并重建格子。"""
        selected = [n for n, c in self.category_checks.items() if c.isChecked()]
        self.ctx.config["categories"] = selected
        cfg.save_config(self.ctx.config)
        self.ctx.on_widgets_rebuild()

    def _save_shortcut_option(self):
        """保存"是否收走快捷方式"选项。"""
        self.ctx.config["includeShortcuts"] = self.shortcut_check.isChecked()
        cfg.save_config(self.ctx.config)

    def _save_folder_option(self):
        """保存"是否收走文件夹"选项。"""
        self.ctx.config["includeFolders"] = self.folder_check.isChecked()
        cfg.save_config(self.ctx.config)

    def _save_confirm_option(self):
        """保存"整理前先预览确认"选项。"""
        self.ctx.config["confirmOrganize"] = self.confirm_check.isChecked()
        cfg.save_config(self.ctx.config)

    # ---------- 分类格子管理 ----------

    @staticmethod
    def _count_folder_items(folder: str) -> int:
        """快速统计目录顶层条目数；目录不存在或无权限时返回 0。"""
        if not folder or not os.path.isdir(folder):
            return 0
        try:
            with os.scandir(folder) as scan:
                return sum(1 for _ in scan)
        except OSError:
            return 0

    def _rebuild_category_checks(self):
        """按当前配置重建格子管理列表：同步展示显示名、条目数、映射路径与快捷操作。"""
        while self._cat_list.count():
            item = self._cat_list.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self.category_checks = {}
        self.grid_rows = {}
        categories = self.ctx.config.get("categories", [])
        titles = self.ctx.config.get("gridTitles", {})
        mapped = self.ctx.config.get("gridPaths", {})
        root = self.ctx.config.get("storageRoot", "")
        builtin_set = set(org.CATEGORY_RULES) | {cfg.FOLDER_CATEGORY}

        names = [n for n in org.CATEGORY_RULES if n != "其他"] + [cfg.FOLDER_CATEGORY]
        for name in categories:
            if name not in names and name != "其他":
                names.append(name)          # 自定义 / 映射格子
        names.append("其他")

        for name in names:
            row_frame = QFrame()
            row_frame.setStyleSheet(
                "QFrame{background:rgba(255,255,255,7);"
                "border:1px solid rgba(255,255,255,16);border-radius:10px;}"
                "QFrame QLabel{border:none;background:transparent;}")
            row_layout = QHBoxLayout(row_frame)
            row_layout.setContentsMargins(12, 6, 10, 6)
            row_layout.setSpacing(10)

            display = titles.get(name, name)
            check = GlassCheckBox(display)
            check.setChecked(name in categories)
            check.toggled.connect(self._save_categories)
            self.category_checks[name] = check
            row_layout.addWidget(check)

            folder = mapped.get(name) or (os.path.join(root, name) if root else "")
            meta_parts = []
            if name in mapped:
                meta_parts.append(f"映射：{mapped[name]}")
            elif name not in builtin_set:
                meta_parts.append("自定义")
            elif display != name:
                meta_parts.append(f"内置：{name}")
            count = self._count_folder_items(folder)
            meta_parts.append(f"{count} 项" if count else "空")
            meta_label = QLabel(" · ".join(meta_parts))
            meta_label.setObjectName("sectionHint")
            meta_label.setToolTip(folder)
            row_layout.addWidget(meta_label, 1)

            open_btn = QPushButton("打开")
            open_btn.setObjectName("ghostBtn")
            open_btn.setStyleSheet("padding:4px 10px;")
            open_btn.clicked.connect(
                lambda _c=False, path=folder: open_in_shell(path)
                if path and os.path.isdir(path)
                else self.ctx.refresh_status("目录尚未创建"))
            row_layout.addWidget(open_btn)

            rename_btn = QPushButton("重命名")
            rename_btn.setObjectName("ghostBtn")
            rename_btn.setStyleSheet("padding:4px 10px;")
            rename_btn.clicked.connect(
                lambda _c=False, key=name: self._rename_grid_by_key(key))
            row_layout.addWidget(rename_btn)

            if name not in builtin_set:
                remove_btn = QPushButton("移除")
                remove_btn.setObjectName("ghostBtn")
                remove_btn.setStyleSheet("padding:4px 10px;color:#E4A39B;")
                remove_btn.clicked.connect(
                    lambda _c=False, key=name: self._remove_grid_by_key(key))
                row_layout.addWidget(remove_btn)

            self._cat_list.addWidget(row_frame)
            self.grid_rows[name] = row_frame

    def _rename_grid_by_key(self, key: str):
        fn = getattr(self.ctx, "rename_grid_interactive_by_key", None)
        if callable(fn):
            fn(key)

    def _remove_grid_by_key(self, key: str):
        fn = getattr(self.ctx, "remove_grid_interactive_by_key", None)
        if callable(fn):
            fn(key)

    def refresh_category_checks(self):
        """供 AppContext 在新建/重命名/删除格子后刷新勾选区。"""
        self._rebuild_category_checks()

    def _create_grid(self):
        """新建自定义格子（弹窗与校验逻辑与格子右键菜单共用）。"""
        self.ctx.create_grid_interactive()

    def _toggle_toast(self, checked: bool):
        """开关桌面轻浮层反馈。"""
        self.ctx.config["toastEnabled"] = bool(checked)
        cfg.save_config(self.ctx.config)
        self.ctx.refresh_status(
            "已开启桌面轻浮层反馈" if checked else "已关闭桌面轻浮层反馈")

    def _on_hotkey_edited(self, action_key: str, new_spec: str):
        """用户在设置页修改单个快捷键：先检查重复，再实时重注册。"""
        current = hotkeys.sanitize_hotkeys(self.ctx.config.get("hotkeys", {}))
        updated = dict(current)
        updated[action_key] = new_spec
        dups = hotkeys.find_duplicate_hotkeys(updated)
        if dups:
            spec = next(iter(dups))
            QMessageBox.warning(
                self, "快捷键冲突",
                f"快捷键 {spec} 已被其它功能占用，请换一个组合键。")
            self.hotkey_edits[action_key].set_hotkey(current.get(action_key, ""))
            return
        self._apply_hotkey_mapping(updated)

    def _clear_hotkey(self, action_key: str):
        self.hotkey_edits[action_key].set_hotkey("")
        self._on_hotkey_edited(action_key, "")

    def _reset_hotkeys(self):
        self._apply_hotkey_mapping(dict(hotkeys.DEFAULT_HOTKEYS))

    def _apply_hotkey_mapping(self, mapping: dict):
        setter = getattr(self.ctx, "set_hotkeys", None)
        if callable(setter):
            failed = setter(mapping) or []
            if failed:
                QMessageBox.warning(
                    self, "部分快捷键注册失败",
                    "以下快捷键可能被其它程序占用，建议换一组按键：\n"
                    + "、".join(failed))
        else:
            self.ctx.config["hotkeys"] = hotkeys.sanitize_hotkeys(mapping)
            cfg.save_config(self.ctx.config)
            self.update_hotkey_hints(self.ctx.config["hotkeys"])

    def _toggle_autostart(self, checked: bool):
        """开关开机自启；注册表操作失败时回滚勾选并提示。"""
        try:
            self.ctx.set_autostart(checked)
        except OSError as exc:
            self.autostart_check.blockSignals(True)
            self.autostart_check.setChecked(not checked)
            self.autostart_check.blockSignals(False)
            QMessageBox.warning(self, "开机自启设置失败", str(exc))

    def _toggle_shell_menu(self, checked: bool):
        """开关桌面右键菜单项；注册表操作失败时回滚勾选并提示。"""
        try:
            self.ctx.set_shell_menu(checked)
        except OSError as exc:
            self.shell_menu_check.blockSignals(True)
            self.shell_menu_check.setChecked(not checked)
            self.shell_menu_check.blockSignals(False)
            QMessageBox.warning(self, "桌面右键菜单设置失败", str(exc))

    def _show_about(self):
        """打开「关于」对话框（详情介绍 / 更新日志 / 免责声明）。"""
        AboutDialog(self, self.ctx.config.get("storageRoot", "")).exec()

    def _open_storage(self):
        """打开收纳库目录（不存在时只提示，不弹系统错误框）。"""
        root = self.ctx.config.get("storageRoot", "")
        if root and os.path.isdir(root):
            open_in_shell(root)
        else:
            self.ctx.refresh_status("收纳目录不存在，请检查上方「收纳目录」设置")

    def _open_logs(self):
        """打开日志目录（不存在则创建），方便用户反馈崩溃现场。"""
        try:
            path = os.path.join(cfg.CONFIG_DIR, "logs")
            os.makedirs(path, exist_ok=True)
            open_in_shell(path)
        except OSError as exc:
            QMessageBox.warning(self, "无法打开日志目录", str(exc))

    def _request_quit(self):
        """面板「退出助手」：确认后退出程序（AppContext 统一收尾并保存状态）。"""
        answer = QMessageBox.question(
            self, "退出桌面分类助手",
            "确定要退出吗？\n\n"
            "· 退出后桌面格子与文件监听都会停止；\n"
            "· 收纳库文件、整理记录与设置都会保留，下次启动自动恢复；\n\n"
            "（只想收起窗口的话：直接关掉本窗口即可，程序会继续在托盘运行；"
            "想开机自动运行可在中栏勾选「开机自启」。）",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        self.save_geometry()
        quit_fn = getattr(self.ctx, "request_quit", None)
        if callable(quit_fn):
            quit_fn()
        else:
            QApplication.instance().quit()

    # ---------- 版本更新 ----------

    def _save_update_url(self):
        """保存更新源地址（值未变化时不写配置）。"""
        text = self.update_url_edit.text().strip()
        if text == str(self.ctx.config.get("updateUrl", "")):
            return
        self.ctx.config["updateUrl"] = text
        cfg.save_config(self.ctx.config)
        self.ctx.refresh_status("更新源已保存" if text else "已清空更新源")

    def _check_update(self):
        """点击「检查更新」：后台拉取新版本清单（唯一的主动联网入口）。"""
        url = self.update_url_edit.text().strip()
        if not url:
            QMessageBox.information(
                self, "检查更新",
                "请先在下方填写更新源地址（新版本清单 JSON 的地址）。")
            return
        self.update_btn.setEnabled(False)
        self.ctx.refresh_status("正在检查更新…")
        self.update_service.check(url)

    def _on_update_checked(self, ok: bool, payload):
        """清单返回：无新版本提示最新；有新版本弹确认（源码模式打开下载页）。"""
        self.update_btn.setEnabled(True)
        if not ok:
            self.ctx.refresh_status("检查更新失败（网络或地址问题）")
            QMessageBox.warning(self, "检查更新失败", str(payload))
            return
        manifest = payload
        if not updater.is_newer(manifest["version"], cfg.APP_VERSION):
            self.ctx.refresh_status(f"已是最新版本 v{cfg.APP_VERSION}")
            QMessageBox.information(
                self, "检查更新", f"已是最新版本（v{cfg.APP_VERSION}）。")
            return
        notes = manifest["notes"] or "（作者未填写更新说明）"
        answer = QMessageBox.question(
            self, "发现新版本",
            f"发现新版本 v{manifest['version']}（当前 v{cfg.APP_VERSION}）。"
            f"\n\n更新说明：\n{notes}\n\n现在更新吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if answer != QMessageBox.Yes:
            return
        if not getattr(sys, "frozen", False):
            # 源码模式：打开下载页，由用户手动更新（不覆盖正在使用的源码）
            webbrowser.open(manifest["page"])
            self.ctx.refresh_status("已打开下载页（源码模式请手动更新）")
            return
        self._pending_manifest = manifest
        self.update_btn.setEnabled(False)
        self.ctx.refresh_status(f"正在下载 v{manifest['version']}… 0%")
        dest = os.path.join(
            tempfile.gettempdir(),
            f"桌面分类助手_v{manifest['version']}.exe")
        self.update_service.download(
            manifest["url"], dest, manifest["sha256"])

    def _on_update_progress(self, percent: int):
        """下载进度回填状态栏。"""
        self.ctx.refresh_status(f"正在下载新版本… {percent}%")

    def _on_update_downloaded(self, ok: bool, payload: str):
        """下载完成：替换程序文件并重启到新版本（失败时保持原样并提示）。"""
        if not ok:
            self.update_btn.setEnabled(True)
            self.ctx.refresh_status("更新下载失败")
            QMessageBox.warning(self, "更新失败", payload)
            return
        try:
            exe = updater.apply_update(sys.executable, payload)
        except OSError as exc:
            self.update_btn.setEnabled(True)
            self.ctx.refresh_status("更新失败（程序文件被占用？）")
            QMessageBox.critical(
                self, "更新失败",
                f"替换程序文件失败：{exc}\n可稍后重试或手动更新。")
            return
        version = (self._pending_manifest or {}).get("version", "")
        self.ctx.refresh_status(f"更新完成，正在重启到 v{version}…")
        # 启动新版本并退出当前进程；新实例会先等旧进程退出（--updated-from）
        subprocess.Popen([exe, "--updated-from", str(os.getpid())])
        QApplication.instance().quit()

    def _create_shortcuts(self):
        """生成桌面与开始菜单快捷方式并汇报结果（含组合键提示）。"""
        try:
            created = self.ctx.create_shortcuts()
        except (RuntimeError, OSError) as exc:
            QMessageBox.warning(self, "创建快捷方式失败", str(exc))
            return
        self.ctx.refresh_status(
            f"已创建 {len(created)} 个快捷方式（可直接双击启动）")
        QMessageBox.information(
            self, "创建完成",
            "已创建以下快捷方式：\n" + "\n".join(created) +
            "\n\n提示：双击即可启动；若已常驻托盘，"
            "按 Ctrl+Alt+D 可随时唤起控制面板。")

    def _change_preview(self, index: int):
        """批量切换全部格子的预览方式（单个格子用右键菜单切换）。"""
        self.ctx.set_preview_all(index == 0)

    def set_game_mode_checked(self, checked: bool):
        """由外部（托盘菜单/F7）同步游戏模式勾选状态，不触发回调。"""
        self.game_check.blockSignals(True)
        self.game_check.setChecked(checked)
        self.game_check.blockSignals(False)

    def set_layout_locked(self, locked: bool):
        self.layout_lock_check.blockSignals(True)
        self.layout_lock_check.setChecked(locked)
        self.layout_lock_check.blockSignals(False)
        self.tidy_btn.setEnabled(not locked)

    def set_search_grid_checked(self, checked: bool):
        """由外部（格子右键删除等）同步搜索格子开关，不触发回调。"""
        self.search_grid_check.blockSignals(True)
        self.search_grid_check.setChecked(checked)
        self.search_grid_check.blockSignals(False)

    def set_auto_organize_checked(self, checked: bool):
        """由外部（托盘菜单）同步自动整理勾选状态，不触发回调。"""
        self.auto_check.blockSignals(True)
        self.auto_check.setChecked(checked)
        self.auto_check.blockSignals(False)

    # ---------- 收纳库搜索 ----------

    def _run_search(self):
        """提交收纳库搜索请求（后台线程执行，UI 线程不再全库遍历）。"""
        keyword = self.search_edit.text()
        self.search_list.clear()
        self._search_pending = False
        if not keyword.strip():
            self.ctx.refresh_status("输入关键词搜索收纳库")
            return
        service = self.ctx.search_service
        if service is not None:
            self._search_pending = True
            self._search_seq = service.start(keyword, SEARCH_RESULT_LIMIT)
            self.ctx.refresh_status("搜索中…")
        else:
            self._apply_search_results(keyword,
                                       self._search_now(keyword, SEARCH_RESULT_LIMIT))

    def _search_now(self, keyword: str, limit: int) -> list:
        """同步搜索（service 未配置时的降级路径，与后台逻辑一致）。"""
        root = self.ctx.config.get("storageRoot", "")
        mapped = [(name, path)
                  for name, path in self.ctx.config.get("gridPaths", {}).items()
                  if os.path.isdir(path)]
        return org.search_storage(root, keyword, limit=limit, extra_dirs=mapped)

    def _apply_search_results(self, keyword: str, results: list):
        """把搜索结果填充到面板列表并更新状态栏。"""
        if self._search_pending:
            self._search_pending = False
        for cat, path in results:
            name = os.path.basename(path)
            label = f"{name} [文件夹]（{cat}）" if os.path.isdir(path) else f"{name}（{cat}）"
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, path)
            item.setToolTip(path)
            self.search_list.addItem(item)
        note = "（已达上限，可细化关键词）" if len(results) >= SEARCH_RESULT_LIMIT else ""
        self.ctx.refresh_status(f"搜索到 {len(results)} 个结果{note}")

    def _on_search_results(self, seq: int, keyword: str, results: list):
        """后台搜索回填结果；序号不匹配或关键词已变（过期结果）则丢弃。"""
        if seq != self._search_seq or not self._search_pending:
            return
        if keyword != self.search_edit.text():
            return
        self._apply_search_results(keyword, results or [])

    def _open_search_item(self, item):
        """双击搜索结果：用系统默认程序打开。"""
        path = item.data(Qt.UserRole)
        if path:
            open_in_shell(path)

    def _locate_search_item(self):
        """在资源管理器中打开并精准高亮选中当前搜索结果。"""
        item = self.search_list.currentItem()
        if item is None:
            self.ctx.refresh_status("请先在搜索结果中选中一项")
            return
        path = item.data(Qt.UserRole)
        if path:
            reveal_in_shell(path)

    # ---------- 窗口几何记忆 ----------

    def _restore_geometry(self):
        """恢复上次关闭时的面板位置与大小；旧版竖版尺寸或越界时用横向默认布局。

        横向改版后旧几何（宽 480）不再适配：宽度 < 800 的历史记忆直接忽略、
        居中显示新默认尺寸；恢复的尺寸同样按屏幕钳制（换到小屏显示器不会超界）。
        """
        screen = QApplication.primaryScreen()
        available = screen.availableGeometry() if screen is not None else QRect(0, 0, 1280, 800)
        saved = cfg.parse_geometry(self.ctx.config.get("panelGeometry", ""))
        if saved and saved[2] >= 800 and self.ctx._position_visible(*saved):
            width = max(600, min(int(saved[2]), available.width() - 40))
            height = max(420, min(int(saved[3]), available.height() - 80))
            # 高 DPI / 换屏后旧的左上角坐标可能让右/下缘越界：整体收进屏幕内
            x = min(max(int(saved[0]), available.x()),
                    available.x() + available.width() - width)
            y = min(max(int(saved[1]), available.y()),
                    available.y() + available.height() - height)
            self.resize(width, height)
            self.move(x, y)
            return
        self.move(available.center() - self.rect().center())

    def save_geometry(self):
        """把面板当前位置与大小写入配置（关闭/退出时调用）。"""
        self.ctx.config["panelGeometry"] = cfg.format_geometry(
            self.x(), self.y(), self.width(), self.height())
        cfg.save_config(self.ctx.config)

    def closeEvent(self, event):
        """关闭面板（隐藏）前保存几何，下次打开保持原位。"""
        self.save_geometry()
        super().closeEvent(event)
