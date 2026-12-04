from uuid import uuid4

from catalog.compare import IncompatibleTakes, compare_takes
from catalog.materials import extract_frames
from catalog.takes import TakeCatalog
from input_fields import InputError, identifier, two_identifiers
from rounds.aliases import assign_aliases
from rounds.blind import BLIND_ITEMS, BlindRound, BlindRoundStore
from rounds.groups import DeskAssignment, IssuedRound, RoundStore
from rounds.packages import AnonymousItem, PackageRegistry, make_bundle
from rounds.source_map import FrozenSource, SourceMap


class RoundConflict(Exception):
    pass


def issue_round(connection, payload):
    if not isinstance(payload, dict):
        raise InputError('expected a JSON object')
    allowed = {'round_id', 'revision_ids', 'tolerance_ms', 'desk_ids', 'blind_first_item'}
    if payload.keys() - allowed:
        raise InputError('unexpected round field')
    for name in ('round_id', 'revision_ids', 'tolerance_ms', 'desk_ids'):
        if name not in payload:
            raise InputError('missing round field: ' + name)
    round_id = identifier(payload['round_id'])
    revision_ids = two_identifiers(payload['revision_ids'])
    desk_ids = two_identifiers(payload['desk_ids'])
    blind_item = None
    if 'blind_first_item' in payload:
        blind_item = identifier(payload['blind_first_item'])
        if blind_item not in BLIND_ITEMS:
            raise InputError('blind_first_item must be X or Y')
    catalog = TakeCatalog(connection)
    rounds = RoundStore(connection)
    packages = PackageRegistry(connection)
    sources = SourceMap(connection)

    with connection:
        connection.execute('BEGIN IMMEDIATE')
        revisions = tuple(catalog.get_revision(revision_id) for revision_id in revision_ids)
        if any(revision is None for revision in revisions):
            raise IncompatibleTakes('both selected revisions must exist')
        compare_takes(*revisions, payload['tolerance_ms'])
        if rounds.get_round(round_id) is not None:
            raise RoundConflict('round identifier is already issued')

        assignments = tuple(DeskAssignment(desk, seat) for seat, desk in enumerate(desk_ids, 1))
        rounds.insert(IssuedRound(round_id, assignments))
        if blind_item is not None:
            BlindRoundStore(connection).insert(BlindRound(round_id, blind_item))
        items, provenance = [], []
        for item_id, revision in assign_aliases(revisions):
            items.append(AnonymousItem(
                item_id, revision.sample_rate, revision.channels,
                extract_frames(revision.material, revision.segment),
            ))
            provenance.append(FrozenSource(
                round_id, item_id, revision.take_id, revision.revision_id, revision.script_id,
                revision.material.source_ref, revision.sample_rate, revision.channels,
                revision.segment.start, revision.segment.end,
            ))
        sources.insert_round_sources(provenance)
        bundles = []
        for desk in assignments:
            bundle = make_bundle('pkg-' + uuid4().hex, round_id, desk.desk_id, items)
            packages.insert(bundle)
            bundles.append(bundle.to_payload())
    return {'round_id': round_id, 'bundles': bundles}
