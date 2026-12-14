'''Application wiring: Discord interaction server and periodic checks.'''

from __future__ import annotations

import asyncio
import faulthandler
import logging
import signal
import threading
import time

from aiohttp import web

from theater_alert.alert import AlertEngine, CheckReport
from theater_alert.config import (
    CHECK_INTERVAL_HOURS,
    DISCORD_INTERACTIONS_HOST,
    DISCORD_INTERACTIONS_PORT,
    now,
)
from theater_alert.database.store import Database
from theater_alert.discord.api import DiscordClient, DiscordNotifier, NullDiscordClient
from theater_alert.discord.interactions import create_app
from theater_alert.theater.client import TheaterBrowser
from theater_alert.theater.login import KulturticketSession

# How many times to retry starting the Discord client before giving up.
# Backing off (instead of crash-looping) keeps us from hammering Discord,
# which would only extend a rate limit.
STARTUP_RETRY_ATTEMPTS = 10

LOGGER = logging.getLogger(__name__)
START_WATCH_INTERVAL_SECONDS = 30
HEARTBEAT_INTERVAL_SECONDS = 30
# How long the event loop may go without running before we consider the bot
# stuck and dump stack traces. Legitimate blocking work (image rendering,
# SQLite) takes seconds, not minutes, so this stays quiet under normal load.
EVENT_LOOP_STALL_SECONDS = 180


async def _heartbeat(state: dict[str, float]) -> None:
    '''Update the last-beat timestamp as long as the event loop is responsive.'''
    while True:
        state['last_beat'] = time.monotonic()
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)


def _watch_event_loop(
    state: dict[str, float],
    stop: threading.Event,
    poll_interval: float = 10.0,
) -> None:
    '''Dump stack traces if the event loop stops responding.

    Runs in its own thread so it can observe a blocked loop. Dumps once per
    stall episode and stays quiet afterwards; the manual trigger
    (``kill -USR1 <pid>``, registered in :func:`serve`) is available at any
    time.
    '''
    dumped = False
    while not stop.wait(poll_interval):
        stalled_for = time.monotonic() - state['last_beat']
        if stalled_for < EVENT_LOOP_STALL_SECONDS:
            dumped = False
            continue
        if dumped:
            continue
        LOGGER.error(
            'The event loop has not run for %.0f seconds; the bot is stuck. '
            'Dumping stack traces of all threads.',
            stalled_for,
        )
        faulthandler.dump_traceback()
        dumped = True


async def check_forever(engine: AlertEngine, discord: DiscordNotifier) -> None:
    '''Check immediately, then every CHECK_INTERVAL_HOURS hours.'''
    while True:
        try:
            LOGGER.info('Availability check started')
            report = await engine.check()

            # Mark events as past as soon as they end
            marked = await engine.mark_past_events()
            if marked > 0:
                LOGGER.info('Marked %s events as past', marked)
            
            LOGGER.info(
                'Checked %s events: %s new, %s changed, %s messages sent, %s updated',
                report.events,
                report.new_events,
                report.changed_events,
                report.messages_sent,
                report.messages_updated,
            )
        except Exception as error:
            LOGGER.exception('Availability check failed')
            await discord.report_error(f'Availability check failed: {error}')
        await asyncio.sleep(CHECK_INTERVAL_HOURS * 60 * 60)


async def advance_check_forever(engine: AlertEngine, discord: DiscordNotifier) -> None:
    '''Check for events that need advance checking, with dynamic scheduling.
    
    Only processes one event at a time (to avoid rate limiting) and schedules
    the next check based on when the next event will need checking.
    '''
    while True:
        try:
            sent = await engine.check_advance_events()
            if sent > 0:
                LOGGER.info('Advance check: %s messages sent for events 3 days away', sent)
            
            # Mark events as past as soon as they end
            marked = await engine.mark_past_events()
            if marked > 0:
                LOGGER.info('Marked %s events as past', marked)
            
            # Check sold out events that might need to be marked as past
            marked_sold_out = await engine.check_sold_out_past_events()
            if marked_sold_out > 0:
                LOGGER.info('Marked %s sold out events as past', marked_sold_out)
            
            # Calculate when to check next based on events that need checking
            checked_at = now()
            delay_minutes = engine.database.next_advance_check_delay(checked_at)
            delay_seconds = max(60, delay_minutes * 60)  # Minimum 60 seconds
            LOGGER.debug('Advance check: next check in %s seconds (%s minutes)', delay_seconds, delay_minutes)
        except Exception as error:
            LOGGER.exception('Advance check failed')
            await discord.report_error(f'Advance check failed: {error}')
            delay_seconds = 60  # Use default on error
        await asyncio.sleep(delay_seconds)


async def watch_event_starts(engine: AlertEngine, discord: DiscordNotifier) -> None:
    '''Redraw events briefly after their advertised start time.'''
    while True:
        await asyncio.sleep(START_WATCH_INTERVAL_SECONDS)
        try:
            redrawn = await engine.redraw_starting_events()
            if redrawn:
                LOGGER.info('Redrew %s messages for events that started', redrawn)
        except Exception as error:
            LOGGER.exception('Start-time watcher failed')
            await discord.report_error(f'Start-time watcher failed: {error}')


