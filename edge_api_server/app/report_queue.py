from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import time
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5
import zipfile

from .database import Database
from .time_utils import isoformat_kst


class ReportQueueError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def _validate_lims_method(options: dict[str, Any], experiment_code: str) -> None:
    """Check the method fields consumed by Spring before any queue mutation."""
    def check(value: Any) -> None:
        # Java String.strip excludes nonbreaking spaces; Python str.strip does
        # not. ISO controls are rejected below, including whitespace controls.
        whitespace = " \u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2008\u2009\u200a\u2028\u2029\u205f\u3000"
        stripped = value.strip(whitespace) if isinstance(value, str) else ""
        utf16_length = len(stripped) + sum(ord(character) > 0xffff for character in stripped)
        if (not isinstance(value, str) or not stripped or utf16_length > 20
                or re.search(r"[\x00-\x1f\x7f-\x9f]", value)):
            raise ReportQueueError(
                "REPORT_TEST_METHOD_INVALID",
                "LIMS 시험방법코드는 제어문자 없이 1~20자로 입력하세요. 의뢰 정보를 확인하고 보고서를 다시 저장하세요.",
                retryable=False,
            )

    # Spring validates the saved transfer even when an explicit method overrides
    # it. Keep its alias order so old reports fail here, not in the worker.
    transfer = options.get("transfer")
    if transfer is not None and not isinstance(transfer, dict):
        raise ReportQueueError(
            "REPORT_TEST_METHOD_INVALID", "저장된 전송 정보 형식을 확인하세요.", retryable=False,
        )
    has_saved_method = False
    for key in ("limsExperimentCode", "experimentCode"):
        if isinstance(transfer, dict) and key in transfer:
            check(transfer[key])
            has_saved_method = True
            break
    explicit = options.get("testMtdCode")
    if explicit is None:
        explicit = options.get("test_mtd_code")
    if explicit is not None:
        check(explicit)
    elif not has_saved_method:
        check(experiment_code)


# An exact request lookup is bounded and completed before accepting a key.
# A first-page match alone cannot rule out another test with the same display code.
_METHOD_LOOKUP_PAGE_SIZE = 1000
_METHOD_LOOKUP_MAX_ITEMS = 10000
_METHOD_LOOKUP_DEADLINE_SECONDS = 20.0


