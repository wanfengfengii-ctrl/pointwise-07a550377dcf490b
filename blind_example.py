"""Run the classroom sample against the local HTTP services."""
import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from http.client import RemoteDisconnected

from tests.support import Classroom, DESKS


def sample_takes():
    for revision, source, start, end in (
        ("a-old", "A", 0, 2),
        ("a-cross", "A", 1, 4),
        ("a-next", "A", 2, 4),
        ("b-equal", "B", 1, 4),
    ):
        yield {
            "take_id": "take-" + revision,
            "revision_id": revision,
            "source_ref": source,
            "script_id": "bridge",
            "sample_rate": 1000,
            "channels": 1,
            "segment": {"start": start, "end": end},
            "frames": [[5 if source == "A" else 7], [11], [19], [29]],
        }


def issue(school, round_id, first, second, *, protected=None):
    options = {} if protected is None else {"blind_first_item": protected}
    issued = school.issue(round_id=round_id, revision_ids=[first, second],
                          desk_ids=list(DESKS.values()), tolerance_ms=1, **options).require(201)
    school.load(issued)


def basis(school, role, round_id):
    path = f"/rounds/{round_id}/blind-basis/{DESKS[role]}"
    return school.request("office", path).require(200)


def install(school, role, round_id, record, status=200):
    return school.request(role, f"/rounds/{round_id}/blind-basis", record).require(status)


def lost_delivery(school, role, round_id, request_id, item_id):
    path = f"/rounds/{round_id}/listen"
    payload = {"request_id": request_id, "item_id": item_id}
    with ThreadPoolExecutor(max_workers=1) as executor:
        with school.pause_reply(role, "POST", path, drop=True) as gate:
            sent = executor.submit(school.request, role, path, payload)
            assert gate.arrived.wait(5), "delivery did not reach the successful response boundary"
            receipt = school.request(role, f"/listen-receipts/{request_id}").require(200)
            gate.released.set()
            try:
                sent.result(timeout=10)
            except RemoteDisconnected:
                return receipt
            raise AssertionError("the successful response was delivered instead of dropped")


def no_delivery(school, role, request_id, body):
    assert "item" not in body and "receipt" not in body, body
    school.request(role, f"/listen-receipts/{request_id}").require(404)


def learner_receipt(delivery):
    assert set(delivery) == {"item", "receipt"}, delivery
    assert set(delivery["item"]) == {"item_id", "sample_rate", "channels", "frames"}
    assert set(delivery["receipt"]) == {
        "receipt_id", "request_id", "round_id", "desk_id", "bundle_id", "item_id",
    }
    return delivery["receipt"]


def normal_example():
    with Classroom() as school:
        school.request("office", "/health").require(200)
        school.register(sample_takes())
        issue(school, "old", "a-old", "b-equal")
        issue(school, "trial", "a-cross", "b-equal")
        school.stop("office")
        seed = school.listen("alpha", "old", "seed", "X")
        x = school.listen("alpha", "trial", "trial-x", "X")
        y = school.listen("alpha", "trial", "trial-y", "Y")
        assert seed["item"]["frames"] == [[5], [11]]
        assert x["item"]["frames"] == y["item"]["frames"] == [[11], [19], [29]]
        school.request("beta", "/listen-receipts/seed").require(404)
        school.restart("alpha")
        assert school.request("alpha", "/listen-receipts/trial-x").require(200) == x["receipt"]
        print(json.dumps({"old_frames": seed["item"]["frames"], "trial_frames": x["item"]["frames"],
                          "v1_receipts": [x["receipt"], y["receipt"]]}))


def separate_desks():
    with Classroom() as school:
        school.register(sample_takes())
        issue(school, "old", "a-old", "b-equal")
        old = lost_delivery(school, "alpha", "old", "old-x", "X")
        issue(school, "trial", "a-cross", "b-equal", protected="X")
        alpha = basis(school, "alpha", "trial")
        beta = basis(school, "beta", "trial")
        install(school, "beta", "trial", alpha, 409)
        install(school, "alpha", "old", alpha, 409)
        install(school, "alpha", "trial", {**alpha, "bundle_id": beta["bundle_id"]}, 409)
        install(school, "alpha", "trial", alpha)
        install(school, "alpha", "trial", alpha)
        install(school, "beta", "trial", beta)
        school.stop("office")
        denied = school.listen("alpha", "trial", "trial-x", "X", status=409)
        no_delivery(school, "alpha", "trial-x", denied)
        received = lost_delivery(school, "beta", "trial", "trial-x", "X")
        school.listen("beta", "old", "after-trial", "X")
        school.restart("beta")
        replay = school.listen("beta", "trial", "trial-x", "X")
        assert learner_receipt(replay) == received
        assert replay["item"]["frames"] == [[11], [19], [29]]
        school.listen("beta", "trial", "trial-x", "Y", status=409)
        denied = school.listen("beta", "trial", "second-trial-x", "X", status=409)
        no_delivery(school, "beta", "second-trial-x", denied)
        print(json.dumps({"old": old, "replay": received, "alpha_status": 409}))


def later_round(revision, expected):
    with Classroom() as school:
        school.register(sample_takes())
        other = "a-cross" if revision == "b-equal" else "b-equal"
        issue(school, "trial", revision, other, protected="X")
        install(school, "alpha", "trial", basis(school, "alpha", "trial"))
        issue(school, "later", "a-old", "b-equal")
        lost_delivery(school, "alpha", "later", "later-x", "X")
        payload = {"request_id": "trial-x", "item_id": "X"}
        first = school.request("alpha", "/rounds/trial/listen", payload)
        assert first.status in (202, expected), first
        if first.status != 200:
            no_delivery(school, "alpha", "trial-x", first.body)
        install(school, "alpha", "trial", basis(school, "alpha", "trial"))
        school.stop("office")
        school.restart("alpha")
        result = school.listen("alpha", "trial", "trial-x", "X", status=expected)
        if expected == 200:
            learner_receipt(result)
            if first.status == 200:
                assert result == first.body
        else:
            no_delivery(school, "alpha", "trial-x", result)
        print(json.dumps({"revision": revision, "before_supplement": first.status,
                          "status": expected, "response": result}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--feature", action="store_true", help="exercise blind first delivery")
    if parser.parse_args().feature:
        separate_desks()
        for revision, expected in (("a-cross", 409), ("a-next", 200), ("b-equal", 200)):
            later_round(revision, expected)
    else:
        normal_example()


if __name__ == "__main__":
    main()
