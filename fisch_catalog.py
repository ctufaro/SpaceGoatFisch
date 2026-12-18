"""Validated immutable vocabulary, loaded once and shared for a server session."""
from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path
import sys
import unicodedata


def normalized_name(value):
    return ' '.join(unicodedata.normalize('NFKC',value).split())


def names(values, label):
    if not isinstance(values,list) or not values:
        raise ValueError('Catalog '+label+' must be a nonempty list')
    canonical = {}
    for value in values:
        if not isinstance(value,str) or not normalized_name(value):
            raise ValueError('Invalid catalog '+label+' name')
        value = normalized_name(value)
        canonical.setdefault(value.casefold(),value)
    return tuple(sorted(canonical.values(),key=lambda v:(-len(v),v.casefold())))


@dataclass(frozen=True)
class Catalog:
    species: tuple[str,...]
    rarities: tuple[str,...]
    mutations: tuple[str,...]
    attributes: tuple[str,...]
    collected_on: str | None
    path: str

    def summary(self):
        return {'species':len(self.species),'rarities':len(self.rarities),
                'mutations':len(self.mutations),'attributes':len(self.attributes),
                'collected_on':self.collected_on}


@lru_cache(maxsize=8)
def load_catalog(path=None):
    selected = Path(path) if path else Path(getattr(sys,'_MEIPASS',Path(__file__).resolve().parent))/'fisch_catalog.json'
    with selected.open(encoding='utf-8-sig') as handle:
        data = json.load(handle)
    if not isinstance(data,dict) or data.get('schema_version') != 1:
        raise ValueError('Unsupported Fisch catalog schema')
    records = data.get('species')
    if not isinstance(records,list) or not all(isinstance(r,dict) and isinstance(r.get('name'),str) for r in records):
        raise ValueError('Catalog species must contain named records')
    # Source notes/limitations are metadata, not executable parser instructions.
    return Catalog(names([r['name'] for r in records],'species'),names(data.get('rarities'),'rarities'),
                   names(data.get('mutations'),'mutations'),names(data.get('attributes'),'attributes'),
                   data.get('collected_on'),str(selected))
