"""Encodage des messages de contrôle scrcpy (client -> téléphone).

Format binaire vérifié sur le code source de scrcpy v5.0.1
(server/src/main/java/com/genymobile/scrcpy/control/ControlMessageReader.java).
Tous les entiers sont en big-endian.
"""
from __future__ import annotations

import struct

# Types de messages (ControlMessage.java)
TYPE_INJECT_KEYCODE = 0
TYPE_INJECT_TEXT = 1
TYPE_INJECT_TOUCH_EVENT = 2
TYPE_INJECT_SCROLL_EVENT = 3
TYPE_BACK_OR_SCREEN_ON = 4
TYPE_EXPAND_NOTIFICATION_PANEL = 5
TYPE_EXPAND_SETTINGS_PANEL = 6
TYPE_COLLAPSE_PANELS = 7
TYPE_GET_CLIPBOARD = 8
TYPE_SET_CLIPBOARD = 9
TYPE_SET_DISPLAY_POWER = 10
TYPE_ROTATE_DEVICE = 11
TYPE_START_APP = 16
TYPE_RESET_VIDEO = 17

# MotionEvent / KeyEvent actions
ACTION_DOWN = 0
ACTION_UP = 1
ACTION_MOVE = 2

# Identifiants de pointeur spéciaux (scrcpy)
POINTER_ID_MOUSE = -1
POINTER_ID_GENERIC_FINGER = -2

INJECT_TEXT_MAX_BYTES = 300

# KeyEvent meta state
META_SHIFT_ON = 0x1 | 0x40
META_ALT_ON = 0x2 | 0x10
META_CTRL_ON = 0x1000 | 0x2000
META_META_ON = 0x10000 | 0x20000

# Codes de touches Android utiles
KEYCODE_HOME = 3
KEYCODE_BACK = 4
KEYCODE_VOLUME_UP = 24
KEYCODE_VOLUME_DOWN = 25
KEYCODE_POWER = 26
KEYCODE_MENU = 82
KEYCODE_APP_SWITCH = 187


def _u16_fixed(value: float) -> int:
    value = max(0.0, min(1.0, value))
    if value >= 1.0:
        return 0xFFFF
    return int(value * 0x10000)


def _i16_fixed(value: float) -> int:
    value = max(-1.0, min(1.0, value))
    if value >= 1.0:
        return 0x7FFF
    return int(value * 0x8000)


def _clamp_u16(v: int) -> int:
    return max(0, min(0xFFFF, int(v)))


def inject_keycode(action: int, keycode: int, repeat: int = 0, metastate: int = 0) -> bytes:
    return struct.pack(">BBiii", TYPE_INJECT_KEYCODE, action, keycode, repeat, metastate)


def inject_text(text: str) -> list[bytes]:
    """Découpe le texte en messages de 300 octets max (limite côté téléphone)."""
    messages = []
    chunk = b""
    for ch in text:
        b = ch.encode("utf-8")
        if len(chunk) + len(b) > INJECT_TEXT_MAX_BYTES:
            messages.append(struct.pack(">BI", TYPE_INJECT_TEXT, len(chunk)) + chunk)
            chunk = b""
        chunk += b
    if chunk:
        messages.append(struct.pack(">BI", TYPE_INJECT_TEXT, len(chunk)) + chunk)
    return messages


def inject_touch(action: int, pointer_id: int, x: int, y: int, width: int, height: int,
                 pressure: float = 1.0, action_button: int = 0, buttons: int = 0) -> bytes:
    """Événement tactile. width/height = taille de la vidéo courante.

    Le téléphone ignore l'événement si width/height ne correspondent pas
    à la taille de la vidéo qu'il encode à ce moment-là.
    """
    if action == ACTION_UP:
        pressure = 0.0
    return struct.pack(
        ">BBqiiHHHii",
        TYPE_INJECT_TOUCH_EVENT, action, pointer_id, int(x), int(y),
        _clamp_u16(width), _clamp_u16(height), _u16_fixed(pressure), action_button, buttons,
    )