def _registration_test_method(settings: Any, request_number: str, method: str, *,
                              required_project: str | None = None, equipment_code: str = "") -> str:
    from .errors import ApiException
    from .lims_requests import LimsRequestsClient

    client = LimsRequestsClient.from_settings(settings)
    started = time.monotonic()
    rows: list[dict[str, Any]] = []
    count: int | None = None
    seen: set[tuple] = set()
    page = 1
    while True:
        if time.monotonic() - started > _METHOD_LOOKUP_DEADLINE_SECONDS:
            raise ReportQueueError("REPORT_TEST_METHOD_LOOKUP_UNAVAILABLE",
                                   "LIMS 시험방법 확인 시간이 초과되었습니다. 잠시 후 다시 시도하세요.", retryable=True)
        try:
            result = client.fetch(page, _METHOD_LOOKUP_PAGE_SIZE,
                                  {"reqNumber": request_number, "matchMode": "EXACT"})
        except ApiException as exc:
            raise ReportQueueError("REPORT_TEST_METHOD_LOOKUP_UNAVAILABLE",
                                   "LIMS에서 문서등록용 시험코드를 확인하지 못했습니다. 의뢰를 다시 조회하고 전송하세요.",
                                   retryable=exc.retryable) from exc
        if time.monotonic() - started > _METHOD_LOOKUP_DEADLINE_SECONDS:
            raise ReportQueueError("REPORT_TEST_METHOD_LOOKUP_UNAVAILABLE",
                                   "LIMS 시험방법 확인 시간이 초과되었습니다. 잠시 후 다시 시도하세요.", retryable=True)
        total = result["totalCount"]
        if total > _METHOD_LOOKUP_MAX_ITEMS:
            raise ReportQueueError("REPORT_TEST_METHOD_LOOKUP_TOO_BROAD",
                                   "선택한 의뢰의 시험이 너무 많아 등록 코드를 확정할 수 없습니다. LIMS 담당자에게 확인하세요.",
                                   retryable=False)
        if count is None:
            count = total
        items = result["items"]
        if (total != count or len(items) != min(_METHOD_LOOKUP_PAGE_SIZE, count - len(rows))
                or any(item.get("reqNumber") != request_number for item in items)):
            raise ReportQueueError("REPORT_TEST_METHOD_LOOKUP_INVALID",
                                   "LIMS 의뢰조회 결과가 선택한 의뢰 또는 전체 건수와 일치하지 않습니다. 다시 조회하세요.",
                                   retryable=True)
        for item in items:
            ids = tuple(item.get(key) for key in ("reqResultNo", "smpResultNo", "testMtdResultNo"))
            key = ("id", *ids) if all(value is not None for value in ids) else ("row", json.dumps(item, sort_keys=True))
            if key in seen:
                raise ReportQueueError("REPORT_TEST_METHOD_LOOKUP_INVALID",
                                       "LIMS 의뢰조회에 중복 시험이 있어 전체 결과를 확인할 수 없습니다. 다시 조회하세요.", retryable=True)
            seen.add(key)
        rows.extend(items)
        if len(rows) == count:
            break
        page += 1
    # Prefer an exact registration-key match. Never replace one valid test key
    # with another merely because its display method happens to be identical.
    matches = [item for item in rows if item.get("axTestMtdCode") == method]
    if not matches:
        matches = [item for item in rows if item.get("testMtdCode") == method]
    if not matches:
        raise ReportQueueError("REPORT_TEST_METHOD_NOT_FOUND",
                               "선택한 의뢰에서 입력한 시험코드를 찾지 못했습니다. 의뢰·시험을 다시 선택하세요.", retryable=False)
    codes = {item.get("axTestMtdCode") for item in matches}
    if any(not isinstance(code, str) or not code.strip() for code in codes):
        raise ReportQueueError("REPORT_AX_TEST_METHOD_REQUIRED",
                               "LIMS 조회에 문서등록용 시험코드(axTestMtdCode)가 없습니다. LIMS 담당자에게 확인하고 다시 조회하세요.",
                               retryable=False)
    if len(codes) != 1:
        raise ReportQueueError("REPORT_TEST_METHOD_AMBIGUOUS",
                               "선택한 시험방법에 문서등록용 코드가 여러 개입니다. LIMS 담당자에게 정확한 등록 코드를 확인하세요.",
                               retryable=False)
    if required_project is not None:
        from .experiment_routing import resolve_analysis_type, resolve_mapped_analysis_type
        from .request_scope import RequestScope
        scope = RequestScope.from_settings(required_project, settings)
        configured = getattr(settings, "analysis_type_map", ())

        def matches_project(item: dict[str, Any]) -> bool:
            # Only the upstream row's display code/name can establish scope.
            # Client-authored aliases and an AX key's apparent year are not evidence.
            code, name = item.get("testMtdCode"), item.get("testMtdName")
            mapped = scope.mapped_project(str(code or ""))
            routed = resolve_mapped_analysis_type(experiment_code=code, equipment_code=equipment_code,
                                                  configured_map=configured)
            if mapped not in (None, required_project) or routed not in (None, required_project):
                return False
            if scope.methods:
                return scope.matches(code, name)
            if mapped == required_project:
                return True
            if any(RequestScope(project).matches(code, name)
                   for project in ("FTIR", "RAMAN", "XRD", "TEM") if project != required_project):
                return False
            return scope.matches(code, name) or resolve_analysis_type(
                experiment_code=code, equipment_code=equipment_code, configured_map=configured) == required_project

        if not all(matches_project(item) for item in matches):
            raise ReportQueueError("REPORT_REQUEST_SCOPE_MISMATCH",
                                   f"LIMS 조회 원본에서 {required_project} 의뢰임을 확인할 수 없습니다. 의뢰·시험·사용 장비를 확인하세요.",
                                   retryable=False)
    return next(iter(codes))


