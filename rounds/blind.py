from dataclasses import dataclass

from rounds.groups import RoundStore
from rounds.packages import PackageRegistry
from rounds.source_map import SourceMap

BLIND_ITEMS = ('X', 'Y')


class BlindBasisUnavailable(Exception):
    pass


@dataclass(frozen=True)
class BlindRound:
    round_id: str
    blind_item: str


class BlindRoundStore:
    def __init__(self, connection):
        self.connection = connection

    @staticmethod
    def initialize(connection):
        connection.executescript('''
            CREATE TABLE IF NOT EXISTS blind_rounds (
                round_id TEXT PRIMARY KEY REFERENCES issued_rounds(round_id),
                blind_item TEXT NOT NULL CHECK (blind_item IN ('X', 'Y'))
            );
        ''')

    def insert(self, blind_round):
        self.connection.execute(
            'INSERT INTO blind_rounds VALUES (?, ?)',
            (blind_round.round_id, blind_round.blind_item),
        )

    def get(self, round_id):
        row = self.connection.execute(
            'SELECT blind_item FROM blind_rounds WHERE round_id = ?', (round_id,)
        ).fetchone()
        return None if row is None else BlindRound(round_id, row['blind_item'])


def _evidence_entry(package, item, source):
    return {
        'bundle_id': package.bundle_id,
        'round_id': package.round_id,
        'item_id': item.item_id,
        'source_ref': source.source_ref,
        'segment': {'start': source.start, 'end': source.end},
    }


def build_blind_basis(connection, round_id, desk_id):
    """Collect the provenance of every package ever issued to this desk."""
    blind_round = BlindRoundStore(connection).get(round_id)
    if blind_round is None:
        raise BlindBasisUnavailable('round is not issued as a blind-first round')
    if RoundStore(connection).seat_for(round_id, desk_id) is None:
        raise BlindBasisUnavailable('desk is not assigned to this round')
    packages = PackageRegistry(connection)
    own_package = packages.package_for_desk(round_id, desk_id)
    if own_package is None:
        raise BlindBasisUnavailable('no issued package for this desk and round')
    sources = SourceMap(connection)
    entries = []
    for package in packages.packages_for_desk(desk_id):
        for item in package.items:
            source = sources.get_source(package.round_id, item.item_id)
            if source is not None:
                entries.append(_evidence_entry(package, item, source))
    entries.sort(key=lambda entry: (entry['round_id'], entry['item_id'], entry['bundle_id']))
    return {
        'round_id': round_id,
        'desk_id': desk_id,
        'bundle_id': own_package.bundle_id,
        'blind_item': blind_round.blind_item,
        'basis': entries,
    }
