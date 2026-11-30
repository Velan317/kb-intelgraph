from kb.ocr import with_figure_text


def test_figure_text_is_inserted_under_its_image_and_missing_images_leave_the_page_alone():
    body = "Intro\n\n![Development architecture.](./media/arch.png)\n\n**Figure 2-2**. Development architecture."
    got = with_figure_text(body, {"./media/arch.png": b"png"}, lambda b: "Ordering.API\nOrdering.BackgroundTasks")
    assert got.index("Ordering.BackgroundTasks") < got.index("**Figure 2-2**")
    assert "[Figure text: Development architecture.]" in got
    assert with_figure_text(body, {}, lambda b: "unused") == body
    assert with_figure_text(body, {"./media/arch.png": b"png"}, lambda b: "  ") == body  # nothing read: unchanged


def test_real_engine_reads_a_scanned_pdf_page():
    import io

    import pytest
    from PIL import Image, ImageDraw, ImageFont

    from kb.file_intake import extract
    from kb.ocr import available, image_text
    if not available():
        pytest.skip("rapidocr_onnxruntime not installed")
    page = Image.new("RGB", (900, 200), "white")
    ImageDraw.Draw(page).text((30, 70), "Refund settlement within 72 hours", fill="black", font=ImageFont.load_default(size=44))
    pdf = io.BytesIO()
    page.save(pdf, "PDF")  # an image-only PDF: no text layer, as a scanner produces
    assert "72 hours" in extract("scan.pdf", pdf.getvalue(), ocr=image_text).text
