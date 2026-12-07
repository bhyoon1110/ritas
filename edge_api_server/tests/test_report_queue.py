from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest

from app.preview_report import PreviewReportSendRequest, send_preview_report_package
from app.report_queue import (
    ReportQueueError,
    enqueue_report_package,
    enqueue_registered_report_package,
    register_generated_report_package,
)


class CapturingDatabase:
    def __init__(self) -> None:
        self.values: dict[str, object] = {}
        self.report_runs: list[dict[str, object]] = []
        self.artifacts: list[dict[str, object]] = []

    def fetch_job(self, _job_id: str) -> None:
        return None

    def register_report_run(self, **values: object) -> dict[str, object]:
        self.report_runs.append(values)
        return values

    def upsert_report_artifact(self, **values: object) -> None:
        self.artifacts.append(values)

    def enqueue_report_transfer(self, **values: object) -> dict[str, object]:
        self.values = values
        return {
            "transfer_id": values["transfer_id"],
            "status": "PENDING",
        }


def settings(storage_root: Path) -> SimpleNamespace:
    return SimpleNamespace(
        storage_root=storage_root,
        report_storage_key="RIST_REPORTS",
        report_transfer_max_attempts=5,
    )


def write_zip(path: Path) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("report.pptx", b"pptx")
        archive.writestr("report.md", "report")
    return path.read_bytes()


def authored_mail_options(**options):
    return {**options, "email": {"subject": "분석 결과", "bodyHtml": "<p>검토한 분석 결과입니다.</p>"}}


@pytest.mark.parametrize("options,method", [
    ({}, "M" * 21),
    ({}, " "),
    ({}, "METHOD\t1"),
    ({}, "METHOD\x85"),
    ({}, "\U0001f9ea" * 11),  # Java's 20-character boundary uses UTF-16 units.
    ({}, "M" * 20 + "\u00a0"),  # Java keeps nonbreaking spaces when stripping.
    ({}, "\u202f" + "M" * 20),
    ({"transfer": {"limsExperimentCode": "M" * 21}}, "XRD"),
    ({"transfer": {"experimentCode": "M" * 21}}, "XRD"),
    ({"testMtdCode": "M" * 21}, "XRD"),
    ({"test_mtd_code": "M" * 21}, "XRD"),
    ({"transfer": {"limsExperimentCode": "M" * 21}, "testMtdCode": "VALID"}, "XRD"),
])
def test_invalid_lims_method_is_rejected_before_report_or_queue_write(tmp_path, options, method):
    package = tmp_path / "report.zip"
    write_zip(package)
    database = CapturingDatabase()
    with pytest.raises(ReportQueueError) as error:
        enqueue_report_package(
            settings=settings(tmp_path), database=database, report_id="method-check",
            package_path=package, source_job_id=None, request_number="2022T00793",
            experiment_code=method, equipment_code="100000128", operator_id="operator-1",
            report_options=options,
        )
    assert error.value.code == "REPORT_TEST_METHOD_INVALID"
    assert error.value.retryable is False
    assert not database.values and not database.report_runs and not database.artifacts


@pytest.mark.parametrize("method", ["2022A11112", "M" * 20, "\U0001f9ea" * 10, "\u3000" + "M" * 20 + " "])
def test_lims_method_boundary_can_be_queued(tmp_path, method):
    package = tmp_path / "report.zip"
    write_zip(package)
    database = CapturingDatabase()
    result = enqueue_report_package(
        settings=settings(tmp_path), database=database, report_id="method-check",
        package_path=package, source_job_id=None, request_number="2022T00793",
        experiment_code=method, equipment_code="100000128", operator_id="operator-1",
        report_options=authored_mail_options(),
    )
    assert result["queued"] is True
    assert database.values["experiment_code"] == method


def test_enqueue_report_package_registers_relative_shared_path_and_integrity(
    tmp_path: Path,
) -> None:
    storage_root = tmp_path / "shared"
    package = storage_root / "jobs" / "job-1" / "report" / "report-package.zip"
    package_bytes = write_zip(package)
    database = CapturingDatabase()

    result = enqueue_report_package(
        settings=settings(storage_root),
        database=database,
        report_id="job-1",
        package_path=package,
        source_job_id="job-1",
        request_number="REQ-001",
        experiment_code="FT-IR",
        equipment_code="FTIR-01",
        operator_id="operator-1",
        report_options=authored_mail_options(reportFormats=["PPTX"]),
    )

    assert result["queued"] is True
    assert result["status"] == "PENDING"
    assert result["storageKey"] == "RIST_REPORTS"
    assert result["packageRelativePath"] == (
        "jobs/job-1/report/report-package.zip"
    )
    assert database.values["package_relative_path"] == result["packageRelativePath"]
    assert database.values["package_size_bytes"] == len(package_bytes)
    assert database.values["package_sha256"] == hashlib.sha256(package_bytes).hexdigest()
    assert database.values["max_attempts"] == 5
    assert database.report_runs[0]["report_id"] == "job-1"
    assert {item["artifact_type"] for item in database.artifacts} == {"ZIP"}


