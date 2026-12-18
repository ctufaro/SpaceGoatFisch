"""Immutable observed facts, conservative parsing/tracking, and in-memory fan-out."""
from __future__ import annotations
import asyncio
from collections import deque
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from difflib import SequenceMatcher
import math
import re
import threading
import time
import unicodedata
import uuid

DEFAULT_RARITIES = ['Common', 'Uncommon', 'Unusual', 'Rare', 'Legendary', 'Mythical', 'Exotic', 'Secret', 'Limited', 'Divine']
DEFAULT_SPECIES = ['Santa Walrus', 'Cinnamon Cod', 'Trout', 'Carp', 'Bass', 'Sea Bass', 'Scylla', 'Whisker Bill', 'Colossal Squid', 'Subspace Pufferfish', 'Obsidian Salmon', 'Void Wood']
DEFAULT_MODIFIERS = ['Nuclear', 'Shiny', 'Thankful', 'Big', 'Giant', 'Darkened', 'Sparkling', 'Albino', 'Hexed', 'Plagued', 'Harmonized', 'Negative', 'Jolly', 'Typhoon', 'Fossilized']


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


@dataclass(frozen=True)
class OCRRow:
    text: str
    box: tuple[float, float, float, float]
    confidence: float | None = None


@dataclass(frozen=True)
class Message:
    raw_text: str
    box: tuple[float, float, float, float]
    confidence: float | None
    complete: bool


@dataclass(frozen=True)
class ParsedCatch:
    username: str
    species: str | None
    rarity: str
    weight_kg: float
    modifiers: tuple[str, ...]
    perfect_catch: bool | None
    issues: tuple[str, ...] = ()


@dataclass(frozen=True)
class CatchEvent:
    schema_version: int
    session_id: str
    event_id: int
    event_type: str
    observed_at: str
    username: str
    species: str | None
    rarity: str
    weight_kg: float
    modifiers: tuple[str, ...]
    perfect_catch: bool | None
    raw_text: str
    ocr_engine: str
    ocr_confidence: float | None
    inspection_reasons: tuple[str, ...] = ()
    ocr_box: tuple[float, float, float, float] | None = None

    def json(self):
        value = asdict(self)
        value['modifiers'] = list(self.modifiers)
        value['inspection_reasons'] = list(self.inspection_reasons)
        value['ocr_box'] = list(self.ocr_box) if self.ocr_box else None
        return value


class CatchParser:
    """Only correct whitespace and Unicode punctuation; never guess identities/numbers."""
    def __init__(self, species=None, rarities=None, modifiers=None):
        self.species = sorted(DEFAULT_SPECIES if species is None else species, key=len, reverse=True)
        self.rarities = DEFAULT_RARITIES if rarities is None else rarities
        self.modifiers = sorted(DEFAULT_MODIFIERS if modifiers is None else modifiers, key=len, reverse=True)
        rarities_regex = '|'.join(re.escape(x) for x in self.rarities)
        self.pattern = re.compile(
            r'^\[\s*System\s*\]\s*(?P<username>[A-Za-z0-9_]{1,20})\s*has\s*'
            r'(?P<perfect>perfectly\s*)?caught\s*an?\s*(?P<rarity>'+rarities_regex+r')\s*'
            r'(?P<weight>\d+(?:[.,]\d+)?)\s*kg\s*(?P<description>.*?)\s*[!.]+$', re.I)

    def parse(self, raw):
        text = ' '.join(unicodedata.normalize('NFKC', raw).split())
        match = self.pattern.fullmatch(text)
        if not match:
            raise ValueError('Incomplete or malformed catch: username, rarity, numeric weight, or completion missing')
        fields = match.groupdict()
        weight = float(fields['weight'].replace(',', '.'))
        if not math.isfinite(weight) or weight <= 0:
            raise ValueError('Weight must be finite and positive')
        description = fields['description'].strip()
        species = next((s for s in self.species if description.casefold() == s.casefold() or description.casefold().endswith(' '+s.casefold())), None)
        issues, modifiers = [], []
        if species is None:
            issues.append('Unknown species; original description retained in raw_text')
        else:
            prefix = description[:-len(species)].strip()
            while prefix:
                modifier = next((m for m in self.modifiers if prefix.casefold() == m.casefold() or prefix.casefold().startswith(m.casefold()+' ')), None)
                if modifier is None:
                    issues.append('Unrecognized modifier text: '+prefix)
                    break
                modifiers.append(modifier)
                prefix = prefix[len(modifier):].strip()
        rarity = next(r for r in self.rarities if r.casefold() == fields['rarity'].casefold())
        return ParsedCatch(fields['username'], species, rarity, weight, tuple(modifiers), bool(fields['perfect']), tuple(issues))


