"""Parsers for everything that is not a PDF or Word file.

Interface definition files (ASN.1, WSDL, XSD, OpenAPI) are split along their
own structure: one block per type, message, operation or endpoint, with the
identifier as the section title. Each definition stays whole, so a question
like "what fields does CreateOrderRequest carry" lands on the definition.
"""
from __future__ import annotations

import csv
import html.parser
import io
import re
import xml.etree.ElementTree as ET

from .parse import Block

API_EXT = (".asn", ".asn1", ".wsdl", ".xsd", ".yaml", ".yml", ".json")
TABLE_EXT = (".xlsx", ".csv")
TEXT_EXT = (".txt", ".md", ".rst")
MAX_ROWS = 20000


def decode(data: bytes) -> str:
    # UTF-16 only when the file says so (a byte-order mark) or plainly is (every
    # other byte is zero). Almost any even number of bytes decodes as UTF-16
    # without an error, so trying it blind turns Windows-1252 text into nonsense.
    encodings = ["utf-8-sig", "cp1252", "latin-1"]
    sample = data[:4000]
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        encodings.insert(0, "utf-16")
    elif len(sample) >= 8 and sample[1::2].count(0) > len(sample) * 0.3:
        encodings.insert(0, "utf-16-le")
    elif len(sample) >= 8 and sample[0::2].count(0) > len(sample) * 0.3:
        encodings.insert(0, "utf-16-be")
    for enc in encodings:
        try:
            return data.decode(enc)
        except UnicodeError:
            continue
    return data.decode("utf-8", "replace")


# ---------------------------------------------------------------- ASN.1

ASN_DEF_RE = re.compile(r"^([A-Za-z][\w-]*)\s*(?:\{[^}\n]*\}\s*)?::=", re.M)
ASN_MODULE_RE = re.compile(r"^([A-Za-z][\w-]*)\s*(?:\{[^}]*\})?\s*DEFINITIONS\b", re.M)


def parse_asn1(data: bytes) -> list[Block]:
    text = decode(data)
    module = ASN_MODULE_RE.search(text)
    module_name = module.group(1) if module else ""
    lines = text.replace("\r\n", "\n").split("\n")
    starts: list[tuple[int, str]] = []          # (first line of the block, name)
    for i, line in enumerate(lines):
        m = ASN_DEF_RE.match(line)
        if not m:
            continue
        # comment lines directly above a definition describe it; keep them attached
        first = i
        while first > 0 and lines[first - 1].strip().startswith("--"):
            first -= 1
        if starts and first <= starts[-1][0]:
            first = i
        starts.append((first, m.group(1)))
    if not starts:
        return [Block(text.strip(), "ASN.1")] if text.strip() else []
    blocks = []
    head = "\n".join(lines[:starts[0][0]]).strip()
    if head:
        blocks.append(Block(head, f"ASN.1 module {module_name}".strip()))
    for n, (first, name) in enumerate(starts):
        last = starts[n + 1][0] if n + 1 < len(starts) else len(lines)
        body = "\n".join(lines[first:last]).strip()
        body = re.sub(r"\n\s*END\s*$", "", body)
        if body:
            title = f"ASN.1 {name}" + (f" ({module_name})" if module_name else "")
            blocks.append(Block(body, title))
    return blocks


# ---------------------------------------------------------------- WSDL / XSD

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _xml_text(el: ET.Element) -> str:
    """Serialise an element compactly, without namespace noise."""
    for node in el.iter():
        if isinstance(node.tag, str):
            node.tag = _local(node.tag)
    ET.indent(el, space=" ")
    return ET.tostring(el, encoding="unicode").strip()


def parse_xml_api(data: bytes) -> list[Block]:
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        text = decode(data).strip()
        return [Block(text, "XML")] if text else []
    blocks: list[Block] = []
    kind = _local(root.tag)

    def schema(el: ET.Element):
        ns = el.get("targetNamespace", "")
        for child in list(el):
            tag, name = _local(child.tag), child.get("name")
            if name and tag in ("element", "complexType", "simpleType", "group", "attributeGroup"):
                title = f"XSD {tag} {name}"
                blocks.append(Block((f"Namespace: {ns}\n" if ns else "") + _xml_text(child), title))

    if kind == "schema":
        schema(root)
    elif kind == "definitions":                       # WSDL 1.1
        service = root.get("name", "")
        for el in list(root):
            tag, name = _local(el.tag), el.get("name", "")
            if tag == "types":
                for sch in el:
                    if _local(sch.tag) == "schema":
                        schema(sch)
            elif tag == "message":
                blocks.append(Block(_xml_text(el), f"WSDL message {name}"))
            elif tag in ("portType", "binding"):
                for op in list(el):
                    if _local(op.tag) == "operation":
                        title = f"WSDL {tag} {name} operation {op.get('name', '')}"
                        blocks.append(Block(_xml_text(op), title))
            elif tag == "service":
                blocks.append(Block(_xml_text(el), f"WSDL service {name or service}"))
    else:
        blocks.append(Block(_xml_text(root), f"XML {kind}"))
    return blocks


# ---------------------------------------------------------------- OpenAPI