def inject_scroll(x: int, y: int, width: int, height: int, hscroll: float, vscroll: float,
                  buttons: int = 0) -> bytes:
    """hscroll / vscroll dans [-16, 16] (comme scrcpy)."""
    return struct.pack(
        ">BiiHHhhi",
        TYPE_INJECT_SCROLL_EVENT, int(x), int(y), _clamp_u16(width), _clamp_u16(height),
        _i16_fixed(hscroll / 16.0), _i16_fixed(vscroll / 16.0), buttons,
    )


def back_or_screen_on(action: int) -> bytes:
    return struct.pack(">BB", TYPE_BACK_OR_SCREEN_ON, action)


def set_display_power(on: bool) -> bytes:
    return struct.pack(">BB", TYPE_SET_DISPLAY_POWER, 1 if on else 0)


def simple(msg_type: int) -> bytes:
    return struct.pack(">B", msg_type)


def rotate_device() -> bytes:
    return simple(TYPE_ROTATE_DEVICE)


def reset_video() -> bytes:
    return simple(TYPE_RESET_VIDEO)


def expand_notification_panel() -> bytes:
    return simple(TYPE_EXPAND_NOTIFICATION_PANEL)


def collapse_panels() -> bytes:
    return simple(TYPE_COLLAPSE_PANELS)


def start_app(name: str) -> bytes:
    data = name.encode("utf-8")[:255]
    return struct.pack(">BB", TYPE_START_APP, len(data)) + data


def key_press(keycode: int) -> list[bytes]:
    return [inject_keycode(ACTION_DOWN, keycode), inject_keycode(ACTION_UP, keycode)]


# Correspondance KeyboardEvent.code (navigateur) -> KEYCODE Android.
KEYMAP: dict[str, int] = {
    "Enter": 66, "NumpadEnter": 66, "Backspace": 67, "Delete": 112, "Tab": 61,
    "Escape": 111, "Space": 62,
    "ArrowUp": 19, "ArrowDown": 20, "ArrowLeft": 21, "ArrowRight": 22,
    "Home": 122, "End": 123, "PageUp": 92, "PageDown": 93, "Insert": 124,
    "ShiftLeft": 59, "ShiftRight": 60, "ControlLeft": 113, "ControlRight": 114,
    "AltLeft": 57, "AltRight": 58,
    "Comma": 55, "Period": 56, "Minus": 69, "Equal": 70, "BracketLeft": 71,
    "BracketRight": 72, "Backslash": 73, "Semicolon": 74, "Quote": 75, "Slash": 76,
    "Backquote": 68,
}
for _i, _c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
    KEYMAP["Key" + _c] = 29 + _i
for _i in range(10):
    KEYMAP[f"Digit{_i}"] = 7 + _i
    KEYMAP[f"Numpad{_i}"] = 144 + _i
for _i in range(1, 13):
    KEYMAP[f"F{_i}"] = 130 + _i

# Noms lisibles -> KEYCODE (utilisés par l'API et le serveur MCP)
NAMED_KEYS: dict[str, int] = {
    "home": KEYCODE_HOME, "back": KEYCODE_BACK, "recents": KEYCODE_APP_SWITCH,
    "app_switch": KEYCODE_APP_SWITCH, "power": KEYCODE_POWER,
    "volume_up": KEYCODE_VOLUME_UP, "volume_down": KEYCODE_VOLUME_DOWN,
    "menu": KEYCODE_MENU, "enter": 66, "delete": 67, "backspace": 67,
    "forward_delete": 112, "tab": 61, "escape": 111, "space": 62,
    "up": 19, "down": 20, "left": 21, "right": 22, "dpad_center": 23,
    "camera": 27, "search": 84, "media_play_pause": 85, "mute": 164,
    "wakeup": 224, "sleep": 223, "brightness_up": 221, "brightness_down": 220,
}


def meta_from_flags(shift: bool = False, ctrl: bool = False, alt: bool = False, meta: bool = False) -> int:
    m = 0
    if shift:
        m |= META_SHIFT_ON
    if ctrl:
        m |= META_CTRL_ON
    if alt:
        m |= META_ALT_ON
    if meta:
        m |= META_META_ON
    return m
