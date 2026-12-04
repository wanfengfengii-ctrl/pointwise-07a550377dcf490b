import sqlite3
from concurrent.futures import ThreadPoolExecutor
from http.client import RemoteDisconnected

from tests.support import ClassroomCase, DESKS

TAKES = [
    {
        'take_id': 'take-' + revision, 'revision_id': revision, 'source_ref': source,
        'script_id': 'bridge', 'sample_rate': 1000, 'channels': 1,
        'segment': {'start': start, 'end': end},
        'frames': [[5 if source == 'A' else 7], [11], [19], [29]],
    }
    for revision, source, start, end in (
        ('a-old', 'A', 0, 2),
        ('a-cross', 'A', 1, 4),
        ('a-next', 'A', 2, 4),
        ('b-equal', 'B', 1, 4),
    )
]


class BlindFirstCase(ClassroomCase):
    def register_blind_takes(self):
        for take in TAKES:
            self.school.request('office', '/takes', take).require(201)

    def issue_round(self, round_id, first, second, *, protected=None):
        payload = {
            'round_id': round_id, 'revision_ids': [first, second],
            'desk_ids': list(DESKS.values()), 'tolerance_ms': 1,
        }
        if protected is not None:
            payload['blind_first_item'] = protected
        issued = self.school.request('office', '/rounds', payload).require(201)
        self.school.load(issued)
        return issued

    def basis(self, role, round_id, status=200):
        return self.school.request(
            'office', f'/rounds/{round_id}/blind-basis/{DESKS[role]}',
        ).require(status)

    def install(self, role, round_id, record, status=200):
        return self.school.request(
            role, f'/rounds/{round_id}/blind-basis', record,
        ).require(status)

    def listen(self, role, round_id, request_id, item_id, status):
        return self.school.listen(role, round_id, request_id, item_id, status=status)

    def receipt(self, role, request_id, status=200):
        return self.school.request(role, f'/listen-receipts/{request_id}').require(status)


class TestIssueBasis(BlindFirstCase):
    def test_blind_first_item_validation(self):
        self.register_blind_takes()
        good = {
            'round_id': 'trial', 'revision_ids': ['a-cross', 'b-equal'],
            'desk_ids': list(DESKS.values()), 'tolerance_ms': 1,
        }
        for bad_value in ('Z', 'x', '', 3):
            with self.subTest(bad_value=bad_value):
                self.assertEqual(
                    self.school.request('office', '/rounds', {**good, 'blind_first_item': bad_value}).status,
                    422,
                )
        self.assertEqual(
            self.school.request('office', '/rounds', {**good, 'unexpected': 'X'}).status, 422,
        )
        issued = self.school.request('office', '/rounds', {**good, 'blind_first_item': 'X'})
        self.assertEqual(issued.status, 201)
        self.assertEqual({bundle['desk_id'] for bundle in issued.body['bundles']}, set(DESKS.values()))
        # Omitting the field still issues a normal round, and its bundles keep the V1 shape.
        normal = self.school.request('office', '/rounds', {**good, 'round_id': 'plain'})
        self.assertEqual(normal.status, 201)
        self.assertEqual(set(normal.body['bundles'][0]), {'bundle_id', 'round_id', 'desk_id', 'items'})

    def test_basis_envelope_and_404(self):
        self.register_blind_takes()
        self.issue_round('old', 'a-old', 'b-equal')
        self.issue_round('trial', 'a-cross', 'b-equal', protected='X')
        self.basis('alpha', 'old', status=404)
        self.assertEqual(
            self.school.request('office', '/rounds/missing/blind-basis/desk-z').status, 404,
        )
        self.assertEqual(
            self.school.request('office', '/rounds/trial/blind-basis/desk-other').status, 404,
        )
        record = self.basis('alpha', 'trial')
        self.assertEqual(set(record), {'round_id', 'desk_id', 'bundle_id', 'blind_item', 'basis'})
        self.assertEqual(record['round_id'], 'trial')
        self.assertEqual(record['desk_id'], 'desk-z')
        self.assertEqual(record['blind_item'], 'X')
        entries = {(entry['round_id'], entry['item_id']): entry for entry in record['basis']}
        self.assertEqual(set(entries), {('old', 'X'), ('old', 'Y'), ('trial', 'X'), ('trial', 'Y')})
        self.assertEqual(entries[('old', 'X')]['source_ref'], 'A')
        self.assertEqual(entries[('old', 'X')]['segment'], {'start': 0, 'end': 2})
        self.assertEqual(entries[('trial', 'X')]['source_ref'], 'A')
        self.assertEqual(entries[('trial', 'X')]['segment'], {'start': 1, 'end': 4})
        bundle_ids = {entry['bundle_id'] for entry in record['basis']}
        loaded = {
            row[0] for row in self.school.rows(
                'alpha', 'SELECT bundle_id FROM loaded_bundles ORDER BY bundle_id',
            )
        }
        self.assertEqual(bundle_ids, loaded)


