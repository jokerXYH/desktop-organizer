# -*- coding: utf-8 -*-
"""桌面格子窗口：无边框、半透明、置底，支持文件/文件夹拖入与窗口拖动。

每个格子对应收纳目录下的一个分类文件夹：
- 双击条目用系统默认程序打开；拖入外部文件自动移入本格子的文件夹
- 格子里选中的文件/文件夹（可多选）可拖出到资源管理器、桌面或其它格子
- 预览方式可在"图标视图 / 紧凑列表"间切换（右键菜单），图标模式显示
  Windows 真实文件图标（QFileIconProvider，系统级缓存，开销极低）
- 图片类文件（jpg/png/gif 等栅格图）显示内容缩略图：解码在后台线程执行，
  缩放后的 QImage 先缓存再由 GUI 线程转成图标，避免大图/多图卡住界面
- 窗口拖动结束后通过防抖回调上报位置，实现"格子位置记忆"
"""
import atexit
import os
import stat
import struct
import subprocess
import threading
import weakref
from datetime import datetime

from PySide6.QtCore import (QEvent, QFileInfo, QMimeData, QObject, QPoint, QRect, QRectF,
                            QRunnable, QSize, QThreadPool, Qt, QTimer, QUrl,
                            Signal)
from PySide6.QtGui import (QAction, QActionGroup, QBrush, QColor, QFont,
                           QFontMetrics, QIcon, QImage, QImageReader,
                           QLinearGradient, QPainter, QPainterPath, QPen,
                           QPixmap)
from PySide6.QtWidgets import (QAbstractItemView, QApplication,
                               QFileIconProvider, QHBoxLayout, QInputDialog,
                               QLabel, QLayout, QLineEdit, QListWidget, QListWidgetItem,
                               QListView, QMenu, QMessageBox, QPushButton, QStyle,
                               QStyledItemDelegate, QToolButton, QVBoxLayout, QWidget)

from organizer import (CATEGORY_RULES, FOLDER_CATEGORY, move_to_recycle_bin,
                       rename_entry)
import config as cfg
import theme

# 格子外观常量
WIDGET_WIDTH = 270        # 格子宽度（像素）
WIDGET_HEIGHT = 360       # 格子高度（像素）
ICON_SIZE = 38            # 图标模式下文件图标的边长（像素）
GRID_CELL_W = 76          # 图标模式网格单元宽（保证每行 3 列排满）
GRID_TEXT_LINES = 3       # 图标模式下文件名最多显示几行（超出才用省略号）
COMPACT_ICON_PX = 24      # 紧凑列表左侧图标/缩略图的边长（比原 16px 更能看出图片内容）

# 桌面搜索格子：扁平搜索条——平时只有"搜索框高度"，有结果时才向下展开显示结果
SEARCH_BAR_WIDTH = 300    # 搜索条宽度（仍是"一个搜索框"的尺度）
SEARCH_BAR_HEIGHT = 46    # 搜索条高度（仅容纳输入框，不再占满 270×360）
SEARCH_RESULT_ROW_H = 28  # 结果行高（用于估算展开高度）
SEARCH_RESULT_MAX_ROWS = 9  # 展开时最多显示的结果行数（再多就滚动）

# 内置分类（由扩展名/文件夹规则决定，参与自动整理）：
# 可以改"显示名"，但分类键（文件夹名与 classify() 的返回值）必须保持稳定
BUILTIN_GRID_NAMES = set(CATEGORY_RULES) | {FOLDER_CATEGORY}

# 桌面搜索格子的保留名称（独立于分类，位置/尺寸记忆也用它作键）
SEARCH_GRID_TITLE = "搜索"

# 性能与行为常量
MAX_LIST_ITEMS = 200            # 列表最多渲染的条目数，防止大目录拖慢游戏
SNAP_DISTANCE = 10              # 拖动窗口时与其它格子边缘对齐的吸附距离（像素）

# 格子条目的拖出效果：只声明"移动"，避免跨盘（D: 收纳库 -> C: 桌面）被系统
# 按"复制"处理而把源文件留在收纳库里（详见 FileListWidget.startDrag 的说明）
DRAG_ACTION = Qt.MoveAction

# 自由调整窗口尺寸（拖拽右/下边缘或右下角，内容自动重排）
RESIZE_EDGE = 8                 # 边缘/角落拖拽热区宽度（像素；6px 在小格子上难点中）
MIN_WIDGET_W, MIN_WIDGET_H = 170, 150      # 窗口最小宽高
MAX_WIDGET_W, MAX_WIDGET_H = 1200, 1200    # 窗口最大宽高

# 图标/列宽缩放（Ctrl+滚轮）：按档位缩放单元格，窗口尺寸不变
SCALE_LEVELS = (0.75, 0.85, 1.0, 1.15, 1.3, 1.5)
SCALE_MIN, SCALE_MAX = SCALE_LEVELS[0], SCALE_LEVELS[-1]

# 统一间距系统：格子的间距与贴边外边距一律同一数值，外观才"对得齐"。
# 一键「整齐排列」（plan_tidy_layout）与默认落位（plan_default_placement）共用。
WIDGET_GAP = 16        # 格子之间的统一间距（水平与垂直一致）
SCREEN_MARGIN = 16     # 贴屏幕边缘的统一外边距
WIDTH_GROW_CAP = 32    # 排列时单列宽度统一的最大生长量（差异更大则不强行对齐）
HEIGHT_GROW_CAP = 48   # 排列时同行高度统一的最大生长量（同上）

# 图片缩略图：可直接像素解码的栅格图（svg/psd/ai/ico 交给系统图标，不做解码）
THUMB_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".gif", ".webp", ".tif", ".tiff"}
THUMB_MAX_SRC_BYTES = 40 * 1024 * 1024   # 超大图不缩略（PNG 需全量解码，避免卡顿）
THUMB_CACHE_MAX = 500                    # 缩略图缓存上限，超出后淘汰最早的一半

# 瓷白纸感主题：颜色与控件样式集中在 theme.py，格子/面板/对话框共用。
COLOR_SEPARATOR = theme.GRID_SEPARATOR
COLOR_TEXT = theme.COLOR_TEXT
COLOR_TEXT_DIM = theme.COLOR_TEXT_DIM
COLOR_TEXT_FAINT = theme.COLOR_TEXT_FAINT
COLOR_ACCENT = theme.COLOR_ACCENT

# 图标视图委托的选中/悬停绘制色：从 theme 强调色派生的模块常量。
# 逐条目 paint 不再重复构造 QColor（微开销），且颜色统一由 theme.py 供给。
DELEGATE_SELECT_BG = QColor(theme.GRID_ACCENT)
DELEGATE_SELECT_BG.setAlpha(38)
DELEGATE_SELECT_PEN = QColor(theme.GRID_ACCENT)
DELEGATE_SELECT_PEN.setAlpha(96)
DELEGATE_HOVER_BG = QColor(255, 255, 255, 14)
DELEGATE_TEXT_SELECTED = QColor("#F2F8F5")
DELEGATE_TEXT = QColor(theme.COLOR_TEXT)

LIST_QSS = theme.GRID_QSS
COMPACT_LIST_QSS = theme.COMPACT_LIST_QSS
SEARCH_EDIT_QSS = theme.SEARCH_EDIT_QSS

# 共享图标提供器：全局仅创建一次，Windows 资源管理器图标缓存复用
_ICON_PROVIDER = None

# 文件图标缓存：{(路径, mtime): QIcon}，避免每次刷新重复做白页检测与 Shell 兜底
_FILE_ICON_CACHE = {}


def entry_recency_ns(info) -> int:
    """返回条目的"新近程度"时间戳（纳秒），用于格子内排序。

    取 mtime 与 ctime 的较大值：
    - Windows 上 st_ctime 是创建时间；文件从桌面（C:）移入收纳库（D:）属于
      跨盘复制，创建时间就是"放进格子的时间"，因此新放入的文件一定排在最前。
    - 同盘移动会保留旧创建时间，此时用 mtime 兜底；刚改过的文件也会排前。
    两个时间都取不到（stat 失败）时返回 0，让它排到最后。
    """
    try:
        return max(int(info.st_mtime_ns), int(info.st_ctime_ns))
    except (AttributeError, OSError, ValueError):
        return 0


def get_icon_provider() -> QFileIconProvider:
    """返回全局共享的 QFileIconProvider（懒加载单例）。"""
    global _ICON_PROVIDER
    if _ICON_PROVIDER is None:
        _ICON_PROVIDER = QFileIconProvider()
    return _ICON_PROVIDER


def shell_fallback_icon(path: str):
    """Shell API 图标兜底：个别 .lnk/.exe 的 QFileIconProvider 图标为空时改用它。

    通过 SHGetFileInfoW 取 HICON，再经 GDI 拷成 QImage（32bpp）。失败返回 None。
    """
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class SHFILEINFOW(ctypes.Structure):
        _fields_ = [("hIcon", wintypes.HANDLE), ("iIcon", ctypes.c_int),
                    ("dwAttributes", wintypes.DWORD),
                    ("szDisplayName", ctypes.c_wchar * 260),
                    ("szTypeName", ctypes.c_wchar * 80)]

    class ICONINFO(ctypes.Structure):
        _fields_ = [("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD),
                    ("yHotspot", wintypes.DWORD),
                    ("hbmMask", wintypes.HBITMAP),
                    ("hbmColor", wintypes.HBITMAP)]

    class BITMAP(ctypes.Structure):
        _fields_ = [("bmType", wintypes.LONG), ("bmWidth", wintypes.LONG),
                    ("bmHeight", wintypes.LONG), ("bmWidthBytes", wintypes.LONG),
                    ("bmPlanes", wintypes.WORD), ("bmBitsPixel", wintypes.WORD),
                    ("bmBits", ctypes.c_void_p)]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                    ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                    ("biBitCount", wintypes.WORD),
                    ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD),
                    ("biXPelsPerMeter", wintypes.LONG),
                    ("biYPelsPerMeter", wintypes.LONG),
                    ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD)]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER),
                    ("bmiColors", wintypes.DWORD * 3)]

    shell32 = ctypes.windll.shell32
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    shell32.SHGetFileInfoW.restype = ctypes.c_size_t
    user32.GetIconInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(ICONINFO)]
    user32.GetIconInfo.restype = wintypes.BOOL
    user32.DestroyIcon.argtypes = [wintypes.HANDLE]
    user32.GetDC.restype = wintypes.HDC
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    gdi32.GetObjectW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
    gdi32.SelectObject.restype = wintypes.HANDLE
    gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HANDLE, wintypes.UINT,
                                wintypes.UINT, ctypes.c_void_p,
                                ctypes.POINTER(BITMAPINFO), wintypes.UINT]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
    gdi32.DeleteDC.argtypes = [wintypes.HDC]

    info = SHFILEINFOW()
    res = shell32.SHGetFileInfoW(path, 0, ctypes.byref(info),
                                 ctypes.sizeof(info), 0x100)   # SHGFI_ICON
    if not res or not info.hIcon:
        return None
    hicon = info.hIcon
    icon_info = ICONINFO()
    if not user32.GetIconInfo(hicon, ctypes.byref(icon_info)):
        user32.DestroyIcon(hicon)
        return None
    try:
        bmp = BITMAP()
        gdi32.GetObjectW(icon_info.hbmColor, ctypes.sizeof(BITMAP),
                         ctypes.byref(bmp))
        width, height = bmp.bmWidth, bmp.bmHeight
        if width <= 0 or height <= 0:
            return None
        hdc = user32.GetDC(None)
        memdc = gdi32.CreateCompatibleDC(hdc)
        try:
            bitmap_info = BITMAPINFO()
            bitmap_info.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bitmap_info.bmiHeader.biWidth = width
            bitmap_info.bmiHeader.biHeight = -height   # 自顶向下
            bitmap_info.bmiHeader.biPlanes = 1
            bitmap_info.bmiHeader.biBitCount = 32
            buffer = ctypes.create_string_buffer(width * height * 4)
            gdi32.SelectObject(memdc, icon_info.hbmColor)
            gdi32.GetDIBits(memdc, icon_info.hbmColor, 0, height, buffer,
                            ctypes.byref(bitmap_info), 0)
            image = QImage(bytes(buffer), width, height,
                           QImage.Format_ARGB32).copy()
            alpha = bytes(image.constBits())[3::4]
            if alpha and max(alpha) == 0:      # 老式无透明通道图标：按不透明处理
                image = image.convertToFormat(QImage.Format_RGB32)
            return QIcon(QPixmap.fromImage(image))
        finally:
            gdi32.DeleteDC(memdc)
            user32.ReleaseDC(None, hdc)
    except Exception:
        return None
    finally:
        if icon_info.hbmColor:
            gdi32.DeleteObject(icon_info.hbmColor)
        if icon_info.hbmMask:
            gdi32.DeleteObject(icon_info.hbmMask)
        user32.DestroyIcon(hicon)


def _startfile_via_thread(path: str) -> bool:
    """在独立短命线程中执行 os.startfile，成功返回 True。

    实机日志取证（%APPDATA%\\MyDeskOrganizer\\logs\\app.log，2026-11 多次）：
    在 Qt 事件回调（双击条目、右键/面板的"打开"动作）里直接调用 os.startfile
    偶发 Windows 致命异常 0x8001010D（RPC_E_CANTCALLOUT_INSYNCCALLLEVEL）——
    主线程正处于输入同步调用的派发中，ShellExecute 发起的 COM 外呼被拒，
    并以 SEH 异常直接击穿进程（faulthandler 只能留栈，无法恢复）。
    专用线程拥有干净的 COM 上下文、不在任何输入同步派发层级里，从根上
    避开该状态；startfile 本身毫秒级返回，短暂 join 不影响界面响应。
    """
    outcome = {}

    def _open():
        try:
            os.startfile(path)
            outcome["ok"] = True
        except OSError:
            outcome["ok"] = False

    worker = threading.Thread(target=_open, daemon=True)
    worker.start()
    worker.join(timeout=2.0)
    return bool(outcome.get("ok"))


