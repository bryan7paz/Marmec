"""IMODOCS adapter — authenticated spider for IMO documents portal."""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import time
from pathlib import Path
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from core.config import load_env, logger

from crawler.auth_session import (
    AuthenticationRequiredError,
    Cookie,
    get_session,
    register_session,
)
from crawler.spiders.base import BaseSpider, Item

DEFAULT_STORAGE_STATE = "data/imodocs_state.json"

_CAPTCHA_MARKERS = ("cf-turnstile-response", "cf-chl-widget", "turnstile-container")


def _cookies_from_state_file(path: Path) -> list[dict]:
    """Lê cookies do storage_state do Playwright (sem logar valores)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    raw = data.get("cookies") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return []
    return [c for c in raw if isinstance(c, dict)]


def _has_valid_cookie(cookies: list[dict]) -> bool:
    now = time.time()
    for raw in cookies:
        cookie = Cookie.from_dict(raw)
        if cookie is not None and not cookie.is_expired(now):
            return True
    return False


def _is_captcha_page(html: str) -> bool:
    """``True`` quando a página exibe o desafio Cloudflare Turnstile."""
    lower = (html or "").lower()
    return any(marker in lower for marker in _CAPTCHA_MARKERS)


def _storage_state_path(auth: dict, env: dict) -> Path:
    """Arquivo de sessão: ``auth.storage_state`` > ``IMODOCS_STORAGE_STATE`` > padrão."""
    raw = auth.get("storage_state") or env.get("IMODOCS_STORAGE_STATE") or DEFAULT_STORAGE_STATE
    return Path(str(raw)).expanduser()


def _selector_candidates(configured: str | None, defaults: list[str]) -> list[str]:
    """Seletores na ordem: o configurado em ``source["auth"]`` (se houver) + padrões."""
    candidates: list[str] = []
    if configured and configured.strip():
        candidates.append(configured.strip())
    for selector in defaults:
        if selector not in candidates:
            candidates.append(selector)
    return candidates


class ImodocsAdapter(BaseSpider):
    """IMODOCS-specific spider with login, pagination, and date extraction."""

    BASE_URL = "https://docs.imo.org"

    async def fetch_items(self) -> list[Item]:
        from core.browser import get_browser

        env = load_env()
        auth = self.source.get("auth", {})
        user = env.get(auth.get("user_env", "IMODOCS_USER"), "")
        password = env.get(auth.get("password_env", "IMODOCS_PASSWORD"), "")

        if not user or not password:
            raise RuntimeError(
                "Credenciais IMODOCS não configuradas. "
                "Defina IMODOCS_USER e IMODOCS_PASSWORD em config/secrets.env"
            )

        login_url = auth.get("login_url", f"{self.BASE_URL}/en/LogOn")
        state_path = _storage_state_path(auth, env)
        reusable = state_path.exists()

        async with get_browser(storage_state=state_path if reusable else None) as page:
            if reusable and await self._session_alive(page):
                logger.info("IMODOCS: sessão reutilizada de %s", state_path)
            else:
                if reusable:
                    logger.warning("IMODOCS: sessão de %s expirou; refazendo login", state_path)
                await self._login(page, login_url, user, password, auth)
                await self._save_state(page, state_path)
            items = await self._collect(page)
            await self._register_http_session(page, auth, state_path, login_url, user, password)
            return items

    async def _session_alive(self, page) -> bool:
        """Confere se a sessão salva ainda abre o portal autenticado."""
        try:
            response = await page.goto(
                f"{self.BASE_URL}/en", wait_until="domcontentloaded", timeout=60000
            )
        except Exception as exc:
            logger.warning("IMODOCS: falha ao validar sessão: %s", exc)
            return False
        if response is not None and response.status >= 400:
            logger.warning("IMODOCS: sessão inválida (HTTP %s)", response.status)
            return False
        url = (page.url or "").lower()
        if "logon" in url or "weblogin" in url or "webaccounts" in url:
            return False
        html = await page.content()
        return "txtusername" not in html.lower() and not _is_captcha_page(html)

    async def _save_state(self, page, path: Path) -> None:
        """Guarda cookies/localStorage para reutilizar a sessão autenticada."""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            await page.context.storage_state(path=str(path))
            # Best-effort: restringe leitura/escrita ao dono (POSIX; no Windows
            # o chmod ignora bits extras, mas não quebra).
            with contextlib.suppress(OSError):
                os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
            logger.info("IMODOCS: sessão salva em %s", path)
        except Exception as exc:
            logger.warning("IMODOCS: não foi possível salvar a sessão: %s", exc)

    def _make_session_refresh(
        self,
        auth: dict,
        state_path: Path,
        login_url: str,
        user: str,
        password: str,
    ):
        """Callback de renovação usado pelo downloader quando cookies expiram."""

        async def _refresh() -> list[dict]:
            # 1) O usuário pode ter renovado a sessão manualmente pelo helper.
            # Só aceita se os cookies do arquivo mudaram em relação à sessão
            # atual — senão seriam os mesmos cookies já rejeitados pelo portal.
            if state_path.exists():
                file_cookies = _cookies_from_state_file(state_path)
                current = get_session(self.BASE_URL)
                current_pairs = (
                    {(c.name, c.value) for c in current.cookies} if current is not None else set()
                )
                file_pairs = {
                    (str(c.get("name")), str(c.get("value")))
                    for c in file_cookies
                    if c.get("name") is not None
                }
                if _has_valid_cookie(file_cookies) and file_pairs != current_pairs:
                    logger.info("IMODOCS: cookies recarregados de %s", state_path)
                    return file_cookies

            # 2) Tenta revalidar/refazer login no browser (pode esbarrar no CAPTCHA).
            from core.browser import get_browser

            async with get_browser(
                storage_state=state_path if state_path.exists() else None
            ) as page:
                if not await self._session_alive(page):
                    logger.info("IMODOCS: sessão expirada; tentando novo login")
                    await self._login(page, login_url, user, password, auth)
                    await self._save_state(page, state_path)
                cookies = await page.context.cookies()
                if not cookies:
                    raise AuthenticationRequiredError(
                        "Sessão IMODOCS expirada e sem cookies após novo login. "
                        "Rode scripts/imodocs_login.py."
                    )
                return cookies

        return _refresh

    async def _register_http_session(
        self,
        page,
        auth: dict,
        state_path: Path,
        login_url: str,
        user: str,
        password: str,
    ) -> None:
        """Compartilha cookies/headers da sessão com o downloader HTTPX.

        Os cookies ficam somente em memória (``auth_session``), indexados pelo
        domínio do portal; nunca são logados.
        """
        cookies: list[dict] = []
        try:
            cookies = await page.context.cookies()
        except Exception:
            cookies = []
        if not cookies:
            cookies = _cookies_from_state_file(state_path)
        if not cookies:
            logger.warning("IMODOCS: nenhum cookie de sessão disponível para downloads")
            return
        raw_headers = auth.get("headers")
        headers = raw_headers if isinstance(raw_headers, dict) else {}
        register_session(
            self.BASE_URL,
            cookies,
            headers=headers,
            refresh=self._make_session_refresh(auth, state_path, login_url, user, password),
        )

    async def _login(self, page, login_url: str, user: str, password: str, auth: dict) -> None:
        """Login automatizado (bloqueado por CAPTCHA em muitos casos)."""
        logger.info("Fazendo login no IMODOCS...")
        response = await page.goto(login_url, wait_until="domcontentloaded", timeout=120000)
        status = response.status if response is not None else None
        if status is not None and status >= 400:
            raise RuntimeError(
                f"IMODOCS indisponível: HTTP {status} em {page.url} — "
                "o portal do IMO está fora do ar ou bloqueou o acesso"
            )

        try:
            # Wait for username field to be visible with multiple selector attempts
            username_selectors = _selector_candidates(
                auth.get("username_selector"),
                [
                    "#ctl00_cpMain_txtUsername",
                    "input[name*='Username' i]",
                    "input[id*='User' i]",
                    "input[type='text'][name*='user' i]",
                    "input[placeholder*='User' i]",
                ],
            )

            username_filled = False
            for selector in username_selectors:
                try:
                    await page.wait_for_selector(selector, state="visible", timeout=10000)
                    await page.fill(selector, user, timeout=10000)
                    username_filled = True
                    logger.info(f"Username preenchido com seletor: {selector}")
                    break
                except Exception:
                    continue

            if not username_filled:
                title = await page.title()
                logger.warning("Username não encontrado. Page title: %s. URL: %s", title, page.url)
                raise RuntimeError(
                    "Campo de username não encontrado no IMODOCS "
                    f"(título: {title!r}, URL: {page.url}). "
                    "O layout do portal mudou — ajuste auth.username_selector."
                )

            # Click "Next" button to proceed to password step
            next_selectors = _selector_candidates(
                auth.get("next_selector"),
                [
                    "#ctl00_cpMain_btnStep1",
                    "input[name*='btnStep1']",
                    "input[value='Next']",
                    "button:has-text('Next')",
                ],
            )

            next_clicked = False
            for selector in next_selectors:
                try:
                    await page.wait_for_selector(selector, state="visible", timeout=5000)
                    await page.click(selector, timeout=10000)
                    await page.wait_for_load_state("networkidle", timeout=30000)
                    next_clicked = True
                    logger.info(f"Botão Next clicado com seletor: {selector}")
                    break
                except Exception:
                    continue

            if not next_clicked:
                raise RuntimeError("Botão Next não encontrado no IMODOCS")

        except Exception as exc:
            raise RuntimeError(f"Falha no login IMODOCS (username/next): {exc}") from exc

        logger.info("Etapa 1 concluída, aguardando campo de senha...")

        # Now wait for password field
        try:
            # Wait for password field to be visible with multiple selector attempts
            password_selectors = _selector_candidates(
                auth.get("password_selector"),
                [
                    "#ctl00_cpMain_txtPassword",
                    "input[name*='Password' i]",
                    "input[id*='Password' i]",
                    "input[type='password']",
                    "input[type='password'][name*='pass' i]",
                    "input[id*='Pass' i]",
                    "input[name*='Pass' i]",
                    "input[placeholder*='Pass' i]",
                    "input[placeholder*='Senha' i]",
                    "input[placeholder*='Password' i]",
                    "input[id*='password' i]",
                    "input[name*='password' i]",
                ],
            )

            password_filled = False
            for selector in password_selectors:
                try:
                    await page.wait_for_selector(selector, state="visible", timeout=10000)
                    await page.fill(selector, password, timeout=10000)
                    password_filled = True
                    logger.info(f"Password preenchido com seletor: {selector}")
                    break
                except Exception:
                    continue

            # Strategy 2: If no selector worked, try to find ANY password input
            if not password_filled:
                logger.info("Tentando encontrar qualquer campo de senha na página...")
                try:
                    password_inputs = await page.query_selector_all("input[type='password']")
                    if password_inputs:
                        for inp in password_inputs:
                            try:
                                await inp.fill(password, timeout=10000)
                                password_filled = True
                                logger.info("Password preenchido via query_selector_all")
                                break
                            except Exception:
                                continue
                except Exception:
                    pass

            # Strategy 3: Try to find by label association
            if not password_filled:
                try:
                    labels = await page.query_selector_all("label")
                    for label in labels:
                        text = await label.inner_text()
                        if any(kw in text.lower() for kw in ["password", "senha"]):
                            for_attr = await label.get_attribute("for")
                            if for_attr:
                                inp = await page.query_selector(f"#{for_attr}")
                                if inp:
                                    await inp.fill(password, timeout=10000)
                                    password_filled = True
                                    logger.info("Password preenchido via label association")
                                    break
                except Exception:
                    pass

            # Strategy 4: Try to find by aria-label or aria-labelledby
            if not password_filled:
                try:
                    inputs = await page.query_selector_all(
                        "input[aria-label*='Password' i], input[aria-label*='Senha' i], input[aria-labelledby*='Password' i], input[aria-labelledby*='Senha' i]"
                    )
                    for inp in inputs:
                        try:
                            await inp.fill(password, timeout=10000)
                            password_filled = True
                            logger.info("Password preenchido via aria-label")
                            break
                        except Exception:
                            continue
                except Exception:
                    pass

            if not password_filled:
                html = await page.content()
                title = await page.title()
                logger.warning("Password não encontrado. Page title: %s. URL: %s", title, page.url)
                if _is_captcha_page(html):
                    raise RuntimeError(
                        "Login IMODOCS exige CAPTCHA (Cloudflare Turnstile): o "
                        "portal barra a automação antes do passo da senha. "
                        "Autentique manualmente no navegador e reutilize a "
                        "sessão (cookies) para coletar."
                    )
                raise RuntimeError(
                    "Campo de senha não encontrado no IMODOCS "
                    f"(título: {title!r}, URL: {page.url}). "
                    "O layout do portal mudou — ajuste auth.password_selector."
                )

            # Submit button
            submit_selectors = _selector_candidates(
                auth.get("submit_selector"),
                [
                    "input[type=submit]",
                    "button[type=submit]",
                    "button:has-text('Login')",
                    "button:has-text('Sign in')",
                    "button:has-text('Entrar')",
                    "input[value*='Login' i]",
                    "input[value*='Sign' i]",
                ],
            )

            submit_clicked = False
            for selector in submit_selectors:
                try:
                    await page.wait_for_selector(selector, state="visible", timeout=5000)
                    await page.click(selector, timeout=10000)
                    submit_clicked = True
                    logger.info(f"Submit clicado com seletor: {selector}")
                    break
                except Exception:
                    continue

            if not submit_clicked:
                raise RuntimeError("Botão de submit não encontrado no IMODOCS")

            await page.wait_for_load_state("networkidle", timeout=60000)

        except Exception as exc:
            raise RuntimeError(f"Falha no login IMODOCS: {exc}") from exc

    async def _collect(self, page) -> list[Item]:
        all_items: list[Item] = []
        # Extract items from current page
        html = await page.content()
        all_items.extend(self._extract_items(html))

        # Handle pagination (up to 5 pages max)
        max_pages = self.source.get("max_pages", 5)
        for page_num in range(2, max_pages + 1):
            try:
                next_btn = await page.query_selector(
                    f'a:has-text("{page_num}"), .pagination a:text("{page_num}")'
                )
                if not next_btn:
                    break
                await next_btn.click()
                await page.wait_for_load_state("networkidle", timeout=30000)
                html = await page.content()
                items = self._extract_items(html)
                if not items:
                    break
                all_items.extend(items)
            except Exception:
                break

        logger.info("IMODOCS: %d documentos encontrados", len(all_items))
        return all_items

    def _extract_items(self, html: str) -> list[Item]:
        """Extract document links and metadata from HTML."""
        soup = BeautifulSoup(html, "html.parser")
        items: list[Item] = []
        seen: set[str] = set()

        # IMODOCS uses table rows or card layouts for document listings
        for row in soup.select("tr, .document-row, .search-result"):
            links = row.find_all("a", href=True)
            for a in links:
                href = a["href"]
                if not href or href == "#":
                    continue

                # Must link to a document (PDF, HTML, or detail page)
                if not any(
                    ext in href.lower() for ext in [".pdf", "/document/", "/detail", "/view"]
                ):
                    continue

                title = a.get_text(" ", strip=True)
                if not title or len(title) < 3:
                    # Try to get title from row context
                    title = row.get_text(" ", strip=True)[:200] or "Documento IMO"

                full_url = urljoin(self.BASE_URL, href)
                if full_url in seen:
                    continue
                seen.add(full_url)

                # Try to extract date from row context
                date = self._extract_date(row)

                items.append(
                    Item(
                        title=title,
                        url=full_url,
                        published_date=date,
                        source_id=self.source_id,
                        extra={"portal": "imodocs"},
                    )
                )

        # Fallback: extract all PDF links if no structured listing found
        if not items:
            for a in soup.find_all("a", href=True):
                href = a["href"]
                if href.lower().endswith(".pdf"):
                    full_url = urljoin(self.BASE_URL, href)
                    if full_url not in seen:
                        seen.add(full_url)
                        title = a.get_text(" ", strip=True) or "Documento IMO"
                        items.append(
                            Item(
                                title=title,
                                url=full_url,
                                source_id=self.source_id,
                                extra={"portal": "imodocs"},
                            )
                        )

        return items

    def _extract_date(self, element) -> str | None:
        """Try to extract a date from the HTML element."""
        text = element.get_text(" ", strip=True)
        # Match common date formats
        patterns = [
            r"(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4})",  # DD/MM/YYYY
            r"(\d{4})[/\-.](\d{1,2})[/\-.](\d{1,2})",  # YYYY-MM-DD
        ]
        for pat in patterns:
            m = re.search(pat, text)
            if m:
                groups = m.groups()
                if len(groups[0]) == 4:
                    return f"{groups[0]}-{groups[1].zfill(2)}-{groups[2].zfill(2)}"
                return f"{groups[2]}-{groups[1].zfill(2)}-{groups[0].zfill(2)}"

        return None