HTTP_METHODS = ("get", "put", "post", "delete", "patch", "options", "head")


def parse_openapi(data: bytes) -> list[Block]:
    import yaml
    try:
        doc = yaml.safe_load(decode(data))
    except Exception:
        doc = None
    if not isinstance(doc, dict) or not ("paths" in doc or "components" in doc or "definitions" in doc):
        text = decode(data).strip()
        return [Block(text, "")] if text and not isinstance(doc, (dict, list)) else _generic_yaml(text)

    def dump(obj) -> str:
        return yaml.safe_dump(obj, sort_keys=False, width=100, allow_unicode=True).strip()

    blocks: list[Block] = []
    info = doc.get("info") or {}
    api = str(info.get("title") or "API")
    if info:
        blocks.append(Block(dump({"info": info, "servers": doc.get("servers")}), f"{api}: overview"))
    for path, item in (doc.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        for method, op in item.items():
            if method.lower() not in HTTP_METHODS or not isinstance(op, dict):
                continue
            title = f"{api}: {method.upper()} {path}"
            if op.get("operationId"):
                title += f" ({op['operationId']})"
            blocks.append(Block(f"{method.upper()} {path}\n{dump(op)}", title))
    schemas = (doc.get("components") or {}).get("schemas") or doc.get("definitions") or {}
    for name, body in schemas.items():
        blocks.append(Block(f"{name}:\n{dump(body)}", f"{api}: schema {name}"))
    for group in ("parameters", "responses", "securitySchemes"):
        for name, body in ((doc.get("components") or {}).get(group) or {}).items():
            blocks.append(Block(f"{name}:\n{dump(body)}", f"{api}: {group} {name}"))
    return blocks


def _generic_yaml(text: str) -> list[Block]:
    return [Block(text, "")] if text else []


# ---------------------------------------------------------------- tables / slides / text

def _rows_to_blocks(title: str, rows) -> tuple[list[Block], bool]:
    """Return (blocks, cut short?): only the first MAX_ROWS rows are read."""
    blocks: list[Block] = []
    header: list[str] = []
    cut = False
    for n, row in enumerate(rows):
        if n >= MAX_ROWS:
            cut = True
            break
        cells = ["" if c is None else " ".join(str(c).split()) for c in row]
        if not any(cells):
            continue
        if not header:
            header = cells
            continue
        pairs = [f"{h}: {c}" if h else c for h, c in zip(header, cells) if c]
        pairs += [c for c in cells[len(header):] if c]
        if pairs:
            blocks.append(Block(" | ".join(pairs), title))
    return blocks, cut


def parse_xlsx(data: bytes) -> tuple[list[Block], str]:
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    blocks: list[Block] = []
    long_sheets = []
    for ws in wb.worksheets:
        found, cut = _rows_to_blocks(f"Sheet: {ws.title}", ws.iter_rows(values_only=True))
        blocks += found
        if cut:
            long_sheets.append(ws.title)
    wb.close()
    problem = (f"Only the first {MAX_ROWS:,} rows were read from: {', '.join(long_sheets)}."
               if long_sheets else "")
    return blocks, problem


def _csv_delimiter(text: str) -> str:
    """Comma, semicolon, tab or bar: whichever the first line uses most."""
    first = next((line for line in text.splitlines() if line.strip()), "")
    counts = {d: first.count(d) for d in ",;\t|"}
    best = max(counts, key=counts.get)
    return best if counts[best] else ","


def parse_csv(data: bytes) -> tuple[list[Block], str]:
    text = decode(data)
    blocks, cut = _rows_to_blocks("", csv.reader(io.StringIO(text), delimiter=_csv_delimiter(text)))
    return blocks, f"Only the first {MAX_ROWS:,} rows were read." if cut else ""


def parse_pptx(data: bytes) -> list[Block]:
    from pptx import Presentation
    blocks: list[Block] = []
    for n, slide in enumerate(Presentation(io.BytesIO(data)).slides, 1):
        title = ""
        if slide.shapes.title is not None and slide.shapes.title.has_text_frame:
            title = " ".join(slide.shapes.title.text_frame.text.split())
        section = f"Slide {n}" + (f": {title}" if title else "")

        def read(shapes):
            for shape in shapes:
                if hasattr(shape, "shapes"):          # a group: its text is in the shapes inside it
                    read(shape.shapes)
                    continue
                if shape.has_text_frame:
                    text = "\n".join(p.text for p in shape.text_frame.paragraphs if p.text.strip())
                    if text.strip() and text.strip() != title:
                        blocks.append(Block(text.strip(), section))
                if getattr(shape, "has_table", False) and shape.has_table:
                    for row in shape.table.rows:
                        cells = [" ".join(c.text.split()) for c in row.cells]
                        if any(cells):
                            blocks.append(Block(" | ".join(cells), section))
        read(slide.shapes)
    return blocks


class _HtmlText(html.parser.HTMLParser):
    """Collects visible text, using h1-h4 as section headings."""
    SKIP = {"script", "style", "noscript", "template", "svg", "head", "nav", "footer"}
    BREAK = {"p", "div", "br", "li", "tr", "section", "article", "table", "ul", "ol", "pre",
             "blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "dt", "dd"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks: list[Block] = []
        self.section, self.buf, self.skip, self.heading = "", [], 0, None

    def flush(self):
        text = " ".join("".join(self.buf).split())
        self.buf = []
        if not text:
            return
        if self.heading:
            self.section = text[:120]
        else:
            self.blocks.append(Block(text, self.section))

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BREAK:
            self.flush()
            self.heading = tag if tag in ("h1", "h2", "h3", "h4") else None
        elif tag in ("td", "th"):
            self.buf.append(" | ")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in self.BREAK:
            self.flush()
            self.heading = None

    def handle_data(self, data):
        if not self.skip:
            self.buf.append(data)


def parse_html(data: bytes) -> list[Block]:
    parser = _HtmlText()
    parser.feed(decode(data))
    parser.flush()
    return parser.blocks


def parse_text(data: bytes) -> list[Block]:
    return [Block(p.strip(), "") for p in re.split(r"\n\s*\n", decode(data)) if p.strip()]


MD_HEADING_RE = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$")
MD_FENCE_RE = re.compile(r"^ {0,3}(```|~~~)")
MD_RULE_RE = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
RST_LINE_RE = re.compile(r"^([=\-~^\"'`#*+.:_])\1{2,}[ \t]*$")


def _heading_text(text: str) -> str:
    """A heading as plain words: no emphasis marks, links reduced to their text."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    return " ".join(re.sub(r"[*`]+|(?<!\w)_+|_+(?!\w)", "", text).split())[:120]


def parse_markdown(data: bytes) -> list[Block]:
    """One block per paragraph, under the heading it sits below.

    Both heading styles are read: "## Title", and a title underlined with ===
    or ---. A "#" inside a fenced code block is a comment, not a heading.
    """
    lines = decode(data).replace("\r\n", "\n").split("\n")
    if lines and lines[0].strip() == "---":                 # front matter: settings, not content
        for i in range(1, min(len(lines), 200)):
            if lines[i].strip() in ("---", "..."):
                lines = lines[i + 1:]
                break
    blocks: list[Block] = []
    section, para, fence = "", [], None

    def flush():
        text = "\n".join(para).strip()
        para.clear()
        if text:
            blocks.append(Block(text, section))

    for line in lines:
        mark = MD_FENCE_RE.match(line)
        if mark and fence in (None, mark.group(1)):
            fence = mark.group(1) if fence is None else None
            para.append(line)
            continue
        if fence is not None:
            para.append(line)
            continue
        heading = MD_HEADING_RE.match(line)
        if heading:
            flush()
            section = _heading_text(heading.group(1))
            continue
        rule = MD_RULE_RE.match(line)
        if rule and len(para) == 1 and (rule.group(1)[0] == "=" or len(rule.group(1)) >= 2):
            section = _heading_text(para[0])                # the line above was a title
            para.clear()
            continue
        if rule and rule.group(1)[0] == "-" and len(rule.group(1)) >= 3:
            flush()                                         # a horizontal rule
            continue
        if not line.strip():
            flush()
            continue
        para.append(line)
    flush()
    return blocks


def parse_rst(data: bytes) -> list[Block]:
    """One block per paragraph, under its heading: a title line with a row of
    punctuation beneath it at least as long as the title."""
    lines = decode(data).replace("\r\n", "\n").split("\n")
    blocks: list[Block] = []
    section, para = "", []

    def flush():
        text = "\n".join(para).strip()
        para.clear()
        if text:
            blocks.append(Block(text, section))

    i = 0
    while i < len(lines):
        line = lines[i]
        below = lines[i + 1] if i + 1 < len(lines) else ""
        if (line.strip() and not RST_LINE_RE.match(line) and RST_LINE_RE.match(below)
                and len(below.rstrip()) >= len(line.rstrip()) and not para):
            section = _heading_text(line)
            i += 2
            continue
        if RST_LINE_RE.match(line) and not para:
            i += 1                                          # the row above a title, or a divider
            continue
        if not line.strip():
            flush()
        else:
            para.append(line)
        i += 1
    flush()
    return blocks


def parse(ext: str, data: bytes) -> tuple[str, list[Block], str]:
    """Return (kind, blocks, problem).

    kind is 'api', 'table' or 'text'. problem is empty, or says what part of
    the file was left out.
    """
    if ext in (".asn", ".asn1"):
        return "api", parse_asn1(data), ""
    if ext in (".wsdl", ".xsd"):
        return "api", parse_xml_api(data), ""
    if ext in (".yaml", ".yml", ".json"):
        return "api", parse_openapi(data), ""
    if ext == ".xlsx":
        return ("table", *parse_xlsx(data))
    if ext == ".csv":
        return ("table", *parse_csv(data))
    if ext == ".pptx":
        return "text", parse_pptx(data), ""
    if ext in (".html", ".htm"):
        return "text", parse_html(data), ""
    if ext == ".md":
        return "text", parse_markdown(data), ""
    if ext == ".rst":
        return "text", parse_rst(data), ""
    if ext in TEXT_EXT:
        return "text", parse_text(data), ""
    return "text", [], ""
