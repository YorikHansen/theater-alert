'''Data models shared by the scraper, the database and Discord messages.'''

from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from theater_alert.config import BASE_URL

WHEELCHAIR_GROUP_KEYWORD = 'rollstuhl'


@dataclass(frozen=True)

class SeatGroup:
    '''A single, selectable price group of an event's seatmap.'''

    key: str
    name: str
    color: str
    price: Decimal
    available: bool = True

    @property
    def price_label(self) -> str:
        return f'{self.price:.2f} €'.replace('.', ',')

    @property
    def is_wheelchair(self) -> bool:
        '''Whether this group holds wheelchair spaces rather than regular seats.'''
        return WHEELCHAIR_GROUP_KEYWORD in self.name.casefold()

    def to_dict(self) -> dict[str, Any]:
        return {
            'key': self.key,
            'name': self.name,
            'color': self.color,
            'price': str(self.price),
            'available': self.available,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SeatGroup:
        try:
            price = Decimal(str(data['price']))
        except (InvalidOperation, KeyError, TypeError):
            price = Decimal(0)
        return cls(
            key=str(data.get('key', '')),
            name=str(data.get('name', '')),
            color=str(data.get('color', '#000000')),
            price=price,
            available=bool(data.get('available', True)),
        )


@dataclass(frozen=True)
class Seatmap:
    '''All seat groups of an event, plus an optional screenshot of the map.'''

    groups: tuple[SeatGroup, ...] = ()
    screenshot: bytes | None = field(default=None, compare=False, repr=False)

    @property
    def regular_groups(self) -> tuple[SeatGroup, ...]:
        '''Seat groups with regular seats, excluding wheelchair places.'''
        return tuple(group for group in self.groups if not group.is_wheelchair)

    @property
    def available(self) -> bool:
        return any(group.available for group in self.regular_groups)

    @property
    def fingerprint(self) -> str:
        payload = json.dumps(
            [group.to_dict() for group in self.groups],
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode('utf-8')).hexdigest()

    def to_json(self) -> str:
        image = base64.b64encode(self.screenshot).decode('ascii') if self.screenshot else ''
        return json.dumps(
            {'groups': [group.to_dict() for group in self.groups], 'image': image},
            ensure_ascii=False,
        )

    @classmethod
    def from_json(cls, raw: str) -> Seatmap:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return cls()
        if isinstance(data, list):
            data = {'groups': data, 'image': ''}
        if not isinstance(data, dict):
            return cls()
        groups = data.get('groups', [])
        if not isinstance(groups, list):
            groups = []
        image = data.get('image', '')
        screenshot = None
        if isinstance(image, str) and image:
            try:
                screenshot = base64.b64decode(image, validate=True)
            except (ValueError, TypeError):
                screenshot = None
        return cls(
            groups=tuple(SeatGroup.from_dict(item) for item in groups),
            screenshot=screenshot,
        )


@dataclass(frozen=True)
class Event:
    '''A single performance at Theater Kiel.'''

    id: str
    production_id: str
    title: str
    date: date
    time: str
    location: str
    url: str = ''

    @property
    def ticket_url(self) -> str:
        return f'{BASE_URL}webticket/shop?event={self.id}'

    @property
    def date_label(self) -> str:
        return self.date.strftime('%d.%m.%Y')

    @property
    def date_time_label(self) -> str:
        return f'{self.date_label} · {self.time} Uhr'

    def is_past(self, checked_at: datetime) -> bool:
        '''Check if event has started (passed the start time).'''
        if self.date != checked_at.date():
            return self.date < checked_at.date()
        match = re.match(r'(\d{1,2}):(\d{2})', self.time.strip())
        if not match:
            return False
        hour, minute = (int(part) for part in match.groups())
        return (hour, minute) <= (checked_at.hour, checked_at.minute)

    def is_future(self, checked_at: datetime) -> bool:
        return not self.is_past(checked_at)
    
    def is_within_hours(self, checked_at: datetime, hours: int) -> bool:
        '''Check if event is within the specified number of hours from now.'''
        time_diff = checked_at + timedelta(hours=hours)
        # Compare the event datetime with the time_diff datetime
        event_dt = datetime.combine(self.date, datetime.strptime(self.time, '%H:%M').time())
        event_dt = event_dt.replace(tzinfo=checked_at.tzinfo)
        return event_dt <= time_diff
    
    def mark_past_time(self, checked_at: datetime | None = None) -> datetime:
        '''Calculate when this event should be marked as past (immediately after start).
        
        If checked_at is provided, the returned datetime will have the same timezone.
        '''
        event_dt = datetime.combine(self.date, datetime.strptime(self.time, '%H:%M').time())
        # Mark as past 1 minute after start
        result = event_dt + timedelta(minutes=1)
        # Add timezone info if checked_at is provided
        if checked_at is not None:
            result = result.replace(tzinfo=checked_at.tzinfo)
        return result
    
    def advance_check_time(self, checked_at: datetime | None = None, hours: int = 3 * 24) -> datetime:
        '''Calculate when this event should be checked (when it will be exactly 'hours' in advance).
        
        If checked_at is provided, the returned datetime will have the same timezone.
        '''
        event_dt = datetime.combine(self.date, datetime.strptime(self.time, '%H:%M').time())
        # The check time is when the event is 'hours' away
        result = event_dt - timedelta(hours=hours)
        # Add timezone info if checked_at is provided
        if checked_at is not None:
            result = result.replace(tzinfo=checked_at.tzinfo)
        return result

    def notification_status(
        self, seatmap: Seatmap, checked_at: datetime
    ) -> Literal['available', 'sold_out', 'past']:
        if self.is_past(checked_at):
            return 'past'
        if not seatmap.available:
            return 'sold_out'
        return 'available'
