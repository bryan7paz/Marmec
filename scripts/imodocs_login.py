r"""Salva a sessão autenticada do IMODOCS para o pipeline reutilizar.

O portal do IMO usa Cloudflare Turnstile no login, então a automação não
consegue passar do passo da senha. Este utilitário abre um Chromium visível:
você faz o login manualmente (resolvendo o CAPTCHA), o script espera a
autenticação e grava cookies/localStorage em ``data/imodocs_state.json``
(ignorado pelo git). A partir daí ``ImodocsAdapter`` reusa a sessão.

Uso:
    .\.venv\Scripts\python.exe scripts\\imodocs_login.py

O arquivo de sessão pode ser trocado por ``IMODOCS_STORAGE_STATE``.
A sessão expira; basta rodar o script de novo quando o pipeline avisar.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.config import load_env  # noqa: E402
from crawler.spiders.adapters.imodocs import (  # noqa: E402
    DEFAULT_STORAGE_STATE,
    _storage_state_path,
)

LOGIN_URL = "https://docs.imo.org/en/LogOn"
TIMEOUT_SECONDS = 600


def _logged_in(url: str) -> bool:
    lowered = (url or "").lower()
    return not any(marker in lowered for marker in ("logon", "weblogin", "webaccounts"))


async def main() -> int:
    from playwright.async_api import async_playwright

    env = {**load_env()}
    state_path = _storage_state_path({}, env)
    if str(state_path) == DEFAULT_STORAGE_STATE:
        state_path = ROOT / DEFAULT_STORAGE_STATE

    print(f"Sessão será salva em: {state_path}")
    print("1) O navegador vai abrir na tela de login do IMODOCS.")
    print("2) Faça login normalmente (usuário, senha e o CAPTCHA).")
    print(f"3) Aguardando até {TIMEOUT_SECONDS}s a autenticação...\n")

    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=False)
        context = await browser.new_context()
        page = await context.new_page()
        try:
            await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=120000)
            deadline = time.monotonic() + TIMEOUT_SECONDS
            while time.monotonic() < deadline:
                if _logged_in(page.url):
                    break
                await asyncio.sleep(2)
            else:
                print("Tempo esgotado: login não concluído. Nada foi salvo.")
                return 1

            # Deixa o portal terminar a navegação pós-login antes de salvar
            await page.wait_for_timeout(3000)
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state = await context.storage_state(path=str(state_path))
        finally:
            await context.close()
            await browser.close()

    cookies = state.get("cookies", [])
    domains = sorted({c.get("domain", "?") for c in cookies})
    print(f"\nSessão salva: {len(cookies)} cookie(s)")
    print("Domínios:", ", ".join(domains) or "(nenhum)")
    if not any("imo.org" in d for d in domains):
        print("AVISO: nenhum cookie de imo.org — o login pode não ter sido concluído.")
        return 2
    print("\nPronto. O pipeline vai reutilizar esta sessão ao coletar IMODOCS.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
