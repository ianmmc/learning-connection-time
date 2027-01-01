"""REQ-063 (#1364): Stage 1 stratified_pick must be a pure function of (batch_id, eligible pool),
independent of Python's per-process PYTHONHASHSEED and pool dict insertion order."""
import json
import os
import subprocess
import sys

from infrastructure.acquisition.stage1_queue import queue_batch as Q

_STATES = ["AK", "AL", "AR", "AZ", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID"]


def _sample_pool(n_districts: int = 40) -> dict:
    return {
        f"{1000000 + i:07d}": {
            "enrollment_k12": (i + 1) * 100,
            "state": _STATES[i % len(_STATES)],
        }
        for i in range(n_districts)
    }


def _run_pick_in_subprocess(pool: dict, batch_id: str, n: int, hash_seed: str) -> list:
    code = (
        "import json, sys; "
        "from infrastructure.acquisition.stage1_queue import queue_batch as Q; "
        "payload = json.loads(sys.stdin.read()); "
        "print(json.dumps(Q.stratified_pick(payload['pool'], payload['batch_id'], n=payload['n'])))"
    )
    env = {**os.environ, "PYTHONHASHSEED": hash_seed}
    proc = subprocess.run(
        [sys.executable, "-c", code],
        input=json.dumps({"pool": pool, "batch_id": batch_id, "n": n}),
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )
    return json.loads(proc.stdout)


def test_stratified_pick_identical_across_pythonhashseed():
    """Same pool + same batch_id must draw identical districts across processes with different PYTHONHASHSEED."""
    pool = _sample_pool(40)
    pick_seed_1 = _run_pick_in_subprocess(pool, "batch_00001", n=12, hash_seed="1")
    pick_seed_2 = _run_pick_in_subprocess(pool, "batch_00001", n=12, hash_seed="2")
    assert len(pick_seed_1) == 12
    assert pick_seed_1 == pick_seed_2


def test_stratified_pick_topup_identical_across_pythonhashseed():
    """The remaining_all top-up path (when n is not a multiple of k) must also be hash-seed independent."""
    pool = _sample_pool(20)
    pick_seed_1 = _run_pick_in_subprocess(pool, "batch_topup", n=10, hash_seed="1")
    pick_seed_2 = _run_pick_in_subprocess(pool, "batch_topup", n=10, hash_seed="2")
    assert len(pick_seed_1) == 10
    assert pick_seed_1 == pick_seed_2


def test_stratified_pick_topup_only_identical_across_pythonhashseed():
    """n smaller than the quartile count makes ZERO bucket picks, so every pick comes from the
    remaining_all top-up: the mixed case above cannot tell a top-up regression from a fixed one."""
    pool = _sample_pool(20)
    pick_seed_1 = _run_pick_in_subprocess(pool, "batch_topup", n=3, hash_seed="1")
    pick_seed_2 = _run_pick_in_subprocess(pool, "batch_topup", n=3, hash_seed="2")
    assert len(pick_seed_1) == 3
    assert pick_seed_1 == pick_seed_2


def test_stratified_pick_independent_of_pool_insertion_order():
    """Enrollment ties must break deterministically on district ID, never dict insertion order."""
    # Tied enrollments span quartile boundaries so insertion order would otherwise alter bucket membership.
    pool = {
        f"{2000000 + i:07d}": {
            "enrollment_k12": 500 if i < 20 else 1000,
            "state": _STATES[i % len(_STATES)],
        }
        for i in range(40)
    }
    reversed_pool = dict(reversed(list(pool.items())))
    assert Q.stratified_pick(pool, "batch_ties", n=12) == Q.stratified_pick(
        reversed_pool, "batch_ties", n=12
    )
