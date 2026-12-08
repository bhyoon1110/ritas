"""One integrated interpretation per result group, with graph-scoped evidence."""
from pathlib import Path
import hashlib
import os

from ..llm_client import LlmError
from .ftir_interpretation import FLAG, graph_specs, fallback_text, _prose_spec
from .model import ReportSection
from .saved_graphs import _collection_spec

MODE = "integrated-v1"


def group_sections(document):
    for start in range(0, len(document.figures), 4):
        figures = document.figures[start:start+4]
        # Keep the original interpretation field for the first result page.
        key = "\n".join(f.figure_id for f in figures)
        sid = "interpretation" if start == 0 else "ftir-integrated-" + hashlib.sha256(key.encode()).hexdigest()[:20]
        yield figures, sid


def prepare(document, builder, job, graphs, single_spec):
    evidence = graph_specs(document, builder, job, graphs, single_spec)
    work = []
    for index, (figures, sid) in enumerate(group_sections(document)):
        specs = [s for _, s in evidence[index*4:index*4+4]]
        # Preserve graph/sample prefixes, displayed ranges, edited peak facts and notes.
        metadata = [{"title": f.title} for f in figures]
        spec = _collection_spec(specs, metadata, document) if len(specs)>1 else specs[0]
        section = document.section(sid)
        if section is None:
            section = ReportSection(sid, "")
            document.sections.append(section)
        section.heading = "통합 해석" + (f" · 결과 {index+1}" if index else "")
        section.paragraphs, section.bullets, section.source = [fallback_text(spec)], [], "rule"
        work.append((figures, sid, spec))
    document.traceability[FLAG] = MODE
    return work


def annotate_groups(document, work, settings, client, processed_dir, logs_dir, annotate, progress=None):
    errors = []
    for index, (figures, sid, original) in enumerate(work):
        if original is None:
            continue
        if progress:
            progress("llm", 54+int(14*index/max(1,len(work))),
                     f"결과 {index+1}/{len(work)}의 그래프를 종합해 통합 해석을 작성하는 중입니다.")
        spec = _prose_spec(original,
            "interpretation에는 이 결과 페이지의 모든 그래프를 종합한 하나의 자연스러운 설명을 작성하세요. "
            "그래프별 제목·번호 목록이나 개별 설명과 별도 공통 결론으로 나누지 마세요. "
            "관찰된 특징, 비교 가능한 공통점·차이와 근거가 있는 해석을 연결하고 한계도 간결하게 적으세요. "
            "보통 2~4문장, 150~250자 이내로 쓰되 근거가 적으면 짧게 쓰세요. "
            "같은 시료의 확대·중첩·스택 화면은 서로 다른 시료나 반복 측정이 아닙니다. "
            "그래프 개수로 시료 수·측정 횟수·재현성을 추정하지 마세요. "
            "스택·Y 이동이나 축 범위를 실제 강도·조성의 차이로 해석하지 마세요. "
            "피크·메모를 그래프와 시료 접두어로 구분하되 설명은 하나로 통합하세요. "
            "피크 근거가 없으면 물질을 추정하지 말고 검토 한계를 명시하세요.")
        # Optional model images are limited to the graphs being discussed on this page.
        evidence_dir = Path(processed_dir)/"ftir-integrated"/str(index+1)
        evidence_dir.mkdir(parents=True,exist_ok=True)
        for number, figure in enumerate(figures):
            image=evidence_dir/f"graph-{number+1}.png"
            if not image.exists():
                os.link(figure.path,image)
        try:
            slots=annotate(settings,client,spec,processed_dir=evidence_dir,
                           logs_dir=Path(logs_dir)/("integrated-"+str(index+1)))
            text=slots.get("interpretation", "").strip()
            if not text:
                raise LlmError("LLM_RESPONSE_EMPTY","통합 해석이 없습니다.",retryable=False)
            section=document.section(sid)
            section.paragraphs,section.bullets,section.source=[text],[],"llm"
            document.llm_used=True
        except LlmError as exc:
            errors.append(f"결과 {index+1}: {exc.code}")
            if exc.retryable:
                break  # Remaining groups retain their own safe observation text.
    if errors:
        document.llm_error="; ".join(errors)