def _resolve_queue_test_method(settings: Any, options: dict[str, Any], request_number: str,
                               experiment_code: str, *, required_project: str | None = None,
                               equipment_code: str = "") -> None:
    if not getattr(settings, "lims_requests_enabled", False):
        return  # Existing offline/machine integrations supply the registration code themselves.
    transfer = options.get("transfer") or {}
    if transfer.get("requestNumber") and transfer["requestNumber"] != request_number:
        raise ReportQueueError("REPORT_TEST_METHOD_INVALID",
                               "저장된 의뢰번호와 전송할 의뢰번호가 다릅니다. 보고서를 수정·저장하세요.", retryable=False)
    method = options.get("testMtdCode")
    if method is None:
        method = options.get("test_mtd_code")
    if method is None:
        method = transfer.get("limsExperimentCode", transfer.get("experimentCode", experiment_code))
    if (required_project is None and options.get("workbenchVersion") == 1
            and options.get("analysisType") == "XRD" and transfer.get("requestScope") != "all"):
        required_project = "XRD"
    options["testMtdCode"] = _registration_test_method(
        settings, request_number, method.strip(), required_project=required_project, equipment_code=equipment_code)
    # Preserve the authored transfer/display and analysis project. Only the
    # outbound document-registration key changes to the verified upstream value.
    _validate_lims_method(options, experiment_code)


def validate_mail_attachment_sizes(settings: Any, sizes: list[int]) -> None:
    """Validate raw attachment bytes; SMTP/MIME limits need LIMS confirmation."""
    single = int(getattr(settings, "report_mail_max_attachment_bytes", 0) or 0)
    total = int(getattr(settings, "report_mail_max_total_attachment_bytes", 0) or 0)
    if single > 0 and any(size > single for size in sizes):
        raise ReportQueueError(
            "REPORT_MAIL_ATTACHMENT_TOO_LARGE",
            f"첨부파일이 설정된 단일 파일 한도({single:,} bytes)를 초과했습니다.",
            retryable=False,
        )
    if total > 0 and sum(sizes) > total:
        raise ReportQueueError(
            "REPORT_MAIL_ATTACHMENTS_TOO_LARGE",
            f"첨부파일 합계가 설정된 한도({total:,} bytes)를 초과했습니다.",
            retryable=False,
        )


