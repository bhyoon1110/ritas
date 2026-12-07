from __future__ import annotations

import zipfile
from pathlib import Path


_INTERNAL_REPORT_SUFFIXES = {".json", ".zip"}


def build_report_package(
    report_dir: Path,
    input_dir: Path,
    *,
    include_raw_files: bool,
    pptx_protection=None,
    delivery_files=None,
) -> Path:
    """공유 저장소에 게시할 최종 결과 ZIP을 만들고 내부 JSON은 제외한다."""
    if delivery_files is not None:
        missing = [name for name in delivery_files if not (report_dir / name).is_file()]
        if missing:
            raise FileNotFoundError("보고서 전달 파일이 누락되었습니다: " + ", ".join(missing))
    package_path = report_dir / "report-package.zip"
    archived_names: set[str] = set()
    with zipfile.ZipFile(package_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(report_dir.rglob("*")):
            if "editor-assets" in path.relative_to(report_dir).parts:
                continue  # Author uploads (including unused images) are not recipient attachments.
            if not path.is_file() or path == package_path:
                continue
            if path.suffix.lower() in _INTERNAL_REPORT_SUFFIXES:
                continue
            archive_name = path.relative_to(report_dir).as_posix()
            if delivery_files is not None and archive_name not in delivery_files:
                continue
            if pptx_protection and path.suffix.lower() == ".pptx":
                from .pptx_protection import protect_pptx
                archive.writestr(archive_name, protect_pptx(path.read_bytes(), pptx_protection))
            else:
                archive.write(path, archive_name)
            archived_names.add(archive_name)
        if delivery_files is None and include_raw_files and input_dir.exists():
            for path in sorted(input_dir.rglob("*")):
                if path.is_file():
                    archive_name = (
                        Path("raw") / path.relative_to(input_dir)
                    ).as_posix()
                    if archive_name in archived_names:
                        continue
                    archive.write(path, archive_name)
                    archived_names.add(archive_name)
    return package_path
