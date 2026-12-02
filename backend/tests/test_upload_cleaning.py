"""Real policy PDFs repeat headers/footers on every page and open with a dotted table of contents."""
from app.upload import clauses_from_chunks, clean_text, to_chunks

HEADER = "Acme General Insurance Ltd. Acme Health Policy – Policy Wordings (UIN123) Page {} of 40"
TOC = "SECTION 1. HOSPITALIZATION COVER .................................... 12"


def doc():
    pages = [TOC, "SECTION 2. ROOM RENT .................................... 14"]
    for n in range(1, 9):
        pages.append(HEADER.format(n))
        pages.append(f"SECTION {n}. COVER NUMBER {n}")
        pages.append(f"If You have opted for cover {n}, We will pay the reasonable and customary expenses incurred towards it, "
                     f"up to the limit mentioned in Your Policy Schedule against this Section, for each Insured Person. " * 4)
    return "\n".join(pages)


def test_long_repeated_sentences_kept():
    assert "If You have opted for cover 5" in clean_text(doc())


def test_headers_and_toc_removed():
    t = clean_text(doc())
    assert "Page 3 of 40" not in t and "....." not in t
    assert "SECTION 4. COVER NUMBER 4" in t  # real headings kept even though they look alike


def test_chunks_start_at_sections_and_carry_titles():
    cl = clauses_from_chunks(to_chunks(clean_text(doc())), "upload-x")
    titles = [c.title for c in cl.values()]
    assert any("SECTION 3." in t for t in titles)
    assert all(len(c.text) <= 2000 for c in cl.values())