def enqueue_report_package(
    *,
    settings: Any,
    database: Database | None,
    report_id: str,
    package_path: Path,
    source_job_id: str | None,
    request_number: str,
    experiment_code: str,
    equipment_code: str,
    operator_id: str,
    report_options: Any = None,
    generated_at: str | None = None,
    register_report_run: bool = True,
    owner_user_id: str | None = None,
    required_project: str | None = None,
) -> dict[str, Any]:
    """Register a completed shared-storage ZIP for downstream LIMS delivery."""
    # Workspace ownership is recorded by server-side generation code only.
    # Never accept a cleanup context supplied by a browser's report options.
    options = json.loads(report_options) if isinstance(report_options, str) else dict(report_options or {})
    _validate_lims_method(options, experiment_code)
    options.pop("_sourceRetention", None)
    existing = getattr(database, "fetch_report_run", lambda _id: None)(report_id)
    if existing:
        saved = existing.get("report_options_json")
        saved = json.loads(saved) if isinstance(saved, str) else (saved or {})
        if isinstance(saved, dict) and isinstance(saved.get("_sourceRetention"), dict):
            options["_sourceRetention"] = saved["_sourceRetention"]
    from .report_mail import validate_envelope
    try:
        options['email'] = validate_envelope(options.get('email'))
    except ValueError as exc:
        raise ReportQueueError('REPORT_MAIL_INVALID', str(exc), retryable=False) from exc
    report_options = options
    if database is None:
        raise ReportQueueError(
            "REPORT_QUEUE_DATABASE_UNAVAILABLE",
            "보고서 전송 큐를 등록할 데이터베이스가 연결되어 있지 않습니다.",
            retryable=True,
        )

    storage_root = Path(settings.storage_root).expanduser().resolve()
    resolved_package = package_path.expanduser().resolve()
    try:
        relative_path = resolved_package.relative_to(storage_root)
    except ValueError as exc:
        raise ReportQueueError(
            "REPORT_PACKAGE_OUTSIDE_SHARED_STORAGE",
            "보고서 ZIP은 공유 저장소 내부에 있어야 합니다.",
            retryable=False,
        ) from exc

    if not resolved_package.is_file():
        raise ReportQueueError(
            "REPORT_PACKAGE_NOT_FOUND",
            "전송 큐에 등록할 보고서 ZIP을 찾을 수 없습니다.",
            retryable=False,
        )
    if not zipfile.is_zipfile(resolved_package):
        raise ReportQueueError(
            "REPORT_PACKAGE_INVALID_ZIP",
            "보고서 패키지가 올바른 ZIP 파일이 아닙니다.",
            retryable=False,
        )

    if isinstance(report_options, dict) and report_options.get("email"):
        validate_mail_attachment_sizes(settings, [resolved_package.stat().st_size])

    normalized_relative_path = relative_path.as_posix()
    if normalized_relative_path.startswith("/") or ".." in relative_path.parts:
        raise ReportQueueError(
            "REPORT_PACKAGE_PATH_INVALID",
            "공유 저장소 상대 경로가 올바르지 않습니다.",
            retryable=False,
        )

    _resolve_queue_test_method(settings, options, request_number, experiment_code,
                               required_project=required_project, equipment_code=equipment_code)

    resolved_source_job_id = _existing_source_job_id(database, source_job_id)
    if register_report_run:
        _register_shared_report(
            settings=settings,
            database=database,
            report_id=report_id,
            package_path=resolved_package,
            source_job_id=resolved_source_job_id,
            request_number=request_number,
            experiment_code=experiment_code,
            equipment_code=equipment_code,
            operator_id=operator_id,
            report_options=report_options,
            generated_at=generated_at,
            is_test=False,
            owner_user_id=owner_user_id,
        )

    _register_delivery_sources(settings=settings, database=database, report_id=report_id,
                               source_job_id=resolved_source_job_id, report_options=report_options)

    transfer_id = str(
        uuid5(NAMESPACE_URL, f"rist-report-transfer:{report_id}:LIMS")
    )
    try:
        transfer = database.enqueue_report_transfer(
            report_id=report_id,
            transfer_id=transfer_id,
            source_job_id=resolved_source_job_id,
            request_number=request_number,
            experiment_code=experiment_code,
            equipment_code=equipment_code,
            operator_id=operator_id,
            storage_key=str(settings.report_storage_key),
            package_relative_path=normalized_relative_path,
            package_file_name=resolved_package.name,
            package_size_bytes=resolved_package.stat().st_size,
            package_sha256=_sha256_file(resolved_package),
            report_options_json=_json_or_none(report_options),
            generated_at=generated_at or isoformat_kst(),
            max_attempts=max(1, int(settings.report_transfer_max_attempts)),
            register_report_run=register_report_run,
        )
    except ReportQueueError:
        raise
    except Exception as exc:
        raise ReportQueueError(
            "REPORT_QUEUE_REGISTRATION_FAILED",
            f"보고서 전송 큐 등록에 실패했습니다: {exc}",
            retryable=True,
        ) from exc

    return {
        "queued": True,
        "reportId": report_id,
        "transferId": str(transfer["transfer_id"]),
        "status": str(transfer["status"]),
        "storageKey": str(settings.report_storage_key),
        "packageRelativePath": normalized_relative_path,
        "packageSizeBytes": resolved_package.stat().st_size,
    }


