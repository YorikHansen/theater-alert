'''Persistent state: events, sent messages, DM channels and subscriptions.'''

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from theater_alert.config import DATABASE_PATH, KULTURTICKET_WINDOW_DAYS, now
from theater_alert.models import Event, Seatmap

WILDCARD = '*'


@dataclass(frozen=True)
class EventState:
    '''What changed during the last check of an event.'''

    is_new: bool
    changed: bool


@dataclass(frozen=True)
class MessageRef:
    '''A Discord message already sent for an event.'''

    event_id: str
    user_id: str
    channel_id: str
    message_id: str


@dataclass(frozen=True)
class Subscription:
    '''A user's explicit rule for one production (or the wildcard).'''

    production_id: str
    subscribed: bool
    title: str = ''


class Database:
    '''Small SQLite backed store, shared by the bot and the scheduler.'''

    def __init__(self, path: Path = DATABASE_PATH) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._connection: sqlite3.Connection | None = None

    @contextmanager
    def _cursor(self) -> Generator[sqlite3.Cursor]:
        with self._lock:
            if self._connection is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._connection = sqlite3.connect(self.path, check_same_thread=False)
                self._connection.row_factory = sqlite3.Row
            cursor = self._connection.cursor()
            try:
                yield cursor
                self._connection.commit()
            except Exception:
                self._connection.rollback()
                raise
            finally:
                cursor.close()

    def setup(self) -> None:
        '''Create all tables if they do not exist yet.'''
        with self._cursor() as cursor:
            cursor.executescript(
                '''
                CREATE TABLE IF NOT EXISTS events (
                    event_id TEXT PRIMARY KEY,
                    production_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    event_date TEXT NOT NULL,
                    event_time TEXT NOT NULL,
                    location TEXT NOT NULL,
                    url TEXT NOT NULL DEFAULT '',
                    seatmap TEXT NOT NULL,
                    seatmap_hash TEXT NOT NULL,
                    available INTEGER NOT NULL,
                    first_seen TEXT NOT NULL,
                    last_checked TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    past INTEGER NOT NULL DEFAULT 0,
                    sold_out INTEGER NOT NULL DEFAULT 0,
                    start_redrawn INTEGER NOT NULL DEFAULT 0,
                    advance_checked INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS messages (
                    event_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    channel_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    PRIMARY KEY (event_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS dm_channels (
                    user_id TEXT PRIMARY KEY,
                    channel_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS subscriptions (
                    user_id TEXT NOT NULL,
                    production_id TEXT NOT NULL,
                    subscribed INTEGER NOT NULL,
                    PRIMARY KEY (user_id, production_id)
                );
                CREATE TABLE IF NOT EXISTS production_names (
                    production_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL
                );
                '''
            )
            columns = {row['name'] for row in cursor.execute('PRAGMA table_info(events)')}
            if 'url' not in columns:
                cursor.execute("ALTER TABLE events ADD COLUMN url TEXT NOT NULL DEFAULT ''")
            if 'past' not in columns:
                cursor.execute('ALTER TABLE events ADD COLUMN past INTEGER NOT NULL DEFAULT 0')
                # Migrate existing past events to the past flag
                # Events that have already started (based on last_checked) should be marked as past
                cursor.execute('''
                    UPDATE events SET past = 1
                    WHERE active = 1
                      AND (
                          event_date < date('now')
                          OR (event_date = date('now') AND event_time < time('now'))
                      )
                ''')
            if 'sold_out' not in columns:
                cursor.execute('ALTER TABLE events ADD COLUMN sold_out INTEGER NOT NULL DEFAULT 0')
            if 'start_redrawn' not in columns:
                cursor.execute(
                    'ALTER TABLE events ADD COLUMN start_redrawn INTEGER NOT NULL DEFAULT 0'
                )
            if 'advance_checked' not in columns:
                cursor.execute(
                    'ALTER TABLE events ADD COLUMN advance_checked INTEGER NOT NULL DEFAULT 0'
                )
            if 'kulturticket' not in columns:
                cursor.execute(
                    'ALTER TABLE events ADD COLUMN kulturticket INTEGER NOT NULL DEFAULT 0'
                )
            if 'kulturticket_checked' not in columns:
                cursor.execute(
                    'ALTER TABLE events ADD COLUMN kulturticket_checked INTEGER NOT NULL DEFAULT 0'
                )

    def save_event(self, event: Event, seatmap: Seatmap, checked_at: datetime, is_past: bool = False, is_sold_out: bool = False) -> EventState:
        '''Store the current state of an event and report new/changed data.'''
        fingerprint = seatmap.fingerprint
        timestamp = checked_at.isoformat()
        with self._cursor() as cursor:
            row = cursor.execute(
                '''
                SELECT active, past, sold_out, seatmap_hash, production_id, title, event_date, event_time, location, url
                FROM events WHERE event_id = ?
                ''',
                (event.id,),
            ).fetchone()
            is_new = row is None or not bool(row['active'])
            info_changed = row is not None and (
                row['production_id'] != event.production_id
                or row['title'] != event.title
                or row['event_date'] != event.date.isoformat()
                or row['event_time'] != event.time
                or row['location'] != event.location
                or row['url'] != event.url
            )
            changed = bool(
                row is not None
                and not is_new
                and (row['seatmap_hash'] != fingerprint or info_changed)
            )

            cursor.execute(
                '''
                INSERT INTO events (
                    event_id, production_id, title, event_date, event_time, location, url,
                    seatmap, seatmap_hash, available, first_seen, last_checked, active, past, sold_out
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    production_id = excluded.production_id,
                    title = excluded.title,
                    event_date = excluded.event_date,
                    event_time = excluded.event_time,
                    location = excluded.location,
                    url = excluded.url,
                    seatmap = excluded.seatmap,
                    seatmap_hash = excluded.seatmap_hash,
                    available = excluded.available,
                    last_checked = excluded.last_checked,
                    active = 1,
                    past = excluded.past,
                    sold_out = excluded.sold_out
                ''',
                (
                    event.id,
                    event.production_id,
                    event.title,
                    event.date.isoformat(),
                    event.time,
                    event.location,
                    event.url,
                    seatmap.to_json(),
                    fingerprint,
                    int(seatmap.available),
                    timestamp,
                    timestamp,
                    1,
                    1 if is_past else 0,
                    1 if is_sold_out else 0,
                ),
            )
            if is_new:
                cursor.execute(
                    'UPDATE events SET start_redrawn = 0 WHERE event_id = ?',
                    (event.id,),
                )
            cursor.execute(
                '''
                INSERT INTO production_names (production_id, title) VALUES (?, ?)
                ON CONFLICT(production_id) DO UPDATE SET title = excluded.title
                ''',
                (event.production_id, event.title),
            )

        return EventState(is_new=is_new, changed=changed)

    def save_production_names(self, events: Sequence[Event]) -> None:
        '''Keep names from the full event list available for autocomplete.'''
        if not events:
            return
        with self._cursor() as cursor:
            cursor.executemany(
                '''
                INSERT INTO production_names (production_id, title) VALUES (?, ?)
                ON CONFLICT(production_id) DO UPDATE SET title = excluded.title
                ''',
                [(event.production_id, event.title) for event in events],
            )

    def mark_inactive_except(self, event_ids: set[str]) -> None:
        '''Events outside the window are no longer considered active.'''
        with self._cursor() as cursor:
            if event_ids:
                placeholders = ', '.join('?' for _ in event_ids)
                cursor.execute(
                    f'UPDATE events SET active = 0 WHERE active = 1 AND event_id NOT IN ({placeholders})',
                    tuple(event_ids),
                )
            else:
                cursor.execute('UPDATE events SET active = 0 WHERE active = 1')
            # Clear advance_checked for inactive events so they can be rechecked if they return
            cursor.execute('''
                UPDATE events SET advance_checked = 0
                WHERE advance_checked = 1 AND active = 0
            ''')
            # Clear past flag for inactive events so they can be rechecked if they return
            cursor.execute('''
                UPDATE events SET past = 0
                WHERE past = 1 AND active = 0
            ''')

    def get_event(self, event_id: str) -> Event | None:
        with self._cursor() as cursor:
            row = cursor.execute('SELECT * FROM events WHERE event_id = ?', (event_id,)).fetchone()
        return self._event_from_row(row) if row else None

    def event_seatmap(self, event_id: str) -> Seatmap:
        with self._cursor() as cursor:
            row = cursor.execute('SELECT seatmap FROM events WHERE event_id = ?', (event_id,)).fetchone()
        return Seatmap.from_json(row['seatmap']) if row else Seatmap()

    def event_last_checked(self, event_id: str) -> datetime | None:
        with self._cursor() as cursor:
            row = cursor.execute(
                'SELECT last_checked FROM events WHERE event_id = ?', (event_id,)
            ).fetchone()
        return self._parse_timestamp(row['last_checked']) if row else None

    def cached_events(self) -> list[tuple[Event, bool, bool, bool, bool, datetime, bool | None]]:
        '''All cached events with their state flags.

        The last value is the Kulturticket support: True/False once the event
        has been checked, None if it has not been checked yet.
        '''
        # Select only the columns that are needed: the seatmap column holds
        # a base64 screenshot per event (hundreds of KB each) and would slow
        # the /sudo events response past Discord's 3 second deadline.
        with self._cursor() as cursor:
            rows = cursor.execute(
                '''SELECT event_id, production_id, title, event_date, event_time,
                          location, url, active, available, past, sold_out,
                          last_checked, kulturticket, kulturticket_checked
                   FROM events
                   ORDER BY event_date DESC, event_time DESC, event_id DESC'''
            ).fetchall()
        return [
            (
                self._event_from_row(row),
                bool(row['active']),
                bool(row['available']),
                bool(row['past']),
                bool(row['sold_out']),
                self._parse_timestamp(row['last_checked']),
                (bool(row['kulturticket']) if row['kulturticket_checked'] else None),
            )
            for row in rows
        ]

    def events_to_redraw_at_start(self, checked_at: datetime) -> list[Event]:
        with self._cursor() as cursor:
            rows = cursor.execute(
                '''
                SELECT e.* FROM events e
                WHERE e.start_redrawn = 0
                  AND e.past = 0
                  AND EXISTS (SELECT 1 FROM messages m WHERE m.event_id = e.event_id)
                ORDER BY e.event_date, e.event_time, e.event_id
                '''
            ).fetchall()
        events = [self._event_from_row(row) for row in rows]
        return [event for event in events if event.is_past(checked_at)]

    def events_within_hours(self, checked_at: datetime, hours: int) -> list[Event]:
        '''Get events that are within the specified hours from now.'''
        with self._cursor() as cursor:
            rows = cursor.execute(
                '''
                SELECT * FROM events 
                WHERE active = 1 AND past = 0
                ORDER BY event_date, event_time, event_id
                '''
            ).fetchall()
        events = [self._event_from_row(row) for row in rows]
        return [event for event in events if event.is_within_hours(checked_at, hours)]
    
    def events_to_check(self, checked_at: datetime) -> list[Event]:
        '''Get events that should be checked (active and past, but not sold out).
        
        Sold out events are not in this list because they need special handling.
        '''
        with self._cursor() as cursor:
            rows = cursor.execute(
                '''
                SELECT * FROM events 
                WHERE active = 1 AND past = 0 AND sold_out = 0
                ORDER BY event_date, event_time, event_id
                '''
            ).fetchall()
        events = [self._event_from_row(row) for row in rows]
        # Filter by hours - sold out events are excluded from this method
        return [event for event in events if event.is_within_hours(checked_at, 3 * 24)]
    
    def get_sold_out_events_within_window(self, checked_at: datetime) -> list[Event]:
        '''Get sold out events that are within the notification window and should be checked.
        
        These events should be queried to see if tickets become available.
        '''
        with self._cursor() as cursor:
            rows = cursor.execute(
                '''
                SELECT * FROM events 
                WHERE active = 1 AND past = 0 AND sold_out = 1
                ORDER BY event_date, event_time, event_id
                '''
            ).fetchall()
        events = [self._event_from_row(row) for row in rows]
        # Filter by hours - only check sold out events within the notification window
        return [event for event in events if event.is_within_hours(checked_at, 3 * 24)]

    def mark_start_redrawn(self, event_id: str) -> None:
        with self._cursor() as cursor:
            cursor.execute(
                'UPDATE events SET start_redrawn = 1 WHERE event_id = ?',
                (event_id,),
            )

    def mark_advance_checked(self, event_id: str) -> None:
        '''Mark an event as having been checked for advance notification.'''
        with self._cursor() as cursor:
            cursor.execute(
                'UPDATE events SET advance_checked = 1 WHERE event_id = ?',
                (event_id,),
            )

    def mark_past(self, event_id: str) -> None:
        '''Mark an event as past so it won't be investigated anymore.'''
        with self._cursor() as cursor:
            cursor.execute(
                'UPDATE events SET past = 1 WHERE event_id = ?',
                (event_id,),
            )
    
    def clear_sold_out(self, event_id: str) -> None:
        '''Clear the sold out flag for an event.'''
        with self._cursor() as cursor:
            cursor.execute(
                'UPDATE events SET sold_out = 0 WHERE event_id = ?',
                (event_id,),
            )

    def needs_advance_check(self, checked_at: datetime, hours: int = 3 * 24) -> list[Event]:
        '''Get events that need advance checking (not yet checked and within 4 days).'''
        with self._cursor() as cursor:
            rows = cursor.execute(
                '''
                SELECT * FROM events 
                WHERE active = 1 AND past = 0 AND sold_out = 0
                  AND advance_checked = 0
                ORDER BY event_date, event_time, event_id
                '''
            ).fetchall()
        events = [self._event_from_row(row) for row in rows]
        return [event for event in events if event.is_within_hours(checked_at, 4 * 24)]
    
    def events_needing_advance_check_sorted(self, checked_at: datetime) -> list[tuple[Event, int]]:
        '''Get events needing advance check sorted by their next check time (earliest first).
        
        Returns list of (event, minutes_until_check) tuples.
        Only considers events within 4 days that haven't been advance-checked yet.
        '''
        
        events = self.needs_advance_check(checked_at, 3 * 24)
        results = []
        
        for event in events:
            # Calculate when this event will be exactly 3 days away
            check_time = event.advance_check_time(checked_at, 3 * 24)
            minutes_until = int((check_time - checked_at).total_seconds() / 60)
            
            # Only include if within the next 4 days window and in the future
            if minutes_until >= 0 and event.is_within_hours(checked_at, 4 * 24):
                results.append((event, minutes_until))
        
        # Sort by minutes until check (earliest first)
        results.sort(key=lambda x: x[1])
        return results
    
    def clear_advance_checked_for_inactive(self, checked_at: datetime) -> None:
        '''Clear advance_checked flag for events outside the notification window.'''
        with self._cursor() as cursor:
            # Reset advance_checked for events that are now outside the 4-day window
            # This allows them to be checked again if they re-enter the window
            cursor.execute('''
                UPDATE events SET advance_checked = 0
                WHERE advance_checked = 1
                  AND active = 0
            ''')
    
    def next_advance_check_delay(self, checked_at: datetime, max_wait_minutes: int = 60) -> int:
        '''Calculate how long to wait until the next advance check.
        
        Returns the number of minutes to wait until the earliest event needs checking,
        or max_wait_minutes if no events need checking soon.
        '''
        events = self.events_needing_advance_check_sorted(checked_at)
        
        if not events:
            return max_wait_minutes
        
        # Get the minutes until the first event needs checking
        # Add a small buffer to avoid missing the window
        minutes_until = max(0, events[0][1])
        
        # Don't wait longer than max_wait_minutes
        return min(minutes_until, max_wait_minutes)
    
    def events_to_mark_past(self, checked_at: datetime) -> list[Event]:
        '''Get events that should be marked as past (as soon as they start).'''
        # Get all active events that aren't already marked as past
        with self._cursor() as cursor:
            rows = cursor.execute(
                'SELECT * FROM events WHERE active = 1 AND past = 0 ORDER BY event_date, event_time, event_id'
            ).fetchall()
        events = [self._event_from_row(row) for row in rows]
        results = []
        
        for event in events:
            # Check if event has started (is_past now includes the start minute)
            if event.is_past(checked_at):
                results.append(event)
        
        return results
    
    def next_mark_past_delay(self, checked_at: datetime) -> int:
        '''Calculate how long to wait until the next event should be marked as past.
        
        Returns the number of seconds to wait until the earliest event starts.
        Returns 30 seconds if no events need marking soon.
        '''
        # Get active events that aren't already marked as past
        with self._cursor() as cursor:
            rows = cursor.execute(
                'SELECT * FROM events WHERE active = 1 AND past = 0 ORDER BY event_date, event_time, event_id'
            ).fetchall()
        events = [self._event_from_row(row) for row in rows]
        min_delay = None  # Track minimum delay
        
        for event in events:
            if not event.is_past(checked_at):
                # Calculate when this event will start
                event_dt = datetime.combine(event.date, datetime.strptime(event.time, '%H:%M').time())
                event_dt = event_dt.replace(tzinfo=checked_at.tzinfo)
                seconds_until = int((event_dt - checked_at).total_seconds())
                
                # Only consider events within the next 2 minutes (we'll mark them within 1 minute)
                if 0 < seconds_until <= 120:
                    # Mark 30 seconds after start to ensure we catch it
                    delay = seconds_until + 30
                    if min_delay is None or delay < min_delay:
                        min_delay = delay
        
        # Return minimum delay or default to 30 seconds
        return min_delay if min_delay is not None else 30

    @staticmethod
    def _parse_timestamp(value: str) -> datetime:
        try:
            return datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return now()

    @staticmethod
    def _event_from_row(row: sqlite3.Row) -> Event:
        return Event(
            id=row['event_id'],
            production_id=row['production_id'],
            title=row['title'],
            date=datetime.strptime(row['event_date'], '%Y-%m-%d').date(),
            time=row['event_time'],
            location=row['location'],
            url=row['url'],
        )

    def is_event_past(self, event_id: str) -> bool:
        '''Check if an event is marked as past.'''
        with self._cursor() as cursor:
            row = cursor.execute(
                'SELECT past FROM events WHERE event_id = ?', (event_id,)
            ).fetchone()
        return row is not None and bool(row['past'])

    def is_event_sold_out(self, event_id: str) -> bool:
        '''Check if an event is marked as sold out.'''
        with self._cursor() as cursor:
            row = cursor.execute(
                'SELECT sold_out FROM events WHERE event_id = ?', (event_id,)
            ).fetchone()
        return row is not None and bool(row['sold_out'])

    def is_event_kulturticket_checked(self, event_id: str) -> bool:
        '''Check if the Kulturticket support of an event is known.'''
        with self._cursor() as cursor:
            row = cursor.execute(
                'SELECT kulturticket_checked FROM events WHERE event_id = ?',
                (event_id,),
            ).fetchone()
        return row is not None and bool(row['kulturticket_checked'])

    def event_kulturticket(self, event_id: str) -> bool | None:
        '''Whether the event accepts the Kulturticket; None if never checked.'''
        with self._cursor() as cursor:
            row = cursor.execute(
                'SELECT kulturticket, kulturticket_checked FROM events WHERE event_id = ?',
                (event_id,),
            ).fetchone()
        if row is None or not row['kulturticket_checked']:
            return None
        return bool(row['kulturticket'])

    def set_event_kulturticket(self, event_id: str, supported: bool) -> None:
        '''Store the Kulturticket check result for an event.'''
        with self._cursor() as cursor:
            cursor.execute(
                'UPDATE events SET kulturticket = ?, kulturticket_checked = 1 '
                'WHERE event_id = ?',
                (1 if supported else 0, event_id),
            )

    def events_needing_kulturticket_check(self, checked_at: datetime) -> list[Event]:
        '''Events for which the Kulturticket support is still unknown.

        Only active events that are not past, not sold out and inside the
        three day window can be checked at all.
        '''
        with self._cursor() as cursor:
            rows = cursor.execute(
                '''
                SELECT * FROM events
                WHERE active = 1 AND past = 0 AND sold_out = 0 AND kulturticket_checked = 0
                ORDER BY event_date, event_time, event_id
                '''
            ).fetchall()
        events = [self._event_from_row(row) for row in rows]
        window_hours = KULTURTICKET_WINDOW_DAYS * 24
        return [event for event in events if event.is_within_hours(checked_at, window_hours)]

    def get_messages(self, event_id: str) -> list[MessageRef]:
        with self._cursor() as cursor:
            rows = cursor.execute(
                'SELECT * FROM messages WHERE event_id = ?', (event_id,)
            ).fetchall()
        return [
            MessageRef(
                event_id=row['event_id'],
                user_id=row['user_id'],
                channel_id=row['channel_id'],
                message_id=row['message_id'],
            )
            for row in rows
        ]

    def all_messages(self) -> list[MessageRef]:
        with self._cursor() as cursor:
            rows = cursor.execute(
                'SELECT * FROM messages ORDER BY event_id, user_id'
            ).fetchall()
        return [
            MessageRef(
                event_id=row['event_id'],
                user_id=row['user_id'],
                channel_id=row['channel_id'],
                message_id=row['message_id'],
            )
            for row in rows
        ]

    def save_message(self, event_id: str, user_id: str, channel_id: str, message_id: str) -> None:
        with self._cursor() as cursor:
            cursor.execute(
                '''
                INSERT INTO messages (event_id, user_id, channel_id, message_id)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(event_id, user_id) DO UPDATE SET
                    channel_id = excluded.channel_id,
                    message_id = excluded.message_id
                ''',
                (event_id, user_id, channel_id, message_id),
            )

    def delete_message(self, event_id: str, user_id: str) -> None:
        with self._cursor() as cursor:
            cursor.execute(
                'DELETE FROM messages WHERE event_id = ? AND user_id = ?',
                (event_id, user_id),
            )

    def has_message(self, event_id: str, user_id: str) -> bool:
        with self._cursor() as cursor:
            row = cursor.execute(
                'SELECT 1 FROM messages WHERE event_id = ? AND user_id = ?',
                (event_id, user_id),
            ).fetchone()
        return row is not None

    def delete_user_data(self, user_id: str) -> None:
        with self._cursor() as cursor:
            cursor.execute('DELETE FROM messages WHERE user_id = ?', (user_id,))
            cursor.execute('DELETE FROM dm_channels WHERE user_id = ?', (user_id,))
            cursor.execute('DELETE FROM subscriptions WHERE user_id = ?', (user_id,))

    def get_dm_channel(self, user_id: str) -> str | None:
        with self._cursor() as cursor:
            row = cursor.execute(
                'SELECT channel_id FROM dm_channels WHERE user_id = ?', (user_id,)
            ).fetchone()
        return str(row['channel_id']) if row else None

    def save_dm_channel(self, user_id: str, channel_id: str) -> None:
        with self._cursor() as cursor:
            cursor.execute(
                '''
                INSERT INTO dm_channels (user_id, channel_id) VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET channel_id = excluded.channel_id
                ''',
                (user_id, channel_id),
            )

    def set_subscription(self, user_id: str, production_id: str, subscribed: bool) -> None:
        with self._cursor() as cursor:
            cursor.execute(
                '''
                INSERT INTO subscriptions (user_id, production_id, subscribed) VALUES (?, ?, ?)
                ON CONFLICT(user_id, production_id) DO UPDATE SET subscribed = excluded.subscribed
                ''',
                (user_id, production_id, int(subscribed)),
            )
            if subscribed and production_id == WILDCARD:
                cursor.execute(
                    '''
                    DELETE FROM subscriptions
                    WHERE user_id = ? AND production_id != ? AND subscribed = 0
                    ''',
                    (user_id, WILDCARD),
                )

    def clear_subscription(self, user_id: str, production_id: str) -> None:
        with self._cursor() as cursor:
            cursor.execute(
                'DELETE FROM subscriptions WHERE user_id = ? AND production_id = ?',
                (user_id, production_id),
            )

    def list_subscriptions(self, user_id: str) -> list[Subscription]:
        with self._cursor() as cursor:
            rows = cursor.execute(
                '''
                SELECT s.production_id, s.subscribed, COALESCE(p.title, '') AS title
                FROM subscriptions s
                LEFT JOIN production_names p ON p.production_id = s.production_id
                WHERE s.user_id = ?
                ORDER BY s.production_id
                ''',
                (user_id,),
            ).fetchall()
        return [
            Subscription(
                production_id=row['production_id'],
                subscribed=bool(row['subscribed']),
                title=row['title'],
            )
            for row in rows
        ]

    def all_rules(self) -> dict[str, dict[str, bool]]:
        with self._cursor() as cursor:
            rows = cursor.execute(
                'SELECT user_id, production_id, subscribed FROM subscriptions'
            ).fetchall()
        rules: dict[str, dict[str, bool]] = {}
        for row in rows:
            rules.setdefault(row['user_id'], {})[row['production_id']] = bool(row['subscribed'])
        return rules

    def production_names(self) -> list[tuple[str, str]]:
        with self._cursor() as cursor:
            rows = cursor.execute(
                'SELECT production_id, title FROM production_names ORDER BY title'
            ).fetchall()
        return [(row['production_id'], row['title']) for row in rows]

    def production_title(self, production_id: str) -> str:
        with self._cursor() as cursor:
            row = cursor.execute(
                'SELECT title FROM production_names WHERE production_id = ?',
                (production_id,),
            ).fetchone()
        return str(row['title']) if row else ''

    def active_available_events(self, production_id: str | None = None) -> list[Event]:
        '''Return active events with available seats, optionally for one production.'''
        query = 'SELECT * FROM events WHERE active = 1 AND available = 1'
        params: tuple[str, ...] = ()
        if production_id is not None:
            query += ' AND production_id = ?'
            params = (production_id,)
        query += ' ORDER BY event_date, event_time, event_id'
        with self._cursor() as cursor:
            rows = cursor.execute(query, params).fetchall()
        return [self._event_from_row(row) for row in rows]


__all__ = ['WILDCARD', 'Database', 'EventState', 'MessageRef', 'Subscription']
