"""Single definition of parser-owned Rule obligation rows."""
from __future__ import annotations

from pipeline.checks.branch_inventory import BranchInventory


_RULE_ROLES = ("decision", "complement", "entry", "continuation")


def _candidate_rows(inventory: BranchInventory, *, gate_only: bool) -> list[dict]:
    if gate_only:
        return [
            row for row in inventory.table_rows()
            if row["role"] in ("decision", "complement")
        ]
    return [
        row
        for row in inventory.table_rows()
        if row["role"] in _RULE_ROLES
        or (row["role"] in ("exit", "handler") and not row.get("in_branch"))
    ]


def unseparated_rule_rows(inventory: BranchInventory) -> dict[int, str]:
    """Rows whose structural condition/effect split cannot be proven by line coordinates.

    줄 좌표가 유일하다는 가정이 깨지는 자리(한 줄 ``if (c) a(); else b();`` 등)에서
    그 행을 그대로 물질화하면 then 팔 효과가 else 조건 아래로 들어가는 **틀린** 규칙이
    된다. 그런 행은 규칙 의무에서 빼고 finding 으로만 남긴다 — run 은 계속된다.
    반환: 절대 줄 → 사유.
    """
    from pipeline.checks.rule_prompt_evidence import _condition_path

    shared = inventory.shared_line_conditions()
    if not shared:
        return {}
    found: dict[int, str] = {}
    for row in _candidate_rows(inventory, gate_only=False):
        line = int(row["line"])
        if line in shared:
            found[line] = (
                "한 줄에 조건 분기와 그 대안 팔이 함께 있어 줄 좌표로 "
                "조건과 효과를 나눌 수 없음"
            )
            continue
        ambiguous = [
            reference for reference, _required in _condition_path(inventory, row)
            if len(shared.get(reference, ())) > 1
        ]
        if ambiguous:
            found[line] = (
                f"경로 조건 줄 {ambiguous} 에 조건 분기가 둘 이상 있어 "
                "어느 조건인지 줄 좌표로 정할 수 없음"
            )
    return found


def required_rule_rows(
    inventory: BranchInventory, *, gate_only: bool = False,
) -> list[int]:
    """Return every branch-table row that must materialize as a Rule."""
    excluded = unseparated_rule_rows(inventory)
    return [
        row["line"]
        for row in _candidate_rows(inventory, gate_only=gate_only)
        if row["line"] not in excluded
    ]