def registered_test_method(report: dict[str, Any]) -> str:
    """Read the authored LIMS method separately from the local analysis project."""
    raw = report.get("report_options_json")
    try:
        options = json.loads(raw) if isinstance(raw, str) else (raw or {})
    except ValueError:
        return ""
    if not isinstance(options, dict):
        return ""
    transfer = options.get("transfer")
    if isinstance(transfer, dict) and ("limsExperimentCode" in transfer or "experimentCode" in transfer):
        if transfer.get("requestNumber") and transfer["requestNumber"] != report.get("request_number"):
            return ""
        method = transfer.get("limsExperimentCode", transfer.get("experimentCode"))
    elif "testMtdCode" in options or "test_mtd_code" in options:
        method = options.get("testMtdCode") or options.get("test_mtd_code")
    else:
        method = report.get("experiment_code")
        # Older web previews registered only the local renderer's name. Source
        # jobs, in contrast, already recorded the supplied LIMS experiment code.
        if not report.get("source_job_id") and method in {"FT-IR", "FTIR", "RAMAN", "TEM", "XRD", "UNKNOWN"}:
            return ""
    return method.strip() if isinstance(method, str) else ""


def enqueue_registered_report_package(
    *,
    settings: Any,
    database: Database | None,
    report: dict[str, Any],
    operator_id: str,
) -> dict[str, Any]:
    """Queue an already generated report after user/SSO authorization."""
    if database is None:
        raise ReportQueueError(
            "REPORT_QUEUE_DATABASE_UNAVAILABLE",
            "보고서 전송 큐를 등록할 데이터베이스가 연결되어 있지 않습니다.",
            retryable=True,
        )
    if report.get("deleted_at") is not None:
        raise ReportQueueError(
            "REPORT_PACKAGE_DELETED",
            "삭제되었거나 휴지통으로 이동한 보고서는 전송할 수 없습니다.",
            retryable=False,
        )
    if str(report.get("generation_status") or "") != "READY":
        raise ReportQueueError(
            "REPORT_PACKAGE_NOT_READY",
            "보고서 생성과 무결성 등록이 완료되지 않았습니다.",
            retryable=False,
        )
    expected_storage_key = str(settings.report_storage_key)
    if str(report.get("storage_key") or "") != expected_storage_key:
        raise ReportQueueError(
            "REPORT_STORAGE_KEY_MISMATCH",
            "보고서 저장소 키가 현재 Edge 설정과 일치하지 않습니다.",
            retryable=False,
        )
    relative = Path(str(report.get("package_relative_path") or ""))
    if not relative.parts or relative.is_absolute() or ".." in relative.parts:
        raise ReportQueueError(
            "REPORT_PACKAGE_PATH_INVALID",
            "공유 저장소 상대 경로가 올바르지 않습니다.",
            retryable=False,
        )
    storage_root = Path(settings.storage_root).expanduser().resolve()
    package_path = (storage_root / relative).resolve()
    if package_path != storage_root and storage_root not in package_path.parents:
        raise ReportQueueError(
            "REPORT_PACKAGE_PATH_INVALID",
            "공유 저장소 상대 경로가 저장소 루트를 벗어났습니다.",
            retryable=False,
        )
    if not package_path.is_file():
        raise ReportQueueError(
            "REPORT_PACKAGE_NOT_FOUND",
            "전송할 보고서 ZIP을 공유 저장소에서 찾을 수 없습니다.",
            retryable=True,
        )
    actual_size = package_path.stat().st_size
    actual_sha256 = _sha256_file(package_path)
    if (
        actual_size != int(report.get("package_size_bytes") or -1)
        or actual_sha256 != str(report.get("package_sha256") or "")
    ):
        raise ReportQueueError(
            "REPORT_PACKAGE_INTEGRITY_MISMATCH",
            "보고서 ZIP의 크기 또는 SHA-256이 생성 시점과 일치하지 않습니다.",
            retryable=False,
        )
    method = registered_test_method(report)
    if not method:
        raise ReportQueueError(
            "REPORT_TEST_METHOD_REQUIRED",
            "보고서 편집 화면에서 의뢰와 LIMS 시험방법코드를 확인하고 수정본을 저장하세요.",
            retryable=False,
        )
    raw = report.get("report_options_json")
    options = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    options["testMtdCode"] = method
    return enqueue_report_package(
        settings=settings,
        database=database,
        report_id=str(report["report_id"]),
        package_path=package_path,
        source_job_id=report.get("source_job_id"),
        request_number=str(report.get("request_number") or ""),
        experiment_code=method,
        equipment_code=str(report.get("equipment_code") or ""),
        operator_id=operator_id,
        report_options=options,
        generated_at=str(report.get("generated_at") or "") or None,
        register_report_run=False,
    )


