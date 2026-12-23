"""Atalho global do controle (XInput): Start + Back juntos abrem o Modo Console,
mesmo com o launcher em segundo plano (a Gamepad API do navegador só funciona com foco)."""
import ctypes
import threading
import time


class _Gamepad(ctypes.Structure):
    _fields_ = [("wButtons", ctypes.c_ushort), ("bLeftTrigger", ctypes.c_ubyte), ("bRightTrigger", ctypes.c_ubyte),
                ("sThumbLX", ctypes.c_short), ("sThumbLY", ctypes.c_short),
                ("sThumbRX", ctypes.c_short), ("sThumbRY", ctypes.c_short)]


class _State(ctypes.Structure):
    _fields_ = [("dwPacketNumber", ctypes.c_ulong), ("Gamepad", _Gamepad)]


START, BACK = 0x0010, 0x0020


def _load_dll():
    for name in ("xinput1_4.dll", "xinput1_3.dll", "xinput9_1_0.dll"):
        try:
            return ctypes.windll.LoadLibrary(name)
        except Exception:
            continue
    return None


def combo_slots(dll):
    """Start e Back precisam estar pressionados no mesmo controle."""
    active = set()
    for index in range(4):
        state = _State()
        if dll.XInputGetState(index, ctypes.byref(state)) == 0:
            if (state.Gamepad.wButtons & (START | BACK)) == (START | BACK):
                active.add(index)
    return active


def watch_combo(on_combo):
    dll = _load_dll()
    if dll is None:
        return

    def loop():
        was = set()
        while True:
            time.sleep(0.05)
            active = combo_slots(dll)
            if active - was:
                on_combo()
            was = active

    threading.Thread(target=loop, daemon=True).start()
