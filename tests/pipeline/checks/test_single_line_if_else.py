"""한 줄 ``if (cond) a(); else b();`` — IF 와 ELSE 가 같은 줄에서 시작하는 형상.

Java 파서는 이 줄을 IF(N..N) 아래 자식 ELSE(N..N) 로 내보낸다. 줄 좌표가 유일하다는
가정 아래 ELSE(더 깊은 쪽)가 그 줄의 대표가 되어, else 행의 ``!CN`` 이 조건 원문을
찾지 못하고 ``branch condition source missing`` 으로 run 전체가 멈췄다.

- 그 줄 효과마다 구조 부모(owner_control)를 알면 then 팔은 정상 규칙
  (``x > 0 → accept()``)이 되고, else 팔은 규칙 ID(줄 하나에 규칙 하나) 때문에
  finding 으로만 남는다.
- 구조 부모를 모르면 팔을 나눌 수 없으므로 그 행을 규칙 의무에서 빼고 finding 으로 남긴다.
- 어느 쪽이든 ``not (x > 0) → accept(); reject()`` 같은 틀린 규칙은 없고 run 은 계속된다.
여러 줄 · 중괄호 형상은 결과가 바뀌지 않아야 한다.
"""
import dataclasses
import json
import tempfile
import unittest
from pathlib import Path

from graph.schema.graph_nodes import CodeNode
from pipeline.checks.branch_inventory import build_inventory
from pipeline.checks.rule_audit_artifact import (
    build_rule_audit_record,
    persist_rule_audit,
    unseparated_row_findings,
)
from pipeline.checks.rule_obligations import (
    required_rule_rows,
    unseparated_rule_rows,
)
from pipeline.checks.rule_prompt_evidence import rule_evidence
from pipeline.execution.run_output_context import (
    active_run_dir,
    reset_run_dir,
    set_run_dir,
)
from pipeline.models.analysis_context import ControlSubtreeNode, StatementFact
from tests.pipeline.parser_call_fixtures import parser_call_occurrences


def _routine() -> CodeNode:
    return CodeNode(
        id="t:f", signature="f(int x)", file_path="F.java",
        start_line=1, end_line=5, label="METHOD", name="f",
    )


_ONE_LINE_SOURCE = "\n".join([
    "void f(int x) {",                          # 1
    "  init();",                                # 2
    "  if (x > 0) accept(); else reject();",    # 3
    "  done();",                                # 4
    "}",                                        # 5
])
_OWNERS = {2: "t:f", 3: None, 4: "t:f"}


def _one_line_tree():
    return [ControlSubtreeNode(
        "if@3", "IF", 3, 3, expression="x > 0",
        children=[ControlSubtreeNode("else@3", "ELSE", 3, 3)],
    )]


def _one_line():
    """구조 부모를 모르는 호출 — 팔을 나눌 수 없는 형상."""
    return build_inventory(
        _ONE_LINE_SOURCE, _one_line_tree(), "java", statements=(),
        call_occurrences=parser_call_occurrences(
            ((2, "init"), (3, "accept"), (3, "reject"), (4, "done"))
        ),
    )


def _one_line_owned(owners=("t:f", "if@3", "else@3", "t:f")):
    """framework 리더가 싣는 구조 부모가 있는 형상."""
    calls = parser_call_occurrences(
        ((2, "init"), (3, "accept"), (3, "reject"), (4, "done"))
    )
    return build_inventory(
        _ONE_LINE_SOURCE, _one_line_tree(), "java", statements=(),
        call_occurrences=tuple(
            dataclasses.replace(call, owner_control=owner)
            for call, owner in zip(calls, owners)
        ),
    )


