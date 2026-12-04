from dataclasses import dataclass

from input_fields import InputError, fields, identifier
from listening.bundles import BundleStore


class BlindBasisConflict(Exception):
    pass


class BlindBasisMissing(Exception):
    pass


class ProtectedOverlap(Exception):
    pass


class ProtectedEvidencePending(Exception):
    pass


@dataclass(frozen=True)
class BlindEnvelope:
    round_id: str
    desk_id: str
    bundle_id: str
    blind_item: str
    basis: tuple[dict, ...]


def _validate_segment(segment):
    if not isinstance(segment, dict) or segment.keys() != {'start', 'end'}:
        raise InputError('basis entry segment must contain start and end')
    start, end = segment['start'], segment['end']
    if type(start) is not int or type(end) is not int or not 0 <= start < end:
        raise InputError('basis segment boundaries must be nonnegative integer frames')
    return start, end


def parse_blind_envelope(payload):
    if not isinstance(payload, dict):
        raise InputError('blind basis must be a JSON object')
    fields(payload, 'round_id', 'desk_id', 'bundle_id', 'blind_item', 'basis')
    round_id = identifier(payload['round_id'])
    desk_id = identifier(payload['desk_id'])
    bundle_id = identifier(payload['bundle_id'])
    blind_item = identifier(payload['blind_item'])
    if blind_item not in ('X', 'Y'):
        raise InputError('blind_item must be X or Y')
    raw_basis = payload['basis']
    if not isinstance(raw_basis, list) or not raw_basis:
        raise InputError('blind basis must contain provenance entries')
    entries = []
    for entry in raw_basis:
        fields(entry, 'bundle_id', 'round_id', 'item_id', 'source_ref', 'segment')
        item_id = identifier(entry['item_id'])
        if item_id not in ('X', 'Y'):
            raise InputError('basis entry item must be X or Y')
        start, end = _validate_segment(entry['segment'])
        entries.append({
            'bundle_id': identifier(entry['bundle_id']),
            'round_id': identifier(entry['round_id']),
            'item_id': item_id,
            'source_ref': identifier(entry['source_ref']),
            'start': start,
            'end': end,
        })
    return BlindEnvelope(round_id, desk_id, bundle_id, blind_item, tuple(entries))


class BlindBasisStore:
    def __init__(self, connection, desk_id=None):
        self.connection = connection
        self.desk_id = desk_id

    @staticmethod
    def initialize(connection):
        connection.executescript('''
            CREATE TABLE IF NOT EXISTS blind_basis (
                bundle_id TEXT NOT NULL,
                round_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                source_ref TEXT NOT NULL,
                start_frame INTEGER NOT NULL,
                end_frame INTEGER NOT NULL,
                PRIMARY KEY (bundle_id, item_id)
            );
            CREATE TABLE IF NOT EXISTS blind_marks (
                round_id TEXT PRIMARY KEY,
                bundle_id TEXT NOT NULL,
                blind_item TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS blind_pending (
                request_id TEXT PRIMARY KEY,
                round_id TEXT NOT NULL,
                item_id TEXT NOT NULL
            );
        ''')

    def install(self, envelope, path_round_id):
        if envelope.desk_id != self.desk_id:
            raise BlindBasisConflict('blind basis belongs to another desk')
        if envelope.round_id != path_round_id:
            raise BlindBasisConflict('blind basis belongs to another round')
        with self.connection:
            self.connection.execute('BEGIN IMMEDIATE')
            bundle = BundleStore(self.connection, self.desk_id).get_for_round(path_round_id)
            if bundle is None:
                raise BlindBasisMissing('no loaded bundle for this round')
            if bundle.bundle_id != envelope.bundle_id:
                raise BlindBasisConflict('blind basis does not match the loaded package')
            if bundle.get_item(envelope.blind_item) is None:
                raise BlindBasisConflict('protected item is absent from the loaded package')
            marked = self.connection.execute(
                'SELECT bundle_id, blind_item FROM blind_marks WHERE round_id = ?',
                (envelope.round_id,),
            ).fetchone()
            if marked is not None and tuple(marked) != (envelope.bundle_id, envelope.blind_item):
                raise BlindBasisConflict('round already carries a different blind marker')
            self.connection.execute(
                'INSERT OR IGNORE INTO blind_marks VALUES (?, ?, ?)',
                (envelope.round_id, envelope.bundle_id, envelope.blind_item),
            )
            self.connection.executemany('''
                INSERT OR IGNORE INTO blind_basis
                    (bundle_id, round_id, item_id, source_ref, start_frame, end_frame)
                VALUES (:bundle_id, :round_id, :item_id, :source_ref, :start, :end)
            ''', envelope.basis)

    def protected_item(self, round_id):
        row = self.connection.execute(
            'SELECT blind_item FROM blind_marks WHERE round_id = ?', (round_id,)
        ).fetchone()
        return None if row is None else row['blind_item']

    def provenance(self, bundle_id, item_id):
        row = self.connection.execute('''
            SELECT source_ref, start_frame, end_frame
              FROM blind_basis WHERE bundle_id = ? AND item_id = ?
        ''', (bundle_id, item_id)).fetchone()
        if row is None:
            return None
        return row['source_ref'], row['start_frame'], row['end_frame']

    def remember_pending(self, request_id, round_id, item_id):
        self.connection.execute('''
            INSERT OR REPLACE INTO blind_pending (request_id, round_id, item_id)
            VALUES (?, ?, ?)
        ''', (request_id, round_id, item_id))

    def get_pending(self, request_id):
        row = self.connection.execute(
            'SELECT round_id, item_id FROM blind_pending WHERE request_id = ?', (request_id,)
        ).fetchone()
        return None if row is None else (row['round_id'], row['item_id'])

    def clear_pending(self, request_id):
        self.connection.execute('DELETE FROM blind_pending WHERE request_id = ?', (request_id,))


def _overlaps(first_start, first_end, second_start, second_end):
    # Segments include the start frame and exclude the end frame, so touching
    # endpoints (one end equals the other start) do not share any frame.
    return first_start < second_end and second_start < first_end


def adjudicate_protected(connection, bundle, item_id, deliveries):
    """Decide a protected delivery against this desk's formal deliveries."""
    own = BlindBasisStore(connection).provenance(bundle.bundle_id, item_id)
    if own is None:
        raise ProtectedEvidencePending('protected item is missing provenance evidence')
    source_ref, start, end = own
    provenance = [
        BlindBasisStore(connection).provenance(prior_bundle_id, prior_item_id)
        for prior_bundle_id, prior_item_id in deliveries
    ]
    # Proven overlap has priority: even when other records still lack evidence,
    # a proven overlap decides the request as blocked.
    for prior in provenance:
        if prior is not None and prior[0] == source_ref and _overlaps(
            start, end, prior[1], prior[2],
        ):
            raise ProtectedOverlap('protected item overlaps a delivery already heard at this desk')
    if any(prior is None for prior in provenance):
        # A real delivery exists but its overlap cannot be ruled out.
        raise ProtectedEvidencePending('prior delivery cannot be checked for overlap')