def test_register_generated_report_extracts_individual_artifacts(tmp_path: Path) -> None:
    storage_root = tmp_path / "shared"
    source = tmp_path / "temporary" / "report-package.zip"
    write_zip(source)
    database = CapturingDatabase()

    published = register_generated_report_package(
        settings=settings(storage_root),
        database=database,
        report_id="preview-1",
        package_path=source,
        experiment_code="FT-IR",
    )

    assert published.is_file()
    assert database.report_runs[0]["is_test"] is True
    assert {item["artifact_type"] for item in database.artifacts} == {"ZIP", "PPTX"}


def test_enqueue_report_package_rejects_path_outside_shared_root(
    tmp_path: Path,
) -> None:
    package = tmp_path / "outside" / "report-package.zip"
    write_zip(package)

    with pytest.raises(ReportQueueError) as captured:
        enqueue_report_package(
            settings=settings(tmp_path / "shared"),
            database=CapturingDatabase(),
            report_id="job-1",
            package_path=package,
            source_job_id="job-1",
            request_number="REQ-001",
            experiment_code="XRD",
            equipment_code="XRD-01",
            operator_id="operator-1",
            report_options=authored_mail_options(),
        )

    assert captured.value.code == "REPORT_PACKAGE_OUTSIDE_SHARED_STORAGE"
    assert captured.value.retryable is False


def test_enqueue_report_package_rejects_invalid_zip(tmp_path: Path) -> None:
    storage_root = tmp_path / "shared"
    package = storage_root / "report-package.zip"
    package.parent.mkdir(parents=True)
    package.write_bytes(b"not-a-zip")

    with pytest.raises(ReportQueueError) as captured:
        enqueue_report_package(
            settings=settings(storage_root),
            database=CapturingDatabase(),
            report_id="job-1",
            package_path=package,
            source_job_id="job-1",
            request_number="REQ-001",
            experiment_code="TEM",
            equipment_code="TEM-01",
            operator_id="operator-1",
            report_options=authored_mail_options(),
        )

    assert captured.value.code == "REPORT_PACKAGE_INVALID_ZIP"
    assert captured.value.retryable is False


def test_enqueue_registered_report_rechecks_published_package_integrity(
    tmp_path: Path,
) -> None:
    storage_root = tmp_path / "shared"
    package = (
        storage_root
        / "web-reports"
        / "XRD"
        / "report-1"
        / "report-package.zip"
    )
    package_bytes = write_zip(package)
    report = {
        "report_id": "report-1",
        "source_job_id": None,
        "request_number": "REQ-001",
        "experiment_code": "XRD",
        "equipment_code": "XRD-01",
        "operator_id": "operator-1",
        "generation_status": "READY",
        "storage_key": "RIST_REPORTS",
        "package_relative_path": package.relative_to(storage_root).as_posix(),
        "package_size_bytes": len(package_bytes),
        "package_sha256": hashlib.sha256(package_bytes).hexdigest(),
        "report_options_json": None,
        "generated_at": "2026-08-26T10:00:00+09:00",
    }

    package.write_bytes(package_bytes + b"tampered")

    with pytest.raises(ReportQueueError) as captured:
        enqueue_registered_report_package(
            settings=settings(storage_root),
            database=CapturingDatabase(),
            report=report,
            operator_id="SSO-EMP-001",
        )

    assert captured.value.code == "REPORT_PACKAGE_INTEGRITY_MISMATCH"
    assert captured.value.retryable is False


