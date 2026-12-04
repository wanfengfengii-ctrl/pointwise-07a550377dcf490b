from dataclasses import dataclass

from listening.blind import (
    BlindBasisStore,
    ProtectedEvidencePending,
    ProtectedOverlap,
    adjudicate_protected,
)
from listening.bundles import BundleStore
from listening.receipts import ListenReceipt, ReceiptStore
from listening.requests import ListenRequest, RequestStore, require_same_request
from rounds.packages import AnonymousItem


class ListeningItemNotFound(Exception):
    pass


@dataclass(frozen=True)
class DeliveryResult:
    item: AnonymousItem
    receipt: ListenReceipt

    def to_payload(self):
        return {'item': self.item.to_payload(), 'receipt': self.receipt.to_record()}


def _formal_deliveries(connection, exclude_request_id):
    rows = connection.execute('''
        SELECT lr.bundle_id, lr.item_id
          FROM listen_receipts AS lr
         WHERE lr.request_id != ?
    ''', (exclude_request_id,)).fetchall()
    return tuple((row[0], row[1]) for row in rows)


def deliver_listening(connection, desk_id, round_id, request_id, item_id):
    bundles = BundleStore(connection, desk_id)
    requests = RequestStore(connection)
    receipts = ReceiptStore(connection)
    blind = BlindBasisStore(connection, desk_id)
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        existing = requests.get(request_id)
        if existing is not None:
            require_same_request(existing, round_id, item_id)
        pending = blind.get_pending(request_id)
        if pending is not None and pending != (round_id, item_id):
            raise ProtectedOverlap('request identifier already binds another round or item')
        bundle = bundles.get_for_round(round_id)
        if bundle is None:
            raise ListeningItemNotFound('no loaded bundle for this round')
        item = bundle.get_item(item_id)
        if item is None:
            raise ListeningItemNotFound('unknown anonymous item')
        if existing is not None:
            receipt = receipts.get_by_id(existing.receipt_id)
            return DeliveryResult(item, receipt)

        protected_item = blind.protected_item(round_id)
        if protected_item is not None and item_id == protected_item:
            try:
                adjudicate_protected(
                    connection, bundle, item_id, _formal_deliveries(connection, request_id),
                )
            except (ProtectedOverlap, ProtectedEvidencePending):
                # The undecided request becomes part of this desk's records and
                # must survive the rollback of the attempted delivery.
                blind.remember_pending(request_id, round_id, item_id)
                connection.commit()
                raise
        receipt = receipts.record_delivery(request_id, bundle, item_id)
        requests.bind(ListenRequest(request_id, round_id, item_id, receipt.receipt_id))
        blind.clear_pending(request_id)
    return DeliveryResult(item, receipt)
