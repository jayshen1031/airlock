"""Reconcile in-scope findings from seven #40 reports against an actual synthetic pytest JUnit run."""
from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path
from xml.etree import ElementTree


# Original report order. D = dispatch, W = writes, A = approval/coverage.
REPORTS = {
    "52d6cc2": ("test_planned_boundaries", [
        ("DA", "no_rejected_unit_resampling"),
        ("DA", "ambiguous_transport_does_not_repeat"),
        ("A", "recreated_index_deletion"),
        ("DW", "test_failure_evidence_and_truncation"),
        ("A", "incomplete_planned_schema"),
        ("W", "cancellation_after_launcher_exit"),
        ("DW", "oversize_writer_not_dispatched"),
        ("DWA", "removed_addition_repair_and_resume"),
        ("D", "legacy_cli_import_without_fcntl"),
        ("W", "nested_cancel"),
    ]),
    "da9c088": ("test_review_contracts", [
        ("DA", "whole_rejection_survives_revert_and_regrouping"),
        ("DA", "retry_veto_in_both_paths"),
        ("W", "launcher_exit_cannot_leave_redirected_descendants"),
        ("A", "conflicting_envelopes_are_invalid"),
        ("DWA", "incomplete_gate_never_writes"),
        ("A", "index_mode_cannot_disappear"),
        ("D", "original_grant_path_rechecked"),
        ("D", "invoke_uses_verified_executable"),
        ("DA", "removed_addition_cannot_drop_out_of_scope"),
        ("DA", "malformed_decision_is_blocked_and_audited"),
    ]),
    "11122f5": ("test_review_matrix", [
        ("DWA", "invalid_recovery_never_executes"),
        ("DA", "conflicting_diagnostics"),
        ("D", "complete_delayed_input"),
        ("DA", "removal_identity"),
        ("DA", "committed_deletion_with_ignored_copy"),
        ("DW", "controller_loss"),
        ("DA", "nonfinite_decisions"),
        ("DWA", "invalid_serialization"),
        ("A", "coverage_evidence"),
    ]),
    "50419ac": ("test_review_acceptance", [
        ("DA", "closed_diagnostic"),
        ("DWA", "capture_failure"),
        ("DA", "unlisted_mode"),
        ("DW", "writer_launch_identity"),
        ("DWA", "gate_lifecycle"),
        ("DW", "reopen_invalid_record"),
        ("W", "unknown_metrics"),
        ("DWA", "real_cli"),
    ]),
    "4151577": ("test_convergence", [
        ("DWA", "verified_operation"),
        ("DW", "launch_authority"),
        ("DA", "specific_diagnostic"),
        ("DA", "dirty_index"),
        ("W", "typed_restore"),
        ("DWA", "capture_encoding"),
        ("A", "stream_bound"),
        ("DWA", "cancel_inspection"),
    ]),
    "3447618": ("test_compound", [
        ("DA", "intermediate_removal"),
        ("DW", "drift_then_restore"),
        ("DW", "cancel_suspended"),
        ("DWA", "writer_encoding"),
        ("W", "writer_accounting"),
        ("A", "receipt_gap"),
        ("D", "timeout_identity"),
    ]),
    "309c654": ("test_core_approval", [
        ("DWA", "ignored_gate_input"),
        ("DWA", "legacy_error_envelope"),
    ]),
}


# Freeze the accepted scenario counts as well as the finding IDs. A
# filtered JUnit report must not pass by retaining a single parameter.
EXPECTED = {
    "309c654": (3, 4),
    "3447618": (1, 1, 2, 2, 5, 1, 2),
    "52d6cc2": (1, 5, 2, 1, 2, 1, 1, 1, 1, 1),
    "da9c088": (1, 6, 1, 9, 2, 1, 2, 1, 1, 5),
    "4151577": (3, 2, 2, 2, 2, 4, 2, 1),
    "50419ac": (14, 4, 2, 2, 2, 1, 4, 4),
    "11122f5": (6, 7, 1, 2, 1, 1, 4, 2, 1),
}


def check(path):
    cases = ElementTree.parse(path).findall(".//testcase")
    counts = Counter()
    failed = []
    for key in ("test_entry_owners", "test_unregistered_effects"):
        matches = [c for c in cases if c.get("classname", "").split(".")[-1] == "test_dispatch_contract"
                   and c.get("name") == key]
        if len(matches) != 1 or any(c.tag in {"failure", "skipped", "error"} for c in matches[0]):
            failed.append(key)
    for commit, (module, checks) in REPORTS.items():
        # Preserve report numbering. The other five R7 observations are tracked in #42.
        numbers = (2, 5) if commit == "309c654" else range(1, len(checks) + 1)
        for index, (number, (axes, key)) in enumerate(zip(numbers, checks, strict=True)):
            matches = [case for case in cases if case.get("classname", "").split(".")[-1] == module
                       and case.get("name", "").split("[")[0] == "test_" + key]
            names = {case.get("name") for case in matches}
            valid = len(names) == len(matches) == EXPECTED[commit][index] and all(
                child.tag not in ("skipped", "error", "failure") for case in matches for child in case)
            label = f"{commit}/{number}"
            if not valid:
                failed.append(label)
            else:
                counts.update(axes)
            print(label, axes, key, len(matches), "pass" if valid else "incomplete")
    total = sum(len(checks) for _, checks in REPORTS.values())
    if failed or total != 54:
        raise SystemExit(f"Incomplete matrix ({total} rows): {failed}")
    print(f"{total} findings reconciled. Dispatch {counts['D']}, writes {counts['W']}, approval {counts['A']}.")


if __name__ == "__main__":
    check(Path(sys.argv[1]))