class TestInstallValidation(BlindFirstCase):
    def setUp(self):
        super().setUp()
        self.register_blind_takes()
        self.issue_round('old', 'a-old', 'b-equal')
        self.issued = self.issue_round('trial', 'a-cross', 'b-equal', protected='X')
        self.alpha = self.basis('alpha', 'trial')
        self.beta = self.basis('beta', 'trial')

    def test_format_and_identity_checks(self):
        malformed = [
            {},
            {**self.alpha, 'round_id': ['trial']},
            {**self.alpha, 'blind_item': 'Z'},
            {**self.alpha, 'basis': []},
            {**self.alpha, 'basis': [
                {**self.alpha['basis'][0], 'segment': {'start': 2, 'end': 1}},
            ]},
        ]
        for record in malformed:
            with self.subTest(record=record):
                self.assertEqual(
                    self.school.request('alpha', '/rounds/trial/blind-basis', record).status, 422,
                )
        self.install('beta', 'trial', self.alpha, 409)
        self.install('alpha', 'old', self.alpha, 409)
        self.install('alpha', 'trial', {**self.alpha, 'bundle_id': self.beta['bundle_id']}, 409)
        self.assertEqual(
            self.school.request(
                'alpha', '/rounds/never/blind-basis', {**self.alpha, 'round_id': 'never'},
            ).status, 404,
        )

    def test_reinstall_is_idempotent(self):
        self.install('alpha', 'trial', self.alpha)
        self.install('alpha', 'trial', self.alpha)
        self.assertEqual(self.school.rows('alpha', 'SELECT COUNT(*) FROM blind_marks'), [(1,)])
        rows = self.school.rows('alpha', 'SELECT COUNT(*) FROM blind_basis')[0][0]
        self.assertGreater(rows, 0)
        self.install('alpha', 'trial', self.alpha)
        self.assertEqual(self.school.rows('alpha', 'SELECT COUNT(*) FROM blind_basis'), [(rows,)])

    def test_loading_and_fetching_create_no_receipt(self):
        self.install('alpha', 'trial', self.alpha)
        self.assertEqual(self.school.rows('alpha', 'SELECT COUNT(*) FROM listen_receipts'), [(0,)])
        self.assertEqual(self.school.rows('alpha', 'SELECT COUNT(*) FROM listen_requests'), [(0,)])