async def watch_event_pasts(engine: AlertEngine, discord: DiscordNotifier) -> None:
    '''Mark events as past as soon as they start (within 1 minute).
    
    Uses dynamic scheduling to check only when events are actually due.
    '''
    while True:
        try:
            marked = await engine.mark_past_events()
            if marked > 0:
                LOGGER.info('Marked %s events as past', marked)
            
            # Calculate when to check next based on events that need marking
            checked_at = now()
            delay_seconds = engine.database.next_mark_past_delay(checked_at)
            LOGGER.debug('Past watcher: next check in %s seconds', delay_seconds)
        except Exception as error:
            LOGGER.exception('End-time watcher failed')
            await discord.report_error(f'End-time watcher failed: {error}')
            delay_seconds = START_WATCH_INTERVAL_SECONDS  # Use default on error
        await asyncio.sleep(delay_seconds)


async def _start_discord_client() -> DiscordClient:
    '''Start the Discord client, backing off while Discord is unreachable.'''
    for attempt in range(1, STARTUP_RETRY_ATTEMPTS + 1):
        client = DiscordClient()
        try:
            await client.start()
        except Exception:
            await client.close()
            if attempt == STARTUP_RETRY_ATTEMPTS:
                LOGGER.exception(
                    'Giving up on the Discord client after %s attempts', attempt
                )
                raise
            delay = min(30 * 2 ** (attempt - 1), 300)
            LOGGER.error(
                'Discord client start failed (attempt %s/%s); retrying in %s s',
                attempt,
                STARTUP_RETRY_ATTEMPTS,
                delay,
            )
            await asyncio.sleep(delay)
        else:
            return client
    raise AssertionError('unreachable')


async def serve(headless: bool = True) -> None:
    '''Run the Discord bot, the interactions endpoint and the scheduler.'''
    database = Database()
    database.setup()

    async with TheaterBrowser(headless=headless) as browser:
        discord = await _start_discord_client()
        try:
            kulturticket = KulturticketSession.from_environment()
            if kulturticket is not None:
                await kulturticket.start(browser)
            engine = AlertEngine(browser, database, discord, kulturticket=kulturticket)
            runner = web.AppRunner(create_app(database, discord, engine))
            await runner.setup()
            site = web.TCPSite(runner, DISCORD_INTERACTIONS_HOST, DISCORD_INTERACTIONS_PORT)
            await site.start()
            LOGGER.info(
                'Listening for Discord interactions on port %s; checking every %s hours',
                DISCORD_INTERACTIONS_PORT,
                CHECK_INTERVAL_HOURS,
            )
            sigusr1 = getattr(signal, 'SIGUSR1', None)
            register = getattr(faulthandler, 'register', None)
            if sigusr1 is not None and register is not None:
                try:
                    register(sigusr1, all_threads=True)
                    LOGGER.info(
                        'Stack dumps of all threads can be triggered with: kill -USR1 <pid>'
                    )
                except Exception:
                    LOGGER.debug('Could not register SIGUSR1 stack dump handler', exc_info=True)

            loop_state: dict[str, float] = {'last_beat': time.monotonic()}
            stop_watchdog = threading.Event()
            watchdog = threading.Thread(
                target=_watch_event_loop,
                args=(loop_state, stop_watchdog),
                name='event-loop-watchdog',
                daemon=True,
            )
            watchdog.start()

            scheduler = asyncio.create_task(check_forever(engine, discord))
            advance_scheduler = asyncio.create_task(advance_check_forever(engine, discord))
            watcher = asyncio.create_task(watch_event_starts(engine, discord))
            past_watcher = asyncio.create_task(watch_event_pasts(engine, discord))
            heartbeat = asyncio.create_task(_heartbeat(loop_state))
            try:
                await asyncio.gather(
                    scheduler, advance_scheduler, watcher, past_watcher, heartbeat
                )
            finally:
                stop_watchdog.set()
                for task in (
                    scheduler, advance_scheduler, watcher, past_watcher, heartbeat
                ):
                    task.cancel()
                await asyncio.gather(
                    scheduler, advance_scheduler, watcher, past_watcher, heartbeat,
                    return_exceptions=True,
                )
                watchdog.join(timeout=5)
                await runner.cleanup()
                if kulturticket is not None:
                    await kulturticket.close()
        finally:
            await discord.close()


async def check_once(
    discord: DiscordNotifier | None = None,
    headless: bool = True,
    force: bool = False,
) -> CheckReport:
    '''Run a single availability check (used by the CLI).'''
    database = Database()
    database.setup()
    client = discord or NullDiscordClient()
    async with TheaterBrowser(headless=headless) as browser:
        kulturticket = KulturticketSession.from_environment()
        if kulturticket is not None:
            await kulturticket.start(browser)
        engine = AlertEngine(browser, database, client, kulturticket=kulturticket)
        try:
            return await engine.check(force=force)
        finally:
            if kulturticket is not None:
                await kulturticket.close()