def register_generated_report_package(
    *,
    settings: Any | None,
    database: Database | None,
    report_id: str,
    package_path: Path,
    experiment_code: str,
    request_number: str = "",
    equipment_code: str = "",
    operator_id: str = "",
    source_job_id: str | None = None,
    report_options: Any = None,
    is_test: bool | None = None,
    source_artifact_paths: tuple[Path, ...] | list[Path] = (),
    source_retention_context: dict[str, Any] | None = None,
    owner_user_id: str | None = None,
) -> Path:
    """Publish and register a generated report before a transfer is requested."""
    if settings is None or database is None:
        return package_path
    options = json.loads(report_options) if isinstance(report_options, str) else dict(report_options or {})
    options.pop("_sourceRetention", None)
    if source_retention_context is not None:
        from .report_source_retention import _safe
        root = Path(settings.storage_root).expanduser().resolve()
        sources = []
        for source in source_artifact_paths:
            relative = source.absolute().relative_to(root).as_posix()
            path = _safe(root, relative)
            if path.is_file():
                sources.append({"relative_path": relative, "size_bytes": path.stat().st_size, "sha256": _sha256_file(path)})
        options["_sourceRetention"] = {**source_retention_context, "artifacts": sources}
    published = persist_preview_report_package(
        settings=settings,
        report_id=report_id,
        experiment_code=experiment_code,
        source_path=package_path,
    )
    _extract_report_artifacts(published)
    # Author/review preview is retained privately, not an attachment/artifact.
    if str(experiment_code).upper().replace("-", "") in {"FTIR", "IR"}:
        preview = package_path.parent / "report.html"
        if preview.is_file():
            private_preview = published.parent / "preview/report.html"
            private_preview.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(preview, private_preview)
    _register_shared_report(
        settings=settings,
        database=database,
        report_id=report_id,
        package_path=published,
        source_job_id=source_job_id,
        request_number=request_number,
        experiment_code=experiment_code,
        equipment_code=equipment_code,
        operator_id=operator_id,
        report_options=options,
        generated_at=None,
        is_test=_looks_like_test_report(request_number) if is_test is None else is_test,
        owner_user_id=owner_user_id,
    )
    return published


def _register_delivery_sources(*, settings: Any, database: Database, report_id: str,
                               source_job_id: str | None, report_options: Any) -> None:
    """Link unchanged generation sources only when a report is actually queued.

    Unsended editable drafts must not create permanent references that prevent
    delivered report files from expiring. Modified files belong to newer work.
    """
    from .report_source_retention import _safe
    context = (report_options or {}).get("_sourceRetention")
    if not isinstance(context, dict):
        return
    root = Path(settings.storage_root).expanduser().resolve()
    for record in context.get("artifacts", []):
        path = _safe(root, record.get("relative_path"))
        if (path.is_file() and path.stat().st_size == record.get("size_bytes")
                and _sha256_file(path) == record.get("sha256")):
            _register_artifact_path(settings=settings, database=database, report_id=report_id,
                                    source_job_id=source_job_id, path=path)


