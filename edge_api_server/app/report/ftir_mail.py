"""Server-generated mail illustration from the final, page/canvas-edited PPT."""
import base64
from html import escape
from io import BytesIO
from pathlib import Path

from PIL import Image

from .ftir_compact import VERSION, enabled, capture_page

CAPTURE = "ftir-mail-result.jpg"


def validate_capture_budget(document):
    if not enabled(document) or capture_page(document) is None:
        return
    from ..report_mail import clean_html
    from ..report_mail_media import MailImages, MAX_IMAGE_COUNT
    images = MailImages()
    clean_html(document.delivery_email.get("bodyHtml", ""), images=images)
    if document.delivery_email.get("signatureImage"):
        images.source(document.delivery_email["signatureImage"])
    if images.count >= MAX_IMAGE_COUNT:
        raise ValueError("FTIR 결과 장표 1장을 자동 포함하므로 본문·서명 이미지는 합계 3장까지 사용할 수 있습니다.")


def prepare_capture(document, directory):
    target = Path(directory) / CAPTURE
    target.unlink(missing_ok=True)
    if not enabled(document):
        return
    page = capture_page(document)
    if page is None:
        return  # Analyst deliberately removed all result pages.
    from .direct_edit import slide_image
    from ..report_mail_media import MAX_IMAGE_BYTES, MAX_IMAGE_EDGE
    pdf = Path(directory) / "report-from-pptx.pdf"
    source = slide_image(str(pdf), pdf.stat().st_mtime_ns, page)
    with Image.open(BytesIO(source)) as im:
        im = im.convert("RGB")
        im.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE))
        for quality in (85, 75, 65, 55):
            output = BytesIO()
            im.save(output, format="JPEG", quality=quality, optimize=True)
            if output.tell() <= MAX_IMAGE_BYTES:
                target.write_bytes(output.getvalue())
                return
    raise ValueError("FTIR 메일용 결과 이미지 용량을 줄이지 못했습니다.")


def delivery_payload(value, directory):
    from ..report_mail import mail_payload, clean_html, validate_envelope
    from ..report_mail_media import MailImages
    auxiliary = value.get("auxiliary", {})
    mail = mail_payload(auxiliary.get("email_subject", ""), auxiliary.get("email_body", ""), value.get("deliveryEmail"))
    if value.get("traceability", {}).get("reportLayout") != VERSION:
        return mail
    capture = Path(directory) / CAPTURE
    if not capture.is_file():
        return mail
    html = clean_html(mail["bodyHtml"], images=MailImages(mail.get("inlineImages")))[0]
    html += '<br><br><img src="data:image/jpeg;base64,' + base64.b64encode(capture.read_bytes()).decode("ascii") + '" width="1000" alt="FT-IR 분석 결과 장표" style="max-width:100%;height:auto">'
    mail.update(bodyHtml=html, inlineImages=[], bodyText=mail["bodyText"] + "\n\n[FT-IR 분석 결과 장표]")
    # Same image/size/recipient limits as authored mail. Never silently drop a capture.
    return validate_envelope(mail)


def write_mail(document, directory):
    if not enabled(document):
        return
    from ..report_mail import clean_html
    from ..report_mail_media import MailImages
    mail = delivery_payload(document.to_dict(), directory)
    html = clean_html(mail["bodyHtml"], images=MailImages(mail.get("inlineImages")))[0]
    Path(directory, "email_body.html").write_text(
        '<!doctype html><html lang="ko"><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src data:; style-src \'unsafe-inline\'"><title>'
        + escape(mail["subject"]) + "</title><body>" + html + "</body></html>", encoding="utf-8")
    Path(directory, "email_body.md").write_text("# " + mail["subject"] + "\n\n" + mail["bodyText"], encoding="utf-8")
