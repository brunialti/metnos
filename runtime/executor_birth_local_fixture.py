"""Local calendar and registry states owned by the Birth property observer."""
from __future__ import annotations

import ast
import base64
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path


_STAMP = '2026-10-10T10:15:00Z'
_TURN = 'birth-round-trip'
_VEVENT = re.compile(r'^BEGIN:VEVENT\r?\n.*?^END:VEVENT\r?$', re.M | re.S)
_UID = re.compile(r'^UID:([^\r\n]+)', re.M)


def _digest(data: bytes) -> str:
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def _state_digest(value) -> str:
    return _digest(json.dumps(value, sort_keys=True).encode())


def _registry_schema(runtime: Path) -> str:
    # Read the schema from the staged, authenticated support module without
    # importing that module (or any of the candidate's dependencies).
    tree = ast.parse((runtime / 'persons_registry.py').read_bytes())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == '_SCHEMA' for target in node.targets
        ):
            return ast.literal_eval(node.value)
    raise ValueError('registry_fixture_schema_unavailable')


def _crop_digests(directory: Path) -> dict:
    return {path.name: _digest(path.read_bytes()) for path in directory.glob('*.jpg')}


class LocalRecoveryFixture:
    def __init__(self, work: Path, domain: str, runtime: Path):
        self.domain = domain
        self.data = work / 'fixture'
        self.calendar = self.data / 'calendar.ics'
        self.db = self.data / 'persons.sqlite'
        self.crops = self.data / 'persons_examples'
        self.history = work / 'history'
        self.history.mkdir()
        self.environment = {
            'METNOS_USER_DATA': str(self.data),
            'METNOS_USER_CONFIG': str(work / 'config'),
            'METNOS_USER_STATE': str(work / 'state'),
            'METNOS_USER_CACHE': str(work / 'cache'),
            'METNOS_CALENDAR_ICS': str(self.calendar),
            'METNOS_HISTORY_DIR': str(self.history),
            'METNOS_TURN_ID': _TURN,
        }
        if domain == 'local_calendar':
            events = ''.join(f'BEGIN:VEVENT\r\nUID:{uid}\r\n'
                             'DTSTAMP:20261010T101500Z\r\nDTSTART:20261010T110000Z\r\n'
                             f'DTEND:20261010T120000Z\r\nSUMMARY:{uid}\r\nEND:VEVENT\r\n'
                             for uid in ('test-id-1', 'birth-later-id-extra', 'birth-later-id'))
            self.calendar.write_bytes(('BEGIN:VCALENDAR\r\nVERSION:2.0\r\n' + events
                                       + 'END:VCALENDAR\r\n').encode())
        else:
            self._seed_registry(runtime)

    def _seed_registry(self, runtime: Path) -> None:
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript(_registry_schema(runtime))
            for name in ('Birth A', 'Birth B'):
                slug = name.lower().replace(' ', '_')
                payload = f'synthetic-crop-{slug}'.encode()
                checksum = hashlib.sha256(payload).hexdigest()
                crop = self.crops / slug / f'{checksum}.jpg'
                crop.parent.mkdir(parents=True)
                crop.write_bytes(payload)
                db.execute('INSERT INTO persons VALUES (?, ?, ?, ?, ?, ?)',
                           (slug, name, _STAMP, _STAMP, 1, 'fixture'))
                db.execute('''INSERT INTO person_examples
                           (person_slug, image_path, face_box, embedding, embedding_dim, sha256, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?)''',
                           (slug, str(crop), '[0,0,10,10]', bytes(512 * 4), 512, checksum, _STAMP))

    def objects(self) -> dict:
        if self.domain == 'local_calendar':
            raw = self.calendar.read_bytes().decode()
            return {_UID.search(block)[1]: block for block in _VEVENT.findall(raw)}
        objects = {}
        with closing(sqlite3.connect(self.db.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            for person in db.execute('SELECT * FROM persons ORDER BY slug'):
                slug = person['slug']
                examples = []
                for row in db.execute('''SELECT image_path, face_box, embedding, embedding_dim,
                                         sha256, created_at FROM person_examples
                                         WHERE person_slug = ? ORDER BY id''', (slug,)):
                    example = dict(row)
                    example['embedding_b64'] = base64.b64encode(example.pop('embedding')).decode()
                    examples.append(example)
                objects[slug] = {'backup': {'person': dict(person), 'examples': examples},
                                 'crops': _crop_digests(self.crops / slug)}
        return objects

    def digest(self) -> str:
        return _state_digest(self.objects())

    def targets(self, arguments: dict) -> set[str]:
        if self.domain == 'local_calendar':
            return set(arguments.get('event_ids') or [arguments.get('event_id')])
        return {name.lower().replace(' ', '_') for name in arguments.get('names', [])}

    def preserved_scope(self, before: dict, targets: set[str]) -> bool:
        remaining = {key: value for key, value in before.items() if key not in targets}
        return (bool(targets) and targets <= before.keys() and self.objects() == remaining
                and (self.domain == 'local_calendar'
                     or not any((self.crops / slug).exists() for slug in targets)))

    def source_digest(self, original: dict, target: str) -> str:
        if self.domain == 'local_calendar':
            return _digest(self.calendar.read_bytes())
        return _state_digest(original[target])

    def backup_digest(self, target: str, source_hash: str) -> str | None:
        if self.domain == 'local_calendar':
            copy = self.history / _TURN / 'blob' / f"{source_hash.removeprefix('sha256:')}.bin"
            return _digest(copy.read_bytes()) if copy.is_file() else None
        copies = list((self.history / _TURN / 'persons_backup').rglob(f'{target}.json'))
        if len(copies) != 1:
            return None
        return _state_digest({'backup': json.loads(copies[0].read_bytes()),
                              'crops': _crop_digests(copies[0].parent / f'{target}_crops')})
