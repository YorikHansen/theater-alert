'''Login handling for the Kulturticket check.

Only some webshop events accept the "Kulturticket", and the event page only
says so when viewed while logged in with a Kulturticket account, and only if
the event is less than three days away. The login is recorded once with the
Playwright code generator and pasted into :func:`login_sequence`. The
resulting session is persisted as a storage state and reused on every check
run, so the recorded steps only need to run when the session is missing or
has expired. Without credentials the whole feature stays disabled.
'''

from __future__ import annotations

import logging
import os
from pathlib import Path

from playwright.async_api import BrowserContext, Page
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from theater_alert.config import (
    AUTH_STATE_PATH,
    BASE_URL,
    KULTURTICKET_MARKER,
    kulturticket_credentials,
)
from theater_alert.models import Event
from theater_alert.theater.client import TheaterBrowser

LOGGER = logging.getLogger(__name__)


async def login_sequence(page: Page, email: str, password: str) -> None:
    '''Perform the webshop login with the recorded steps.

    INSERT YOUR RECORDED LOGIN STEPS HERE.

    Record them with one of:

        uv run theater-alert record-login

    or

        uv run playwright codegen --target python-async \\
            --save-storage=data/auth-state.json \\
            https://theater-kiel.eventim-inhouse.de/webshop/

    In the recorder, log in with the Kulturticket account, then close the
    browser. Paste the generated ``await page...`` lines between the markers
    below and use the ``email`` and ``password`` parameters instead of
    hard-coded values. This function is the only place that has to be edited.
    '''
    await page.get_by_role('link', name='Anmelden').click()
    await page.get_by_role('textbox', name='E-Mail').click()
    await page.get_by_role('textbox', name='E-Mail').fill(email)
    await page.get_by_role('textbox', name='Passwort').click()
    await page.get_by_role('textbox', name='Passwort').fill(password)
    await page.get_by_role('button', name='Anmelden').click()


class KulturticketSession:
    '''A logged-in browser context used to check events for Kulturticket support.'''

    def __init__(
        self,
        credentials: tuple[str, str],
        auth_state_path: Path = AUTH_STATE_PATH,
    ) -> None:
        self.email, self.password = credentials
        self.auth_state_path = auth_state_path
        self._browser: TheaterBrowser | None = None
        self._context: BrowserContext | None = None
        self._expired = False

    @classmethod
    def from_environment(cls) -> KulturticketSession | None:
        '''Create the session from the environment, or None without credentials.'''
        credentials = kulturticket_credentials()
        if credentials is None:
            return None
        return cls(credentials)

    @property
    def active(self) -> bool:
        '''Whether a logged-in context is currently available.'''
        return self._context is not None

    async def start(self, browser: TheaterBrowser) -> None:
        '''Open the logged-in context; reuse the saved session if possible.'''
        self._browser = browser
        if self.auth_state_path.exists():
            self._context = await browser.new_context(
                storage_state=self.auth_state_path
            )
            LOGGER.info(
                'Loaded the stored Kulturticket session from %s', self.auth_state_path
            )
            return
        context = await self._perform_login()
        if context is not None:
            self._context = context
            self._expired = False

    async def _perform_login(self) -> BrowserContext | None:
        '''Run the recorded login sequence and persist the resulting session.

        Returns the logged-in context, or None when the login is missing or
        failed (the existing session, if any, is left untouched).
        '''
        if self._browser is None:
            raise RuntimeError('KulturticketSession.start() was not called.')
        context = await self._browser.new_context()
        page = await context.new_page()
        try:
            await page.goto(BASE_URL, wait_until='domcontentloaded', timeout=60_000)
            await login_sequence(page, self.email, self.password)
            try:
                await page.wait_for_load_state('networkidle', timeout=15_000)
            except PlaywrightTimeoutError:
                pass
            self.auth_state_path.parent.mkdir(parents=True, exist_ok=True)
            await context.storage_state(path=str(self.auth_state_path))
        except NotImplementedError:
            await context.close()
            LOGGER.warning(
                'No login sequence recorded yet (and no stored session): '
                'the Kulturticket check stays disabled.'
            )
            return None
        except Exception:
            await context.close()
            LOGGER.exception('Kulturticket login failed; the check stays disabled.')
            return None
        await page.close()
        LOGGER.info('Kulturticket login succeeded; session saved to %s', self.auth_state_path)
        return context

    async def refresh(self) -> bool:
        '''Replace the current session with a fresh login; True on success.'''
        context = await self._perform_login()
        if context is None:
            return False
        if self._context is not None:
            await self._context.close()
        self._context = context
        self._expired = False
        return True

    async def check_event(self, event: Event) -> bool | None:
        '''Open the event page logged in and check it for the Kulturticket.

        Returns True/False when the page could be read, or None when the
        session is missing or has expired.
        '''
        if self._context is None:
            return None
        if self._expired:
            # A previous check detected an expired session; try to recover once.
            if not await self.refresh():
                return None
        found = await self._check_event_once(event)
        if found is None and self._expired:
            # The session expired during this check; refresh and retry once.
            if await self.refresh():
                found = await self._check_event_once(event)
        return found

    async def _check_event_once(self, event: Event) -> bool | None:
        if self._context is None:
            return None
        page = await self._context.new_page()
        try:
            await page.goto(
                event.url or event.ticket_url,
                wait_until='domcontentloaded',
                timeout=60_000,
            )
            try:
                await page.wait_for_load_state('networkidle', timeout=15_000)
            except PlaywrightTimeoutError:
                pass
            content = await page.content()
            if self._session_expired(page, content):
                LOGGER.warning(
                    'The stored Kulturticket session appears to be expired (event %s).',
                    event.id,
                )
                self._expired = True
                return None
            return KULTURTICKET_MARKER in content
        except PlaywrightError:
            LOGGER.exception('Could not check the Kulturticket page of event %s', event.id)
            return None
        finally:
            await page.close()

    @staticmethod
    def _session_expired(page: Page, content: str) -> bool:
        '''Heuristic for a logged-out session.

        The URL check catches redirects to a login page; the optional
        THEATER_LOGIN_LOGGED_IN_MARKER (a string that only shows while
        logged in, e.g. "Mein Konto") makes the detection reliable.
        '''
        if 'login' in page.url.casefold():
            return True
        marker = os.environ.get('THEATER_LOGIN_LOGGED_IN_MARKER', '').strip()
        if marker:
            return marker not in content
        return False

    async def base_url_content(self) -> str | None:
        '''Load the base URL in the logged-in context and return its HTML.'''
        if self._context is None:
            return None
        page = await self._context.new_page()
        try:
            await page.goto(BASE_URL, wait_until='domcontentloaded', timeout=60_000)
            return await page.content()
        except PlaywrightError:
            LOGGER.exception('Could not load the base URL in the logged-in context')
            return None
        finally:
            await page.close()

    async def close(self) -> None:
        '''Close the logged-in context.'''
        if self._context is not None:
            await self._context.close()
            self._context = None
