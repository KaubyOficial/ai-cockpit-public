"""Story 8.5 (decisão 11/11): fechar a janela para o cockpit. Lógica do vigia com relógio e
Windows falsos; mais uma prova real (janela do Edge de verdade, `stop` falso)."""
import io
import os
import sys
import time

import pytest

from cockpit import __main__ as cli
from cockpit import janela, janela_watch, launcher, procs

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="janela do Edge: Windows")


class World:
    """Relógio, janelas e servidor falsos. `windows` = {tempo: hwnd|None} da janela que `find` devolve."""

    def __init__(self, *, alive_hwnds=(), found=None, server_dies_at=None, opening_until=-1):
        self.now = 0.0
        self.alive = set(alive_hwnds)        # HWNDs que `exists` aceita
        self.found = found                    # função tempo -> hwnd|None; None = nunca acha
        self.server_dies_at = server_dies_at
        self.opening_until = opening_until
        self.stopped = []
        self.iconed = []
        self.events = []                      # (tempo, ação) para os testes de reload/fechar

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        for at, action in list(self.events):
            if self.now >= at:
                self.events.remove((at, action))
                action(self)

    def find(self):
        return self.found(self.now) if self.found else None

    def exists(self, hwnd):
        return hwnd in self.alive

    def server_alive(self):
        return self.server_dies_at is None or self.now < self.server_dies_at

    def stop(self):
        self.stopped.append(self.now)

    def run(self, **kwargs):
        return janela_watch.watch(find=self.find, exists=self.exists, server_alive=self.server_alive,
                                  stop=self.stop, apply_icon=self.iconed.append,
                                  opening=lambda: self.now < self.opening_until,
                                  clock=self.clock, sleep=self.sleep, poll=1.0, grace=8.0, first_wait=30.0,
                                  **kwargs)


def test_window_closed_and_nobody_reopens_stops_the_cockpit_after_the_grace():
    w = World(alive_hwnds={10}, found=lambda t: 10 if 10 in w.alive else None)
    w.events.append((5, lambda world: world.alive.discard(10)))    # o dono fecha a janela em t=5
    assert w.run() == "parou"
    assert len(w.stopped) == 1 and 12.9 < w.stopped[0] < 15.1       # 5 s + carência de 8 s, não antes


def test_reload_or_minimise_does_not_stop_anything():
    """Recarregar/navegar/minimizar não destrói o HWND: `exists` segue verdadeiro e o vigia não age."""
    w = World(alive_hwnds={10}, found=lambda t: 10, server_dies_at=120)
    assert w.run() == "servidor-saiu"                                # só sai quando o servidor sai (parar.cmd)
    assert w.stopped == []


def test_window_recreated_inside_the_grace_is_adopted_and_nothing_stops():
    """Edge recriou a janela / `abrir.cmd` logo depois de fechar: HWND novo antes do fim da carência."""
    state = {}

    w = World(alive_hwnds={10}, server_dies_at=60)
    w.found = lambda t: state.get("new") or (10 if 10 in w.alive else None)
    w.events.append((5, lambda world: world.alive.discard(10)))
    w.events.append((8, lambda world: (world.alive.add(20), state.__setitem__("new", 20))))
    assert w.run() == "servidor-saiu" and w.stopped == []
    assert w.iconed[0] == 10 and 20 in w.iconed                       # o ícone foi reaplicado na janela nova


def test_closing_the_adopted_window_later_still_stops():
    state = {}
    w = World(alive_hwnds={10})
    w.found = lambda t: state.get("new") or (10 if 10 in w.alive else None)
    w.events.append((5, lambda world: world.alive.discard(10)))
    w.events.append((8, lambda world: (world.alive.add(20), state.__setitem__("new", 20))))
    w.events.append((30, lambda world: (world.alive.discard(20), state.__setitem__("new", None))))
    assert w.run() == "parou" and len(w.stopped) == 1 and w.stopped[0] >= 38


def test_an_open_in_progress_holds_the_stop_until_it_ends():
    w = World(alive_hwnds={10}, found=lambda t: 10 if 10 in w.alive else None, opening_until=40)
    w.events.append((5, lambda world: world.alive.discard(10)))
    assert w.run() == "parou" and w.stopped[0] >= 40                   # `open` ainda abrindo: espera


def test_server_that_is_gone_ends_the_watcher_without_stopping():
    w = World(alive_hwnds={10}, found=lambda t: 10, server_dies_at=3)
    assert w.run() == "servidor-saiu" and w.stopped == []


def test_window_that_never_shows_ends_the_watcher_without_stopping():
    w = World(found=None)
    assert w.run() == "sem-janela" and w.stopped == [] and w.iconed == []


def test_icon_is_reapplied_while_the_window_lives():
    w = World(alive_hwnds={10}, found=lambda t: 10, server_dies_at=5)
    w.run()
    assert len(w.iconed) >= 4                                            # uma vez ao achar + a cada segundo


# ---------------------------------------------------------------- ensure (lado do `open`)

def test_ensure_without_a_registered_server_never_starts_a_watcher():
    """`serve` puro / servidor de fora: sem registro, nada vigia, nada para sozinho."""
    spawned = []
    assert launcher.own_server_pid() is None                              # dados isolados: sem server.json
    assert janela_watch.ensure(5297, spawner=spawned.append) == "sem-registro" and spawned == []


