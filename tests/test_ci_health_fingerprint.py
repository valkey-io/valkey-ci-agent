"""The ci_health fingerprint must be byte-identical to the detector's.

The detector keys a ``[TEST-FAILURE]`` issue over ``(test_name, test_file)``.
ci_health must land on exactly that for an attributed failure, and on
something that is provably not a detector id for any other name.
"""

from __future__ import annotations

from scripts.ci_health.fingerprint import (
    LOCAL_KIND,
    fingerprint_for_name,
    fingerprint_for_test,
    split_display_name,
)
from scripts.common.incidents import compute_fingerprint
from scripts.test_failure_detector.issue_renderer import MARKER_NAMESPACE, fingerprint_for
from scripts.test_failure_detector.parse_failures import UniqueFailure


class TestSplitDisplayName:
    def test_attributed_failure_splits_on_trailing_in_file(self) -> None:
        name = "WATCHed key in another slot that expired aborts EXEC in tests/unit/cluster/misc.tcl"
        assert split_display_name(name) == (
            "WATCHed key in another slot that expired aborts EXEC",
            "tests/unit/cluster/misc.tcl",
        )

    def test_inner_in_does_not_split_early(self) -> None:
        # The test name itself contains " in "; only the trailing file wins.
        name = "Migration source is auto-updated after failover in source shard in tests/unit/cluster/slot-migration.tcl"
        pair = split_display_name(name)
        assert pair is not None
        assert pair[1] == "tests/unit/cluster/slot-migration.tcl"
        assert pair[0].endswith("in source shard")

    def test_a_file_timeout_is_attributed_to_its_file(self) -> None:
        assert split_display_name("test client timed out in tests/integration/repl-compression.tcl") == (
            "test client timed out",
            "tests/integration/repl-compression.tcl",
        )

    def test_client_state_folds_like_the_detector(self) -> None:
        # A test client that times out outside a test is named by its state,
        # which changes every run; the detector folds it to one stable name.
        a = split_display_name("pid:74389 in tests/unit/type/list.tcl")
        b = split_display_name("port 21581 in tests/unit/type/list.tcl")
        assert a == b
        assert a is not None and a[1] == "tests/unit/type/list.tcl"

    def test_job_level_bucket_is_not_attributed(self) -> None:
        assert split_display_name("test-valgrind-test (unit): unattributed failure") is None

    def test_cause_is_not_attributed(self) -> None:
        assert split_display_name("[exception]: Executing test client: I/O error reading reply.") is None


class TestDetectorParity:
    """A scorecard row and a [TEST-FAILURE] issue must agree on the key."""

    def test_pair_matches_detector_fingerprint(self) -> None:
        failure = UniqueFailure(
            test_name="INCREX BYFLOAT arithmetic overflow does not propagate",
            test_file="tests/integration/replication.tcl",
        )
        assert fingerprint_for_test(failure.test_name, failure.test_file) == fingerprint_for(failure)

    def test_display_name_matches_detector_fingerprint(self) -> None:
        failure = UniqueFailure(
            test_name="modify new keys during forkless bgsave",
            test_file="tests/integration/rdb.tcl",
        )
        assert fingerprint_for_name(failure.display_name) == fingerprint_for(failure)

    def test_name_and_file_swap_do_not_collide(self) -> None:
        a = fingerprint_for_test("alpha", "tests/unit/b.tcl")
        b = fingerprint_for_test("tests/unit/b.tcl", "alpha")
        assert a != b

    def test_digits_are_significant(self) -> None:
        # PSYNC2 vs PSYNC3 must stay distinct: the pair is hashed as it is.
        assert fingerprint_for_test("PSYNC2 #3899 regression", "tests/integration/psync2.tcl") != fingerprint_for_test(
            "PSYNC3 #3899 regression", "tests/integration/psync2.tcl"
        )

    def test_shape_is_20_hex_chars(self) -> None:
        fp = fingerprint_for_name("test client timed out in tests/integration/aof-multi-part.tcl")
        assert len(fp) == 20 and int(fp, 16) >= 0


class TestLocalIds:
    """Names the detector files nothing for get an id that is provably not a detector id."""

    def test_job_level_bucket_gets_local_id(self) -> None:
        name = "test-valgrind-test (unit): unattributed failure"
        assert fingerprint_for_name(name) == compute_fingerprint(
            namespace=(MARKER_NAMESPACE, LOCAL_KIND, name), shapes=()
        )

    def test_local_id_is_not_a_test_fingerprint(self) -> None:
        name = "test-valgrind-test (unit): unattributed failure"
        assert fingerprint_for_name(name) != fingerprint_for(UniqueFailure(test_name=name, test_file="unknown"))

    def test_a_cause_that_ends_in_a_test_file_gets_a_local_id(self) -> None:
        name = "[err]: Check for memory leaks (pid <pid>) in tests/unit/x.tcl"
        assert fingerprint_for_name(name) == compute_fingerprint(
            namespace=(MARKER_NAMESPACE, LOCAL_KIND, name), shapes=()
        )

    def test_local_id_is_stable_and_distinct_per_name(self) -> None:
        a = fingerprint_for_name("test-ubuntu-tls: unattributed failure")
        assert a == fingerprint_for_name("test-ubuntu-tls: unattributed failure")
        assert a != fingerprint_for_name("test-ubuntu-io-threads: unattributed failure")
