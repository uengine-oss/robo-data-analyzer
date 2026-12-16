"""한 줄 ``if (cond) a(); else b();`` — IF 와 ELSE 가 같은 줄에서 시작하는 형상.

Java 파서는 이 줄을 IF(N..N) 아래 자식 ELSE(N..N) 로 내보낸다. 줄 좌표가 유일하다는
가정 아래 ELSE(더 깊은 쪽)가 그 줄의 대표가 되어, else 행의 ``!CN`` 이 조건 원문을
찾지 못하고 ``branch condition source missing`` 으로 run 전체가 멈췄다.

제어 노드에 열 좌표가 없어 두 팔(then/else)의 효과를 줄로는 나눌 수 없다. 조건만
찾아 붙이면 ``not (x > 0) → accept(); reject()`` 라는 틀린 규칙이 된다. 그래서 그 행은
규칙 의무에서 빼고 finding 으로만 남기며 run 은 계속된다. 여러 줄 · 중괄호 형상은
결과가 바뀌지 않아야 한다.
"""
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
from pipeline.models.analysis_context import ControlSubtreeNode
from tests.pipeline.parser_call_fixtures import parser_call_occurrences


def _routine() -> CodeNode:
    return CodeNode(
        id="t:f", signature="f(int x)", file_path="F.java",
        start_line=1, end_line=5, label="METHOD", name="f",
    )


def _one_line():
    source = "\n".join([
        "void f(int x) {",                          # 1
        "  init();",                                # 2
        "  if (x > 0) accept(); else reject();",    # 3
        "  done();",                                # 4
        "}",                                        # 5
    ])
    tree = [ControlSubtreeNode(
        "if@3", "IF", 3, 3, expression="x > 0",
        children=[ControlSubtreeNode("else@3", "ELSE", 3, 3)],
    )]
    return build_inventory(
        source, tree, "java", statements=(),
        call_occurrences=parser_call_occurrences(
            ((2, "init"), (3, "accept"), (3, "reject"), (4, "done"))
        ),
    )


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