def persist_preview_report_package(
    *,
    settings: Any,
    report_id: str,
    experiment_code: str,
    source_path: Path,
) -> Path:
    """Atomically publish a temporary preview ZIP into shared storage."""
    if not source_path.is_file():
        raise FileNotFoundError("보고서 파일이 만료되었습니다.")
    if not zipfile.is_zipfile(source_path):
        raise ReportQueueError(
            "REPORT_PACKAGE_INVALID_ZIP",
            "보고서 패키지가 올바른 ZIP 파일이 아닙니다.",
            retryable=False,
        )

    experiment_segment = _safe_segment(experiment_code)
    report_segment = _safe_segment(report_id)
    destination_dir = (
        Path(settings.storage_root)
        / "web-reports"
        / experiment_segment
        / report_segment
    )
    destination_dir.mkdir(parents=True, exist_ok=True)
    destination = destination_dir / "report-package.zip"
    temporary = destination_dir / f".{destination.name}.{uuid4().hex}.tmp"
    try:
        with source_path.open("rb") as source, temporary.open("xb") as target:
            shutil.copyfileobj(source, target, length=1024 * 1024)
            target.flush()
            os.fsync(target.fileno())
        if not zipfile.is_zipfile(temporary):
            raise ReportQueueError(
                "REPORT_PACKAGE_INVALID_ZIP",
                "공유 저장소에 기록된 보고서 패키지 검증에 실패했습니다.",
                retryable=True,
            )
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def _register_shared_report(
    *,
    settings: Any,
    database: Database,
    report_id: str,
    package_path: Path,
    source_job_id: str | None,
    request_number: str,
    experiment_code: str,
    equipment_code: str,
    operator_id: str,
    report_options: Any,
    generated_at: str | None,
    is_test: bool,
    owner_user_id: str | None = None,
) -> None:
    register_report_run = getattr(database, "register_report_run", None)
    if not callable(register_report_run):
        # Keep older database adapters usable while lifecycle tables are rolled out.
        return
    storage_root = Path(settings.storage_root).expanduser().resolve()
    package_path = package_path.expanduser().resolve()
    package_relative_path = package_path.relative_to(storage_root).as_posix()
    resolved_source_job_id = _existing_source_job_id(database, source_job_id)
    from .experiment_routing import analysis_type_for_report
    owner_args = ({"owner_user_id": owner_user_id, "owner_analysis_type": analysis_type_for_report(
        {"experiment_code": experiment_code, "equipment_code": equipment_code}, settings)} if owner_user_id else {})
    register_report_run(
        **owner_args,
        report_id=report_id,
        source_job_id=resolved_source_job_id,
        request_number=request_number.strip() or "(미지정)",
        experiment_code=experiment_code.strip() or "UNKNOWN",
        equipment_code=equipment_code.strip() or "(미지정)",
        operator_id=operator_id.strip() or "(미지정)",
        storage_key=str(settings.report_storage_key),
        package_relative_path=package_relative_path,
        package_file_name=package_path.name,
        package_size_bytes=package_path.stat().st_size,
        package_sha256=_sha256_file(package_path),
        report_options_json=_json_or_none(report_options),
        generated_at=generated_at or isoformat_kst(),
        is_test=bool(is_test),
    )
    candidates = [package_path]
    artifacts_dir = package_path.parent / "artifacts"
    if artifacts_dir.is_dir():
        candidates.extend(path for path in artifacts_dir.rglob("*") if path.is_file())
    else:
        candidates.extend(
            path
            for path in package_path.parent.iterdir()
            if path.is_file() and path != package_path
        )
    for path in candidates:
        _register_artifact_path(
            settings=settings,
            database=database,
            report_id=report_id,
            source_job_id=resolved_source_job_id,
            path=path,
        )
    if resolved_source_job_id:
        _register_source_job_files(
            settings=settings,
            database=database,
            report_id=report_id,
            source_job_id=resolved_source_job_id,
        )