class SingleLineThenArmRuleTest(unittest.TestCase):

    def test_then_arm_becomes_rule_and_no_wrong_rule(self):
        inventory = _one_line_owned()
        self.assertEqual([2, 3, 4], required_rule_rows(inventory))
        self.assertEqual({}, unseparated_rule_rows(inventory))
        record = build_rule_audit_record(_routine(), inventory)
        rules = {rule["anchor_line"]: rule for rule in record["rules"]}
        self.assertEqual('F("x > 0")', rules[3]["structural_condition"])
        self.assertEqual(['call("accept", None, [])'], rules[3]["structural_effects"])
        for rule in record["rules"]:
            self.assertNotIn("not (", str(rule["structural_condition"]))
            self.assertNotIn('call("reject", None, [])', rule["structural_effects"])
        row = record["evidence"]["rows"]["R3"]
        self.assertEqual("decision", row["role"])
        self.assertEqual(["C3"], row["when"])
        self.assertNotIn("nested_control", row)

    def test_else_arm_is_left_as_finding(self):
        inventory = _one_line_owned()
        findings = unseparated_row_findings(_routine(), inventory)
        self.assertEqual(["t:f::R-3::else"], [item.target_id for item in findings])
        self.assertEqual((3,), findings[0].coordinates)
        self.assertEqual("unavailable", findings[0].status)

    def test_assignment_arms_split_by_owner(self):
        source = "\n".join([
            "String f(boolean ok) {",                                  # 1
            "  String result;",                                       # 2
            '  if (ok) result = "OK"; else result = "FAIL";',        # 3
            "  return result;",                                       # 4
            "}",                                                      # 5
        ])
        tree = [ControlSubtreeNode(
            "if@3", "IF", 3, 3, expression="ok",
            children=[ControlSubtreeNode("else@3", "ELSE", 3, 3)],
        )]
        inventory = build_inventory(
            source, tree, "java",
            statements=(
                StatementFact("a1", "ASSIGNMENT", 3, 3, expression='"OK"',
                              target="result", operator="=", owner_control="if@3"),
                StatementFact("a2", "ASSIGNMENT", 3, 3, expression='"FAIL"',
                              target="result", operator="=", owner_control="else@3"),
                StatementFact("r4", "RETURN", 4, 4, expression="result",
                              owner_control="t:f"),
            ),
            call_occurrences=(),
        )
        self.assertIn(3, required_rule_rows(inventory))
        record = build_rule_audit_record(_routine(), inventory)
        rule = next(item for item in record["rules"] if item["anchor_line"] == 3)
        self.assertEqual('F("ok")', rule["structural_condition"])
        self.assertEqual(1, len(rule["structural_effects"]))
        self.assertEqual('set(F("result"), F("\\"OK\\""))', rule["structural_effects"][0])
        self.assertNotIn("FAIL", json.dumps(record["rules"], ensure_ascii=False))

    def test_unknown_owner_on_line_keeps_finding_path(self):
        # 같은 줄 호출 하나라도 구조 부모를 모르면 나누지 않는다.
        inventory = _one_line_owned(owners=("t:f", "if@3", "", "t:f"))
        self.assertEqual([2, 4], required_rule_rows(inventory))
        self.assertEqual([3], sorted(unseparated_rule_rows(inventory)))