def reconstruct(rows):
    """Group any number of physical rows; clipped leading text stays a separate fragment."""
    groups = []
    for row in sorted(rows, key=lambda r: (r.box[1], r.box[0])):
        starts = bool(re.search(r'\[\s*System\s*\]', row.text, re.I))
        if not groups or starts or groups[-1][-1].text.rstrip().endswith(('!', '!.')):
            groups.append([row])
        else:
            groups[-1].append(row)
    result = []
    for group in groups:
        raw = '\n'.join(r.text for r in group)
        scores = [r.confidence for r in group if r.confidence is not None]
        box = (min(r.box[0] for r in group), min(r.box[1] for r in group), max(r.box[2] for r in group), max(r.box[3] for r in group))
        result.append(Message(raw, box, min(scores) if scores else None, bool(re.match(r'^\[\s*System\s*\]', raw, re.I) and re.search(r'[!.]+\s*$', raw))))
    return result


def normalized(text):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', text)).casefold()


def similar(a, b):
    a, b = normalized(a), normalized(b)
    if a == b:
        return True
    # Never fuzz changed weight digits or usernames; fuzzy matching is only an
    # observation overlap aid, never an event identity or permanent catch key.
    user = lambda s: re.search(r'\]([a-z0-9_]+?)has', s)
    ua, ub = user(a), user(b)
    if ua and ub and ua[1] != ub[1]:
        return False
    return (re.findall(r'\d+(?:[.,]\d+)?', a) == re.findall(r'\d+(?:[.,]\d+)?', b)
            and SequenceMatcher(None, a, b).ratio() >= .965)


class MessageTracker:
    """Ordered viewport overlap plus bounded recent views, with position diagnostics.

    Identical full viewports cannot prove another arrival. We suppress them and
    report the ambiguity rather than invent an event. New ordered occurrences
    after a scroll/append are accepted, even for identical catch payloads.
    """
    def __init__(self, capacity=128, ttl=30):
        self.previous = []
        self.views = deque(maxlen=capacity)
        self.ttl = ttl
        self.pending = None
        self.suppressed = 0
        self.diagnostic = 'Awaiting first viewport'

    def update(self, messages):
        now = time.monotonic()
        messages = list(messages)
        if not messages:
            return []
        if self.pending and now-self.pending[1] < 10 and not messages[0].raw_text.lstrip().startswith('[System]'):
            old = self.pending[0]
            fragment = messages[0]
            raw = old.raw_text+'\n'+fragment.raw_text
            messages[0] = Message(raw, fragment.box, min(x for x in [old.confidence, fragment.confidence] if x is not None) if old.confidence is not None or fragment.confidence is not None else None, bool(re.search(r'[!.]+\s*$', raw)))
        self.pending = (messages[-1], now) if not messages[-1].complete and re.match(r'^\[\s*System\s*\]', messages[-1].raw_text, re.I) else None
        old = self.previous
        overlap = 0
        for count in range(min(len(old), len(messages)), 0, -1):
            if all(similar(a.raw_text, b.raw_text) for a, b in zip(old[-count:], messages[:count])):
                overlap = count
                break
        if overlap:
            fresh = messages[overlap:]
            shift = messages[0].box[1]-old[-overlap].box[1]
            self.diagnostic = f'Ordered overlap {overlap}; vertical shift {shift:g}px'
            if len(old) == len(messages) == overlap:
                self.diagnostic += '; identical viewport cannot reveal unseen identical arrivals'
        elif any(now-seen < self.ttl and len(view) == len(messages) and all(similar(a.raw_text,b.raw_text) for a,b in zip(view,messages)) for seen,view in self.views):
            fresh = []
            self.diagnostic = 'Recent viewport redraw suppressed; insertion uncertain'
        else:
            # Match old messages in relative order, allowing OCR misses and row
            # movement. New bottom occurrences remain distinct from old matches.
            cursor, fresh = 0, []
            for message in messages:
                index = next((i for i in range(cursor,len(old)) if similar(old[i].raw_text,message.raw_text)), None)
                if index is None:
                    fresh.append(message)
                else:
                    cursor = index+1
            self.diagnostic = 'No contiguous overlap; ordered recovery (possible missed/clipped text)' if old else 'Initial visible messages'
        self.suppressed += len(messages)-len(fresh)
        self.previous = messages
        self.views.append((now,messages))
        return fresh