def _existing_source_job_id(
    database: Database,
    source_job_id: str | None,
) -> str | None:
    """Only keep job foreign keys that exist in the common job API."""
    if not source_job_id:
        return None
    fetch_job = getattr(database, "fetch_job", None)
    if fetch_job is None:
        return source_job_id
    return source_job_id if fetch_job(source_job_id) else None


def _register_artifact_path(
    *,
    settings: Any,
    database: Database,
    report_id: str,
    source_job_id: str | None,
    path: Path,
    artifact_type: str | None = None,
) -> None:
    upsert_artifact = getattr(database, "upsert_report_artifact", None)
    if not callable(upsert_artifact):
        return
    storage_root = Path(settings.storage_root).expanduser().resolve()
    resolved = path.expanduser().resolve()
    relative = resolved.relative_to(storage_root).as_posix()
    resolved_artifact_type = artifact_type or _artifact_type(resolved)
    upsert_artifact(
        artifact_id=str(
            uuid5(NAMESPACE_URL, f"rist-report-artifact:{report_id}:{relative}")
        ),
        report_id=report_id,
        source_job_id=source_job_id,
        artifact_type=resolved_artifact_type,
        storage_key=str(settings.report_storage_key),
        relative_path=relative,
        file_name=resolved.name,
        size_bytes=resolved.stat().st_size,
        sha256=_sha256_file(resolved),
    )


def _register_source_job_files(
    *,
    settings: Any,
    database: Database,
    report_id: str,
    source_job_id: str,
) -> None:
    fetch_job = getattr(database, "fetch_job", None)
    fetch_files = getattr(database, "fetch_files", None)
    if not callable(fetch_job) or not callable(fetch_files):
        return
    job = fetch_job(source_job_id)
    if not job:
        return
    input_root = Path(settings.storage_root) / str(job["root_relative_path"]) / "input"
    for row in fetch_files(source_job_id):
        path = input_root / str(row["relative_path"])
        if path.is_file():
            _register_artifact_path(
                settings=settings,
                database=database,
                report_id=report_id,
                source_job_id=source_job_id,
                path=path,
                artifact_type="RAW",
            )


def _extract_report_artifacts(package_path: Path) -> None:
    destination = package_path.parent / "artifacts"
    destination.mkdir(parents=True, exist_ok=True)
    allowed = {".pptx", ".pdf", ".html", ".htm", ".xlsx", ".xls", ".csv", ".png", ".jpg", ".jpeg"}
    with zipfile.ZipFile(package_path) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            source_name = Path(info.filename)
            if source_name.suffix.lower() not in allowed or ".." in source_name.parts:
                continue
            safe_name = destination / source_name.name
            if safe_name.exists():
                safe_name.unlink()
            with archive.open(info) as source, safe_name.open("wb") as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)


def _artifact_type(path: Path) -> str:
    suffix = path.suffix.lower()
    return {
        ".zip": "ZIP",
        ".pptx": "PPTX",
        ".pdf": "PDF",
        ".html": "HTML",
        ".htm": "HTML",
        ".xlsx": "XLSX",
        ".xls": "XLSX",
        ".csv": "XLSX",
        ".png": "IMAGE",
        ".jpg": "IMAGE",
        ".jpeg": "IMAGE",
    }.get(suffix, "RAW")


def _looks_like_test_report(request_number: str) -> bool:
    normalized = request_number.strip().casefold()
    return not normalized or normalized in {"(미지정)", "web-preview", "preview"}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _json_or_none(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _safe_segment(value: str) -> str:
    segment = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip()).strip("._")
    return segment or "report"
