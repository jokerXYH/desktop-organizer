# -*- coding: utf-8 -*-
"""全局热键解析、规范化与 Qt 按键录制辅助（纯逻辑，便于独立测试）。

支持的写法示例：
- 单功能键：F1 ~ F12（如 "F7"、"F8"、"F9"）
- 修饰键组合：Ctrl+Alt+F、Alt+F7、Ctrl+Shift+D、Win+Shift+S
- 空字符串 "" 表示禁用该快捷键
"""
from typing import Dict, Optional, Tuple

# Windows RegisterHotKey 修饰位常量
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

# 热键动作的固定顺序、配置键、默认快捷键与中文说明
HOTKEY_SPECS = (
    ("toggleWidgets", "F7", "显示 / 隐藏格子"),
    ("showPanel", "F8", "打开控制面板"),
    ("toggleGameMode", "F9", "切换游戏模式"),
    ("focusSearch", "Ctrl+Alt+F", "聚焦桌面搜索条"),
)

DEFAULT_HOTKEYS: Dict[str, str] = {key: default for key, default, _ in HOTKEY_SPECS}

# 稳定顺序的修饰键表：规范化时始终按 Ctrl -> Alt -> Shift -> Win 排列
_MOD_ORDER = (
    ("Ctrl", MOD_CONTROL),
    ("Alt", MOD_ALT),
    ("Shift", MOD_SHIFT),
    ("Win", MOD_WIN),
)

_MOD_ALIASES = {
    "ctrl": "Ctrl",
    "control": "Ctrl",
    "alt": "Alt",
    "shift": "Shift",
    "win": "Win",
    "meta": "Win",
    "super": "Win",
}

# 主键名称 -> Windows 虚拟键码（VK）
_KEY_TO_VK: Dict[str, int] = {
    **{f"F{i}": 0x6F + i for i in range(1, 13)},     # F1(0x70) .. F12(0x7B)
    **{chr(c): c for c in range(ord("A"), ord("Z") + 1)},
    **{str(d): ord(str(d)) for d in range(10)},
    "Space": 0x20,
    "Tab": 0x09,
    "Home": 0x24,
    "End": 0x23,
    "PageUp": 0x21,
    "PageDown": 0x22,
    "Insert": 0x2D,
    "Up": 0x26,
    "Down": 0x28,
    "Left": 0x25,
    "Right": 0x27,
    "`": 0xC0,
}

_KEY_ALIASES: Dict[str, str] = {
    **{name.lower(): name for name in _KEY_TO_VK},
    "pgup": "PageUp",
    "pgdown": "PageDown",
    "ins": "Insert",
    "tilde": "`",
    "quoteleft": "`",
}

# 允许不带修饰键直接全局注册的按键（仅功能键 F1~F12，避免劫持普通打字键）
_STANDALONE_KEYS = {f"F{i}" for i in range(1, 13)}


def normalize_hotkey(spec: str) -> Optional[str]:
    """把快捷键文本规范化为标准写法；空串返回 ""；非法返回 None。"""
    raw = str(spec or "").strip()
    if not raw:
        return ""
    tokens = [part.strip() for part in raw.split("+") if part.strip()]
    if not tokens:
        return ""
    mods = set()
    main_key = None
    for token in tokens:
        low = token.lower()
        if low in _MOD_ALIASES:
            mods.add(_MOD_ALIASES[low])
        elif low in _KEY_ALIASES:
            if main_key is not None:
                return None                  # 出现两个主键（如 "A+B"）非法
            main_key = _KEY_ALIASES[low]
        else:
            return None
    if main_key is None:
        return None
    if not mods and main_key not in _STANDALONE_KEYS:
        return None                          # 非功能键必须搭配修饰键
    ordered = [name for name, _flag in _MOD_ORDER if name in mods]
    ordered.append(main_key)
    return "+".join(ordered)


def parse_hotkey(spec: str) -> Optional[Tuple[int, int]]:
    """解析快捷键为 (win32_modifiers, vk_code)；禁用或非法返回 None。"""
    normalized = normalize_hotkey(spec)
    if not normalized:
        return None
    parts = normalized.split("+")
    main_key = parts[-1]
    mod_names = set(parts[:-1])
    mod_flags = MOD_NOREPEAT
    for name, flag in _MOD_ORDER:
        if name in mod_names:
            mod_flags |= flag
    return mod_flags, _KEY_TO_VK[main_key]


def sanitize_hotkeys(raw) -> Dict[str, str]:
    """清洗配置中的 hotkeys 字典：非法字段回退默认值，空串保留为禁用。"""
    result = dict(DEFAULT_HOTKEYS)
    if not isinstance(raw, dict):
        return result
    for key, default in DEFAULT_HOTKEYS.items():
        if key not in raw:
            continue
        value = raw.get(key)
        if not isinstance(value, str):
            result[key] = default
            continue
        normalized = normalize_hotkey(value)
        result[key] = default if normalized is None else normalized
    return result


def find_duplicate_hotkeys(mapping: Dict[str, str]) -> Dict[str, list]:
    """检查是否存在两个动作绑定了同一非空快捷键，返回 {快捷键: [动作键...]}。"""
    buckets: Dict[str, list] = {}
    for action_key, _default, _label in HOTKEY_SPECS:
        spec = normalize_hotkey(mapping.get(action_key, ""))
        if spec:
            buckets.setdefault(spec, []).append(action_key)
    return {spec: keys for spec, keys in buckets.items() if len(keys) > 1}


def format_qt_key(qt_key: int, qt_modifiers) -> Optional[str]:
    """把 Qt 按键事件转换为规范化快捷键字符串；忽略纯修饰键与无效键。"""
    from PySide6.QtCore import Qt

    ignored = {
        Qt.Key_Control, Qt.Key_Shift, Qt.Key_Alt, Qt.Key_Meta,
        Qt.Key_AltGr, Qt.Key_CapsLock, Qt.Key_NumLock, Qt.Key_ScrollLock,
        Qt.Key_unknown,
    }
    if qt_key in ignored:
        return None

    key_name = None
    if Qt.Key_F1 <= qt_key <= Qt.Key_F12:
        key_name = f"F{qt_key - Qt.Key_F1 + 1}"
    elif Qt.Key_A <= qt_key <= Qt.Key_Z:
        key_name = chr(ord("A") + (qt_key - Qt.Key_A))
    elif Qt.Key_0 <= qt_key <= Qt.Key_9:
        key_name = str(qt_key - Qt.Key_0)
    else:
        special = {
            Qt.Key_Space: "Space",
            Qt.Key_Tab: "Tab",
            Qt.Key_Home: "Home",
            Qt.Key_End: "End",
            Qt.Key_PageUp: "PageUp",
            Qt.Key_PageDown: "PageDown",
            Qt.Key_Insert: "Insert",
            Qt.Key_Up: "Up",
            Qt.Key_Down: "Down",
            Qt.Key_Left: "Left",
            Qt.Key_Right: "Right",
            Qt.Key_QuoteLeft: "`",
        }
        key_name = special.get(qt_key)
    if key_name is None:
        return None

    parts = []
    if qt_modifiers & Qt.ControlModifier:
        parts.append("Ctrl")
    if qt_modifiers & Qt.AltModifier:
        parts.append("Alt")
    if qt_modifiers & Qt.ShiftModifier:
        parts.append("Shift")
    if qt_modifiers & Qt.MetaModifier:
        parts.append("Win")
    parts.append(key_name)
    return normalize_hotkey("+".join(parts))
