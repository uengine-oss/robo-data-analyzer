"""호출 · 문장 사실이 가장 가까운 구조 부모(제어 노드 또는 routine)를 싣는가.

한 줄 ``if (c) a(); else b();`` 에서 같은 줄의 효과가 어느 팔 소속인지의 유일한
근거다. 구조 트리에서 이미 아는 사실을 옮길 뿐이며 source 를 재파싱하지 않는다.
"""
from pathlib import Path
import json
import tempfile
import unittest

from pipeline.stages.ast.ast_dispatch import read_antlr_json
from pipeline.stages.ast.framework_reader import _read_framework
from pipeline.stages.context.control_subtree import build_statement_facts
from tests.pipeline.parsing.facts.evidence_fixture import add_common_evidence
from tests.pipeline.parser_reference_fixtures import with_identifier_contract


_SOURCE = (
    "void f(int x) {\n"
    "  init();\n"
    "  if (x > 0) accept(); else reject();\n"
    "  if (x > 1) r = 1; else r = 2;\n"
    "}\n"
)


def _raw():
    return with_identifier_contract({
        "type": "FILE", "fileName": "sample.c", "filePath": "sample.c",
        "packageName": "root",
        "children": [{
            "type": "FUNCTION", "name": "f", "startLine": 1, "endLine": 5,
            "signature": "void f(int x)",
            "children": [
                {"type": "FUNCTION_CALL", "name": "init", "startLine": 2, "endLine": 2},
                {"type": "IF", "startLine": 3, "endLine": 3, "expression": "x > 0",
                 "children": [
                     {"type": "FUNCTION_CALL", "name": "accept",
                      "startLine": 3, "endLine": 3},
                     {"type": "ELSE", "startLine": 3, "endLine": 3, "children": [
                         {"type": "FUNCTION_CALL", "name": "reject",
                          "startLine": 3, "endLine": 3},
                     ]},
                 ]},
                {"type": "IF", "startLine": 4, "endLine": 4, "expression": "x > 1",
                 "children": [
                     {"type": "ASSIGNMENT", "startLine": 4, "endLine": 4,
                      "target": "r", "expression": "1", "operator": "="},
                     {"type": "ELSE", "startLine": 4, "endLine": 4, "children": [
                         {"type": "ASSIGNMENT", "startLine": 4, "endLine": 4,
                          "target": "r", "expression": "2", "operator": "="},
                     ]},
                 ]},
            ],
        }],
    })


def _ids(result):
    by_label = {}
    for node in result.code_nodes:
        by_label.setdefault(node.label, []).append(node)
    function = by_label["FUNCTION"][0]
    ifs = sorted(by_label["IF"], key=lambda node: node.start_line)
    elses = sorted(by_label["ELSE"], key=lambda node: node.start_line)
    return function, ifs, elses


class CallControlOwnerTest(unittest.TestCase):

    def test_structural_call_sites_carry_nearest_control(self):
        result = _read_framework(_raw(), "c", Path("."), Path("sample.c.json"))
        function, ifs, elses = _ids(result)
        owners = {site["call_text"]: site["control_owner_id"] for site in result.call_sites}
        self.assertEqual(function.id, owners["init"])
        self.assertEqual(ifs[0].id, owners["accept"])
        self.assertEqual(elses[0].id, owners["reject"])

    def test_evidence_records_keep_control_owner(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "sample.c").write_bytes(_SOURCE.encode("utf-8"))
            artifact = root / "sample.json"
            raw = add_common_evidence(
                _raw(), _SOURCE,
                calls=[
                    {"expression": f"{name}()", "callee": name, "terminal_name": name}
                    for name in ("init", "accept", "reject")
                ],
            )
            artifact.write_text(json.dumps(raw), encoding="utf-8")
            result = read_antlr_json(artifact, root)
        function, ifs, elses = _ids(result)
        owners = {site["call_text"]: site["control_owner_id"] for site in result.call_sites}
        self.assertEqual(
            {"init": function.id, "accept": ifs[0].id, "reject": elses[0].id},
            owners,
        )

    def test_statement_facts_carry_nearest_control(self):
        result = _read_framework(_raw(), "c", Path("."), Path("sample.c.json"))
        function, ifs, elses = _ids(result)
        facts = build_statement_facts(result.code_nodes)[function.id]
        owners = {fact.expression: fact.owner_control for fact in facts
                  if fact.label == "ASSIGNMENT"}
        self.assertEqual({"1": ifs[1].id, "2": elses[1].id}, owners)


if __name__ == "__main__":
    unittest.main()