def test_ensure_starts_one_watcher_per_server_and_not_two():
    spawned = []
    assert janela_watch.ensure(5297, server_pid=111, spawner=spawned.append, current_watcher=lambda: None) == "iniciado"
    assert spawned[0][-4:] == ["--port", "5297", "--server-pid", "111"] and "watch-window" in spawned[0]
    same = lambda: {"pid": 9, "server_pid": 111}  # noqa: E731
    assert janela_watch.ensure(5297, server_pid=111, spawner=spawned.append, current_watcher=same) == "ja-vigiando"
    other = lambda: {"pid": 9, "server_pid": 222}  # noqa: E731
    assert janela_watch.ensure(5297, server_pid=111, spawner=spawned.append, current_watcher=other) == "iniciado"
    assert len(spawned) == 2


def test_watcher_registry_is_exclusive_and_stale_records_are_dropped():
    me = os.getpid()
    assert janela_watch.register_watcher(111) is True
    assert janela_watch.own_watcher()["server_pid"] == 111 and janela_watch.own_watcher()["pid"] == me
    assert janela_watch.register_watcher(111) is True                    # mesmo processo: idempotente
    janela_watch.unregister_watcher()
    assert janela_watch.own_watcher() is None
    janela_watch.watch_path().write_bytes(b'{"pid": 2147483000, "created": 1, "server_pid": 5}')
    assert janela_watch.own_watcher() is None and not janela_watch.watch_path().exists()   # PID morto: descartado


def test_a_second_watcher_for_the_same_server_refuses_to_run(tmp_path):
    other = procs_alive_other_process()
    try:
        janela_watch.watch_path().parent.mkdir(parents=True, exist_ok=True)
        janela_watch.watch_path().write_bytes(
            ('{"pid": %d, "created": %d, "server_pid": 111}' % (other.pid, procs.start_time(other.pid))).encode())
        assert janela_watch.register_watcher(111, wait=0.1, poll=0.05) is False
    finally:
        other.kill()


def procs_alive_other_process():
    import subprocess
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


def test_opening_mark_expires():
    janela_watch.mark_opening(now=1000.0)
    assert janela_watch.opening_in_progress(now=1000.0 + janela_watch.OPENING_TTL - 1)
    assert not janela_watch.opening_in_progress(now=1000.0 + janela_watch.OPENING_TTL + 1)


def test_watch_window_is_an_internal_subcommand():
    args = cli.build_parser().parse_args(["watch-window", "--port", "6000", "--server-pid", "77"])
    assert (args.command, args.port, args.server_pid) == ("watch-window", 6000, 77)


def test_run_calls_the_same_down_path_and_unregisters(monkeypatch):
    """`run` = vigia real com `launcher.down` (falso aqui): o caminho de parada é o do `parar.cmd`."""
    downs = []
    monkeypatch.setattr(launcher, "own_server_pid", lambda: 111)
    monkeypatch.setattr(launcher, "down", lambda config, port, **kw: downs.append((config, port, kw)) or 0)
    monkeypatch.setattr(janela, "find_window", lambda folder=None: None)
    monkeypatch.setattr(janela_watch, "watch", lambda **kw: kw["stop"]() or "parou")
    assert janela_watch.run(5297, 111, {"cfg": 1}) == 0
    assert downs == [({"cfg": 1}, 5297, {"hidden": False, "out": downs[0][2]["out"]})]
    assert janela_watch.own_watcher() is None


# ---------------------------------------------------------------- prova real (Edge de verdade)

@windows_only
def test_real_window_close_calls_stop_and_reopen_in_grace_does_not(tmp_path, monkeypatch):
    import ctypes
    if not janela.find_edge():
        pytest.skip("sem Edge")
    profile = tmp_path / "janela"
    monkeypatch.setattr(janela, "profile_dir", lambda: profile)
    page = tmp_path / "pagina.html"
    page.write_bytes(b"<!doctype html><title>AI Cockpit</title><body>teste 8.5 vigia")
    url = page.as_uri()
    stopped = []
    out = io.StringIO()
    assert janela.open_app(url, out=out, timeout=40) == "aberta"
    hwnd = janela.find_window(profile)
    assert hwnd
    state = {"closed_at": None}

    def exists(h):
        return janela.window_exists(h)

    def stop():
        stopped.append(time.monotonic())

    clock_start = time.monotonic()
    original_sleep = time.sleep

    def sleep(seconds):
        original_sleep(seconds)
        if state["closed_at"] is None and time.monotonic() - clock_start > 3:
            ctypes.windll.user32.PostMessageW(hwnd, 0x10, 0, 0)      # WM_CLOSE nesta janela e só nela
            state["closed_at"] = time.monotonic()

    try:
        reason = janela_watch.watch(find=lambda: janela.find_window(profile), exists=exists,
                                    server_alive=lambda: True, stop=stop,
                                    apply_icon=lambda h: janela.apply_icon(h),
                                    opening=lambda: False, sleep=sleep, poll=0.5, grace=3.0, first_wait=20)
    finally:
        left = janela.find_window(profile)
        if left:
            ctypes.windll.user32.PostMessageW(left, 0x10, 0, 0)
            original_sleep(3)
    assert reason == "parou" and len(stopped) == 1
    assert stopped[0] - state["closed_at"] >= 3.0                      # respeitou a carência
    assert janela.find_window(profile) is None
