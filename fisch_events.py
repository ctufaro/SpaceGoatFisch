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
from fisch_catalog import load_catalog, normalized_name

# Backwards-compatible exported vocabulary constants; the catalog is primary.
_CATALOG = load_catalog()
DEFAULT_RARITIES = _CATALOG.rarities
DEFAULT_SPECIES = _CATALOG.species
DEFAULT_MODIFIERS = _CATALOG.mutations + _CATALOG.attributes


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
    rarity: str | None
    weight_kg: float
    modifiers: tuple[str, ...]
    perfect_catch: bool | None
    issues: tuple[str, ...] = ()
    mutations: tuple[str, ...] = ()
    attributes: tuple[str, ...] = ()
    unrecognized_text: tuple[str, ...] = ()
    resolution_method: str = 'deterministic'
    description: str = ''


@dataclass(frozen=True)
class CatchEvent:
    schema_version: int
    session_id: str
    event_id: int
    event_type: str
    observed_at: str
    username: str
    species: str | None
    rarity: str | None
    weight_kg: float
    modifiers: tuple[str, ...]
    perfect_catch: bool | None
    raw_text: str
    ocr_engine: str
    ocr_confidence: float | None
    inspection_reasons: tuple[str, ...] = ()
    ocr_box: tuple[float, float, float, float] | None = None
    mutations: tuple[str, ...] = ()
    attributes: tuple[str, ...] = ()
    unrecognized_text: tuple[str, ...] = ()
    resolution_method: str = 'deterministic'

    def json(self):
        value = asdict(self)
        for key in ('modifiers','mutations','attributes','unrecognized_text'):
            value[key] = list(value[key])
        value['inspection_reasons'] = list(self.inspection_reasons)
        value['ocr_box'] = list(self.ocr_box) if self.ocr_box else None
        return value