def open_in_shell(path: str) -> bool:
    """用系统默认方式打开文件或文件夹；失败返回 False（不向上抛异常）。

    路径可能刚被外部程序删除、U 盘被拔出、或没有关联程序；这些都属于
    "用户操作落空"，不应该变成未捕获异常把托盘程序带崩。
    Windows 上经 _startfile_via_thread 分发（防输入同步派发态下的
    COM 原生崩溃，机制见其注释）。
    """
    try:
        if os.name == "nt":
            return _startfile_via_thread(path)
        elif sys_darwin():
            subprocess.call(["open", path])
        else:
            subprocess.call(["xdg-open", path])
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def reveal_in_shell(path: str) -> bool:
    """在系统文件管理器中打开所在位置并精准高亮选中目标文件/文件夹。

    目标不存在时退回打开其父目录；失败返回 False（绝不抛异常）。
    """
    if not path:
        return False
    abs_path = os.path.normpath(os.path.abspath(path))
    if not os.path.exists(abs_path):
        parent = os.path.dirname(abs_path)
        return open_in_shell(parent) if parent and os.path.isdir(parent) else False
    try:
        if os.name == "nt":
            # Windows explorer /select,"<path>" 需要保留引号拼接，避免含空格路径被拆断
            subprocess.Popen(f'explorer.exe /select,"{abs_path}"')
            return True
        if sys_darwin():
            subprocess.Popen(["open", "-R", abs_path])
            return True
        return open_in_shell(os.path.dirname(abs_path))
    except (OSError, subprocess.SubprocessError):
        parent = os.path.dirname(abs_path)
        return open_in_shell(parent) if parent else False


def format_file_size(num_bytes: int) -> str:
    """把字节数格式化为易读的文件大小文本（B / KB / MB / GB）。"""
    try:
        size = max(0, int(num_bytes))
    except (TypeError, ValueError):
        return "0 B"
    if size < 1024:
        return f"{size} B"
    value = float(size)
    for unit in ("KB", "MB", "GB", "TB"):
        value /= 1024.0
        if value < 1024.0 or unit == "TB":
            return f"{value:.1f} {unit}" if value < 100 else f"{value:.0f} {unit}"
    return f"{size} B"


def format_entry_tooltip(name: str, full_path: str, info=None,
                         is_dir: bool = False) -> str:
    """构造条目的悬停详情卡片文本（完整名、类型/大小、修改时间、所在目录）。"""
    lines = [str(name or os.path.basename(full_path))]
    if is_dir:
        lines.append("类型：文件夹")
    else:
        ext = os.path.splitext(lines[0])[1].lstrip(".").upper()
        type_label = f"{ext} 文件" if ext else "文件"
        size = getattr(info, "st_size", None)
        if size is not None:
            lines.append(f"类型：{type_label}  ·  大小：{format_file_size(size)}")
        else:
            lines.append(f"类型：{type_label}")
    mtime = getattr(info, "st_mtime", None)
    if mtime is not None:
        try:
            stamp = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")
            lines.append(f"修改时间：{stamp}")
        except (OSError, OverflowError, ValueError):
            pass
    parent = os.path.dirname(full_path)
    if parent:
        lines.append(f"位置：{parent}")
    return "\n".join(lines)


# Windows 资源管理器识别剪切/复制语义的标准 MIME 键（Preferred DropEffect）
WINDOWS_DROP_EFFECT_MIME = 'application/x-qt-windows-mime;value="Preferred DropEffect"'
_DROPEFFECT_COPY = 5   # DROPEFFECT_COPY(1) | DROPEFFECT_LINK(4)
_DROPEFFECT_MOVE = 2   # DROPEFFECT_MOVE(2)


_CLIPBOARD_HOOK_INSTALLED = False
_OWNED_CLIPBOARD_MIME = None


def _cleanup_owned_clipboard():
    """退出前释放由本进程持有的 QMimeData，规避 PySide6 退出阶段剪贴板访问违例。"""
    try:
        app = QApplication.instance()
        if app is None:
            return
        clipboard = app.clipboard()
        if clipboard is None:
            return
        owned = _OWNED_CLIPBOARD_MIME() if _OWNED_CLIPBOARD_MIME is not None else None
        if clipboard.ownsClipboard() or (owned is not None and clipboard.mimeData() is owned):
            clipboard.clear()
    except RuntimeError:
        pass


def set_system_file_clipboard(paths: list, cut: bool = False) -> bool:
    """把本地文件路径写入系统剪贴板（支持与 Windows 资源管理器 Ctrl+C/X/V 互通）。"""
    global _CLIPBOARD_HOOK_INSTALLED, _OWNED_CLIPBOARD_MIME
    valid = [os.path.abspath(p) for p in (paths or []) if p and os.path.exists(p)]
    if not valid:
        return False
    clipboard = QApplication.clipboard()
    if clipboard is None:
        return False
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(p) for p in valid])
    effect = _DROPEFFECT_MOVE if cut else _DROPEFFECT_COPY
    mime.setData(WINDOWS_DROP_EFFECT_MIME, struct.pack("<I", effect))
    clipboard.setMimeData(mime)
    _OWNED_CLIPBOARD_MIME = weakref.ref(mime)
    if not _CLIPBOARD_HOOK_INSTALLED:
        _CLIPBOARD_HOOK_INSTALLED = True
        atexit.register(_cleanup_owned_clipboard)
    return True


def read_system_file_clipboard() -> tuple:
    """从系统剪贴板读取本地文件路径，返回 (paths: list[str], is_cut: bool)。"""
    clipboard = QApplication.clipboard()
    if clipboard is None:
        return [], False
    mime = clipboard.mimeData()
    if mime is None or not mime.hasUrls():
        return [], False
    paths = []
    for url in mime.urls():
        if url.isLocalFile():
            local = url.toLocalFile()
            if local and os.path.exists(local):
                paths.append(local)
    is_cut = False
    if mime.hasFormat(WINDOWS_DROP_EFFECT_MIME):
        raw = bytes(mime.data(WINDOWS_DROP_EFFECT_MIME))
        if len(raw) >= 4:
            effect = struct.unpack("<I", raw[:4])[0]
            is_cut = bool(effect & _DROPEFFECT_MOVE) and not (effect & 1)
    return paths, is_cut


