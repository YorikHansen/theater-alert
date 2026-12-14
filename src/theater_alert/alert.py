'''Periodic checks that turn scraped changes into Discord notifications.'''

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime

from theater_alert.config import EVENT_WINDOW_DAYS, KULTURTICKET_WINDOW_DAYS, now
from theater_alert.database.store import WILDCARD, Database, MessageRef
from theater_alert.discord.api import DiscordError, DiscordNotifier
from theater_alert.discord.messages import build_message
from theater_alert.models import Event, Seatmap
from theater_alert.seatmap.render import render_seatmap_image
from theater_alert.subscriptions.rules import is_subscribed, subscribed_users
from theater_alert.theater.client import TheaterBrowser
from theater_alert.theater.login import KulturticketSession
from theater_alert.theater.parser import events_in_window

LOGGER = logging.getLogger(__name__)


@dataclass
class CheckReport:
    '''Summary of one complete check run.'''

    events: int = 0
    new_events: int = 0
    changed_events: int = 0
    messages_sent: int = 0
    messages_updated: int = 0


class AlertEngine:
    '''Compare the current webshop state with the stored state and notify.'''

    def __init__(
        self,
        browser: TheaterBrowser,
        database: Database,
        discord: DiscordNotifier,
        fetch_delay: float = 0.5,
        kulturticket: KulturticketSession | None = None,
    ) -> None:
        self.browser = browser
        self.database = database
        self.discord = discord
        self.fetch_delay = fetch_delay
        self.kulturticket = kulturticket
        self._lock = asyncio.Lock()

    async def check(self, force: bool = False) -> CheckReport:
        '''Run one check at a time, even if the scheduler and a command overlap.'''
        async with self._lock:
            # Mark events as past as soon as they start (before other checks)
            marked = await self.mark_past_events()
            if marked > 0:
                LOGGER.info('Marked %s events as past', marked)
            
            # Check sold out events that might need to be marked as past
            marked_sold_out = await self.check_sold_out_past_events()
            if marked_sold_out > 0:
                LOGGER.info('Marked %s sold out events as past', marked_sold_out)
            
            report = await self._check_impl(force=force)
            
            return report

    async def _check_impl(self, force: bool = False) -> CheckReport:
        '''Run one full check of all events inside the notification window.
        
        Only sends notifications for events that are within 3 days.
        Events further out are still tracked for availability changes, but notifications
        are suppressed until they enter the 3-day window.
        '''
        report = CheckReport()
        checked_at = now()
        all_events = await self.browser.list_all_events(today=checked_at.date())
        self.database.save_production_names(all_events)
        events = events_in_window(
            all_events,
            today=checked_at.date(),
            window_days=EVENT_WINDOW_DAYS,
        )
        active_ids: set[str] = set()

        for event in events:
            active_ids.add(event.id)
            try:
                # Check if this event should be marked as past (already started)
                is_past = event.is_past(checked_at)
                
                # Get the current state to check if it was sold out
                was_sold_out = self.database.is_event_sold_out(event.id) if not is_past else False
                
                seatmap = await self.browser.fetch_seatmap(event)
                state = self.database.save_event(event, seatmap, checked_at, is_past=is_past)
                report.events += 1

                await self._maybe_check_kulturticket(event, seatmap, is_past, checked_at)

                existing = self.database.get_messages(event.id)
                if state.is_new:
                    report.new_events += 1
                    if existing:
                        await self._discard_messages(existing)
                        existing = []
                elif state.changed or force:
                    report.changed_events += 1

                if existing:
                    report.messages_updated += await self._update_messages(
                        event, seatmap, existing, checked_at
                    )
                
                # Skip notifications for past events
                if not is_past:
                    # Clear sold out flag if the event shows up in the big query
                    # and has available seats (tickets became available)
                    if was_sold_out and seatmap.available:
                        self.database.clear_sold_out(event.id)
                        LOGGER.info('Event %s has available seats again', event.id)
                    
                    # Skip notifications for sold out events, but still update messages
                    kulturticket = self.database.event_kulturticket(event.id)
                    if (
                        seatmap.available
                        and event.is_within_hours(checked_at, 3 * 24)
                        and kulturticket is not False
                    ):
                        # Only notify if event is within the 3-day window (cheaper tickets)
                        # Events further out are tracked but notifications are suppressed.
                        # Events explicitly marked as not supporting Kulturticket are skipped.
                        recipients = subscribed_users(self.database.all_rules(), event.production_id)
                        notified = {message.user_id for message in existing}
                        missing = [user_id for user_id in recipients if user_id not in notified]
                        if missing:
                            report.messages_sent += await self._notify_subscribers(
                                event, seatmap, missing, checked_at
                            )

                if self.fetch_delay:
                    await asyncio.sleep(self.fetch_delay)
            except Exception:
                LOGGER.exception('Could not check event %s', event.id)

        self.database.mark_inactive_except(active_ids)
        
        # Check sold out events that are within the window but not in the current big query
        # These events should still be queried to see if tickets become available
        sold_out_events = self.database.get_sold_out_events_within_window(checked_at)
        for event in sold_out_events:
            if event.id not in active_ids:
                # This event was sold out and is now missing from the big query
                # Check if it's still sold out or if tickets became available
                try:
                    seatmap = await self.browser.fetch_seatmap(event)
                    is_past = event.is_past(checked_at)
                    is_sold_out = not seatmap.available
                    self.database.save_event(event, seatmap, checked_at, is_past=is_past, is_sold_out=is_sold_out)
                    report.events += 1

                    await self._maybe_check_kulturticket(event, seatmap, is_past, checked_at)
                    
                    existing = self.database.get_messages(event.id)
                    
                    # Update messages to reflect current status
                    if existing:
                        report.messages_updated += await self._update_messages(
                            event, seatmap, existing, checked_at
                        )
                    
                    # Clear sold out flag if tickets became available
                    if seatmap.available:
                        self.database.clear_sold_out(event.id)
                        LOGGER.info('Event %s has available seats again (was sold out)', event.id)
                        
                        # Notify subscribers if event is within the 3-day window
                        kulturticket = self.database.event_kulturticket(event.id)
                        if event.is_within_hours(checked_at, 3 * 24) and kulturticket is not False:
                            recipients = subscribed_users(self.database.all_rules(), event.production_id)
                            notified = {message.user_id for message in existing}
                            missing = [user_id for user_id in recipients if user_id not in notified]
                            if missing:
                                report.messages_sent += await self._notify_subscribers(
                                    event, seatmap, missing, checked_at
                                )
                    else:
                        # Still sold out, mark it again
                        LOGGER.info('Event %s is still sold out', event.id)
                    
                    if self.fetch_delay:
                        await asyncio.sleep(self.fetch_delay)
                except Exception:
                    LOGGER.exception('Could not check sold out event %s', event.id)
        
        return report

    async def redraw_messages(self) -> int:
        '''Redraw all stored messages from cached data without checking the webshop.'''
        checked_at = now()
        messages = self.database.all_messages()
        # Filter out past events (they're still in DB for buttons but shouldn't be redrawn)
        messages = [
            message for message in messages
            if not self.database.is_event_past(message.event_id)
        ]
        return await self._redraw(messages, checked_at)

    async def redraw_starting_events(self) -> int:
        '''Redraw messages of events that started and have not been updated yet.'''
        checked_at = now()
        events = self.database.events_to_redraw_at_start(checked_at)
        messages = [
            message
            for event in events
            for message in self.database.get_messages(event.id)
        ]
        redrawn = await self._redraw(messages, checked_at)
        for event in events:
            self.database.mark_start_redrawn(event.id)
        return redrawn
    
    async def _redraw(self, messages: list[MessageRef], checked_at: datetime | None = None) -> int:
        '''Redraw messages using the provided checked_at time.'''
        if checked_at is None:
            checked_at = now()
        rules = self.database.all_rules()
        redrawn = 0
        for message in messages:
            event = self.database.get_event(message.event_id)
            if event is None:
                continue
            seatmap = self.database.event_seatmap(event.id)
            status_at = now()
            subscribed = is_subscribed(rules.get(message.user_id, {}), event.production_id)
            image = render_seatmap_image(event, seatmap, checked_at, status_at=status_at)
            payload = build_message(
                event, seatmap, checked_at, subscribed=subscribed, status_at=status_at
            )
            try:
                await self.discord.edit_message(
                    message.channel_id, message.message_id, payload, image=image
                )
                redrawn += 1
            except Exception:
                LOGGER.exception('Could not redraw message %s', message.message_id)
        return redrawn
    
    async def mark_past_events(self) -> int:
        '''Mark events as past as soon as they start (within 1 minute).
        
        This updates messages to show "Past" status immediately after the event begins.
        Also marks events as past so they won't be investigated anymore.
        '''
        checked_at = now()
        events = self.database.events_to_mark_past(checked_at)
        marked = 0
        
        for event in events:
            try:
                # Get the current seatmap to update messages
                seatmap = self.database.event_seatmap(event.id)
                
                # Update messages to show "past" status
                existing = self.database.get_messages(event.id)
                if existing:
                    for message in existing:
                        try:
                            await self._update_messages(
                                event, seatmap, [message], checked_at
                            )
                        except DiscordError:
                            pass
                    self.database.mark_start_redrawn(event.id)
                    self.database.mark_past(event.id)
                    self.database.clear_sold_out(event.id)  # Clear sold out flag for past events
                    marked += 1
            except Exception:
                LOGGER.exception('Could not mark event %s as past', event.id)
        
        if marked > 0:
            LOGGER.info('Marked %s events as past', marked)
        
        return marked
    
    async def check_sold_out_past_events(self) -> int:
        '''Check sold out events and mark them as past if their start time has passed.
        
        This handles the case where sold out events might not be in the active_events list
        but should still be marked as past when their time has passed.
        '''
        checked_at = now()
        # Get all events that are sold out but not yet marked as past
        with self.database._cursor() as cursor:
            rows = cursor.execute(
                'SELECT * FROM events WHERE sold_out = 1 AND past = 0'
            ).fetchall()
        events = [self.database._event_from_row(row) for row in rows]
        marked = 0
        
        for event in events:
            if event.is_past(checked_at):
                try:
                    # Get the current seatmap to update messages
                    seatmap = self.database.event_seatmap(event.id)
                    
                    # Update messages to show "past" status
                    existing = self.database.get_messages(event.id)
                    if existing:
                        for message in existing:
                            try:
                                await self._update_messages(
                                    event, seatmap, [message], checked_at
                                )
                            except DiscordError:
                                pass
                        self.database.mark_start_redrawn(event.id)
                        self.database.mark_past(event.id)
                        self.database.clear_sold_out(event.id)  # Clear sold out flag for past events
                        marked += 1
                        LOGGER.info('Event %s has started and was marked as past (was sold out)', event.id)
                except Exception:
                    LOGGER.exception('Could not mark sold out event %s as past', event.id)
        
        if marked > 0:
            LOGGER.info('Marked %s sold out events as past', marked)
        
        return marked

    async def check_advance_events(self) -> int:
        '''Check events that are exactly 3 days in advance and send notifications.
        
        Only processes events that need checking based on their individual schedules,
        sorted by their next check time to process them sequentially.
        '''
        checked_at = now()
        # Get events needing advance check sorted by their next check time
        events_with_timing = self.database.events_needing_advance_check_sorted(checked_at)
        
        # Only process events that are due for checking (within the next minute)
        # This allows us to process them when they're closest to being 3 days away
        processed = 0
        sent = 0
        updated = 0
        for event, minutes_until_check in events_with_timing:
            # Only check if the event is due (minutes_until_check <= 1 means within 1 minute)
            if minutes_until_check <= 1:
                try:
                    # Check if this event should be marked as past (already started)
                    is_past = event.is_past(checked_at)
                    
                    # Always fetch the latest seatmap to check availability
                    seatmap = await self.browser.fetch_seatmap(event)
                    is_sold_out = not seatmap.available
                    self.database.save_event(event, seatmap, checked_at, is_past=is_past, is_sold_out=is_sold_out)

                    await self._maybe_check_kulturticket(event, seatmap, is_past, checked_at)
                    
                    existing = self.database.get_messages(event.id)
                    
                    # If we have existing messages, update them with the current status
                    if existing:
                        updated += await self._update_messages(event, seatmap, existing, checked_at)
                    
                    # Send new notifications if there are available seats and no existing messages
                    # Skip for past events and for events that explicitly do not support Kulturticket
                    kulturticket = self.database.event_kulturticket(event.id)
                    if not is_past and seatmap.available and not existing and kulturticket is not False:
                        recipients = subscribed_users(self.database.all_rules(), event.production_id)
                        sent += await self._notify_subscribers(event, seatmap, recipients, checked_at)
                    
                    # Mark this event as advance-checked so it won't be checked again
                    self.database.mark_advance_checked(event.id)
                    
                    # Mark as past if it has started
                    if is_past:
                        self.database.mark_past(event.id)
                    
                except Exception:
                    LOGGER.exception('Could not check event %s', event.id)
                
                processed += 1
                # Only process one event per check to avoid rate limiting
                # Return to allow the scheduler to continue and check again after delay
                break
        
        if sent > 0 or updated > 0:
            LOGGER.info('Advance check: %s messages sent, %s updated for events 3 days away', sent, updated)
        
        return sent + updated

    async def _maybe_check_kulturticket(
        self,
        event: Event,
        seatmap: Seatmap,
        is_past: bool,
        checked_at: datetime,
    ) -> None:
        '''Learn whether an event accepts the Kulturticket (once per event).

        Only worth checking while the event is inside the three day window
        and still has tickets available. Without a configured session this
        is a no-op.
        '''
        if self.kulturticket is None:
            return
        if is_past or not seatmap.available:
            return
        window_hours = KULTURTICKET_WINDOW_DAYS * 24
        if not event.is_within_hours(checked_at, window_hours):
            return
        if self.database.is_event_kulturticket_checked(event.id):
            return
        try:
            supported = await self.kulturticket.check_event(event)
        except Exception:
            LOGGER.exception('Kulturticket check failed for event %s', event.id)
            return
        if supported is None:
            return
        self.database.set_event_kulturticket(event.id, supported)
        LOGGER.info(
            'Event %s (%s): Kulturticket %s',
            event.id,
            event.title,
            'supported' if supported else 'not supported',
        )

    async def _discard_messages(self, messages: list[MessageRef]) -> None:
        '''Remove messages of an event that re-entered the notification window.'''
        for message in messages:
            try:
                await self.discord.delete_message(message.channel_id, message.message_id)
            except DiscordError:
                pass
            except Exception:
                LOGGER.exception('Could not delete message %s', message.message_id)
            self.database.delete_message(message.event_id, message.user_id)

    async def _notify_subscribers(
        self,
        event: Event,
        seatmap: Seatmap,
        user_ids: list[str],
        checked_at: datetime,
    ) -> int:
        if not user_ids:
            return 0

        image = render_seatmap_image(event, seatmap, checked_at)
        payload = build_message(event, seatmap, checked_at)
        sent = 0
        for user_id in user_ids:
            try:
                channel_id = self.database.get_dm_channel(user_id)
                if channel_id is None:
                    channel_id = await self.discord.create_dm_channel(user_id)
                    self.database.save_dm_channel(user_id, channel_id)
                message = await self.discord.send_message(channel_id, payload, image=image)
                self.database.save_message(event.id, user_id, channel_id, str(message['id']))
                sent += 1
            except Exception:
                LOGGER.exception('Could not notify user %s about event %s', user_id, event.id)
        return sent

    async def notify_new_subscriber(
        self,
        user_id: str,
        production_id: str,
        checked_at: datetime | None = None,
    ) -> int:
        '''Send current available event notifications for a newly subscribed production.'''
        checked_at = checked_at or now()
        rules = self.database.all_rules().get(user_id, {})
        if production_id == WILDCARD:
            events = self.database.active_available_events()
        else:
            events = self.database.active_available_events(production_id)
        sent = 0
        for event in events:
            # Skip past events
            if self.database.is_event_past(event.id):
                continue
            # Skip events outside the 3 day notification window (same gate as
            # the periodic check) so new subscribers only get imminent events.
            if not event.is_within_hours(checked_at, 3 * 24):
                continue
            if not is_subscribed(rules, event.production_id):
                continue
            if self.database.has_message(event.id, user_id):
                continue
            seatmap = self.database.event_seatmap(event.id)
            if not seatmap.available:
                continue
            # Do not notify for events explicitly marked as not supporting Kulturticket
            if self.database.event_kulturticket(event.id) is False:
                continue
            sent += await self._notify_subscribers(event, seatmap, [user_id], checked_at)
        return sent

    async def _update_messages(
        self,
        event: Event,
        seatmap: Seatmap,
        messages: list[MessageRef],
        checked_at: datetime,
    ) -> int:
        image = render_seatmap_image(event, seatmap, checked_at)
        rules = self.database.all_rules()
        updated = 0
        for message in messages:
            subscribed = is_subscribed(rules.get(message.user_id, {}), event.production_id)
            payload = build_message(event, seatmap, checked_at, subscribed=subscribed)
            try:
                try:
                    await self.discord.edit_message(
                        message.channel_id, message.message_id, payload, image=image
                    )
                except DiscordError as error:
                    if error.status not in {400, 404}:
                        raise
                    try:
                        await self.discord.delete_message(
                            message.channel_id, message.message_id
                        )
                    except DiscordError:
                        pass
                    new_message = await self.discord.send_message(
                        message.channel_id, payload, image=image
                    )
                    self.database.save_message(
                        event.id, message.user_id, message.channel_id, str(new_message['id'])
                    )
                updated += 1
            except Exception:
                LOGGER.exception('Could not update message for event %s', event.id)
        return updated
