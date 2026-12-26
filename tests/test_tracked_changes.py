"""A Word file is read as it says, with its tracked changes accepted (Dec 25: text python-docx passes over)."""
import docx
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls

from archive_indexer.extract import extract_text

MC = 'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"'


def written(tmp_path, *paragraphs):
    d = docx.Document()
    for xml in paragraphs:
        d.element.body.insert(len(d.element.body) - 1, parse_xml(f'<w:p {nsdecls("w")} {MC}>{xml}</w:p>'))
    path = tmp_path / "Chapter.docx"
    d.save(str(path))
    return path


def run(text):
    return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'


def test_inserted_and_removed_words(tmp_path):
    path = written(tmp_path, run("The harbor was ") + f'<w:ins w:id="1" w:author="A">{run("not ")}</w:ins>'
                   + '<w:del w:id="2" w:author="A"><w:r><w:delText>very </w:delText></w:r></w:del>' + run("safe."),
                   f'<w:moveFrom w:id="3" w:author="A">{run("Moved words.")}</w:moveFrom>' + run("Second."),
                   f'<w:moveTo w:id="4" w:author="A">{run("Moved words.")}</w:moveTo>')
    before = path.read_bytes()
    text = extract_text(path)
    assert "The harbor was not safe." in text
    assert "very" not in text and text.count("Moved words.") == 1
    assert path.read_bytes() == before          # the file itself is only read


def test_content_controls_fields_and_hyphens(tmp_path):
    text = extract_text(written(
        tmp_path, run("Dated ") + f'<w:sdt><w:sdtPr/><w:sdtContent><w:ins w:id="5" w:author="A">{run("in May")}</w:ins>'
        '</w:sdtContent></w:sdt>' + f'<w:fldSimple w:instr="REF x">{run(", see page 7")}</w:fldSimple>',
        '<w:r><w:t>twenty</w:t><w:noBreakHyphen/><w:t>one</w:t></w:r>'))
    assert "Dated in May, see page 7" in text and "twenty-one" in text


def test_a_text_box_is_read_once_after_its_paragraph(tmp_path):
    box = f'<w:txbxContent><w:p>{run("Boxed one.")}</w:p><w:p>{run("Boxed two.")}</w:p></w:txbxContent>'
    text = extract_text(written(
        tmp_path, run("Before the box.") + f'<w:r><mc:AlternateContent><mc:Choice Requires="wps">{box}</mc:Choice>'
        f'<mc:Fallback>{box}</mc:Fallback></mc:AlternateContent></w:r>', run("After the box.")))
    found = [line for line in text.splitlines() if line.strip()]
    assert found[-4:] == ["Before the box.", "Boxed one.", "Boxed two.", "After the box."]


def test_text_boxes_in_one_paragraph_are_read_in_order(tmp_path):
    import docx
    from docx.oxml import parse_xml
    ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:v="urn:schemas-microsoft-com:vml"'
    d = docx.Document()
    p = d.add_paragraph("Title")._p
    for words in "Verse one", "Verse two":
        p.append(parse_xml(f"<w:r {ns}><w:pict><v:shape><v:textbox><w:txbxContent><w:p><w:r><w:t>{words}</w:t></w:r></w:p>"
                           "</w:txbxContent></v:textbox></v:shape></w:pict></w:r>"))
    d.save(tmp_path / "s.docx")
    text = extract_text(tmp_path / "s.docx")
    assert text.index("Title") < text.index("Verse one") < text.index("Verse two")
