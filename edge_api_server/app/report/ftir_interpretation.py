"""Graph-local FTIR prose; model inputs and saved edits never cross graph boundaries."""
from dataclasses import replace
from pathlib import Path
import os

from ..llm_client import LlmError
from .edited_analysis import edited_graph_spec
from .model import ReportSection

FLAG = "ftirLinkedInterpretations"


def section_id(figure):
    return "ftir-interpretation-" + figure.figure_id


def fallback_text(spec):
    if spec is None:
        return "피크 해석 근거를 확인해 주세요."
    facts = spec.facts
    if facts.get("visible_peak_count") == 0:
        return "선택된 피크가 없어 피크 기반 해석을 작성할 수 없습니다. 스펙트럼과 측정 조건을 검토해 주세요."
    peaks = facts.get("current_peaks", [])
    observations = []
    for peak in peaks[:2]:
        position = peak.get("position_cm-1")
        if position is not None:
            observations.append(f"{peak.get('sample', '')}: {position:g} cm⁻¹")
    if observations:
        return "표시 피크: " + ", ".join(observations) + (" 등." if len(peaks)>2 else ".") + " 물질 해석은 분석자 검토가 필요합니다."
    return "피크 위치 근거가 충분하지 않습니다. 스펙트럼과 측정 조건을 검토해 주세요."


def graph_specs(document, builder, job, graphs, single_spec):
    work = []
    for index, figure in enumerate(document.figures):
        spec = single_spec
        if graphs:
            payload = graphs[index]["analysis"]
            items = [{"relativePath": figure.figure_id + ".json", "data": payload}]
            spec = builder.llm_slots(job, items)
            if spec:
                spec = edited_graph_spec(spec, payload, job["experiment_code"])
        work.append((figure, spec))
    return work


def prepare(document, builder, job, graphs, single_spec):
    """Retained for the graph-local layout saved by the previous report version."""
    work = graph_specs(document, builder, job, graphs, single_spec)
    for figure, spec in work:
        document.sections.append(ReportSection(section_id(figure), figure.title + " · 해석", paragraphs=[fallback_text(spec)]))
    common = document.section("interpretation")
    if common:
        common.heading = "공통 결론"
        common.paragraphs, common.bullets = [""], []
        common.source = "rule"
    document.traceability[FLAG] = True
    return work


def _prose_spec(spec, instruction):
    # Request no email: FTIR deliberately uses a short delivery notice.
    prompt = "\n".join(line for line in spec.system_prompt.splitlines() if not line.startswith("- "))
    return replace(spec, requested_slots=["interpretation"], system_prompt=prompt + "\n" + instruction)


def annotate_graphs(document, work, common_spec, settings, client, processed_dir, logs_dir, annotate, progress=None):
    errors = []
    unavailable = False
    for index, (figure, original) in enumerate(work):
        if progress:
            progress("llm", 54 + int(14 * index / max(1, len(work))),
                     f"그래프 {index + 1}/{len(work)}의 피크와 메모로 해석을 작성하는 중입니다.")
        if original is None or unavailable:
            continue
        spec = _prose_spec(original,
            "interpretation만 작성하세요. 이 한 그래프의 시료·현재 피크·주석만 설명하고 다른 그래프를 추정하지 마세요. "
            "핵심 관찰과 해석 한계를 1~2문장, 가급적 80자 안팎으로 간결하게 쓰세요. "
            "관측 피크가 없으면 물질을 추정하지 말고 피크 기반 해석의 한계를 밝히세요.")
        # Image-enabled models also receive only this graph, never the collection directory.
        evidence_dir = Path(processed_dir) / "ftir-llm" / str(index + 1)
        evidence_dir.mkdir(parents=True, exist_ok=True)
        image = evidence_dir / "graph.png"
        if not image.exists():
            os.link(figure.path, image)
        try:
            slots = annotate(settings, client, spec, processed_dir=evidence_dir,
                             logs_dir=Path(logs_dir) / ("graph-" + str(index + 1)))
            text = slots.get("interpretation", "").strip()
            if not text:
                raise LlmError("LLM_RESPONSE_EMPTY", "그래프 해석이 없습니다.", retryable=False)
            section = document.section(section_id(figure))
            section.paragraphs, section.bullets, section.source = [text], [], "llm"
            document.llm_used = True
        except LlmError as exc:
            errors.append(f"{figure.title}: {exc.code}")
            # Do not repeat a disconnected/timed-out service for every remaining graph.
            unavailable = bool(exc.retryable)
    if len(work) > 1 and common_spec is not None and not unavailable:
        # Common conclusion is separate, only from the final measured evidence.
        # No generated graph prose is promoted to measurement evidence.
        spec = _prose_spec(common_spec,
            "interpretation에는 그래프별 설명을 반복하지 말고 공통 결론만 1문장, 가급적 80자 이내로 작성하세요. "
            "그래프 간 비교 근거가 없으면 비교 결론을 낼 수 없다고 명시하세요. "
            "표시 범위·스택·Y 이동의 차이를 강도나 조성의 차이로 해석하지 마세요.")
        # Images are already handled separately; no collection image can be mismatched here.
        evidence_dir = Path(processed_dir) / "ftir-llm" / "common"
        evidence_dir.mkdir(parents=True, exist_ok=True)
        try:
            slots = annotate(settings, client, spec, processed_dir=evidence_dir, logs_dir=Path(logs_dir) / "common")
            text = slots.get("interpretation", "").strip()
            if text:
                document.apply_llm_slots({"interpretation": text})
                document.llm_used = True
        except LlmError as exc:
            errors.append("공통 결론: " + exc.code)
    if errors:
        document.llm_error = "; ".join(errors)