class SingleLineIfElseTest(unittest.TestCase):

    def test_audit_record_builds_without_fatal(self):
        inventory = _one_line()
        record = build_rule_audit_record(_routine(), inventory)
        self.assertNotIn("R3", record["evidence"]["rows"])
        self.assertEqual([2, 4], [rule["anchor_line"] for rule in record["rules"]])

    def test_merged_arms_never_become_a_wrong_rule(self):
        inventory = _one_line()
        self.assertEqual([2, 4], required_rule_rows(inventory))
        self.assertEqual([], required_rule_rows(inventory, gate_only=True))
        payload = rule_evidence(inventory, required_rule_rows(inventory))
        for row in payload["rows"].values():
            self.assertNotIn("!C3", row["when"])

    def test_unseparated_row_is_left_as_finding(self):
        inventory = _one_line()
        self.assertEqual([3], sorted(unseparated_rule_rows(inventory)))
        findings = unseparated_row_findings(_routine(), inventory)
        self.assertEqual(1, len(findings))
        self.assertEqual("t:f::R-3", findings[0].target_id)
        self.assertEqual((3,), findings[0].coordinates)
        self.assertEqual("unavailable", findings[0].status)

    def test_persist_writes_audit_and_finding_in_run_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            token = set_run_dir(run_dir)
            try:
                self.assertEqual(run_dir, active_run_dir())
                persist_rule_audit(_routine(), _one_line())
            finally:
                reset_run_dir(token)
            audits = list((run_dir / "rule-structures").glob("*.json"))
            self.assertEqual(1, len(audits))
            lines = (run_dir / "analysis-findings.jsonl").read_text(
                encoding="utf-8"
            ).splitlines()
            self.assertEqual(["t:f::R-3"], [json.loads(x)["target_id"] for x in lines])

    def test_else_body_on_later_lines_keeps_paired_condition(self):
        # `if (x > 0) accept(); else {` 뒤 여러 줄 본문 — 안쪽 행 경로의 !C3 원문은
        # 같은 줄의 짝 판정에서 그대로 온다.
        source = "\n".join([
            "void f(int x) {",                          # 1
            "  if (x > 0) accept(); else {",            # 2
            "    if (x < -5) {",                        # 3
            "      warn();",                            # 4
            "    }",                                    # 5
            "  }",                                      # 6
            "}",                                        # 7
        ])
        tree = [ControlSubtreeNode(
            "if@2", "IF", 2, 6, expression="x > 0",
            children=[ControlSubtreeNode(
                "else@2", "ELSE", 2, 6,
                children=[ControlSubtreeNode("if@3", "IF", 3, 5, expression="x < -5")],
            )],
        )]
        inventory = build_inventory(
            source, tree, "java", statements=(),
            call_occurrences=parser_call_occurrences(
                ((2, "accept"), (4, "warn"))
            ),
        )
        rows = required_rule_rows(inventory)
        self.assertNotIn(2, rows)
        self.assertIn(3, rows)
        payload = rule_evidence(inventory, rows)
        self.assertEqual("x > 0", payload["conditions"]["C2"])
        self.assertEqual(["!C2", "C3"], payload["rows"]["R3"]["when"])
        build_rule_audit_record(_routine(), inventory)

    def test_multiline_braced_if_else_unchanged(self):
        source = "\n".join([
            "void f(int x) {",       # 1
            "  if (x > 0) {",        # 2
            "    accept();",         # 3
            "  } else {",            # 4
            "    reject();",         # 5
            "  }",                   # 6
            "}",                     # 7
        ])
        tree = [ControlSubtreeNode(
            "if@2", "IF", 2, 6, expression="x > 0",
            children=[ControlSubtreeNode("else@4", "ELSE", 4, 6)],
        )]
        inventory = build_inventory(
            source, tree, "java", statements=(),
            call_occurrences=parser_call_occurrences(((3, "accept"), (5, "reject"))),
        )
        self.assertEqual({}, unseparated_rule_rows(inventory))
        payload = rule_evidence(inventory, required_rule_rows(inventory))
        self.assertEqual({"C2": "x > 0"}, payload["conditions"])
        self.assertEqual(["C2"], payload["rows"]["R2"]["when"])
        self.assertEqual(["!C2"], payload["rows"]["R4"]["when"])
        build_rule_audit_record(_routine(), inventory)

    def test_braced_else_if_on_one_line_unchanged(self):
        source = "\n".join([
            "void f(int x) {",            # 1
            "  if (x > 0) {",             # 2
            "    accept();",              # 3
            "  } else if (x < 0) {",      # 4
            "    reject();",              # 5
            "  }",                        # 6
            "}",                          # 7
        ])
        tree = [ControlSubtreeNode(
            "if@2", "IF", 2, 6, expression="x > 0",
            children=[ControlSubtreeNode(
                "else@4", "ELSE", 4, 6,
                children=[ControlSubtreeNode("if@4", "IF", 4, 6, expression="x < 0")],
            )],
        )]
        inventory = build_inventory(
            source, tree, "java", statements=(),
            call_occurrences=parser_call_occurrences(((3, "accept"), (5, "reject"))),
        )
        self.assertEqual({}, unseparated_rule_rows(inventory))
        self.assertEqual([2, 4], required_rule_rows(inventory))


if __name__ == "__main__":
    unittest.main()