@pytest.mark.parametrize(("experiment", "source_job", "options", "expected"), [
    ("A23141", None, None, "A23141"),  # Historical job with the actual LIMS code.
    ("XRD", "incoming-job", None, "XRD"),  # Explicit experimentCode from an API job.
    ("FT-IR", None, {"transfer": {"requestNumber": "REQ-001", "limsExperimentCode": "A-FT"}}, "A-FT"),
    ("RAMAN", None, {"transfer": {"limsExperimentCode": "A-RM"}, "testMtdCode": "stale"}, "A-RM"),
    ("TEM", None, {"transfer": {"limsExperimentCode": "A-TEM"}}, "A-TEM"),
    ("XRD", None, {"transfer": {"experimentCode": "A-XRD"}}, "A-XRD"),
    ("FTIR", None, {"transfer": {}, "test_mtd_code": "A-OLD"}, "A-OLD"),
    ("XRD", None, None, None),  # Renderer label without an authored method.
    ("TEM", None, {"transfer": {"limsExperimentCode": ""}}, None),
    ("FT-IR", None, {"transfer": {"requestNumber": "REQ-002", "limsExperimentCode": "OTHER"}}, None),
])
def test_enqueue_registered_report_preserves_existing_report_metadata(
    tmp_path: Path, experiment: str, source_job: str | None, options: dict | None, expected: str | None,
) -> None:
    storage_root = tmp_path / "shared"
    package = (
        storage_root
        / "web-reports"
        / "A23141"
        / "report-1"
        / "report-package.zip"
    )
    package_bytes = write_zip(package)
    database = CapturingDatabase()
    report = {
        "report_id": "report-1",
        "source_job_id": source_job,
        "request_number": "REQ-001",
        "experiment_code": experiment,
        "equipment_code": "AX-01",
        "operator_id": "csharp-operator",
        "generation_status": "READY",
        "storage_key": "RIST_REPORTS",
        "package_relative_path": package.relative_to(storage_root).as_posix(),
        "package_size_bytes": len(package_bytes),
        "package_sha256": hashlib.sha256(package_bytes).hexdigest(),
        "report_options_json": json.dumps(authored_mail_options(**(options or {}))),
        "generated_at": "2026-08-26T10:00:00+09:00",
        "is_test": True,
    }

    if expected is None:
        with pytest.raises(ReportQueueError) as error:
            enqueue_registered_report_package(settings=settings(storage_root), database=database,
                                              report=report, operator_id="SSO-EMP-001")
        assert error.value.code == "REPORT_TEST_METHOD_REQUIRED"
        assert not database.values
        return

    result = enqueue_registered_report_package(
        settings=settings(storage_root),
        database=database,
        report=report,
        operator_id="SSO-EMP-001",
    )

    assert result["status"] == "PENDING"
    assert database.report_runs == []
    assert database.values["operator_id"] == "SSO-EMP-001"
    assert database.values["experiment_code"] == expected
    assert json.loads(database.values["report_options_json"])["testMtdCode"] == expected
    assert database.values["register_report_run"] is False


def test_send_preview_report_package_publishes_and_queues(
    tmp_path: Path,
) -> None:
    storage_root = tmp_path / "shared"
    source = tmp_path / "temporary" / "report-package.zip"
    package_bytes = write_zip(source)
    database = CapturingDatabase()
    database.fetch_report_run = lambda report_id: {
        "report_options_json": json.dumps(authored_mail_options()),
    }
    job = SimpleNamespace(
        job_id="tem-job-1",
        status="completed",
        package_path=source,
    )
    payload = PreviewReportSendRequest(
        requestNumber="REQ-001",
        experimentCode="TEM",
        equipmentCode="TEM-EDGE-01",
        operatorId="operator-1",
    )

    result = send_preview_report_package(
        settings=settings(storage_root),
        database=database,
        job=job,
        payload=payload,
    )

    published = (
        storage_root
        / "web-reports"
        / "TEM"
        / "tem-job-1"
        / "report-package.zip"
    )
    assert published.read_bytes() == package_bytes
    assert result["queued"] is True
    assert result["sent"] is False
    assert result["packageRelativePath"] == (
        "web-reports/TEM/tem-job-1/report-package.zip"
    )
    assert database.values["request_number"] == "REQ-001"
    assert database.values["experiment_code"] == "TEM"
    assert database.values["equipment_code"] == "TEM-EDGE-01"
    assert database.values["operator_id"] == "operator-1"
    assert database.values["package_sha256"] == hashlib.sha256(package_bytes).hexdigest()
    assert database.report_runs[0]["is_test"] is False
    assert any(item["artifact_type"] == "ZIP" for item in database.artifacts)


def test_ftir_review_preview_is_retained_privately_without_becoming_attachment(tmp_path):
    from app.report.spectrum_viewer import spectrum_preview_response, VIEWER_MARKER
    root=tmp_path/'shared'
    source=tmp_path/'temp'/'report-package.zip'
    source.parent.mkdir()
    with zipfile.ZipFile(source,'w') as archive:
        for name in ('report.pptx','ftir-edited.html','raw_data.xlsx'):
            archive.writestr(name,b'test artifact')
    (source.parent/'report.html').write_text(VIEWER_MARKER+' private preview',encoding='utf-8')
    database=CapturingDatabase()
    published=register_generated_report_package(settings=settings(root),database=database,
        report_id='compact-report',package_path=source,experiment_code='FTIR')
    preview=published.parent/'preview/report.html'
    assert preview.read_text()==VIEWER_MARKER+' private preview'
    assert b'private preview' in spectrum_preview_response(published,preview).body
    assert not any('preview/report.html' in str(item) for item in database.artifacts)
    assert {item['artifact_type'] for item in database.artifacts}=={'ZIP','PPTX','HTML','XLSX'}