class HistoryError(ValueError):
    def __init__(self, reason, metadata):
        super().__init__(reason)
        self.reason, self.metadata = reason, metadata


@dataclass(eq=False)
class Subscriber:
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue
    dropped: bool = False
    pending: deque = field(default_factory=deque)
    scheduled: bool = False


class EventHub:
    """One lock covers commit, replay snapshot and subscriber registration."""
    def __init__(self, max_events=50000, subscriber_capacity=256):
        if max_events < 1 or subscriber_capacity < 1:
            raise ValueError('Retention and subscriber capacity must be positive')
        self.session_id = str(uuid.uuid4())
        self.events = deque(maxlen=max_events)
        self.next_id = 1
        self.lock = threading.RLock()
        self.subscribers = set()
        self.subscriber_capacity = subscriber_capacity
        self.slow_subscribers = 0

    def _metadata(self):
        return {'session_id': self.session_id, 'oldest_event_id': self.events[0].event_id if self.events else None,
                'latest_event_id': self.events[-1].event_id if self.events else None, 'retained_events': len(self.events)}

    def metadata(self):
        with self.lock:
            return self._metadata()

    def _history(self, after_id, session_id):
        metadata = self._metadata()
        if session_id is not None and session_id != self.session_id:
            raise HistoryError('session_changed', metadata)
        if after_id is not None:
            if session_id is None:
                raise HistoryError('session_id_required', metadata)
            if after_id < 0 or after_id >= self.next_id:
                raise HistoryError('invalid_cursor', metadata)
            if self.events and after_id < self.events[0].event_id-1:
                raise HistoryError('history_unavailable', metadata)
        return [event for event in self.events if after_id is None or event.event_id > after_id]

    def history(self, after_id=None, session_id=None):
        with self.lock:
            return {**self._metadata(), 'events': [e.json() for e in self._history(after_id,session_id)]}

    def latest(self):
        with self.lock:
            return {**self._metadata(), 'event': self.events[-1].json() if self.events else None}

    def publish(self, parsed, message, engine, observed_at=None, extra_issues=()):
        with self.lock:
            event = CatchEvent(1,self.session_id,self.next_id,'fish_caught',observed_at or utc_now(),
                               parsed.username,parsed.species,parsed.rarity,parsed.weight_kg,tuple(parsed.modifiers),
                               parsed.perfect_catch,message.raw_text,engine,message.confidence,
                               parsed.issues+tuple(extra_issues),message.box)
            self.events.append(event)
            self.next_id += 1
            # One scheduled callback per subscriber; the thread-to-loop bridge
            # is bounded too, even when the loop is busy or a client stalls.
            for subscriber in tuple(self.subscribers):
                if len(subscriber.pending)+subscriber.queue.qsize() >= self.subscriber_capacity:
                    subscriber.dropped = True
                    self.slow_subscribers += 1
                    self.subscribers.discard(subscriber)
                    subscriber.pending.clear()
                else:
                    subscriber.pending.append(event)
                if not subscriber.scheduled:
                    subscriber.scheduled = True
                    try:
                        subscriber.loop.call_soon_threadsafe(self._flush,subscriber)
                    except RuntimeError:
                        self.subscribers.discard(subscriber)
            return event

    def _flush(self, subscriber):
        with self.lock:
            if subscriber.dropped:
                while not subscriber.queue.empty():
                    subscriber.queue.get_nowait()
                subscriber.queue.put_nowait(None)
            elif subscriber in self.subscribers:
                while subscriber.pending:
                    subscriber.queue.put_nowait(subscriber.pending.popleft())
            subscriber.pending.clear()
            subscriber.scheduled = False

    def subscribe(self, after_id=None, session_id=None):
        with self.lock:
            replay = self._history(after_id,session_id)
            subscriber = Subscriber(asyncio.get_running_loop(),asyncio.Queue(self.subscriber_capacity))
            self.subscribers.add(subscriber)
            return subscriber, replay, self._metadata()

    def unsubscribe(self, subscriber):
        with self.lock:
            self.subscribers.discard(subscriber)

    def diagnostics(self):
        with self.lock:
            return {**self._metadata(), 'connected_subscribers':len(self.subscribers), 'slow_subscribers':self.slow_subscribers}
