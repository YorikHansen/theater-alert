'''Application wiring: Discord interaction server and periodic checks.'''

from __future__ import annotations

import asyncio
import logging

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

LOGGER = logging.getLogger(__name__)
START_WATCH_INTERVAL_SECONDS = 30


async def check_forever(engine: AlertEngine, discord: DiscordNotifier) -> None:
    '''Check immediately, then every CHECK_INTERVAL_HOURS hours.'''
    while True:
        try:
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


async def serve(headless: bool = True) -> None:
    '''Run the Discord bot, the interactions endpoint and the scheduler.'''
    database = Database()
    database.setup()

    async with DiscordClient() as discord, TheaterBrowser(headless=headless) as browser:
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

        scheduler = asyncio.create_task(check_forever(engine, discord))
        advance_scheduler = asyncio.create_task(advance_check_forever(engine, discord))
        watcher = asyncio.create_task(watch_event_starts(engine, discord))
        past_watcher = asyncio.create_task(watch_event_pasts(engine, discord))
        try:
            await asyncio.gather(scheduler, advance_scheduler, watcher, past_watcher)
        finally:
            for task in (scheduler, advance_scheduler, watcher, past_watcher):
                task.cancel()
            await asyncio.gather(scheduler, advance_scheduler, watcher, past_watcher, return_exceptions=True)
            await runner.cleanup()
            if kulturticket is not None:
                await kulturticket.close()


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