class CatchParser:
    """Exact catalog matching before any optional model assistance.

    Longest species suffix wins, even when shorter suffixes also exist. Modifier
    segmentation considers all whole-token paths, rather than losing tokens after
    an unknown word or blindly choosing a greedy prefix. Catalog rarity hints
    never override the observed rarity or reject an event-season variant.
    """
    def __init__(self, species=None, rarities=None, modifiers=None, catalog=None):
        self.catalog = catalog or _CATALOG
        def ordered(values):
            canonical = {}
            for value in values:
                value = normalized_name(value)
                canonical.setdefault(value.casefold(),value)
            return sorted(canonical.values(),key=lambda v:(-len(v),v.casefold()))
        # Optional legacy config lists extend, rather than replace, the catalog.
        self.species = ordered(self.catalog.species + tuple(species or ()))
        self.rarities = ordered(self.catalog.rarities + tuple(rarities or ()))
        self.mutations = ordered(self.catalog.mutations + tuple(m for m in (modifiers or ())
                                if normalized_name(m).casefold() not in {a.casefold() for a in self.catalog.attributes}))
        self.attributes = ordered(self.catalog.attributes)
        self.modifiers = ordered(self.mutations + self.attributes)
        self.rarity_names = {r.casefold():r for r in self.rarities}
        self.mutation_names = {m.casefold() for m in self.mutations}
        self.attribute_names = {a.casefold() for a in self.attributes}
        envelope = (r'^\[\s*System\s*\]\s*(?P<username>[A-Za-z0-9_]{1,20})\s*has\s*'
                    r'(?P<perfect>perfectly\s*)?caught\s*an?\s*')
        ending = r'(?P<weight>\d+(?:[.,]\d+)?)\s*kg\s*(?P<description>.*?)\s*[!.]+$'
        self.pattern = re.compile(envelope+r'(?P<rarity>'+'|'.join(re.escape(r) for r in self.rarities)+r')\s*'+ending,re.I)
        self.unknown_rarity_pattern = re.compile(envelope+r'(?P<rarity>[^\d]+?)\s+'+ending,re.I)
        self.modifier_tokens = [(name,tuple(name.casefold().split())) for name in self.modifiers]

    def resolve_description(self, description):
        tokens = normalized_name(description).split()
        folded = [t.casefold() for t in tokens]
        species = None
        suffix_length = 0
        for name in self.species:
            suffix = name.casefold().split()
            if len(suffix)<=len(tokens) and folded[-len(suffix):] == suffix:
                species, suffix_length = name,len(suffix)
                break
        prefix = tokens[:-suffix_length] if species else tokens
        lower = [t.casefold() for t in prefix]
        # Dynamic programming: minimize unknown tokens, then preserve multiple
        # equally valid segmentations as ambiguity. Bound alternatives to two.
        choices = {len(prefix):(0,[()])}
        for index in range(len(prefix)-1,-1,-1):
            cost,tail = choices[index+1]
            options = [(cost+1,tuple(((False,prefix[index]),)+path for path in tail))]
            for name,parts in self.modifier_tokens:
                end = index+len(parts)
                if lower[index:end] == list(parts):
                    remaining,paths = choices[end]
                    options.append((remaining,tuple(((True,name),)+path for path in paths)))
            best = min(cost for cost,_ in options)
            paths = []
            for cost,variants in options:
                if cost == best:
                    for path in variants:
                        if path not in paths:
                            paths.append(path)
                        if len(paths)>=2:
                            break
                if len(paths)>=2:
                    break
            choices[index] = best,paths
        _,paths = choices[0]
        path = paths[0]
        known,unresolved,pending = [],[],[]
        for recognized,value in path:
            if recognized:
                if pending:
                    unresolved.append(' '.join(pending))
                    pending = []
                known.append(value)
            else:
                pending.append(value)
        if pending:
            unresolved.append(' '.join(pending))
        unresolved = tuple(unresolved)
        issues = []
        if species is None:
            issues.append('Unknown species; original description retained in raw_text')
        if unresolved:
            issues.append('Unrecognized description text: '+' | '.join(unresolved))
        if len(paths)>1:
            issues.append('Ambiguous modifier segmentation; catalog has multiple valid interpretations')
            # Do not pick one interpretation as a confident observed fact.
            known = []
            unresolved = (normalized_name(' '.join(prefix)),) if prefix else ()
        mutations = tuple(n for n in known if n.casefold() in self.mutation_names)
        attributes = tuple(n for n in known if n.casefold() in self.attribute_names)
        overlap = set(n.casefold() for n in known) & self.mutation_names & self.attribute_names
        if overlap:
            issues.append('Ambiguous mutation/attribute classification: '+', '.join(sorted(overlap)))
        return species,tuple(known),mutations,attributes,unresolved,tuple(issues)

    def parse(self, raw):
        text = normalized_name(raw)
        match = self.pattern.fullmatch(text) or self.unknown_rarity_pattern.fullmatch(text)
        if not match:
            raise ValueError('Incomplete or malformed catch: username, rarity, numeric weight, or completion missing')
        fields = match.groupdict()
        if fields['rarity'].rstrip().endswith('-'):
            raise ValueError('Negative or malformed weight')
        weight = float(fields['weight'].replace(',', '.'))
        if not math.isfinite(weight) or weight <= 0:
            raise ValueError('Weight must be finite and positive')
        description = fields['description'].strip()
        species,modifiers,mutations,attributes,unresolved,issues = self.resolve_description(description)
        observed_rarity = fields['rarity'].strip()
        rarity = self.rarity_names.get(observed_rarity.casefold())
        if rarity is None:
            issues += ('Unknown rarity: '+observed_rarity,)
            unresolved = ('rarity: '+observed_rarity,)+unresolved
        return ParsedCatch(fields['username'],species,rarity,weight,modifiers,bool(fields['perfect']),
                           issues,mutations,attributes,unresolved,'deterministic',description)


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
                               parsed.issues+tuple(extra_issues),message.box,parsed.mutations,parsed.attributes,
                               parsed.unrecognized_text,parsed.resolution_method)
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
