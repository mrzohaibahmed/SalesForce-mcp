import pytest

from sales_usage_coach.practices import get_practices
from sales_usage_coach.settings import ConfigError


def make_pdf(lines_per_page: list[list[str]]) -> bytes:
    """Build a minimal text-based PDF (Helvetica) with the given lines on each page."""
    objs = []
    n_pages = len(lines_per_page)
    font_id = 3 + 2 * n_pages
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n_pages))
    objs.append("<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n_pages} >>")
    for i, lines in enumerate(lines_per_page):
        content = "BT /F1 12 Tf 72 720 Td 14 TL " + " ".join(f"({ln}) Tj T*" for ln in lines) + " ET"
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {4 + 2 * i} 0 R >>"
        )
        objs.append(f"<< /Length {len(content)} >>\nstream\n{content}\nendstream")
    objs.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out, offsets = b"%PDF-1.4\n", []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.delenv("SALES_COACH_PRACTICES_FILE", raising=False)
    return {"_dir": str(tmp_path), "practices_file": ""}


def test_not_configured_is_not_an_error(cfg):
    out = get_practices(cfg)
    assert out["configured"] is False and "playbook" in out["message"]


def test_blank_form_field_counts_as_not_configured(cfg, monkeypatch):
    monkeypatch.setenv("SALES_COACH_PRACTICES_FILE", "${user_config.practices_file}")
    assert get_practices(cfg)["configured"] is False


def test_pdf_text_extracted_with_pages(cfg, tmp_path, monkeypatch):
    pdf = tmp_path / "Sales Practices.pdf"
    pdf.write_bytes(make_pdf([["Log every call on the Lead record."], ["Update Next Step weekly."]]))
    monkeypatch.setenv("SALES_COACH_PRACTICES_FILE", str(pdf))
    out = get_practices(cfg)
    assert out["configured"] and out["document"] == "Sales Practices.pdf" and out["pages"] == 2
    assert "[Page 1]" in out["text"] and "Log every call" in out["text"]
    assert "[Page 2]" in out["text"] and "Next Step weekly" in out["text"]
    assert out["next_offset"] is None


def test_paging_through_long_text(cfg, tmp_path):
    doc = tmp_path / "practices.md"
    doc.write_text("x" * 2500, encoding="utf-8")
    cfg["practices_file"] = "practices.md"          # relative to the config folder
    first = get_practices(cfg, max_chars=1000)
    assert len(first["text"]) == 1000 and first["next_offset"] == 1000
    last = get_practices(cfg, offset=2000, max_chars=1000)
    assert len(last["text"]) == 500 and last["next_offset"] is None


@pytest.mark.parametrize(
    "name,content,match",
    [
        ("missing.pdf", None, "not found"),
        ("practices.docx", b"PK", "must be a .pdf"),
        ("scanned.pdf", make_pdf([[]]), "No text could be extracted"),
        ("broken.pdf", b"%PDF-1.4 garbage", "Could not read"),
    ],
)
def test_clear_errors(cfg, tmp_path, monkeypatch, name, content, match):
    path = tmp_path / name
    if content is not None:
        path.write_bytes(content)
    monkeypatch.setenv("SALES_COACH_PRACTICES_FILE", str(path))
    with pytest.raises(ConfigError, match=match):
        get_practices(cfg)