def _icon_stats(icon, size: int = 38):
    """采样统计图标：返回 (白色占比, 彩色占比)，用于识别"白页"坏图标。

    采样改为字节级读取：pixelColor 每次调用都要构造 QColor 并做格式换算，
    冷启动时成百上千个图标的逐像素采样是 GUI 线程上可感知的开销；转成
    RGBA8888（字节序固定为 R,G,B,A，且为非预乘格式，分量与 pixelColor
    一致）后按同一 8×8 网格取字节，判定阈值完全不变。
    """
    pixmap = icon.pixmap(size, size)
    if pixmap.isNull():
        return 1.0, 0.0
    image = pixmap.toImage()
    width, height = image.width(), image.height()
    if width <= 0 or height <= 0:
        return 1.0, 0.0
    image = image.convertToFormat(QImage.Format_RGBA8888)
    data = bytes(image.constBits())
    stride = image.bytesPerLine()
    whites = colors = samples = 0
    for y in range(0, height, max(1, height // 8)):
        row = y * stride
        for x in range(0, width, max(1, width // 8)):
            base = row + x * 4
            alpha, r, g, b = data[base + 3], data[base], data[base + 1], data[base + 2]
            samples += 1
            if alpha <= 40:
                continue
            if r > 225 and g > 225 and b > 225:
                whites += 1
            if max(r, g, b) - min(r, g, b) > 40:
                colors += 1
    return whites / samples, colors / samples


def _url_icon_file(path: str):
    """解析 .url 快捷方式里的 IconFile= 图标路径；不存在时返回 None。"""
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as handle:
            for line in handle:
                if line.lower().startswith("iconfile="):
                    icon_path = line.split("=", 1)[1].strip()
                    if not os.path.isabs(icon_path):
                        icon_path = os.path.join(os.path.dirname(path), icon_path)
                    return icon_path if os.path.exists(icon_path) else None
    except OSError:
        pass
    return None


def get_file_icon(path: str, mtime: float = None):
    """获取文件图标（带缓存）。

    修复个别环境下 QFileIconProvider 对 .lnk/.url 返回"白页"坏图标的问题：
    采样检测到坏图标时——.url 优先直读 IconFile（Steam 游戏图标），
    否则改走 Shell 兜底（SHGetFileInfoW），取到更"彩色"的图标才替换。
    :param mtime: 已知的文件修改时间（缓存键的一部分）；None 时现取。
    """
    if mtime is None:
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = 0
    key = (path, mtime)
    cached = _FILE_ICON_CACHE.get(key)
    if cached is not None:
        return cached

    icon = get_icon_provider().icon(QFileInfo(path))
    if icon.isNull() or not icon.availableSizes():
        white, colors = 1.0, 0.0
    else:
        white, colors = _icon_stats(icon)

    fixed = None
    if path.lower().endswith(".url"):
        # .url（Steam 游戏快捷方式等）：IconFile= 里记录的就是权威图标，优先直读
        icon_file = _url_icon_file(path)
        if icon_file:
            candidate = QIcon(icon_file)
            if not candidate.pixmap(32, 32).isNull():   # 立即渲染验证，避免懒加载假成功
                fixed = candidate
    elif colors < 0.12 and white > 0.30:                # 疑似"白页"坏图标
        fallback = shell_fallback_icon(path)
        if fallback is not None:
            _fb_white, fb_colors = _icon_stats(fallback)
            if fb_colors > colors:
                fixed = fallback                        # Shell 兜底更彩色才采用
    if fixed is not None:
        icon = fixed

    if len(_FILE_ICON_CACHE) > 2000:                # 防呆：超限时批量淘汰最早的一半
        for key in list(_FILE_ICON_CACHE)[:1000]:   # （原为整体清空：下一轮刷新
            _FILE_ICON_CACHE.pop(key, None)         #   会出现全量重算的卡顿尖峰）
    _FILE_ICON_CACHE[key] = icon
    return icon


def sys_darwin() -> bool:
    """判断是否 macOS（拆出来便于测试桩替换）。"""
    import platform
    return platform.system() == "Darwin"


# ---------- 图片缩略图（后台解码 + 全局缓存） ----------

def is_thumbnailable(path: str, size: int = None) -> bool:
    """是否值得生成缩略图：扩展名支持像素解码，且源文件体积在阈值内。

    :param size: 已知的文件体积（字节）；None 时现取。FileWidget.refresh 的
        scandir 已经 stat 过每个条目，把结果传进来可省一次磁盘访问。
    """
    if os.path.splitext(path)[1].lower() not in THUMB_EXTS:
        return False
    if size is None:
        try:
            size = os.path.getsize(path)
        except OSError:
            return False
    return size <= THUMB_MAX_SRC_BYTES


def decode_thumbnail(path: str, size: int) -> QImage:
    """解码出边长不超过 size 的缩略图；失败返回空 QImage。

    刻意只返回 QImage 而不返回 QIcon/QPixmap：QPixmap 只能在 GUI 线程创建，
    本函数运行在后台线程（见 ThumbnailTask.run）。用 setScaledSize 让解码器
    按比例出小图——JPEG 可直接按比例解码，代价远低于解码全尺寸再缩放。
    """
    try:
        reader = QImageReader(path)
        reader.setAutoTransform(True)          # 尊重 EXIF 方向，避免手机照片倒过来
        source = reader.size()
        if source.isValid() and not source.isEmpty():
            reader.setScaledSize(
                source.scaled(QSize(size, size), Qt.KeepAspectRatio))
        image = reader.read()
    except Exception:                          # 解码器异常不影响格子刷新
        return QImage()
    if image.isNull():
        return image
    if image.width() > size or image.height() > size:
        image = image.scaled(size, size, Qt.KeepAspectRatio,
                             Qt.SmoothTransformation)
    return image


class ThumbnailService(QObject):
    """缩略图后台服务：全局单例，把解码丢到 QThreadPool，完成后回传 QImage。

    为什么放后台：一个装满大图的目录在 UI 线程解码会把界面卡住数百毫秒到
    数秒（刷新、整理、拖拽结束都会触发刷新）。缓存键带上 mtime，文件被改写
    后自动失效重解码；正在解码的键记入 _pending，避免重复提交同一张图。
    """

    ready = Signal(str, int, QImage)           # (路径, 边长, 解码结果；失败为空图)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(2)         # 2 线程足够，避免抢占搜索等其它任务
        self._lock = threading.Lock()          # 缓存/在途集合会被后台线程写入
        self._cache = {}                       # {(路径, mtime, 边长): QImage}
        self._pending = set()                  # 正在解码的键

    def get(self, path: str, size: int, mtime: float = None):
        """取缩略图：命中缓存返回 QImage；未命中则提交后台任务并返回 None。

        调用方（GUI 线程）拿到 None 时先显示系统图标占位，等 ready 信号回填。
        :param mtime: 已知的文件修改时间；None 时现取（同 is_thumbnailable，
            供调用方复用 scandir 已拿到的 stat 信息）。
        """
        if mtime is None:
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                return None
        key = (path, mtime, int(size))
        with self._lock:
            cached = self._cache.get(key)
            submit = cached is None and key not in self._pending
            if submit:
                self._pending.add(key)
        if cached is not None:
            return cached
        if submit:
            self.pool.start(ThumbnailTask(self, key))
        return None

    def _store(self, key, image: QImage):
        """后台解码结束（后台线程调用）：写入缓存并广播结果。"""
        with self._lock:
            self._pending.discard(key)
            if not image.isNull():
                self._cache[key] = image
                if len(self._cache) > THUMB_CACHE_MAX:
                    # 键按插入顺序排列，新键在末尾：只淘汰最早的一半，不会误删刚存入的
                    for stale in list(self._cache)[:THUMB_CACHE_MAX // 2]:
                        self._cache.pop(stale, None)
        self.ready.emit(key[0], key[2], image)


class ThumbnailTask(QRunnable):
    """一次缩略图解码任务：后台产出 QImage，经服务信号回到 GUI 线程。"""

    def __init__(self, service: ThumbnailService, key: tuple):
        super().__init__()
        self.service = service
        self.key = key

    def run(self):
        image = decode_thumbnail(self.key[0], self.key[2])
        self.service._store(self.key, image)


_THUMB_SERVICE = None


def _dispatch_thumb(widget_ref, path: str, size: int, image: QImage):
    """把后台缩略图结果转发给仍存活的格子（weakref 已失效则静默丢弃）。"""
    widget = widget_ref()
    if widget is not None:
        widget._on_thumb_ready(path, size, image)


def get_thumbnail_service() -> ThumbnailService:
    """返回全局共享的缩略图服务（懒加载单例）。"""
    global _THUMB_SERVICE
    if _THUMB_SERVICE is None:
        _THUMB_SERVICE = ThumbnailService()
    return _THUMB_SERVICE


def scale_geometry(scale: float) -> dict:
    """按缩放比计算格子的几何参数（窗口/图标/网格单元/字号）。

    基准（scale=1.0）：窗口 270x360、图标 38px、网格单元 76x97、标题 11pt、条目 9pt；
    超出档位范围自动钳制。单元格高度按"图标 + 3 行文件名"计算：以前固定
    icon+46，只够两行多，第三行会被裁掉半截（图标模式显示不全的根因）。
    """
    s = max(SCALE_MIN, min(SCALE_MAX, float(scale)))
    icon = max(24, min(56, round(ICON_SIZE * s)))
    item_pt = max(8, min(12, round(9 * s)))
    # 微软雅黑 UI 的行距约为字号的 1.65 倍（9pt≈15px、12pt≈20px）
    line_h = max(11, round(item_pt * 1.65))
    return {
        "scale": s,
        "width": round(WIDGET_WIDTH * s),
        "height": round(WIDGET_HEIGHT * s),
        "icon": icon,
        "cell_w": max(58, round(GRID_CELL_W * s)),
        # 图标 + 上下内边距 + 图标与文字间距 + 完整的三行文件名
        "cell_h": icon + 14 + GRID_TEXT_LINES * line_h,
        "title_pt": max(9, min(15, round(11 * s))),
        "small_pt": max(7, min(10, round(8 * s))),
        "item_pt": item_pt,
        "open_pt": max(8, min(12, round(9 * s))),
    }


def current_screen_rects() -> list:
    """当前所有屏幕的可用区域（QRect 列表），供拖动/缩放时的边界钳制使用。"""
    return [screen.availableGeometry() for screen in QApplication.screens()]


def _screen_relation(rect, screen) -> tuple:
    """rect 与 screen 的关系评分：先看交集面积，无交集时看中心距离（越近越大）。"""
    inter = screen.intersected(rect)
    area = max(inter.width(), 0) * max(inter.height(), 0)
    if area:
        return area, 0
    dx = max(screen.x() - rect.x(), rect.x() - (screen.x() + screen.width()), 0)
    dy = max(screen.y() - rect.y(), rect.y() - (screen.y() + screen.height()), 0)
    return 0, -(dx * dx + dy * dy)


def nearest_screen_rect(rect, screens):
    """挑选与 rect 关系最近的屏幕（交集面积优先，其次边缘距离）；screens 为空返回 None。"""
    best = None
    best_key = None
    for screen in screens:
        key = _screen_relation(rect, screen)
        if best_key is None or key > best_key:
            best, best_key = screen, key
    return best


def clamp_rect_to_screens(rect, screens) -> QRect:
    """把矩形整体收进"最近的"屏幕内：先按屏幕收小尺寸，再平移保证四边不越界。

    - 完全在屏内：原样返回（不产生任何副作用，可放心在热路径每次调用）；
    - 部分越界（拖动、缩放、展开、换屏后）：平移回屏内；
    - 尺寸比屏幕还大：先缩到屏幕大小（贴屏幕左上）；
    - screens 为空（极端环境）：原样返回。
    """
    if not screens:
        return QRect(rect)
    screen = nearest_screen_rect(rect, screens)
    width = min(rect.width(), screen.width())
    height = min(rect.height(), screen.height())
    x = min(max(rect.x(), screen.x()), screen.x() + screen.width() - width)
    y = min(max(rect.y(), screen.y()), screen.y() + screen.height() - height)
    return QRect(x, y, width, height)


def plan_tidy_layout(rects, screen, gap: int = WIDGET_GAP,
                     margin: int = SCREEN_MARGIN, fixed=None):
    """把一组格子矩形整理成"行列栅格"，返回与输入等长（顺序不变）的新 QRect 列表。

    这是「整齐排列」的纯逻辑核心，只做几何计算、不依赖窗口对象，便于单测：
    1) 按 x 区间重叠归列（同一列的格子左右缘对齐）；
    2) 列内宽度、行内高度在容差内"只生长"地统一，让边缘完全对齐——
       差异过大的（如收起的窄条、超长列表）不强行拉伸；
    3) 行顶对齐、列/行间距统一为 gap；
    4) 整块超出屏幕时平移回统一外边距以内（优先保证右缘不越界）。
    fixed 为与 rects 等长的布尔列表：True 的矩形（收起态格子）锁定尺寸、
    不参与统一，仅参与对位。
    """
    count = len(rects)
    if count == 0:
        return []
    fixed_flags = list(fixed) if fixed else [False] * count
    work = [QRect(r) for r in rects]

    # 1) 按 x 区间重叠归列（从左到右扫描）
    order = sorted(range(count), key=lambda i: (work[i].x(), work[i].y()))
    columns = []
    column_right = None
    for index in order:
        if columns and work[index].x() < column_right:
            columns[-1].append(index)
            column_right = max(column_right,
                               work[index].x() + work[index].width())
        else:
            columns.append([index])
            column_right = work[index].x() + work[index].width()
    for column in columns:
        column.sort(key=lambda i: (work[i].y(), work[i].x()))

    # 2) 列内宽度统一（容差内只生长，绝不缩小）
    column_widths = []
    for column in columns:
        target = max(work[i].width() for i in column)
        for index in column:
            if (not fixed_flags[index]
                    and target - work[index].width() <= WIDTH_GROW_CAP):
                work[index].setWidth(target)
        column_widths.append(max(work[i].width() for i in column))

    # 3) 行内高度统一（同样只生长）
    row_count = max(len(column) for column in columns)
    for row in range(row_count):
        ids = [column[row] for column in columns if len(column) > row]
        target = max(work[i].height() for i in ids)
        for index in ids:
            if (not fixed_flags[index]
                    and target - work[index].height() <= HEIGHT_GROW_CAP):
                work[index].setHeight(target)

    # 4) 列 x 布局：从左到右、统一间距
    cursor = min(r.x() for r in work)
    for column, width in zip(columns, column_widths):
        for index in column:
            work[index].moveLeft(cursor)
        cursor += width + gap

    # 5) 行 y 布局：各列首行顶部对齐，列内自上而下堆叠
    top = min(work[column[0]].y() for column in columns)
    for column in columns:
        row_top = top
        for index in column:
            work[index].moveTop(row_top)
            row_top += work[index].height() + gap

    # 6) 越界归位：先保证右/下缘不越界，再保证左/上缘不越界
    dx = 0
    right_limit = screen.x() + screen.width() - margin
    right_edge = max(r.x() + r.width() for r in work)
    if right_edge > right_limit:
        dx = right_limit - right_edge
    left_edge = min(r.x() for r in work) + dx
    if left_edge < screen.x() + margin:
        dx += (screen.x() + margin) - left_edge
    dy = 0
    bottom_limit = screen.y() + screen.height() - margin
    bottom_edge = max(r.y() + r.height() for r in work)
    if bottom_edge > bottom_limit:
        dy = bottom_limit - bottom_edge
    top_edge = min(r.y() for r in work) + dy
    if top_edge < screen.y() + margin:
        dy += (screen.y() + margin) - top_edge
    if dx or dy:
        for rect in work:
            rect.translate(dx, dy)
    return work


def plan_default_placement(rects, size, screen, gap: int = WIDGET_GAP,
                           margin: int = SCREEN_MARGIN):
    """为"没有位置记忆"的新格子挑选落点（默认布局，纯逻辑可单测）。

    优先级：① 贴到右侧列的下缘（右缘对齐统一外边距）；② 右侧列放不下时，
    在整块左侧开新列、顶部与整块对齐；③ 空间不足时在屏内找重叠最少的位置。
    """
    width, height = min(int(size[0]), screen.width()), min(int(size[1]), screen.height())
    margin_x = min(margin, (screen.width() - width) // 2)
    margin_y = min(margin, (screen.height() - height) // 2)
    left_limit = screen.x() + margin_x
    right_limit = screen.x() + screen.width() - margin_x
    bottom_limit = screen.y() + screen.height() - margin_y
    top = screen.y() + margin_y

    x = max(left_limit, right_limit - width)
    zone = [r for r in rects if r.x() < x + width and r.x() + r.width() > x]
    if zone:
        y = max(r.y() + r.height() for r in zone) + gap
    else:
        y = top
    if y + height <= bottom_limit:
        return QPoint(x, y)

    if rects:                                  # 整块左侧开新列
        new_x = min(r.x() for r in rects) - gap - width
        new_y = min(r.y() for r in rects)
        if new_x >= left_limit and top <= new_y <= bottom_limit - height:
            return QPoint(new_x, new_y)

    scan_x, scan_y = left_limit, top             # 兜底：自上而下扫描空位
    while scan_y + height <= bottom_limit:
        blocked = [r for r in rects
                   if r.x() < scan_x + width and r.x() + r.width() > scan_x
                   and r.y() < scan_y + height and r.y() + r.height() > scan_y]
        if not blocked:
            return QPoint(scan_x, scan_y)
        scan_y = max(r.y() + r.height() for r in blocked) + gap
    xs, ys = {left_limit, x}, {top, bottom_limit - height}
    for rect in rects:
        xs.add(min(x, max(left_limit, rect.left() - gap - width)))
        xs.add(min(x, max(left_limit, rect.right() + 1 + gap)))
        ys.add(min(bottom_limit - height, max(top, rect.top() - gap - height)))
        ys.add(min(bottom_limit - height, max(top, rect.bottom() + 1 + gap)))

    def score(point):
        candidate = QRect(point, QSize(width, height))
        overlaps = (candidate.intersected(rect) for rect in rects)
        return (sum(overlap.width() * overlap.height() for overlap in overlaps),
                candidate in rects, point.y(), -point.x())

    return min((QPoint(px, py) for px in xs for py in ys), key=score)


def wrap_icon_label(text: str, metrics, width: int,
                    max_lines: int = GRID_TEXT_LINES) -> list:
    """把文件名按像素宽度折成最多 max_lines 行，最后一行为超长时补省略号。

    Qt 自带的图标委托只会按单元格高度硬裁：名字一长就出现"半截字"。
    这里先按宽度逐字折行，再在最后一行留出省略号的位置，保证任何文件名
    都只占整数行、不会被切掉半个字。
    """
    text = (text or "").strip()
    width = int(width)
    if not text or width <= 0 or max_lines <= 0:
        return []
    ellipsis = "…"
    lines = []
    rest = text
    for index in range(max_lines):
        last = index == max_lines - 1
        limit = width - (metrics.horizontalAdvance(ellipsis) if last else 0)
        limit = max(1, limit)
        if metrics.horizontalAdvance(rest) <= limit:
            lines.append(rest)
            return lines
        # 二分查找当前行能放下的最长前缀
        low, high = 1, len(rest)
        while low < high:
            mid = (low + high + 1) // 2
            if metrics.horizontalAdvance(rest[:mid]) <= limit:
                low = mid
            else:
                high = mid - 1
        cut = max(1, low)
        # 尽量在空格/连字符处断行，避免把英文单词从中间劈开
        window = rest[:cut]
        for sep in (" ", "-", "_", "·", "&", "+"):
            pos = window.rfind(sep)
            if pos >= max(1, cut // 2):
                cut = pos + 1
                break
        chunk = rest[:cut].rstrip()
        rest = rest[cut:].lstrip()
        if last:
            lines.append(chunk + ellipsis)
            return lines
        lines.append(chunk)
    return lines


class IconGridDelegate(QStyledItemDelegate):
    """图标视图委托：图标居上、文件名最多三行且自动省略，不再裁掉半行字。"""

    def __init__(self, icon_px: int = ICON_SIZE,
                 max_lines: int = GRID_TEXT_LINES, parent=None):
        super().__init__(parent)
        self.icon_px = int(icon_px)
        self.max_lines = int(max_lines)

    def set_metrics(self, icon_px: int, max_lines: int = GRID_TEXT_LINES):
        """跟随 Ctrl+滚轮缩放更新图标尺寸与最大行数。"""
        self.icon_px = int(icon_px)
        self.max_lines = int(max_lines)

    def paint(self, painter, option, index):
        rect = option.rect.adjusted(3, 3, -3, -3)
        if rect.width() <= 0 or rect.height() <= 0:
            return

        # 背景/选中/悬停：QSS 的 ::item 规则由默认委托绘制，但默认委托会顺带
        # 重画被硬裁的文字（QStyledItemDelegate::paint 会重新读取 index 文本），
        # 所以这里自己画圆角底色，文字与图标完全由本委托控制。
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        if selected:
            painter.setPen(QPen(DELEGATE_SELECT_PEN, 1))
            painter.setBrush(DELEGATE_SELECT_BG)
            painter.drawRoundedRect(option.rect.adjusted(1, 1, -1, -1), 10, 10)
        elif hovered:
            painter.setPen(Qt.NoPen)
            painter.setBrush(DELEGATE_HOVER_BG)
            painter.drawRoundedRect(option.rect.adjusted(1, 1, -1, -1), 10, 10)

        metrics = QFontMetrics(option.font)
        icon_px = max(0, min(self.icon_px, rect.width(),
                             rect.height() - metrics.lineSpacing()))
        icon = index.data(Qt.DecorationRole)
        icon_rect = QRect(rect.x(), rect.y() + 1, rect.width(), icon_px)
        if icon is not None:
            icon.paint(painter, icon_rect, Qt.AlignHCenter | Qt.AlignTop)

        painter.setFont(option.font)
        painter.setPen(DELEGATE_TEXT_SELECTED if selected else DELEGATE_TEXT)
        line_h = metrics.lineSpacing()
        y = icon_rect.bottom() + 5
        lines = wrap_icon_label(str(index.data(Qt.DisplayRole) or ""),
                                metrics, rect.width(), self.max_lines)
        for line in lines:
            if y + line_h > option.rect.bottom() + 1:
                break
            painter.drawText(QRect(rect.x(), y, rect.width(), line_h),
                             Qt.AlignHCenter | Qt.AlignVCenter, line)
            y += line_h
        painter.restore()


class FileListWidget(QListWidget):
    """文件列表控件：支持多选，并把选中的真实文件作为拖动源拖出到资源管理器/桌面/其它格子。

    - 拖动数据使用标准 file URL（Windows 上即 CF_HDROP）。
    - 拖动结果与 Delete 键都通过回调交给外层 FileWidget 处理，控件自身不碰文件系统。
    - drag_finished_cb 在拖动结束时回调，用于刷新列表（文件被移出后立即更新）。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.drag_finished_cb = None
        self.delete_cb = None                  # Delete 键删除回调：(paths) -> None
        self.rename_cb = None                  # F2 键重命名回调：(paths) -> None
        self.open_cb = None                    # Enter 键打开回调：(paths) -> None
        self.copy_cb = None                    # Ctrl+C 复制回调：(paths) -> None
        self.cut_cb = None                     # Ctrl+X 剪切回调：(paths) -> None
        self.paste_cb = None                   # Ctrl+V 粘贴回调：() -> None
        self.zoom_cb = None                    # Ctrl+滚轮缩放回调：(direction) -> None
        self.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragOnly)   # 只作拖动源，接收由外层格子处理
        self.setDefaultDropAction(Qt.MoveAction)

    def selected_paths(self) -> list:
        """返回当前选中的真实条目路径（自动跳过空状态/上限占位条目）。"""
        return [it.data(Qt.UserRole) for it in self.selectedItems()
                if (it.flags() & Qt.ItemIsEnabled) and it.data(Qt.UserRole)]

    def wheelEvent(self, event):
        """Ctrl+滚轮缩放整个格子；普通滚轮保持列表滚动。"""
        if event.modifiers() & Qt.ControlModifier and callable(self.zoom_cb):
            self.zoom_cb(1 if event.angleDelta().y() > 0 else -1)
            event.accept()
            return
        super().wheelEvent(event)

    def mimeData(self, items):
        """拖动时携带的真实文件路径列表。"""
        mime = QMimeData()
        urls = []
        for item in items:
            path = item.data(Qt.UserRole)
            if path and os.path.exists(path):
                urls.append(QUrl.fromLocalFile(path))
        mime.setUrls(urls)
        return mime

    def keyPressEvent(self, event):
        """常用文件键盘流：Enter 打开 / Ctrl+A 全选 / Ctrl+C/X/V / Delete / F2。

        只有带真实路径（UserRole）的业务条目才参与操作；空状态下的提示条目
        没有路径，会自然被过滤掉。
        """
        key = event.key()
        mods = event.modifiers()
        if mods & Qt.ControlModifier:
            if key == Qt.Key_A:
                self.clearSelection()
                for row in range(self.count()):
                    it = self.item(row)
                    if it is not None and (it.flags() & Qt.ItemIsEnabled) and it.data(Qt.UserRole):
                        it.setSelected(True)
                event.accept()
                return
            if key == Qt.Key_C and callable(self.copy_cb):
                paths = self.selected_paths()
                if paths:
                    self.copy_cb(paths)
                    event.accept()
                    return
            if key == Qt.Key_X and callable(self.cut_cb):
                paths = self.selected_paths()
                if paths:
                    self.cut_cb(paths)
                    event.accept()
                    return
            if key == Qt.Key_V and callable(self.paste_cb):
                self.paste_cb()
                event.accept()
                return
        if key in (Qt.Key_Return, Qt.Key_Enter) and callable(self.open_cb):
            paths = self.selected_paths()
            if paths:
                self.open_cb(paths)
                event.accept()
                return
        if key == Qt.Key_Delete and callable(self.delete_cb):
            paths = self.selected_paths()
            if paths:
                self.delete_cb(paths)
                event.accept()
                return
        if key == Qt.Key_F2 and callable(self.rename_cb):
            paths = self.selected_paths()
            if paths:
                self.rename_cb(paths)
                event.accept()
                return
        super().keyPressEvent(event)

    def startDrag(self, supported_actions):
        """执行拖动；结束后回调刷新，让"拖出"的结果立即可见。

        为什么忽略基类传来的 supportedActions、只声明"移动"：
        Qt 把允许的拖放效果交给系统决定，资源管理器对跨盘拖放会按"复制"处理
        （同盘才移动）。收纳库在 D:、桌面在 C:，于是"拖出格子"实际是复制，
        源文件仍留在收纳库里 —— 格子上看起来"拖出来了却没少"，桌面上却多了
        一份副本。只允许 MoveAction 后，跨盘拖出也会真正移走源文件。
        """
        if not any(it.data(Qt.UserRole) for it in self.selectedItems()):
            return
        super().startDrag(DRAG_ACTION)
        if callable(self.drag_finished_cb):
            self.drag_finished_cb()


class DesktopToast(QWidget):
    """桌面右下角轻量反馈浮层（石墨玻璃风格，不抢焦点，可选附带一键撤销按钮）。

    鼠标悬停期间暂停自动消失，确保用户有充足时间点击「撤销」。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
            | Qt.Tool | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self._level = "info"
        self._action_cb = None
        self._duration_ms = 3400
        self._hovered = False

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 10, 10, 10)
        layout.setSpacing(10)

        self.message_label = QLabel("")
        self.message_label.setFont(QFont(theme.FONT_FAMILY, 9))
        self.message_label.setStyleSheet(f"color:{COLOR_TEXT};background:transparent;")
        self.message_label.setWordWrap(True)
        self.message_label.setMaximumWidth(320)
        layout.addWidget(self.message_label, 1)

        self.action_btn = QPushButton("")
        self.action_btn.setFont(QFont(theme.FONT_FAMILY, 9, QFont.DemiBold))
        self.action_btn.setCursor(Qt.PointingHandCursor)
        self.action_btn.setStyleSheet(
            f"QPushButton{{background:rgba(127,179,164,34);color:{COLOR_ACCENT};"
            "border:1px solid rgba(127,179,164,120);border-radius:8px;padding:4px 10px;}"
            "QPushButton:hover{background:rgba(127,179,164,58);color:#F2F8F5;}")
        self.action_btn.clicked.connect(self._trigger_action)
        self.action_btn.hide()
        layout.addWidget(self.action_btn)

        self.close_btn = QToolButton()
        self.close_btn.setText("×")
        self.close_btn.setCursor(Qt.PointingHandCursor)
        self.close_btn.setStyleSheet(
            "QToolButton{color:#8B979F;background:transparent;border:none;"
            "font-size:14px;padding:0 4px;border-radius:6px;}"
            "QToolButton:hover{background:rgba(255,255,255,18);color:#E6EDF1;}")
        self.close_btn.clicked.connect(self.hide)
        layout.addWidget(self.close_btn)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)

    def show_toast(self, message: str, action_text: str = "", on_action=None,
                   level: str = "info", duration_ms: int = None):
        """展示一条轻浮层提示并自动定位到主屏右下角。"""
        text = str(message or "").strip()
        if not text:
            return
        self._level = level
        self._action_cb = on_action if callable(on_action) and action_text else None
        self.message_label.setText(text)
        if self._action_cb is not None:
            self.action_btn.setText(action_text)
            self.action_btn.show()
            default_ms = 4800
        else:
            self.action_btn.hide()
            default_ms = 3200
        self._duration_ms = int(duration_ms if duration_ms is not None else default_ms)
        self.adjustSize()
        self._position_bottom_right()
        self.show()
        self.raise_()
        self.update()
        if not self._hovered:
            self._timer.start(self._duration_ms)

    def _position_bottom_right(self):
        screen = QApplication.primaryScreen()
        area = screen.availableGeometry() if screen is not None else QRect(0, 0, 1280, 800)
        margin = 20
        x = area.x() + area.width() - self.width() - margin
        y = area.y() + area.height() - self.height() - margin
        self.move(max(area.x() + 8, x), max(area.y() + 8, y))

    def _trigger_action(self):
        cb = self._action_cb
        self._action_cb = None
        self._timer.stop()
        self.hide()
        if callable(cb):
            cb()

    def enterEvent(self, event):
        self._hovered = True
        self._timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        if self.isVisible():
            self._timer.start(min(self._duration_ms, 2200))
        super().leaveEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        width, height = self.width(), self.height()
        rect = QRectF(0.5, 0.5, width - 1, height - 1)
        path = QPainterPath()
        path.addRoundedRect(rect, 12, 12)
        bg = QLinearGradient(0, 0, 0, height)
        top = QColor(theme.GRID_BG_TOP)
        top.setAlpha(238)
        bottom = QColor(theme.GRID_BG_BOTTOM)
        bottom.setAlpha(242)
        bg.setColorAt(0.0, top)
        bg.setColorAt(1.0, bottom)
        painter.fillPath(path, QBrush(bg))
        border = QColor(theme.PALETTE["danger"] if self._level == "warn"
                        else theme.GRID_BORDER)
        border.setAlpha(130 if self._level == "warn" else 72)
        painter.setPen(QPen(border, 1))
        painter.drawPath(path)

        accent = QColor(theme.PALETTE["danger"] if self._level == "warn"
                        else theme.PALETTE["jade"])
        painter.setPen(Qt.NoPen)
        painter.setBrush(accent)
        painter.drawRoundedRect(QRectF(6, 9, 3, max(10, height - 18)), 1.5, 1.5)


class GuideOverlay(QWidget):
    """拖动格子时的对齐指示线覆盖层：置顶、鼠标穿透、不抢焦点。"""

    def __init__(self):
        super().__init__(None)
        self.setWindowFlags(Qt.FramelessWindowHint |
                            Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self._lines = []          # 覆盖层局部坐标的对齐线（细长 QRect）

    def show_lines(self, lines):
        """显示对齐线；lines 为全局坐标的细长 QRect 列表。"""
        screens = QApplication.screens()
        if not screens:
            return
        area = screens[0].geometry()
        for screen in screens[1:]:
            area = area.united(screen.geometry())
        self.setGeometry(area)
        origin = area.topLeft()
        self._lines = [QRect(line.x() - origin.x(), line.y() - origin.y(),
                             max(1, line.width()), max(1, line.height()))
                       for line in lines]
        self.show()
        self.raise_()
        self.update()

    def hide_lines(self):
        """隐藏全部对齐线。"""
        self._lines = []
        self.hide()

    def paintEvent(self, event):
        """绘制对齐线（中性钢灰、1px，替代原先的霓虹蓝 2px）。"""
        if not self._lines:
            return
        painter = QPainter(self)
        pen = QPen(QColor(COLOR_ACCENT), 1)
        painter.setPen(pen)
        for line in self._lines:
            if line.height() > line.width():
                painter.drawLine(line.left(), line.top(),
                                 line.left(), line.bottom())
            else:
                painter.drawLine(line.left(), line.top(),
                                 line.right(), line.top())


class FileWidget(QWidget):
    """显示一个分类文件夹内容的桌面格子窗口。"""

    def __init__(self, title: str, folder: str, on_drop,
                 on_position_changed=None, on_preview_changed=None,
                 preview_icons: bool = True,
                 snap_provider=None,
                 on_rename_grid=None, on_delete_grid=None,
                 on_new_grid=None, on_map_folder=None,
                 size=None, metrics_scale=None,
                 on_zoom_changed=None, on_size_changed=None,
                 on_copy_files=None, on_cut_files=None, on_paste_files=None,
                 clipboard_count=None, guide_show=None, guide_hide=None,
                 collapsed: bool = False, on_collapse_changed=None,
                 on_tidy_layout=None, on_organize_desktop=None,
                 grid_key=None, parent=None):
        """初始化格子。

        :param title: 格子标题（显示名，可被用户重命名）
        :param grid_key: 配置键（位置/尺寸/缩放/预览记忆的键）；内置分类改名后
            title 变了但键必须保持原样，默认与 title 相同
        :param folder: 本格子对应的收纳文件夹
        :param on_drop: 拖入文件回调，签名 (list[str], FileWidget)
        :param on_position_changed: 窗口位置变化(防抖后)回调，签名 (FileWidget)
        :param on_preview_changed: 预览方式切换回调，签名 (bool)（图标视图=True）
        :param preview_icons: 初始预览方式（True=图标视图）
        :param snap_provider: 拖动吸附提供者，签名 (FileWidget) -> [QRect]（其它格子矩形）
        :param on_rename_grid: 右键"重命名格子…"回调，签名 (FileWidget)
        :param on_delete_grid: 右键"删除此格子"回调，签名 (FileWidget)
        :param on_new_grid: 右键"新建格子…"回调，签名 (FileWidget)
        :param on_map_folder: 右键"映射文件夹…"回调，签名 (FileWidget)
        :param size: 窗口尺寸记忆 (宽, 高)（拖拽调整过）；None 表示默认 270x360
        :param metrics_scale: 图标/列宽缩放比记忆；None 表示 100%
        :param on_zoom_changed: 图标缩放变化回调，签名 (FileWidget, float 缩放比)
        :param on_size_changed: 窗口尺寸变化回调（拖拽/恢复默认后），签名 (FileWidget)
        :param on_cut_files: 右键"剪切"回调，签名 (list[str], FileWidget)
        :param on_paste_files: 右键"粘贴"回调，签名 (FileWidget)
        :param clipboard_count: 返回当前剪切板条目数的回调（用于菜单文案与可用状态）
        :param guide_show: 显示对齐指示线回调，签名 (lines: list[QRect]，全局坐标)
        :param guide_hide: 隐藏对齐指示线回调
        :param collapsed: 是否以收起形态启动（恢复上次的收起状态）
        :param on_collapse_changed: 收起/展开回调，签名 (FileWidget, bool)
        :param on_tidy_layout: 右键「整齐排列全部格子」回调（AppContext 统一整理）
        :param on_organize_desktop: 右键「一键整理桌面」回调（复用面板同一流程）
        """
        super().__init__(parent)
        self.title = title             # 显示名（用户可见，可重命名）
        self.grid_key = grid_key or title   # 配置键：位置/尺寸/缩放记忆与历史记录用
        self.folder = folder
        self.on_drop = on_drop
        self.on_position_changed = on_position_changed
        self.on_preview_changed = on_preview_changed
        self.preview_icons = preview_icons
        self.snap_provider = snap_provider
        self.on_rename_grid = on_rename_grid
        self.on_delete_grid = on_delete_grid
        self.on_new_grid = on_new_grid
        self.on_map_folder = on_map_folder
        self.on_zoom_changed = on_zoom_changed
        self.on_size_changed = on_size_changed
        self.on_copy_files = on_copy_files
        self.on_cut_files = on_cut_files
        self.on_paste_files = on_paste_files
        self.clipboard_count = clipboard_count
        self.guide_show = guide_show
        self.guide_hide = guide_hide
        self.on_collapse_changed = on_collapse_changed
        self.on_tidy_layout = on_tidy_layout
        self.on_organize_desktop = on_organize_desktop
        self._collapsed = False        # 收起状态：只剩标题栏高度
        self._expanded_height = None   # 收起前的高度（展开时还原）
        self.scale = 1.0               # 图标/列宽缩放比（1.0 = 基准 38px 图标）
        self._icon_px = ICON_SIZE      # 当前图标边长（_apply_scale 会覆盖）
        self._cell_w, self._cell_h = GRID_CELL_W, scale_geometry(1.0)["cell_h"]
        if metrics_scale is not None:
            try:
                self.scale = max(SCALE_MIN, min(SCALE_MAX,
                                                float(metrics_scale)))
            except (TypeError, ValueError):
                self.scale = 1.0
        self._init_size = self._clamp_size(size)   # 窗口尺寸记忆 (宽, 高)
        self._resizable = True         # 是否允许拖边缘调整大小（扁平搜索条关闭）
        self._bar_mode = False         # 是否"只有内容区、无标题栏"的扁平形态
        self._layout_locked = False
        self.set_appearance(cfg.DEFAULT_CONFIG["gridTransparency"],
                            cfg.DEFAULT_CONFIG["gridBorder"],
                            cfg.DEFAULT_CONFIG["gridCornerRadius"])
        self._edit_start_geometry = None
        self._drag_pos = None          # 窗口拖动的起始鼠标偏移
        self._resize_edge = None       # 正在拖拽调整的边缘：right / bottom / corner
        self._resize_from = None       # 调整开始时的 (鼠标全局坐标, 宽, 高)
        self._position_ready = False   # 首次 show 之前不保存位置（避免覆盖记忆值）
        self._layout_provisional = False  # 目标屏未就绪：当前位置仅临时显示，不写回
        self._drag_active = False      # 是否有文件正悬停拖拽在本格子上（高亮提示）
        self._item_total = 0           # 最近一次刷新的条目总数（供标题旁计数显示）
        self._is_empty = False         # 最近一次刷新是否为空（空状态走引导布局）
        self._guide_active = False     # 列表当前是否已处于引导布局（避免重复切换）
        self._thumb_items = {}         # 待回填缩略图的条目 {(路径, 边长): QListWidgetItem}

        # 无边框 + 置底 + 不显示任务栏按钮 + 半透明背景
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnBottomHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAcceptDrops(True)
        self.setMouseTracking(True)    # 悬停边缘时切换鼠标指针
        self.resize(WIDGET_WIDTH, WIDGET_HEIGHT)

        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SetNoConstraint)
        layout.setContentsMargins(10, 6, 10, 10)
        layout.setSpacing(4)

        # 标题栏：分类名（含条目数）+ 打开文件夹按钮
        title_row = QHBoxLayout()
        title_row.setSpacing(6)
        self.accent_bar = QLabel()
        self.accent_bar.setFixedSize(3, 14)
        self.accent_bar.setStyleSheet(
            f"background:{theme.PALETTE['jade']};border-radius:1px;")
        self.title_label = QLabel(title)
        self.title_label.setFont(
            QFont(theme.FONT_FAMILY, 11, QFont.DemiBold))
        self.title_label.setStyleSheet(f"color:{COLOR_TEXT};background:transparent;")
        self.count_label = QLabel("")
        self.count_label.setFont(QFont(theme.FONT_FAMILY, 8))
        self.count_label.setStyleSheet(
            f"color:{COLOR_TEXT_DIM};background:transparent;")
        self.open_btn = QToolButton()
        self.open_btn.setText("打开")
        self.open_btn.setToolTip("在资源管理器中打开此文件夹")
        self.open_btn.setFont(QFont(theme.FONT_FAMILY, 9))
        self.open_btn.clicked.connect(self._open_folder)
        self.collapse_btn = QToolButton()
        self.collapse_btn.setText("-")
        self.collapse_btn.setAccessibleName("收起格子")
        self.collapse_btn.setToolTip("收起格子")
        self.collapse_btn.clicked.connect(lambda: self.set_collapsed(not self._collapsed))
        for button in (self.open_btn, self.collapse_btn):
            button.setFocusPolicy(Qt.StrongFocus)
            button.setToolButtonStyle(Qt.ToolButtonTextOnly)
            button.setCursor(Qt.PointingHandCursor)
            button.setStyleSheet(
                f"QToolButton{{color:{COLOR_ACCENT};background:transparent;"
                "padding:2px 6px;border:1px solid transparent;border-radius:6px;}"
                "QToolButton:hover{background:rgba(127,179,164,26);}"
                f"QToolButton:focus{{border-color:{COLOR_ACCENT};}}")
        title_row.addWidget(self.accent_bar)
        title_row.addSpacing(4)
        title_row.addWidget(self.title_label)
        title_row.addWidget(self.count_label)
        title_row.addStretch()
        title_row.addWidget(self.open_btn)
        title_row.addWidget(self.collapse_btn)
        layout.addLayout(title_row)

        # 文件列表：图标视图（默认）或紧凑列表
        self.list_widget = FileListWidget(self)
        self.list_widget.drag_finished_cb = self.refresh   # 拖出结束后立即刷新列表
        self.list_widget.delete_cb = self._delete_paths     # Delete 键删除选中条目
        self.list_widget.rename_cb = self._rename_paths     # F2 键重命名选中条目
        self.list_widget.open_cb = self._open_paths         # Enter 键打开选中条目
        self.list_widget.copy_cb = self._copy_files         # Ctrl+C 复制选中文件
        self.list_widget.cut_cb = self._cut_paths           # Ctrl+X 剪切选中文件
        self.list_widget.paste_cb = self._paste_files       # Ctrl+V 粘贴文件
        self.list_widget.zoom_cb = self._zoom               # Ctrl+滚轮缩放
        self.list_widget.setFont(QFont("Microsoft YaHei UI", 9))
        self.list_widget.setStyleSheet(LIST_QSS)
        self.list_widget.setVerticalScrollMode(QListView.ScrollPerPixel)
        self.list_widget.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list_widget.customContextMenuRequested.connect(self._show_menu)
        self.list_widget.itemDoubleClicked.connect(self._open_item)
        layout.addWidget(self.list_widget)

        # 图标视图专用委托：固定 3 行文件名 + 省略号（避免 Qt 默认委托裁字）
        self._icon_delegate = IconGridDelegate(self._icon_px)
        self._list_delegate = QStyledItemDelegate(self.list_widget)

        # 缩略图后台解码完成：回填对应条目的图标（信号在 GUI 线程触发）
        # 用 weakref 转发：避免"全局服务 → 绑定方法 → 格子"的强引用把窗口钉住不释放
        widget_ref = weakref.ref(self)
        self._thumb_slot = (
            lambda path, size, image: _dispatch_thumb(widget_ref, path, size, image))
        get_thumbnail_service().ready.connect(self._thumb_slot)

        self._apply_window_size(*self._init_size)  # 应用窗口尺寸记忆
        self._apply_scale(self.scale)              # 应用图标/列宽缩放记忆
        self.set_preview(preview_icons)
        if collapsed:
            self.set_collapsed(True, notify=False)  # 恢复上次的收起形态

    # ---------- 外观绘制 ----------

    def set_appearance(self, transparency: int, border_alpha: int, radius: int):
        alpha = round(255 * (100 - transparency) / 100)
        self._background_top = QColor(theme.GRID_BG_TOP)
        self._background_top.setAlpha(min(255, alpha + 6))
        self._background_bottom = QColor(theme.GRID_BG_BOTTOM)
        self._background_bottom.setAlpha(alpha)
        self._border_color = QColor(theme.GRID_BORDER)
        self._border_color.setAlpha(border_alpha)
        self._corner_radius = radius
        self.update()

    def paintEvent(self, event):
        """只改变格子底色和外边缘，文件文字和图标使用原有颜色。"""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        width, height = self.width(), self.height()
        radius = min(self._corner_radius, (width - 1) / 2, (height - 1) / 2)
        path = QPainterPath()
        path.addRoundedRect(QRectF(0.5, 0.5, width - 1, height - 1), radius, radius)
        base = QLinearGradient(0, 0, 0, height)
        base.setColorAt(0.0, self._background_top)
        base.setColorAt(1.0, self._background_bottom)
        painter.fillPath(path, QBrush(base))
        if self._border_color.alpha():
            painter.setPen(QPen(self._border_color, 1))
            painter.drawPath(path)

        if not self._bar_mode and not self._collapsed:
            # 分隔线跟随实际布局几何（标题行与列表之间的空隙），不用固定
            # 常量：v2.12 改了字号与边距后旧常量 42 已深入列表区 14px，
            # 会横穿第一行条目；按布局取值在任何字号/DPI 下都落在空隙里。
            sep_y = self.list_widget.y() - self.layout().spacing() // 2
            separator = QLinearGradient(14, 0, width - 14, 0)
            separator.setColorAt(0.0, QColor(255, 255, 255, 0))
            separator.setColorAt(0.5, COLOR_SEPARATOR)
            separator.setColorAt(1.0, QColor(255, 255, 255, 0))
            painter.setPen(QPen(QBrush(separator), 1))
            painter.drawLine(14, sep_y, width - 14, sep_y)

        if (self._border_color.alpha() and self._resizable
                and not self._collapsed and not self._layout_locked):
            painter.setPen(QPen(QColor(127, 179, 164, 72), 1))
            inset, tick = 9, 8
            for x, y, dx, dy in (
                    (inset, inset, 1, 1),
                    (width - inset, inset, -1, 1),
                    (inset, height - inset, 1, -1),
                    (width - inset, height - inset, -1, -1)):
                painter.drawLine(x, y, x + tick * dx, y)
                painter.drawLine(x, y, x, y + tick * dy)

        if self._drag_active:
            painter.fillPath(path, QColor(127, 179, 164, 26))
            painter.setPen(QPen(theme.GRID_ACCENT, 1.5))
            painter.drawPath(path)

    # ---------- 窗口拖动与位置记忆 ----------

    def mousePressEvent(self, event):
        """按下：从边缘调整尺寸，或从标题栏拖动窗口。"""
        if not self._layout_locked and event.button() == Qt.LeftButton:
            edge = self._edge_at(event.position().toPoint())
            if edge is not None:
                self._edit_start_geometry = self.geometry()
                self._resize_edge = edge
                self._resize_from = (event.globalPosition().toPoint(),
                                     self.x(), self.y(),
                                     self.width(), self.height())
                event.accept()
                return
            if self._bar_mode or self._in_title_area(event.position().y()):
                self._edit_start_geometry = self.geometry()
                self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        """移动：调整尺寸 / 拖动窗口 / 悬停边缘时切换鼠标指针。"""
        if self._resize_edge is not None and event.buttons() & Qt.LeftButton:
            start, x0, y0, width0, height0 = self._resize_from
            delta = event.globalPosition().toPoint() - start
            peers = self.snap_provider(self) if self.snap_provider else []
            geometry, guides = self._resize_geometry(
                self._resize_edge, (x0, y0, width0, height0), delta, peers)
            # 缩放同样不能越出屏幕：右/下缘拖过头时以屏幕边缘为界收住
            clamped = clamp_rect_to_screens(
                QRect(*geometry), current_screen_rects())
            geometry = (clamped.x(), clamped.y(),
                        clamped.width(), clamped.height())
            if guides:
                self._show_guides(guides)
            else:
                self._hide_guides()
            self.setGeometry(*geometry)
            event.accept()
            return
        if self._drag_pos is not None and event.buttons() & Qt.LeftButton:
            pos = event.globalPosition().toPoint() - self._drag_pos
            if self.snap_provider is not None:
                pos, guides = self._apply_snap(
                    pos, self.snap_provider(self) or [])
                if guides:
                    self._show_guides(guides)
                else:
                    self._hide_guides()
            # 屏幕边界钳制：拖到边缘/拖出屏幕时，格子会停在屏幕可见区域内
            target = clamp_rect_to_screens(
                QRect(pos, QSize(self.width(), self.height())),
                current_screen_rects())
            self.setGeometry(target)
        elif not (event.buttons() & Qt.LeftButton):
            edge = self._edge_at(event.position().toPoint())
            cursors = {"bottom-right": Qt.SizeFDiagCursor,
                       "top-left": Qt.SizeFDiagCursor,
                       "top-right": Qt.SizeBDiagCursor,
                       "bottom-left": Qt.SizeBDiagCursor,
                       "right": Qt.SizeHorCursor,
                       "left": Qt.SizeHorCursor,
                       "bottom": Qt.SizeVerCursor,
                       "top": Qt.SizeVerCursor}
            if edge is not None:
                self.setCursor(cursors[edge])
            else:
                self.unsetCursor()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        """释放鼠标：仅在完成实际编辑后保存布局。"""
        if event.button() == Qt.LeftButton and self._edit_start_geometry is not None:
            start = self._edit_start_geometry
            resizing = self._resize_edge is not None
            self._finish_layout_edit()
            self._clamp_into_screens()
            if not self._layout_locked and self.geometry() != start:
                if resizing:
                    self._emit_size()
                else:
                    self._emit_position()
        super().mouseReleaseEvent(event)

    def _finish_layout_edit(self):
        self._edit_start_geometry = None
        self._resize_edge = None
        self._resize_from = None
        self._drag_pos = None
        self._hide_guides()

    def cancel_layout_edit(self):
        if self._edit_start_geometry is not None:
            self.setGeometry(self._edit_start_geometry)
            self._finish_layout_edit()
        self.unsetCursor()

    def set_layout_locked(self, locked: bool):
        self._layout_locked = bool(locked)
        hint = "布局已锁定" if locked else "拖动标题栏可移动格子"
        self.title_label.setToolTip(f"{self.title}\n{hint}")
        if locked:
            self.cancel_layout_edit()
        self.update()

    def layout_size(self):
        if self._bar_mode:
            return QSize(SEARCH_BAR_WIDTH, self._bar_height)
        width, height = self._init_size
        return QSize(width, self.title_bar_height() if self._collapsed else height)

    def remember_layout_size(self):
        if not self._collapsed and not self._bar_mode:
            self._init_size = self.width(), self.height()

    def title_bar_height(self) -> int:
        """收起形态的窗口高度：上边距 + 标题行理想高度 + 下边距。

        用标题行布局的 sizeHint（不受布局拉伸/未激活影响），而非任何控件的
        当前 height()：收起时列表被隐藏，标题行会被 QVBoxLayout 拉伸占满
        全窗（此前固定 50px 常量在标准字体下底部多出约 16px 死空间）。
        """
        layout = self.layout()
        layout.activate()               # 幂等：确保标题行几何已计算
        margins = layout.contentsMargins()
        row = layout.itemAt(0)            # 标题行（QHBoxLayout）
        row_h = (row.sizeHint().height() if row is not None
                 else self.title_label.sizeHint().height())
        return margins.top() + row_h + margins.bottom()

    def _in_title_area(self, y) -> bool:
        """坐标是否落在标题区：收起形态整个窗口都算，展开态为列表顶以上。"""
        if self._bar_mode:
            return False
        if self._collapsed:
            return True
        self.layout().activate()        # 布局未激活时列表 y 还是默认 0
        return y <= self.list_widget.y()

    def mouseDoubleClickEvent(self, event):
        """双击标题栏：收起/展开格子（Fences / 桌面整理类产品的通用交互）。

        列表区域的双击属于"打开文件"，不在此处理。
        """
        if (event.button() == Qt.LeftButton
                and self._in_title_area(event.position().y())):
            self.set_collapsed(not self._collapsed)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event):
        """标题区（含收起形态）右键：弹出格子菜单；列表区仍由列表自身处理。"""
        if self._in_title_area(event.pos().y()):
            self._build_menu(QPoint(-1, -1)).exec(event.globalPos())
            event.accept()
            return
        super().contextMenuEvent(event)

    # ---------- 收起 / 展开 ----------

    def set_collapsed(self, collapsed: bool, notify: bool = True):
        """收起/展开：收起后只剩标题栏高度，展开还原收起前的高度。

        收起**不写尺寸记忆**：44px 的临时高度若被持久化，
        下次启动展开时就找不到原来的高度了。
        """
        if self._bar_mode:
            return                        # 扁平搜索条没有标题栏，不支持收起
        collapsed = bool(collapsed)
        if collapsed == self._collapsed:
            return
        self._collapsed = collapsed
        self.cancel_layout_edit()
        action = "展开格子" if collapsed else "收起格子"
        self.collapse_btn.setText("+" if collapsed else "-")
        self.collapse_btn.setAccessibleName(action)
        self.collapse_btn.setToolTip(action)
        anchor = self.geometry().topLeft()
        if collapsed:
            self._expanded_height = self.height()
            self.list_widget.hide()
            self.layout().activate()   # 先让布局排除已隐藏的列表，最小高度约束随之收紧
            self.resize(self.width(), self.title_bar_height())
        else:
            self.list_widget.show()
            self.layout().activate()
            height = self._expanded_height or self._init_size[1]
            self.resize(self.width(),
                        max(MIN_WIDGET_H, min(MAX_WIDGET_H, int(height))))
        self._clamp_into_screens(anchor)
        self.update()                     # 重绘（收起时不画标题分隔线）
        if notify and self.on_collapse_changed is not None:
            self.on_collapse_changed(self, collapsed)

    def _apply_snap(self, pos, peers):
        """把拖动中的目标位置吸附到其它格子边缘；返回 (新位置, 对齐指示线)。

        对齐规则：左缘对齐、右缘对齐、上缘对齐、下缘对齐（阈值 SNAP_DISTANCE）；
        指示线为全局坐标的细长 QRect，交给 GuideOverlay 绘制。
        """
        guides = []
        width, height = self.width(), self.height()
        for rect in peers:
            if abs(pos.x() - rect.x()) <= SNAP_DISTANCE:            # 左缘对齐
                pos.setX(rect.x())
                top = min(pos.y(), rect.y())
                bottom = max(pos.y() + height, rect.y() + rect.height())
                guides.append(QRect(rect.x(), top, 1, bottom - top))
            elif abs(pos.x() + width - rect.x() - rect.width()) <= SNAP_DISTANCE:
                pos.setX(rect.x() + rect.width() - width)           # 右缘对齐
                top = min(pos.y(), rect.y())
                bottom = max(pos.y() + height, rect.y() + rect.height())
                guides.append(QRect(pos.x() + width, top, 1, bottom - top))
            if abs(pos.y() - rect.y()) <= SNAP_DISTANCE:            # 上缘对齐
                pos.setY(rect.y())
                left = min(pos.x(), rect.x())
                right = max(pos.x() + width, rect.x() + rect.width())
                guides.append(QRect(left, rect.y(), right - left, 1))
            elif abs(pos.y() + height - rect.y() - rect.height()) <= SNAP_DISTANCE:
                pos.setY(rect.y() + rect.height() - height)         # 下缘对齐
                left = min(pos.x(), rect.x())
                right = max(pos.x() + width, rect.x() + rect.width())
                guides.append(QRect(left, pos.y() + height, right - left, 1))
        return pos, guides

    def _show_guides(self, lines):
        """显示对齐指示线（通过外部覆盖层）。"""
        if self.guide_show is not None:
            self.guide_show(lines)

    def _hide_guides(self):
        """隐藏对齐指示线。"""
        if self.guide_hide is not None:
            self.guide_hide()

    def _clamp_into_screens(self, anchor=None) -> bool:
        """临时限制窗口可见范围。"""
        rect = QRect(self.x(), self.y(), self.width(), self.height())
        screens = current_screen_rects()
        anchored = next((area for area in screens if anchor is not None and area.contains(anchor)), None)
        clamped = clamp_rect_to_screens(rect, [anchored] if anchored is not None else screens)
        if clamped == rect:
            return False
        self.setGeometry(clamped)
        return True

    def _clamp_size(self, size):
        """把尺寸记忆解析并钳制到允许范围；无效时返回默认尺寸。"""
        try:
            width = max(MIN_WIDGET_W, min(MAX_WIDGET_W, int(size[0])))
            height = max(MIN_WIDGET_H, min(MAX_WIDGET_H, int(size[1])))
            return width, height
        except (TypeError, ValueError, IndexError):
            return WIDGET_WIDTH, WIDGET_HEIGHT

    def _apply_window_size(self, width: int, height: int):
        """应用窗口宽高（右/下边缘拖拽调整；内容自动重排、不缩放图标）。"""
        width = max(MIN_WIDGET_W, min(MAX_WIDGET_W, int(width)))
        height = max(MIN_WIDGET_H, min(MAX_WIDGET_H, int(height)))
        self.resize(width, height)

    def _edge_at(self, pos):
        """返回上下左右边缘/角落热区名称；不在热区内时返回 None。"""
        if self._layout_locked or not self._resizable or self._collapsed:
            return None                    # 扁平搜索条 / 收起形态：不允许拖边缘改尺寸
        at_left = pos.x() < RESIZE_EDGE
        at_right = pos.x() >= self.width() - RESIZE_EDGE
        at_top = pos.y() < RESIZE_EDGE
        at_bottom = pos.y() >= self.height() - RESIZE_EDGE
        horizontal = "left" if at_left else ("right" if at_right else "")
        vertical = "top" if at_top else ("bottom" if at_bottom else "")
        if horizontal and vertical:
            return f"{vertical}-{horizontal}"    # 例如 bottom-right / top-left
        return horizontal or vertical or None

    def _resize_geometry(self, edge, start, delta, peers):
        """按拖拽的边缘与位移计算新几何（含四边吸附）；返回 (x, y, w, h, 指示线)。

        支持八方向：left/right/top/bottom 及四个角；左/上边缘拖动会同时移动位置。
        拖动中的边缘与其它格子对应边缘（左/右缘、上/下缘）相差 ≤ SNAP_DISTANCE
        时吸附并生成对齐指示线。
        """
        x0, y0, width0, height0 = start
        left, top = x0, y0
        width, height = width0, height0
        if "right" in edge:
            width = width0 + delta.x()
        elif "left" in edge:
            width = width0 - delta.x()
        if "bottom" in edge:
            height = height0 + delta.y()
        elif "top" in edge:
            height = height0 - delta.y()
        width = max(MIN_WIDGET_W, min(MAX_WIDGET_W, width))
        height = max(MIN_WIDGET_H, min(MAX_WIDGET_H, height))
        if "left" in edge:
            left = x0 + (width0 - width)
        if "top" in edge:
            top = y0 + (height0 - height)

        guides = []
        for rect in peers or []:
            x_edges = (rect.x(), rect.x() + rect.width())
            y_edges = (rect.y(), rect.y() + rect.height())
            # 吸附只改"被拖动的那条边"，对边必须钉住：
            # 拖右缘时 left 不动、只改 width；拖下缘时 top 不动、只改 height。
            # （若反过来改 left/top，用户会看到对面的边跟着一起动，很反常。）
            if "left" in edge:
                for edge_x in x_edges:
                    if abs(left - edge_x) <= SNAP_DISTANCE:
                        left = edge_x
                        guide_top = min(top, rect.y())
                        guide_bottom = max(top + height, rect.y() + rect.height())
                        guides.append(QRect(edge_x, guide_top, 1,
                                            guide_bottom - guide_top))
                        break
            if "right" in edge:
                for edge_x in x_edges:
                    if abs(left + width - edge_x) <= SNAP_DISTANCE:
                        width = max(MIN_WIDGET_W, edge_x - left)
                        guide_top = min(top, rect.y())
                        guide_bottom = max(top + height, rect.y() + rect.height())
                        guides.append(QRect(edge_x, guide_top, 1,
                                            guide_bottom - guide_top))
                        break
            if "top" in edge:
                for edge_y in y_edges:
                    if abs(top - edge_y) <= SNAP_DISTANCE:
                        top = edge_y
                        guide_left = min(left, rect.x())
                        guide_right = max(left + width, rect.x() + rect.width())
                        guides.append(QRect(guide_left, edge_y,
                                            guide_right - guide_left, 1))
                        break
            if "bottom" in edge:
                for edge_y in y_edges:
                    if abs(top + height - edge_y) <= SNAP_DISTANCE:
                        height = max(MIN_WIDGET_H, edge_y - top)
                        guide_left = min(left, rect.x())
                        guide_right = max(left + width, rect.x() + rect.width())
                        guides.append(QRect(guide_left, edge_y,
                                            guide_right - guide_left, 1))
                        break
        return (left, top, width, height), guides

    def _emit_size(self):
        """尺寸防抖到期：把当前窗口宽高上报给回调（持久化）。

        收起形态的高度是临时的，不上报，避免覆盖展开时的尺寸记忆。
        """
        if self._collapsed:
            return
        self.remember_layout_size()
        if self.on_size_changed is not None:
            self.on_size_changed(self)

    def showEvent(self, event):
        """首次显示后位置即视为有效，之后的移动才需要记忆。"""
        super().showEvent(event)
        self._clamp_into_screens()
        self._position_ready = True

    def hideEvent(self, event):
        """隐藏时结束尚未完成的拖动或缩放。"""
        self.cancel_layout_edit()
        self._hide_guides()
        super().hideEvent(event)

    def _emit_position(self):
        """防抖到期：把当前窗口位置上报给回调（保存进配置）。"""
        if self._position_ready and self.on_position_changed is not None:
            self.on_position_changed(self)

    # ---------- 预览方式 ----------

    def set_preview(self, icons: bool):
        """切换预览方式并重建列表：True=图标视图，False=紧凑列表。"""
        self.preview_icons = icons
        self._apply_view_mode()
        self.refresh()

    def _apply_view_mode(self):
        """按当前预览方式与缩放档位设置列表视图参数。"""
        self._guide_active = False         # 网格/紧凑布局覆盖引导布局
        if self.preview_icons:
            self.list_widget.setStyleSheet(LIST_QSS)
            self.list_widget.setViewMode(QListView.IconMode)
            self._icon_delegate.set_metrics(self._icon_px)
            self.list_widget.setItemDelegate(self._icon_delegate)
            self.list_widget.setIconSize(QSize(self._icon_px, self._icon_px))
            self.list_widget.setGridSize(QSize(self._cell_w, self._cell_h))
            self.list_widget.setWordWrap(True)
            self.list_widget.setResizeMode(QListView.Adjust)
            self.list_widget.setLayoutMode(QListView.Batched)  # 分批绘制更省资源
            self.list_widget.setBatchSize(50)
            self.list_widget.setUniformItemSizes(True)         # 单元格等高等宽，布局更整齐
        else:
            self.list_widget.setStyleSheet(COMPACT_LIST_QSS)   # 行距更松弛
            self.list_widget.setViewMode(QListView.ListMode)
            self.list_widget.setItemDelegate(self._list_delegate)
            self.list_widget.setGridSize(QSize())              # 恢复默认行高
            self.list_widget.setWordWrap(False)
            self.list_widget.setUniformItemSizes(False)
            self.list_widget.setIconSize(QSize(COMPACT_ICON_PX, COMPACT_ICON_PX))
        if self._is_empty:                 # 空状态：网格/紧凑行都会挤坏引导文字
            self._apply_guide_layout()     # 改走单列宽行（保留 gridSize 供缩放档位使用）

    def _apply_guide_layout(self):
        """空状态引导布局：换成单列宽行，避免引导文字被图标网格挤成竖排。

        图标视图的单元格仅 76px 宽，长句会被强行折成 3~4 行竖排，观感破相；
        改为列表模式后文字占满整行宽度，可正常换行显示。
        只调整视图模式与换行策略，**刻意不动 gridSize/iconSize**：
        网格尺寸是缩放档位的持久化依据，缩放切换与测试断言都依赖它保持不变。
        """
        if self._guide_active:                            # 已在引导布局：无需重复设置
            return
        self._guide_active = True
        self.list_widget.setViewMode(QListView.ListMode)
        self.list_widget.setItemDelegate(self._list_delegate)  # 引导文字走单列默认委托
        self.list_widget.setWordWrap(True)               # 单列宽行：长提示可正常换行
        self.list_widget.setUniformItemSizes(False)      # 引导条目高度按内容自适应

    # ---------- 尺寸缩放（Ctrl+滚轮） ----------

    def _apply_scale(self, scale: float):
        """按缩放比应用图标/列宽与字号（窗口尺寸不变，内容自动重排；不刷新列表）。"""
        geo = scale_geometry(scale)
        self.scale = geo["scale"]
        self._icon_px = geo["icon"]
        self._cell_w = geo["cell_w"]
        self._cell_h = geo["cell_h"]
        self.title_label.setFont(
            QFont(theme.FONT_FAMILY, geo["title_pt"], QFont.DemiBold))
        self.count_label.setFont(QFont(theme.FONT_FAMILY, geo["small_pt"]))
        self.open_btn.setFont(QFont(theme.FONT_FAMILY, geo["open_pt"]))
        self.list_widget.setFont(QFont(theme.FONT_FAMILY, geo["item_pt"]))
        self._apply_view_mode()

    def _zoom(self, direction: int):
        """按档位放大/缩小：direction=+1 加大、-1 减小；到顶/到底时无动作。"""
        index = min(range(len(SCALE_LEVELS)),
                    key=lambda i: abs(SCALE_LEVELS[i] - self.scale))
        new_index = max(0, min(len(SCALE_LEVELS) - 1, index + direction))
        if new_index == index:
            return
        self._apply_scale(SCALE_LEVELS[new_index])
        self.refresh()
        if self.on_zoom_changed is not None:
            self.on_zoom_changed(self, self.scale)

    def wheelEvent(self, event):
        """Ctrl+滚轮缩放格子（标题栏等空白区域同样生效）。"""
        if event.modifiers() & Qt.ControlModifier:
            self._zoom(1 if event.angleDelta().y() > 0 else -1)
            event.accept()
            return
        super().wheelEvent(event)

    def _show_preview_menu(self, menu: QMenu):
        """向右键菜单追加"预览方式"子菜单（单选互斥）。"""
        sub = menu.addMenu("预览方式")
        group = QActionGroup(sub)
        act_icons = QAction("图标视图", sub, checkable=True)
        act_text = QAction("紧凑列表", sub, checkable=True)
        act_icons.setChecked(self.preview_icons)
        act_text.setChecked(not self.preview_icons)
        group.addAction(act_icons)
        group.addAction(act_text)
        act_icons.triggered.connect(lambda: self._switch_preview(True))
        act_text.triggered.connect(lambda: self._switch_preview(False))
        sub.addAction(act_icons)
        sub.addAction(act_text)

    def _switch_preview(self, icons: bool):
        """切换本格子预览方式并通知外部持久化（只影响本格子）。"""
        if icons == self.preview_icons:
            return
        self.set_preview(icons)
        if self.on_preview_changed is not None:
            self.on_preview_changed(self, icons)

    # ---------- 文件列表 ----------

    def refresh(self):
        """重新读取收纳文件夹内容并刷新列表（最新放入的条目排在最前）。

        排序规则：按"新近程度"（mtime / 创建时间的较大值）倒序；时间相同的
        文件夹优先、再按名称不区分大小写。这样拖入/整理进来的新文件直接出现在
        第一行，而不是被文件名排到列表末尾、需要往下翻才能看到。
        """
        # 构建期间暂停重绘：200 个条目逐个 addItem 时避免整列表反复刷新。
        self.list_widget.setUpdatesEnabled(False)
        try:
            self.list_widget.clear()
            self._thumb_items.clear()      # 列表已重建：旧的待回填条目全部作废
            entries = []
            try:
                # 单次目录遍历同时拿到名称/类型/时间/完整路径，避免逐项再 stat。
                with os.scandir(self.folder) as scan:
                    for entry in scan:
                        try:
                            info = entry.stat()
                            is_dir = stat.S_ISDIR(info.st_mode)
                        except OSError:
                            info = None
                            is_dir = False
                        entries.append((
                            entry_recency_ns(info),      # 新近程度（越大越靠前）
                            0 if is_dir else 1,          # 同一时间：文件夹在前
                            entry.name,
                            entry.path,
                            info,                        # stat 快照：图标管线复用，省重复磁盘访问
                        ))
            except OSError:
                pass
            entries.sort(key=lambda item: (-item[0], item[1], item[2].casefold()))
            total = len(entries)
            self._update_count_label(total)
            was_empty = self._is_empty        # 记录刷新前状态：由空转非空需恢复布局
            self._is_empty = (total == 0)

            if total == 0:                    # 空状态引导：主提示 + 可发现性提示
                main_tip = QListWidgetItem("拖入文件或文件夹即可收纳")
                main_tip.setFlags(Qt.NoItemFlags)
                main_tip.setTextAlignment(Qt.AlignCenter)
                main_tip.setForeground(QBrush(QColor(theme.PALETTE["ink_soft"])))
                self.list_widget.addItem(main_tip)
                hint = QListWidgetItem("右键空白处：新建 / 映射 / 预览方式")
                hint.setFlags(Qt.NoItemFlags)
                hint.setTextAlignment(Qt.AlignCenter)
                hint.setForeground(QBrush(QColor(COLOR_TEXT_FAINT)))
                self.list_widget.addItem(hint)
                self._apply_guide_layout()    # 切单列宽行：引导文字不被网格挤成竖排
                return

            if was_empty:                     # 由空转非空：撤销引导布局，回到预览方式
                self._apply_view_mode()
            shown = entries[:MAX_LIST_ITEMS]
            for _stamp, is_file_flag, name, full, info in shown:
                item = QListWidgetItem(name)
                item.setData(Qt.UserRole, full)   # 完整路径存 UserRole
                item.setToolTip(format_entry_tooltip(
                    name, full, info, is_dir=(is_file_flag == 0)))
                if self.preview_icons:
                    item.setTextAlignment(Qt.AlignHCenter)
                else:
                    item.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
                self._set_item_icon(item, full, info)   # 图片走缩略图，其余走系统图标
                self.list_widget.addItem(item)
            if total > MAX_LIST_ITEMS:        # 超出上限时显示提示占位条目
                tip = QListWidgetItem(
                    f"… 共 {total} 项，点右上角\"打开\"查看全部")
                tip.setFlags(Qt.NoItemFlags)  # 不可选中/双击
                self.list_widget.addItem(tip)
        finally:
            self.list_widget.setUpdatesEnabled(True)
            self.list_widget.viewport().update()

    def _set_item_icon(self, item: QListWidgetItem, path: str, info=None):
        """给条目设置图标：图片显示内容缩略图，其余显示 Windows 系统图标。

        缩略图解码在后台线程：首次遇到某张图时先放系统图标占位，解码完成后
        经 _on_thumb_ready 回填（命中缓存则立即显示）；非图片直接走 get_file_icon。
        :param info: scandir 的 stat 快照（体积/修改时间）；传进来可让缩略图
            准入、缓存键与图标缓存键全部复用，省掉每条目最多 3 次重复 stat。
        """
        size = self._icon_px if self.preview_icons else COMPACT_ICON_PX
        file_size = getattr(info, "st_size", None)
        mtime = getattr(info, "st_mtime", None)
        if is_thumbnailable(path, file_size):
            image = get_thumbnail_service().get(path, size, mtime)
            if image is not None:
                item.setIcon(QIcon(QPixmap.fromImage(image)))
                return
            self._thumb_items[(path, size)] = item    # 等待后台解码回填
        icon = get_file_icon(path, mtime)        # 白页修复 + Shell 兜底 + 缓存
        if not icon.isNull():
            item.setIcon(icon)

    def _on_thumb_ready(self, path: str, size: int, image: QImage):
        """缩略图后台解码完成：回填对应条目的图标（列表已重建则忽略）。"""
        item = self._thumb_items.get((path, size))
        if item is None or image.isNull():
            return
        item.setIcon(QIcon(QPixmap.fromImage(image)))

    def closeEvent(self, event):
        """关闭窗口时断开缩略图服务连接，避免全局服务无限累积失效回调。"""
        try:
            get_thumbnail_service().ready.disconnect(self._thumb_slot)
        except (RuntimeError, TypeError):
            pass                               # 未连接或已断开：静默忽略
        super().closeEvent(event)

    def _update_count_label(self, total=None):
        """更新标题旁的数量标签。"""
        if total is not None:
            self._item_total = total
        if self._item_total:
            self.count_label.setText(f"{self._item_total} 项")
        else:
            self.count_label.setText("")

    def _open_item(self, item):
        """双击列表项：用系统默认程序打开文件或文件夹。"""
        path = item.data(Qt.UserRole)
        if path and not open_in_shell(path):
            self.refresh()          # 文件已被外部删除/占用：立即刷新掉失效条目

    def _open_paths(self, paths):
        """键盘 Enter 打开选中的文件/文件夹（单次最多打开 10 项防误触）。"""
        failed = False
        for path in [p for p in paths if p][:10]:
            if not open_in_shell(path):
                failed = True
        if failed:
            self.refresh()

    def _paste_files(self):
        """粘贴剪贴板文件到当前格子。"""
        if self.on_paste_files is not None:
            self.on_paste_files(self)

    def _copy_files(self, paths):
        """把选中的真实文件复制到系统剪贴板（支持粘贴到资源管理器或其它格子）。"""
        valid = [p for p in paths if p]
        if not valid:
            return
        if self.on_copy_files is not None:
            self.on_copy_files(valid, self)
        else:
            set_system_file_clipboard(valid, cut=False)

    def _open_folder(self, _event):
        """点击"打开"：在资源管理器中打开本格子的收纳文件夹。"""
        try:
            os.makedirs(self.folder, exist_ok=True)
            open_in_shell(self.folder)
        except OSError as exc:
            QMessageBox.warning(self, "无法打开文件夹", str(exc))

    def _show_menu(self, pos):
        """右键菜单：条目操作 / 粘贴 / 外观 / 格子管理 / 刷新 五个分区。

        按使用频率分组：常用文件操作在前，格子管理在后，分隔线区分区块。
        """
        self._build_menu(pos).exec(self.list_widget.mapToGlobal(pos))

    def _build_menu(self, pos) -> QMenu:
        """构建右键菜单（拆分出来便于单元测试，不进入事件循环）。"""
        item = self.list_widget.itemAt(pos)
        if item is not None and not (item.flags() & Qt.ItemIsEnabled):
            item = None                       # 空状态/上限提示条目：不参与条目菜单
        if item is not None and not item.isSelected():
            self.list_widget.clearSelection()
            item.setSelected(True)            # 右键未选中条目时先选中它（支持多选批量操作）
        menu = QMenu(self)
        # 右键菜单沿用全局玻璃配色：深底 + 浅白边 + 强调色选中块
        menu.setStyleSheet(theme.MENU_QSS)
        if item is not None:
            path = item.data(Qt.UserRole)
            menu.addAction("打开", lambda: open_in_shell(path))
            menu.addAction("打开所在位置", lambda: reveal_in_shell(path))
            paths = [it.data(Qt.UserRole) for it in self.list_widget.selectedItems()
                     if it.flags() & Qt.ItemIsEnabled and it.data(Qt.UserRole)]
            suffix = f"（{len(paths)} 项）" if len(paths) > 1 else ""
            # 重命名：与资源管理器一致，一次只处理一项（多项时置灰）
            act_rename_item = menu.addAction(
                "重命名（F2）", lambda: self._rename_paths(paths))
            act_rename_item.setEnabled(len(paths) == 1)
            if len(paths) != 1:
                act_rename_item.setToolTip("一次只能重命名一项")
            menu.addSeparator()
            menu.addAction(f"复制{suffix}（Ctrl+C）",
                           lambda: self._copy_files(paths))
            menu.addAction(f"剪切{suffix}（Ctrl+X）",
                           lambda: self._cut_paths(paths))
            menu.addAction(f"复制路径{suffix}", lambda: self._copy_paths(paths))
            menu.addAction(f"删除到回收站{suffix}",
                           lambda: self._delete_paths(paths))
            menu.addSeparator()
        clip_count = self.clipboard_count() if self.clipboard_count else 0
        if clip_count == 0:
            sys_paths, _is_cut = read_system_file_clipboard()
            clip_count = len(sys_paths)
        act_paste = menu.addAction(
            f"粘贴（{clip_count} 项）" if clip_count else "粘贴（无内容）",
            self._paste_files)
        act_paste.setEnabled(clip_count > 0)
        if clip_count == 0:
            act_paste.setToolTip("先在格子或资源管理器中复制/剪切文件（Ctrl+C / Ctrl+X）")
        menu.addSeparator()
        menu.addAction("打开文件夹", self._open_folder)
        if not self._bar_mode:              # 扁平搜索条固定单列显示，无需预览方式
            self._show_preview_menu(menu)
        tidy = menu.addAction("整齐排列全部格子",
                              lambda: self.on_tidy_layout() if self.on_tidy_layout else None)
        tidy.setEnabled(not self._layout_locked)
        if not self._bar_mode:
            menu.addAction("展开格子" if self._collapsed else "收起格子",
                           lambda: self.set_collapsed(not self._collapsed))
        menu.addSeparator()
        act_rename = menu.addAction("重命名格子…")
        if self.grid_key == SEARCH_GRID_TITLE:
            act_rename.setEnabled(False)
            act_rename.setToolTip("搜索格子不可重命名")
        else:
            # 内置分类同样可改名：只改显示名，分类键与文件夹保持不变
            act_rename.triggered.connect(
                lambda: self.on_rename_grid(self) if self.on_rename_grid else None)
        menu.addAction("新建格子…",
                       lambda: self.on_new_grid(self) if self.on_new_grid else None)
        menu.addAction("映射文件夹…",
                       lambda: self.on_map_folder(self) if self.on_map_folder else None)
        act_delete = menu.addAction("删除此格子")
        act_delete.triggered.connect(
            lambda: self.on_delete_grid(self) if self.on_delete_grid else None)
        menu.addSeparator()
        menu.addAction("一键整理桌面",
                       lambda: self.on_organize_desktop()
                       if self.on_organize_desktop else None)
        menu.addAction("刷新", self.refresh)
        return menu

    def _copy_paths(self, paths):
        """把条目的完整路径复制到剪贴板。"""
        QApplication.clipboard().setText("\n".join(p for p in paths if p))

    def _cut_paths(self, paths):
        """把选中条目交给外部剪切（用于跨格子粘贴移动）。"""
        if self.on_cut_files is not None:
            self.on_cut_files([p for p in paths if p], self)

    def _delete_paths(self, paths):
        """把选中条目删除到回收站（确认后执行，可在资源管理器恢复）。"""
        paths = [p for p in paths if p]
        if not paths:
            return
        names = "、".join(os.path.basename(p) for p in paths[:3])
        if len(paths) > 3:
            names += f" 等 {len(paths)} 项"
        answer = QMessageBox.question(
            self, "删除到回收站",
            f"确定把 {names} 删除到回收站吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer != QMessageBox.Yes:
            return
        for path in paths:
            move_to_recycle_bin(path)
        self.refresh()

    def _rename_paths(self, paths):
        """就地重命名选中的文件/文件夹（与资源管理器一致：一次只能一项）。

        名称非法、目标已存在、被占用等情况弹窗提示；**绝不覆盖**已有文件。
        """
        paths = [p for p in paths if p]
        if len(paths) != 1:
            QMessageBox.information(self, "重命名", "一次只能重命名一项。")
            return
        path = paths[0]
        old_name = os.path.basename(path)
        new_name, ok = QInputDialog.getText(
            self, "重命名", "新名称：", text=old_name)
        if not ok:
            return
        new_name = new_name.strip()
        if not new_name or new_name == old_name:
            return                       # 未改动：不碰文件系统
        try:
            rename_entry(path, new_name)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "无法重命名", str(exc))
            return
        self.refresh()                   # 名称已变：重建列表显示新名字

    # ---------- 文件/文件夹拖入 ----------

    def dragEnterEvent(self, event):
        """有文件拖入时接受并高亮边框（从本格子拖出的除外）。"""
        if event.source() is self.list_widget:
            event.ignore()
            return
        if event.mimeData().hasUrls():
            self._drag_active = True
            self.update()
            event.acceptProposedAction()

    def dragMoveEvent(self, event):
        """拖拽在格子内移动时持续接受，确保 dropEvent 正常触发。"""
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dragLeaveEvent(self, event):
        """拖拽离开格子：取消高亮。"""
        self._drag_active = False
        self.update()
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        """拖放完成：收集本地路径交给回调处理。"""
        self._drag_active = False
        self.update()
        paths = []
        for url in event.mimeData().urls():
            local = url.toLocalFile()
            if local and os.path.exists(local):
                paths.append(local)
        if paths:
            event.acceptProposedAction()
            if self.on_drop is not None:
                self.on_drop(paths, self)


class SearchWidget(FileWidget):
    """桌面搜索条：平时只有"一个搜索框"的高度，输入关键词后向下展开结果。

    - 输入防抖 300ms；支持拼音搜索（organizer.search_storage 内置）；
    - 配 search_service 时搜索在后台线程执行，结果经序号+关键词双重校验回填；
      未配置 service 时退化为前台同步搜索（保持旧行为，便于测试兜底）；
    - 关键词为空或没有结果时自动收起，重新变回"只有一个搜索框"的扁平形态；
    - 结果固定用单列列表显示（行高可预测，便于据此计算展开高度）；
    - 只保留拖动与位置记忆（键名固定为"搜索"），不允许拖边缘改尺寸。
    """

    def __init__(self, on_search, *args, **kwargs):
        self._on_search = on_search        # 同步搜索入口（降级/测试用）
        self._service = kwargs.pop("search_service", None)
        self._search_ready = False
        self._search_seq = 0               # 最近一次提交给后台的请求序号
        self._result_rows = 0              # 当前展开显示的结果行数（决定窗口高度）
        super().__init__(*args, **kwargs)
        self._bar_mode = True              # 扁平形态：不画标题分隔线
        self._resizable = False            # 扁平搜索条：不允许拖边缘调整尺寸
        # 扁平化外观：隐藏标题栏、计数与"打开"按钮，只留输入框
        self.title_label.hide()
        self.accent_bar.hide()
        self.count_label.hide()
        self.open_btn.hide()
        self.collapse_btn.hide()
        self.layout().setContentsMargins(8, 6, 8, 6)
        self.setAcceptDrops(False)         # 搜索条不接受拖入
        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("搜索收纳库（拼音，↑↓选 / Enter开 / Esc收）")
        self.search_edit.setClearButtonEnabled(True)   # 一键清空关键词，收起结果
        self.search_edit.setStyleSheet(SEARCH_EDIT_QSS)
        self.search_edit.installEventFilter(self)
        self.list_widget.installEventFilter(self)
        self.layout().insertWidget(1, self.search_edit)   # 输入框放在标题栏与列表之间
        self.layout().setStretch(1, 0)     # 输入框只占自身高度，不参与纵向拉伸
        self.layout().setStretch(2, 1)     # 结果列表吃掉展开出来的空间
        if self._service is not None:
            self._service.results_ready.connect(self._on_results)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.timeout.connect(self._run_search)
        self.search_edit.textChanged.connect(
            lambda _text: self._search_timer.start(300))
        self._search_ready = True
        self._apply_bar_height()           # 初始态：无结果，只有搜索框高度
        self.refresh()

    def _apply_window_size(self, width: int, height: int):
        """扁平搜索条：高度由"搜索框 + 结果行数"决定，不走通用尺寸记忆与钳制。"""
        self.resize(SEARCH_BAR_WIDTH, SEARCH_BAR_HEIGHT)

    def set_preview(self, icons: bool):
        """搜索条固定用单列列表展示结果：忽略"图标视图"，避免结果被排成网格。"""
        super().set_preview(False)

    def _bar_base_height(self) -> int:
        """纯搜索条的高度 = 上下边距 + 输入框的自然高度。"""
        margins = self.layout().contentsMargins()
        return (margins.top() + margins.bottom()
                + self.search_edit.sizeHint().height())

    def _apply_bar_height(self):
        """按结果行数决定窗口高度：无结果=只有搜索框，有结果=向下展开显示结果。"""
        anchor = self.geometry().topLeft()
        rows = min(self._result_rows, SEARCH_RESULT_MAX_ROWS)
        if rows <= 0:                      # 无结果：收起列表，只剩输入框
            self.list_widget.hide()
            height = self._bar_base_height()
        else:
            self.list_widget.show()
            row_h = self.list_widget.sizeHintForRow(0)
            if row_h <= 0:                 # 列表尚未布局：用估算行高兜底
                row_h = SEARCH_RESULT_ROW_H
            margins = self.layout().contentsMargins()
            height = (self._bar_base_height() + self.layout().spacing()
                      + rows * row_h + margins.bottom())
        self._bar_height = height
        if self.height() != height:
            self.resize(self.width(), height)
        self._clamp_into_screens(anchor)

    def _set_result_rows(self, rows: int):
        """更新结果行数并据此调整窗口高度（0 = 收起为纯搜索条）。"""
        self._result_rows = max(0, int(rows))
        self._apply_bar_height()

    def refresh(self):
        """刷新 = 用当前关键词重跑搜索（存储变动/重建格子时自动保持最新）。"""
        if not getattr(self, "_search_ready", False):
            self.list_widget.clear()
            return
        self._run_search()

    def _run_search(self):
        """执行搜索并填充结果（有后台服务时改为提交请求，结果回来再展开）。"""
        keyword = self.search_edit.text().strip()
        self.list_widget.clear()
        self._thumb_items.clear()
        # count_label 在扁平形态下已隐藏，不再写入（结果数以展开行数直接可见）
        if not keyword:                      # 关键词为空：收起结果区（只剩搜索框）
            self._set_result_rows(0)
            return
        if self._service is not None:
            self._search_seq = self._service.start(keyword, MAX_LIST_ITEMS)
            self._set_result_rows(0)         # 搜索中：先收起，结果回来再展开
        else:
            self._fill_results(self._on_search(keyword) or [])

    def _on_results(self, seq: int, keyword: str, results: list):
        """后台搜索完成回填；序号或关键词不匹配（已过期）则丢弃。"""
        if seq != self._search_seq or keyword != self.search_edit.text().strip():
            return
        self._fill_results(results or [])

    def _fill_results(self, results: list):
        """把搜索结果填充到列表：固定单列、一行一条，并按结果条数展开窗口。"""
        results = results or []
        # count_label 在扁平形态下已隐藏：结果数直接体现在展开的行数上
        for category, path in results[:MAX_LIST_ITEMS]:
            name = os.path.basename(path)
            is_dir = os.path.isdir(path)
            label = f"{name} [文件夹]（{category}）" if is_dir else f"{name}（{category}）"
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, path)
            item.setToolTip(format_entry_tooltip(name, path, is_dir=is_dir))
            item.setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            icon = get_file_icon(path)
            if not icon.isNull():
                item.setIcon(icon)
            self.list_widget.addItem(item)
        if self.list_widget.count() > 0:
            self.list_widget.setCurrentRow(0)
        self._set_result_rows(min(len(results), MAX_LIST_ITEMS))

    def focus_search(self):
        """外部快捷键唤起：显示并聚焦桌面搜索条，全选已有关键词便于直接输入。"""
        self.show()
        self.raise_()
        self.activateWindow()
        self.search_edit.setFocus(Qt.ShortcutFocusReason)
        self.search_edit.selectAll()

    def _activate_current_result(self, reveal: bool = False) -> bool:
        """打开或高亮定位当前选中的搜索结果；无选中项时默认作用于第 1 条。"""
        item = self.list_widget.currentItem()
        if item is None and self.list_widget.count() > 0:
            item = self.list_widget.item(0)
        if item is None:
            return False
        path = item.data(Qt.UserRole)
        if not path:
            return False
        if reveal:
            return reveal_in_shell(path)
        return open_in_shell(path)

    def _step_selection(self, delta: int):
        """在展开的结果列表中上下移动高亮行。"""
        count = self.list_widget.count()
        if count <= 0:
            return
        row = self.list_widget.currentRow()
        if row < 0:
            next_row = 0 if delta >= 0 else count - 1
        else:
            next_row = (row + delta) % count
        self.list_widget.setCurrentRow(next_row)

    def _clear_and_collapse(self):
        """Esc 快捷收起：清空输入、立即收起结果区并释放焦点。"""
        self._search_timer.stop()
        if self.search_edit.text():
            self.search_edit.clear()
        self.list_widget.clear()
        self._set_result_rows(0)
        self.search_edit.clearFocus()

    def eventFilter(self, watched, event):
        """桌面搜索条键盘直达：↑/↓ 切换结果，Enter 打开，Ctrl+Enter 定位，Esc 收起。"""
        if watched in (self.search_edit, self.list_widget) and event.type() == QEvent.KeyPress:
            key = event.key()
            mods = event.modifiers()
            if key == Qt.Key_Escape:
                self._clear_and_collapse()
                return True
            if key == Qt.Key_Down and self.list_widget.count() > 0:
                self._step_selection(1)
                return True
            if key == Qt.Key_Up and self.list_widget.count() > 0:
                self._step_selection(-1)
                return True
            if key in (Qt.Key_Return, Qt.Key_Enter) and self.list_widget.count() > 0:
                self._activate_current_result(reveal=bool(mods & Qt.ControlModifier))
                return True
        return super().eventFilter(watched, event)
