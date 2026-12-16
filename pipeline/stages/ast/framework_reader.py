"""antlr JSON AST → 코드 노드 + 분석 단서.

antlr-parser 가 만든 ``data/analysis/<p>/*.json`` framework 트리만 읽는다 — 소스 재파싱 X.
DBMS tree walk는 ``dbms_reader``가 소유하고, 두 reader의 노드 생성 규약은
``node_builders``가 공유한다. 언어 역할 해석은 ontology가 흡수한다.

생산물 (ParseResult):
- Module / CodeNode / Package / Variable / Constant / DataType 노드
- PARENT_OF (트리 중첩) 엣지
- call_sites (FUNCTION_CALL) · import_refs (INCLUDE/IMPORT) — 노드 아님, 후속 step 단서

노드 라벨 = 자기 antlr ``type`` 하나 (reader 가 ``node["type"]`` 직결, Framework/DBMS 공통).
ontology ``role_of`` 는 분류 전용 — 어느 dataclass/엣지/internal 인지만 정한다 (라벨엔 안 씀).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from graph.schema.graph_edges import (
    ParentOf,
)
from pipeline.source_languages import control_ownership_contracts, role_of
from graph.schema.node_ids import child_id, code_ns_id, positioned


from pipeline.parsing.facts.node_builders import (
    ParseResult, _derive_structure_edges, _file_module_id,
    _folder_package, _make_code_node, _make_constant, _make_data_type,
    _make_module, _make_variable, _node_id, _absolute_source_path,
    _required_source_id, _unique_id,
)
from pipeline.parsing.facts.evidence_ir import (
    CommonEvidenceContractError,
    ValidatedCommonEvidence,
)
from pipeline.parsing.resolution.structural_call_projection import (
    physical_line,
    physical_line_starts,
    project_callable_definitions,
    project_scope_owned_calls,
)
from pipeline.parsing.adapters.c_structural_expression_adapter import (
    StructuralExpressionAdapterError,
    adapt_c_structural_expression,
)
from pipeline.parsing.resolution.expression_semantic_core import (
    ExpressionSemanticError,
    resolve_semantic_expression,
)

@dataclass
class _FwCtx:
    """한 Framework 파일을 순회하는 동안 고정인 값."""
    lang: str
    package: str             # 파일이 든 폴더 id (최상위면 "")
    src_path: str
    result: ParseResult
    seen: set[str]


def _read_framework(
    raw: dict, lang: str, source_root: Path, json_path: Path,
    *, evidence: ValidatedCommonEvidence | None = None,
) -> ParseResult:
    """Framework 파일 → Module / CodeNode / Variable / Constant / DataType 노드.

    ``FILE`` 자체가 모듈인 언어(c / python)는 file-level Module 을 만들고,
    Java 는 ``packageName`` 을 namespace 로 써서 CLASS 가 Module 이 된다.
    """
    _validate_control_ownership(raw, source_ref=str(json_path))
    result = ParseResult()
    source_id = _required_source_id(raw, json_path)
    src_path = _absolute_source_path(source_id, source_root, json_path)
    rel = source_id
    package_id, package = _folder_package(rel)
    if package is not None:
        result.packages.append(package)

    if role_of("FILE", lang) == "module":
        # c / python — **파일이 곧 모듈**이다 (start/end = 0 → 파일 전체).
        module_id = _file_module_id(rel)
        result.modules.append(_make_module(
            raw, module_id, Path(source_id).stem,
            src_path, 0, 0,
        ))
    else:
        # java — FILE 은 internal(노드 X). **클래스가 모듈**이고, 그 위 네임스페이스가 패키지다.
        # 자바는 파일이 아니라 **패키지+클래스**가 유일성의 원천이다 (언어가 보장).
        # 여기 module_id 는 아직 "패키지 네임스페이스"이고, _fw_module 이 클래스를 이어붙인다.
        module_id = code_ns_id(raw.get("packageName") or "")

    ctx = _FwCtx(lang=lang, package=package_id, src_path=src_path, result=result, seen=set())
    # 파일(FILE) 진입 — 아직 구조 부모도 소유 routine 도 없다(둘 다 None). 함수 진입 시 갱신.
    _walk_framework(raw, ctx, module_id, None, None)
    if evidence is not None:
        owner_id_by_definition_range = _bind_callable_evidence(result, evidence)
        _bind_call_evidence(
            result, evidence,
            owner_id_by_definition_range=owner_id_by_definition_range,
        )
        _bind_parameter_evidence(result, evidence)
        _bind_binding_target_evidence(result, evidence)
        _bind_scope_directive_evidence(result, evidence)
        if "structural_expression" in evidence.completeness:
            _bind_structural_expression_evidence(result, evidence)
        _bind_import_evidence(result, evidence)
        result.macro_facts.extend(fact.as_record() for fact in evidence.macro_facts)
        result.evidence_sources.append(evidence.source_record())
        result.evidence_completeness.extend(evidence.completeness_records())
        preprocessing = evidence.preprocessing_record()
        if preprocessing is not None:
            result.preprocessing_contexts.append(preprocessing)
            for site in result.call_sites:
                site["configured_preprocessing_required"] = (
                    site.get("presence_status") in {"conditional", "unknown"}
                )
    _derive_structure_edges(result, package_id)
    return result


def _validate_control_ownership(root: dict, *, source_ref: str = "<AST>") -> None:
    """Reject non-canonical parser ownership with an actionable source coordinate."""
    contracts = control_ownership_contracts()
    grouped_parent = {child: parent for parent, child in contracts.items()}

    def visit(node: dict, parent_type: str | None = None) -> None:
        node_type = str(node.get("type") or "")
        expected_parent = grouped_parent.get(node_type)
        if expected_parent is not None and parent_type != expected_parent:
            raise ValueError(
                f"parser control ownership invalid at {source_ref}: "
                f"{node_type}@{node.get('startLine')} parent={parent_type!r}, "
                f"expected={expected_parent!r}"
            )
        children = list(node.get("children") or ())
        grouped_child = contracts.get(node_type)
        if grouped_child is not None:
            seen_group = False
            groups: list[dict] = []
            for child in children:
                if child.get("type") == grouped_child:
                    seen_group = True
                    groups.append(child)
                elif seen_group:
                    raise ValueError(
                        f"parser control ownership invalid at {source_ref}: "
                        f"{node_type}@{node.get('startLine')} has "
                        f"{child.get('type')}@{child.get('startLine')} "
                        f"after first {grouped_child}"
                    )
            parent_end = int(node.get("endLine") or 0)
            for index, group in enumerate(groups):
                start = int(group.get("startLine") or 0)
                end = int(group.get("endLine") or 0)
                next_start = (
                    int(groups[index + 1].get("startLine") or 0)
                    if index + 1 < len(groups) else parent_end + 1
                )
                if start < 1 or end < start or (next_start > 0 and end >= next_start):
                    raise ValueError(
                        f"parser control range invalid at {source_ref}: {grouped_child} "
                        f"start={start}, end={end}, next={next_start}"
                    )
        for child in children:
            visit(child, node_type)

    visit(root)


def _walk_framework(
    node: dict, ctx: _FwCtx, module_id: str,
    parent_fid: str | None, owner_routine_id: str | None,
) -> None:
    """children 을 role 별 핸들러로 디스패치 (``_FW_DISPATCH``).

    두 컨텍스트를 분리 스레딩한다 :
    - ``parent_fid``       : PARENT_OF(구조 부모). 제어문으로 내려가면 그 제어문으로 바뀐다.
    - ``owner_routine_id`` : CALLS/READS/WRITES 귀속용 소유 routine(가장 가까운 FUNCTION/METHOD).
                             제어문을 지나쳐도 바뀌지 않는다 — 호출의 주어는 언제나 함수다.
    """
    for child in node.get("children") or []:
        child_type = child.get("type", "")
        handler = _FW_DISPATCH.get(role_of(child_type, ctx.lang))
        if handler is not None:
            handler(child, ctx, module_id, parent_fid, owner_routine_id)
            continue
        # ontology 미등록 타입 — 조용히 버리면 서브트리째 증발한다(라벨 67행 소실 사고의
        # 상위 원인 계열). 표면화용으로 기록하고, 자식으로 재귀해 내부의 아는 사실
        # (호출·statement)은 같은 구조 부모/소유 routine 문맥으로 보존한다.
        if child_type:
            ctx.result.unknown_nodes.append({
                "type": child_type,
                "file": ctx.src_path,
                "line": int(child.get("startLine") or 0),
            })
        _walk_framework(child, ctx, module_id, parent_fid, owner_routine_id)


# ── role 별 핸들러 — 노드 1개 생성 + 필요 시 재귀 ──

def _fw_module(child: dict, ctx: _FwCtx, module_id: str,
               parent_fid: str | None, owner_routine_id: str | None) -> None:
    """중첩 컨테이너(java 클래스·inner class) → Module 노드.

    id = ``<상위 컨테이너>:<이름>``  — 패키지·바깥클래스 경로가 끝까지 반영된다.
    """
    name = child.get("name") or ""
    sub_id = child_id(module_id, name)
    ctx.result.modules.append(_make_module(
        child, sub_id, name, ctx.src_path,
        int(child.get("startLine") or 0), int(child.get("endLine") or 0),
    ))
    _walk_framework(child, ctx, sub_id, parent_fid, owner_routine_id)


def _fw_code(child: dict, ctx: _FwCtx, module_id: str,
             parent_fid: str | None, owner_routine_id: str | None) -> None:
    fid = _node_id(child, ctx, module_id)
    ctx.result.code_nodes.append(_make_code_node(
        child, fid, module_id, ctx.package, ctx.src_path, parent_fid,
    ))
    if parent_fid is not None:
        ctx.result.parent_of_edges.append(ParentOf(parent_id=parent_fid, child_id=fid))
    # 함수는 구조 부모이자 소유 routine — 둘 다 자기 자신(fid)으로 갱신하며 하강.
    _walk_framework(child, ctx, module_id, fid, fid)


def _fw_control(child: dict, ctx: _FwCtx, module_id: str,
                parent_fid: str | None, owner_routine_id: str | None) -> None:
    """제어 흐름 뼈대(IF/ELSE/LOOP/SWITCH/CASE) → CodeNode.

    그래프에 보존(라벨=antlr type)하되 routine 이 아니므로 분석 대상에서 제외된다
    (``ROUTINE_LABELS`` 단일 진실 — build_context/step6 가 필터). 구조 부모는 이 제어문
    으로 바뀌지만 **소유 routine 은 불변**이라, 아래 FUNCTION_CALL 의 CALLS 는 함수에 귀속된다.
    id 규칙은 DBMS 구조 노드와 동일: ``<부모>:<TYPE>@<줄>`` (같은 부모의 동종 노드는 줄로 구분).
    """
    sl = int(child.get("startLine") or 0)
    container = parent_fid if parent_fid is not None else module_id
    cid = _unique_id(positioned(child_id(container, child.get("type", "")), sl), sl, ctx.seen)
    ctx.result.code_nodes.append(_make_code_node(
        child, cid, module_id, ctx.package, ctx.src_path, parent_fid,
    ))
    if parent_fid is not None:
        ctx.result.parent_of_edges.append(ParentOf(parent_id=parent_fid, child_id=cid))
    _walk_framework(child, ctx, module_id, cid, owner_routine_id)


def _fw_statement(child: dict, ctx: _FwCtx, module_id: str,
                  parent_fid: str | None, owner_routine_id: str | None) -> None:
    """구조 statement(RETURN/THROW/RAISE/BREAK/CONTINUE/GOTO/LABEL/ASSIGNMENT) → CodeNode.

     이 emit 한 leaf 사실이다. 제어 노드와 같은 id 규칙으로 보존하되
    routine 이 아니므로 LLM 분석 대상에서 제외된다(ROUTINE_LABELS 단일 진실). 표현식
    원문(expression/target/operator)은 ``_make_code_node`` 가 그대로 옮긴다 — analyzer 가
    source 를 재파싱하지 않기 위한 정본이다. leaf 라 하강하지 않는다.
    """
    sl = int(child.get("startLine") or 0)
    container = parent_fid if parent_fid is not None else module_id
    sid = _unique_id(positioned(child_id(container, child.get("type", "")), sl), sl, ctx.seen)
    ctx.result.code_nodes.append(_make_code_node(
        child, sid, module_id, ctx.package, ctx.src_path, parent_fid,
    ))
    if parent_fid is not None:
        ctx.result.parent_of_edges.append(ParentOf(parent_id=parent_fid, child_id=sid))


def _fw_variable(child: dict, ctx: _FwCtx, module_id: str,
                 parent_fid: str | None, owner_routine_id: str | None) -> None:
    vid = _node_id(child, ctx, module_id)
    ctx.result.variables.append(_make_variable(child, vid, module_id, ctx.src_path))
    # Parser evidence includes calls nested in initializer expressions.  Keep walking
    # the structural children so the call population remains identical to evidence.
    _walk_framework(child, ctx, module_id, parent_fid, owner_routine_id)


def _fw_constant(child: dict, ctx: _FwCtx, module_id: str,
                 parent_fid: str | None, owner_routine_id: str | None) -> None:
    cid = _node_id(child, ctx, module_id)
    ctx.result.constants.append(_make_constant(child, cid, module_id, ctx.src_path))
    _walk_framework(child, ctx, module_id, parent_fid, owner_routine_id)


def _fw_data_type(child: dict, ctx: _FwCtx, module_id: str,
                  parent_fid: str | None, owner_routine_id: str | None) -> None:
    did = _node_id(child, ctx, module_id)
    ctx.result.data_types.append(_make_data_type(child, did, module_id, ctx.src_path))
    # struct / union 멤버 → Variable 노드 + PARENT_OF (모듈 대신 자료형 소속).
    # ★ 멤버의 컨테이너는 **구조체(did)** 다 — 모듈이 아니다.
    #   종전엔 module_id 를 넘겨 구조체 이름이 id 에서 사라졌고, 그래서
    #   `member.c` 의 구조체 필드 `member_id` 가 **DB 컬럼 `member.member_id` 와 겹쳤다**.
    #   (owner_id 는 여전히 모듈 — 소속 모듈은 바뀌지 않는다.)
    for member in child.get("children") or []:
        role = role_of(member.get("type", ""), ctx.lang)
        if role == "variable":
            vid = _node_id(member, ctx, did)          # ← 컨테이너 = 구조체
            ctx.result.variables.append(_make_variable(member, vid, module_id, ctx.src_path))
            ctx.result.parent_of_edges.append(ParentOf(did, vid))
        elif role == "data_type":
            _fw_data_type(member, ctx, module_id, parent_fid, owner_routine_id)  # 중첩 struct


def _fw_internal(child: dict, ctx: _FwCtx, module_id: str,
                 parent_fid: str | None, owner_routine_id: str | None) -> None:
    # CALLS/import 의 주어(caller)는 구조 부모가 아니라 소유 routine 이다 (제어문 아래여도 함수).
    _collect_internal(
        child, ctx.src_path, ctx.result, owner_routine_id,
        control_owner_id=parent_fid,
    )
    if child.get("type", "") == "FUNCTION_CALL":
        # foo(bar()) — 중첩 호출도 같은 소유 routine 로
        _walk_framework(child, ctx, module_id, parent_fid, owner_routine_id)


_FW_DISPATCH = {
    "module":            _fw_module,
    "function":          _fw_code,
    "control_structure": _fw_control,
    "statement":         _fw_statement,
    "variable":          _fw_variable,
    "constant":          _fw_constant,
    "data_type":         _fw_data_type,
    "internal":          _fw_internal,
}


def _collect_internal(
    node: dict, src_path: str, result: ParseResult, owner_routine_id: str | None,
    *, control_owner_id: str | None = None,
) -> None:
    """internal 노드 → 호출/import 단서 수집 (Neo4j 노드 X).

    ``owner_routine_id`` = 이 호출의 주어(소유 routine). 제어문 아래에 있어도 구조 부모가
    아니라 이 값(가장 가까운 함수)으로 caller 를 귀속시킨다.
    """
    ctype = node.get("type", "")
    sl = int(node.get("startLine") or 0)
    if ctype == "FUNCTION_CALL":
        result.call_sites.append({
            "call_id": f"{owner_routine_id}:{sl}:{len(result.call_sites)}",
            "caller_id": owner_routine_id or "",
            "call_text": node.get("name") or "",
            "file": src_path,
            "line": sl,
            # 가장 가까운 구조 부모(IF/ELSE 등 제어 노드 또는 routine) — 한 줄에 팔이
            # 둘 있는 분기에서 이 호출이 어느 팔 소속인지의 근거.
            "control_owner_id": control_owner_id or "",
        })
    elif ctype in ("INCLUDE", "IMPORT"):
        result.import_refs.append({
            "name": node.get("name") or "",
            "file": src_path,
            "line": sl,
            "end_line": int(node.get("endLine") or sl),
        })


def _bind_call_evidence(
    result: ParseResult,
    evidence: ValidatedCommonEvidence,
    *,
    owner_id_by_definition_range: dict[tuple[int, int], str],
) -> None:
    """Bind grammar occurrences to enclosing routines without source reparsing.

    Parser listener traversal produces both the structural FUNCTION_CALL tree and
    evidence candidates.  Their traversal populations/order must agree exactly; the
    Analyzer only adds its owner mapping.
    """
    structural_calls = list(result.call_sites)
    # Java's structural AST intentionally does not emit NEW_INSTANCE nodes, while
    # canonical evidence does include constructor calls. Validate the legacy tree
    # against the call kinds it owns, then project the complete evidence population.
    facts = [
        fact for fact in evidence.call_facts
        if fact.callee_kind != "constructor"
    ]
    if len(structural_calls) != len(facts):
        raise CommonEvidenceContractError(
            "common evidence call population: "
            f"tree={len(structural_calls)}, facts={len(facts)}, source={evidence.source_id}"
        )
    line_starts = physical_line_starts(evidence.decoded_text)

    for index, (observed, fact) in enumerate(zip(structural_calls, facts, strict=True)):
        line = physical_line(line_starts, fact.call_range.char_offset)
        if int(observed.get("line") or 0) != line:
            raise CommonEvidenceContractError(
                "common evidence call traversal: "
                f"line mismatch at index={index}, tree={observed.get('line')}, "
                f"canonical={line}, factId={fact.fact_id}"
            )
        tree_name = str(observed.get("call_text") or "")
        if fact.callee_kind == "named" and tree_name != fact.terminal_name:
            raise CommonEvidenceContractError(
                "common evidence call traversal: "
                f"terminal mismatch at index={index}, tree={tree_name!r}, "
                f"canonical={fact.terminal_name!r}, factId={fact.fact_id}"
            )
    file_path = str(structural_calls[0].get("file") or "") if structural_calls else (
        result.modules[0].file_path if result.modules else ""
    )
    control_owner_by_fact = {
        fact.fact_id: str(observed.get("control_owner_id") or "")
        for observed, fact in zip(structural_calls, facts, strict=True)
    }
    project_scope_owned_calls(
        result,
        evidence,
        owner_id_by_definition_range=owner_id_by_definition_range,
        file_path=file_path,
    )
    # 증거 레코드가 call_sites 를 대신하므로 구조 부모를 같은 fact id 로 옮겨 싣는다.
    # 구조 트리가 내지 않는 생성자 호출은 부모를 모른다(빈 값).
    for record in result.call_sites:
        record["control_owner_id"] = control_owner_by_fact.get(
            str(record.get("call_id") or ""), "",
        )


def _bind_callable_evidence(
    result: ParseResult,
    evidence: ValidatedCommonEvidence,
) -> dict[tuple[int, int], str]:
    """Bind structural definition facts to their exact AST CodeNode."""
    return project_callable_definitions(
        result,
        evidence,
        is_routine_node=lambda node: (
            role_of(node.label, evidence.language or "") == "function"
        ),
    )


def _bind_parameter_evidence(
    result: ParseResult,
    evidence: ValidatedCommonEvidence,
) -> None:
    """Project grammar-owned parameter names without reparsing source text."""
    records = [fact.as_record() for fact in evidence.parameter_facts]
    ids = [record["fact_id"] for record in records]
    if len(ids) != len(set(ids)):
        raise CommonEvidenceContractError(
            f"common evidence parameter population: duplicate fact IDs in {evidence.source_id}"
        )
    result.parameter_facts.extend(records)


def _bind_binding_target_evidence(
    result: ParseResult,
    evidence: ValidatedCommonEvidence,
) -> None:
    """Carry exact Python grammar targets to the Analyzer semantic adapter."""
    records = [fact.as_record() for fact in evidence.binding_target_facts]
    ids = [record["fact_id"] for record in records]
    if len(ids) != len(set(ids)):
        raise CommonEvidenceContractError(
            "common evidence binding target population: duplicate fact IDs in "
            f"{evidence.source_id}"
        )
    result.binding_target_facts.extend(records)


def _bind_scope_directive_evidence(
    result: ParseResult,
    evidence: ValidatedCommonEvidence,
) -> None:
    """Carry explicit Python global/nonlocal names to the language adapter."""
    records = [fact.as_record() for fact in evidence.scope_directive_facts]
    ids = [record["fact_id"] for record in records]
    if len(ids) != len(set(ids)):
        raise CommonEvidenceContractError(
            "common evidence scope directive population: duplicate fact IDs in "
            f"{evidence.source_id}"
        )
    result.scope_directive_facts.extend(records)


def _bind_structural_expression_evidence(
    result: ParseResult,
    evidence: ValidatedCommonEvidence,
) -> None:
    """Project exact expression facts onto AST CodeNode fields once.

    The correspondence is listener traversal order plus an exact source-slice
    equality check.  Lines are diagnostics only; they are never used to choose a
    match, so multiple expressions on one physical line remain distinct.
    """
    completeness = evidence.completeness["structural_expression"]
    status = str(completeness.get("status") or "")
    if status in {"unsupported", "not_applicable"}:
        if evidence.structural_expression_facts:
            raise CommonEvidenceContractError(
                "common evidence structural expression population: "
                f"status={status}, facts={len(evidence.structural_expression_facts)}, "
                f"source={evidence.source_id}"
            )
        return

    expected: list[tuple[object, str, str | None]] = []
    for node in result.code_nodes:
        if node.label in {"IF", "SWITCH", "LOOP"} and node.expression:
            expected.append((node, "condition", node.expression))
        elif node.label == "CASE" and node.expression:
            expected.append((node, "case_value", node.expression))
        elif node.label == "RETURN" and node.expression:
            expected.append((node, "return_value", node.expression))
        elif node.label == "ASSIGNMENT":
            if not node.target or not node.expression:
                raise CommonEvidenceContractError(
                    "common evidence structural expression projection: "
                    f"incomplete AST assignment {node.id}"
                )
            if node.statement_origin == "declaration_initializer":
                expected.append((node, "initializer_value", node.expression))
            elif node.statement_origin in {"prefix_update", "postfix_update"}:
                expected.append((node, "update_expression", None))
            else:
                expected.extend((
                    (node, "assignment_target", node.target),
                    (node, "assignment_value", node.expression),
                ))

    facts = list(evidence.structural_expression_facts)
    if len(expected) != len(facts):
        raise CommonEvidenceContractError(
            "common evidence structural expression population: "
            f"tree={len(expected)}, facts={len(facts)}, "
            f"source={evidence.source_id}"
        )
    source = evidence.decoded_text
    line_starts = physical_line_starts(source)
    records: list[dict] = []
    semantic_records: list[dict] = []
    resolved_records: list[dict] = []
    for index, ((node, expected_role, expected_source), fact) in enumerate(
        zip(expected, facts, strict=True)
    ):
        start = fact.expression_range.char_offset
        expression_source = source[start:fact.expression_range.end]
        owner_line = physical_line(line_starts, fact.owner_range.char_offset)
        if (
            fact.role != expected_role
            or (expected_source is not None and expression_source != expected_source)
            or owner_line != node.start_line
        ):
            raise CommonEvidenceContractError(
                "common evidence structural expression traversal: "
                f"index={index}, factId={fact.fact_id}, "
                f"expected=({expected_role},{expected_source!r},line {node.start_line}), "
                f"actual=({fact.role},{expression_source!r},line {owner_line})"
            )
        records.append(fact.as_record(
            code_node_id=node.id,
            expression_source=expression_source,
        ))
        try:
            semantic = adapt_c_structural_expression(
                fact,
                frontend_schema=evidence.frontend_schema or "",
                code_node_id=node.id,
            )
            semantic_records.append(semantic.as_record())
            expression_line = physical_line(line_starts, start)
            expression_end_line = physical_line(
                line_starts, max(start, fact.expression_range.end - 1),
            )
            resolved_records.append(
                resolve_semantic_expression(
                    semantic,
                    start_line=expression_line,
                    end_line=expression_end_line,
                ).as_record()
            )
        except (StructuralExpressionAdapterError, ExpressionSemanticError) as error:
            raise CommonEvidenceContractError(
                "common evidence structural expression adapter: "
                f"factId={fact.fact_id}, {error}"
            ) from error
    ids = [record["fact_id"] for record in records]
    if len(ids) != len(set(ids)):
        raise CommonEvidenceContractError(
            f"common evidence structural expression population: duplicate fact IDs "
            f"in {evidence.source_id}"
        )
    result.structural_expression_facts.extend(records)
    result.semantic_expression_facts.extend(semantic_records)
    result.resolved_expression_facts.extend(resolved_records)


def _bind_import_evidence(
    result: ParseResult,
    evidence: ValidatedCommonEvidence,
) -> None:
    """Bind Parser import facts to their structural AST projection exactly once."""
    structural_imports = list(result.import_refs)
    facts = list(evidence.import_facts)
    completeness = evidence.completeness["import"]
    status = str(completeness.get("status") or "")
    if status in {"unsupported", "not_applicable"}:
        for observed in structural_imports:
            observed.update({
                "import_id": "",
                "source_id": evidence.source_id,
                "evidence_status": status,
                "evidence_reason": "parser_import_evidence_not_available",
            })
        return
    if len(structural_imports) != len(facts):
        raise CommonEvidenceContractError(
            "common evidence import population: "
            f"tree={len(structural_imports)}, facts={len(facts)}, source={evidence.source_id}"
        )
    line_starts = physical_line_starts(evidence.decoded_text)
    bound: list[dict] = []
    for index, (observed, fact) in enumerate(zip(structural_imports, facts, strict=True)):
        line = physical_line(line_starts, fact.directive_range.char_offset)
        end_line = physical_line(
            line_starts,
            max(fact.directive_range.char_offset, fact.directive_range.end - 1),
        )
        if (
            int(observed.get("line") or 0) != line
            or int(observed.get("end_line") or 0) != end_line
        ):
            raise CommonEvidenceContractError(
                "common evidence import traversal: "
                f"mismatch at index={index}, treeLines="
                f"{observed.get('line')}-{observed.get('end_line')}, "
                f"canonicalLines={line}-{end_line}, factId={fact.fact_id}"
            )
        entries = []
        for entry_index, entry in enumerate(fact.entries):
            target = evidence.decoded_text[
                entry.target_range.char_offset:entry.target_range.end
            ]
            entries.append({
                "entry_ordinal": entry_index,
                "import_kind": entry.import_kind,
                "target_kind": entry.target_kind,
                "target": target,
                "target_range": entry.target_range.as_dict(),
                "path_components": [
                    evidence.decoded_text[item.char_offset:item.end]
                    for item in entry.path_component_ranges
                ],
                "path_component_ranges": [
                    item.as_dict() for item in entry.path_component_ranges
                ],
                "member": (
                    evidence.decoded_text[
                        entry.member_range.char_offset:entry.member_range.end
                    ] if entry.member_range is not None else None
                ),
                "member_range": (
                    entry.member_range.as_dict()
                    if entry.member_range is not None else None
                ),
                "alias": (
                    evidence.decoded_text[
                        entry.alias_range.char_offset:entry.alias_range.end
                    ] if entry.alias_range is not None else None
                ),
                "alias_range": (
                    entry.alias_range.as_dict()
                    if entry.alias_range is not None else None
                ),
                "relative_level": entry.relative_level,
                "wildcard": entry.wildcard,
                "locality": entry.locality,
            })
        if evidence.version == "1.0.0":
            target = entries[0]["target"]
            if str(observed.get("name") or "") != target:
                raise CommonEvidenceContractError(
                    "common evidence import traversal: "
                    f"mismatch at index={index}, treeName={observed.get('name')!r}, "
                    f"canonicalTarget={target!r}, factId={fact.fact_id}"
                )
        bound.append({
            "import_id": fact.fact_id,
            "evidence_version": evidence.version,
            "source_id": evidence.source_id,
            "line": line,
            "end_line": end_line,
            "range": fact.directive_range.as_dict(),
            "directive_kind": fact.directive_kind,
            "scope_path": [item.as_record() for item in fact.scope_path],
            "entries": entries,
            "grammar_rule": fact.grammar_rule,
            "presence_status": fact.presence["status"],
            "evidence_status": status,
        })
    ids = [ref["import_id"] for ref in bound]
    if len(ids) != len(set(ids)):
        raise CommonEvidenceContractError(
            f"common evidence import population: duplicate fact IDs in {evidence.source_id}"
        )
    result.import_refs[:] = bound


# ── DBMS (plsql / plpgsql) ────────────────────────────────────
