"""Passagem de foco do NeoSD para a janela do jogo no Windows."""
import ctypes
import logging
import ntpath
import os
import threading
import time

if os.name == "nt":
    import win32api
    import win32con as con
    import win32gui as gui
    import win32process

log = logging.getLogger("neosd.fullscreen")
SHELL = {"", "explorer.exe", "shellexperiencehost.exe", "anyfse.exe", "xboxpcapp.exe",
         "gamingapp.exe", "gamingshell.exe", "gamingfullscreenexperience.exe"}
STORES = {"steam.exe", "steamwebhelper.exe", "epicgameslauncher.exe", "epicwebhelper.exe",
          "galaxyclient.exe", "galaxyclient helper.exe", "emulatorlauncher.exe"}


def _pid(hwnd):
    return win32process.GetWindowThreadProcessId(hwnd)[1] if hwnd else 0


def _image(pid):
    if not pid:
        return ""
    try:
        handle = win32api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        try:
            buf = ctypes.create_unicode_buffer(32768)
            n = ctypes.c_ulong(len(buf))
            if ctypes.windll.kernel32.QueryFullProcessImageNameW(ctypes.c_void_p(int(handle)), 0, buf, ctypes.byref(n)):
                return ntpath.normcase(buf.value)
        finally:
            handle.Close()
    except (OSError, win32api.error):
        pass
    return ""


def foreground_app():
    return ntpath.basename(_image(_pid(gui.GetForegroundWindow())))


def _windows():
    """Janelas visíveis. Ignora diálogos, ferramentas e notificações."""
    result = {}

    def visit(hwnd, _):
        try:
            if not gui.IsWindowVisible(hwnd) or gui.GetClassName(hwnd) in ("#32770", "ConsoleWindowClass"):
                return
            if gui.GetWindowLong(hwnd, con.GWL_EXSTYLE) & (con.WS_EX_TOOLWINDOW | con.WS_EX_NOACTIVATE):
                return
            left, top, right, bottom = gui.GetWindowRect(hwnd)
            if right - left >= 300 and bottom - top >= 180:
                result[hwnd] = _pid(hwnd)
        except gui.error:  # fechou durante a enumeração
            pass

    gui.EnumWindows(visit, None)
    return result


def _target(windows, before, pid, folder, image=_image):
    """O protocolo de loja e o RetroBat podem entregar o jogo a outro processo."""
    folder = ntpath.normcase(ntpath.normpath(folder)) if folder else ""
    if not ntpath.isabs(folder) or not ntpath.splitdrive(folder)[1].strip("\\"):
        folder = ""
    for hwnd, owner in windows.items():
        if owner == os.getpid() or before.get(hwnd) == owner:
            continue
        if pid and owner == pid:
            return hwnd
        if folder:
            exe = image(owner)
            if exe.startswith(folder + "\\") and ntpath.basename(exe) not in STORES:
                return hwnd
    return None


def activate(hwnd, pulse=False):
    """Ativa sem modificar bordas, resolução ou modo gráfico do jogo."""
    u = ctypes.windll.user32
    h = ctypes.c_void_p(hwnd)
    if gui.IsIconic(hwnd):
        u.ShowWindowAsync(h, con.SW_RESTORE)
    flags = con.SWP_NOMOVE | con.SWP_NOSIZE | con.SWP_ASYNCWINDOWPOS | con.SWP_NOOWNERZORDER
    if pulse:  # só na nossa janela, ao sair da tela de carregamento do modo Xbox
        try:
            gui.SetWindowPos(hwnd, con.HWND_TOPMOST, 0, 0, 0, 0, flags)
        finally:
            gui.SetWindowPos(hwnd, con.HWND_NOTOPMOST, 0, 0, 0, 0, flags)
    gui.SetWindowPos(hwnd, con.HWND_TOP, 0, 0, 0, 0, flags)
    u.SetForegroundWindow(h)
    return gui.GetForegroundWindow() == hwnd


class GameFocus:
    def __init__(self, guard):
        self.guard = guard
        self.cancel = threading.Event()
        self.busy = False

    def prepare(self):
        """Registra as janelas antes do Popen/URI, inclusive para jogos que abrem instantaneamente."""
        if os.name != "nt" or not self.guard.is_full():
            return None
        self.cancel.set()
        self.guard.stop_boot.set()
        self.cancel = threading.Event()
        self.busy = False
        before, cancel = _windows(), self.cancel

        def started(proc, folder):
            if cancel.is_set():
                return
            pid = getattr(proc, "pid", None)
            if pid:
                ctypes.windll.user32.AllowSetForegroundWindow(pid)
                if ntpath.basename(_image(pid)) in STORES:
                    pid = None  # a janela real será do emulador
            self.busy = True
            threading.Thread(target=self._watch, args=(cancel, before, pid, folder), daemon=True,
                             name="game-focus").start()

        return started

    def _watch(self, cancel, before, pid, folder):
        guard, own = self.guard, self.guard.hwnd()
        minimized = False
        try:
            if not own:
                return
            deadline = time.monotonic() + 60
            attempts = 0
            while not cancel.wait(0.25) and guard.is_full() and time.monotonic() < deadline:
                windows = _windows()
                target = _target(windows, before, pid, folder)
                if not target:
                    continue
                front = gui.GetForegroundWindow()
                if front != target and front != own and foreground_app() not in SHELL | STORES:
                    return  # o usuário trocou de aplicativo
                if cancel.is_set() or not guard.is_full():
                    return
                if front != target:
                    attempts += 1
                    if attempts == 2 and front == own and not gui.IsIconic(own):
                        # O Windows pode negar a primeira ativação. Ceda o primeiro plano.
                        ctypes.windll.user32.ShowWindowAsync(ctypes.c_void_p(own), con.SW_MINIMIZE)
                        minimized = True
                    activate(target)
                    if cancel.wait(0.2):
                        return
                    if gui.GetForegroundWindow() != target and attempts < 5:
                        continue
                focused = gui.GetForegroundWindow() == target
                log.info("jogo pid=%s, primeiro plano=%s, tentativas=%s", windows[target], focused, attempts)
                if not focused:
                    return
                # Não dispute o foco em Alt+Tab. Aguarde a saída para devolver o launcher.
                while not cancel.wait(0.65) and guard.is_full():
                    if not gui.IsWindow(target) or _pid(target) != windows[target]:
                        break
                    if gui.GetForegroundWindow() == own:
                        return
                if cancel.wait(0.35) or not guard.is_full():
                    return
                if _target(_windows(), before, pid, folder):
                    attempts = 0
                    continue  # tela inicial trocada pela janela de renderização
                if gui.GetForegroundWindow() != own and foreground_app() in SHELL | STORES:
                    guard.front()
                return
            if not cancel.is_set():
                log.info("fim da espera pela janela do jogo (pid inicial=%s)", pid)
        except Exception:
            log.exception("transferência de foco")
        finally:
            if cancel is self.cancel:
                self.busy = False
            if minimized and not cancel.is_set() and own and gui.IsIconic(own):
                ctypes.windll.user32.ShowWindowAsync(ctypes.c_void_p(own), con.SW_SHOWNOACTIVATE)
