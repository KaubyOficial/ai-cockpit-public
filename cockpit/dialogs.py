"""Caixa de mensagem do Windows para quando o cockpit roda escondido (Story 6.2).

Sem console (atalho do desktop, `scripts/oculto.vbs`) um erro impresso some. Aqui ele vira uma
janela de verdade. Módulo leve: só `ctypes`, não depende do `ai_fallback`, então funciona
mesmo com a instalação ainda incompleta. Fora do Windows cai no stderr.
"""
import sys

MB_OK = 0x0
MB_ICONERROR = 0x10
MB_ICONWARNING = 0x30
MB_ICONINFORMATION = 0x40
MB_SETFOREGROUND = 0x10000

KINDS = {"error": MB_ICONERROR, "warning": MB_ICONWARNING, "info": MB_ICONINFORMATION}


def message_box(title, text, kind="error"):
    """Mostra `text` e espera o OK. `kind`: error | warning | info. Nunca levanta."""
    if sys.platform != "win32":
        print(f"{title}: {text}", file=sys.stderr)
        return
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, str(text), str(title),
                                         MB_OK | KINDS.get(kind, MB_ICONERROR) | MB_SETFOREGROUND)
    except Exception:  # noqa: BLE001 - sem GUI disponível: o chamador já imprimiu
        print(f"{title}: {text}", file=sys.stderr)