class TestOverlapAdjudication(BlindFirstCase):
    def setUp(self):
        super().setUp()
        self.register_blind_takes()

    def install_basis(self, role, round_id='trial'):
        self.install(role, round_id, self.basis(role, round_id))

    def test_proven_overlap_blocks_even_with_more_evidence(self):
        self.issue_round('old', 'a-old', 'b-equal')
        self.issue_round('trial', 'a-cross', 'b-equal', protected='X')
        self.school.listen('alpha', 'old', 'old-x', 'X')
        self.install_basis('alpha')
        self.school.stop('office')
        denied = self.listen('alpha', 'trial', 'trial-x', 'X', 409)
        self.assertNotIn('item', denied)
        self.assertNotIn('receipt', denied)
        self.receipt('alpha', 'trial-x', status=404)
        self.listen('alpha', 'trial', 'trial-x', 'X', 409)
        self.receipt('alpha', 'trial-x', status=404)

    def test_proven_overlap_wins_even_when_another_delivery_lacks_evidence(self):
        self.issue_round('old', 'a-old', 'b-equal')
        self.issue_round('trial', 'a-cross', 'b-equal', protected='X')
        self.issue_round('later', 'a-next', 'b-equal')
        self.school.listen('alpha', 'old', 'old-x', 'X')
        self.school.listen('alpha', 'later', 'later-x', 'X')
        # Basis covering old and trial is installed first; the later delivery
        # remains without provenance on this desk.
        record = self.basis('alpha', 'trial')
        self.install('alpha', 'trial', record)
        self.school.stop('office')
        # Overlap with old is already proven, so the result must be 409 rather
        # than 202 despite the undocumented later delivery.
        self.listen('alpha', 'trial', 'trial-x', 'X', 409)
        self.receipt('alpha', 'trial-x', status=404)

    def test_desk_independence(self):
        self.issue_round('old', 'a-old', 'b-equal')
        self.issue_round('trial', 'a-cross', 'b-equal', protected='X')
        self.school.listen('alpha', 'old', 'old-x', 'X')
        self.install_basis('alpha')
        self.install_basis('beta')
        delivery = self.listen('beta', 'trial', 'trial-x', 'X', 200)
        self.assertEqual(delivery['item']['frames'], [[11], [19], [29]])
        self.receipt('beta', 'trial-x')

    def test_touching_endpoints_and_different_sources_deliver(self):
        for protected_revision, companion, frames in (
            ('a-next', 'b-equal', [[19], [29]]),
            ('b-equal', 'a-next', [[11], [19], [29]]),
        ):
            with self.subTest(protected_revision=protected_revision):
                with type(self.school)() as fresh:
                    for take in TAKES:
                        fresh.request('office', '/takes', take).require(201)
                    old = fresh.request('office', '/rounds', {
                        'round_id': 'old', 'revision_ids': ['a-old', 'b-equal'],
                        'desk_ids': list(DESKS.values()), 'tolerance_ms': 1,
                    }).require(201)
                    fresh.load(old)
                    trial = fresh.request('office', '/rounds', {
                        'round_id': 'trial', 'revision_ids': [protected_revision, companion],
                        'desk_ids': list(DESKS.values()), 'tolerance_ms': 1,
                        'blind_first_item': 'X',
                    }).require(201)
                    fresh.load(trial)
                    fresh.listen('alpha', 'old', 'old-x', 'X')
                    record = fresh.request(
                        'office', '/rounds/trial/blind-basis/desk-z',
                    ).require(200)
                    fresh.request('alpha', '/rounds/trial/blind-basis', record).require(200)
                    fresh.stop('office')
                    delivery = fresh.listen('alpha', 'trial', 'trial-x', 'X', 200)
                    self.assertEqual(delivery['item']['frames'], frames)

    def test_pending_then_supplement(self):
        self.issue_round('trial', 'a-cross', 'b-equal', protected='X')
        self.install_basis('alpha')
        self.issue_round('old', 'a-old', 'b-equal')
        # The new package is a real delivery whose provenance is not on the desk yet.
        self.school.listen('alpha', 'old', 'old-x', 'X')
        first = self.listen('alpha', 'trial', 'trial-x', 'X', 202)
        self.assertNotIn('item', first)
        self.receipt('alpha', 'trial-x', status=404)
        self.install_basis('alpha')
        self.school.stop('office')
        self.school.restart('alpha')
        self.listen('alpha', 'trial', 'trial-x', 'X', 409)
        self.receipt('alpha', 'trial-x', status=404)

    def test_non_protected_item_skips_guards(self):
        self.issue_round('trial', 'a-cross', 'b-equal', protected='X')
        self.install_basis('alpha')
        delivery = self.listen('alpha', 'trial', 'trial-y', 'Y', 200)
        self.assertEqual(delivery['receipt']['item_id'], 'Y')

    def test_pending_request_conflicts_on_changed_round(self):
        self.issue_round('trial', 'a-cross', 'b-equal', protected='X')
        self.install_basis('alpha')
        self.issue_round('other', 'a-next', 'b-equal')
        # Remove the protected item's own evidence so the request stays pending.
        trial_bundle = self.school.rows(
            'alpha', 'SELECT bundle_id FROM blind_marks WHERE round_id = ?', ('trial',),
        )[0][0]
        connection = sqlite3.connect(self.school.paths['alpha'])
        try:
            connection.execute(
                'DELETE FROM blind_basis WHERE bundle_id = ? AND item_id = ?',
                (trial_bundle, 'X'),
            )
            connection.commit()
        finally:
            connection.close()
        self.listen('alpha', 'trial', 'same-id', 'X', 202)
        self.assertEqual(
            self.school.request('alpha', '/rounds/other/listen',
                                {'request_id': 'same-id', 'item_id': 'X'}).status, 409,
        )
        # Same parameters remain pending and never produce a receipt.
        self.listen('alpha', 'trial', 'same-id', 'X', 202)
        self.receipt('alpha', 'same-id', status=404)
        self.assertEqual(self.school.rows('alpha', 'SELECT COUNT(*) FROM blind_pending'), [(1,)])

    def test_pending_request_can_be_resolved_after_supplement(self):
        self.issue_round('trial', 'a-next', 'b-equal', protected='X')
        self.install_basis('alpha')
        trial_bundle = self.school.rows(
            'alpha', 'SELECT bundle_id FROM blind_marks WHERE round_id = ?', ('trial',),
        )[0][0]
        connection = sqlite3.connect(self.school.paths['alpha'])
        try:
            connection.execute(
                'DELETE FROM blind_basis WHERE bundle_id = ? AND item_id = ?',
                (trial_bundle, 'X'),
            )
            connection.commit()
        finally:
            connection.close()
        self.listen('alpha', 'trial', 'same-id', 'X', 202)
        # Reinstall the supplement; the same pending number is now delivered.
        self.install_basis('alpha')
        delivery = self.listen('alpha', 'trial', 'same-id', 'X', 200)
        self.assertEqual(delivery['receipt']['request_id'], 'same-id')
        self.receipt('alpha', 'same-id')
        self.assertEqual(self.school.rows('alpha', 'SELECT COUNT(*) FROM blind_pending'), [(0,)])

    def test_recovered_request_replays_original_receipt(self):
        self.issue_round('old', 'a-old', 'b-equal')
        self.issue_round('trial', 'a-next', 'b-equal', protected='X')
        self.install_basis('alpha')
        path = '/rounds/trial/listen'
        payload = {'request_id': 'lost-blind', 'item_id': 'X'}
        with ThreadPoolExecutor(max_workers=1) as executor:
            with self.school.pause_reply('alpha', 'POST', path, drop=True) as gate:
                sent = executor.submit(self.school.request, 'alpha', path, payload)
                assert gate.arrived.wait(5)
                receipt = self.school.request('alpha', '/listen-receipts/lost-blind').require(200)
                gate.released.set()
                try:
                    sent.result(timeout=10)
                except RemoteDisconnected:
                    pass
        replay = self.school.request('alpha', path, payload).require(200)
        self.assertEqual(replay['receipt'], receipt)
        self.assertEqual(self.school.rows('alpha', 'SELECT COUNT(*) FROM listen_receipts'), [(1,)])
        self.assertEqual(self.school.rows('alpha', 'SELECT COUNT(*) FROM blind_pending'), [(0,)])
