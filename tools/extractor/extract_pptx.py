"""
Extract slide titles, subtitles, and body text from a .pptx file.

Library:
    from extract_pptx import extract_pptx
    result = extract_pptx(open("deck.pptx", "rb").read())

CLI:
    python tools/extractor/extract_pptx.py deck.pptx
    (prints JSON to stdout)
"""

import io
import json
import re
import sys
import zipfile
import xml.etree.ElementTree as ET


NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
}


def _slide_number(path: str) -> int:
    match = re.search(r"slide(\d+)\.xml$", path)
    return int(match.group(1)) if match else 0


def _emu_to_in(value):
    try:
        return round(int(value) / 914400, 4)
    except Exception:
        return None


def _get_position(shape):
    xfrm = shape.find(".//a:xfrm", NS)
    if xfrm is None:
        return {"x_in": None, "y_in": None}

    off = xfrm.find("a:off", NS)
    if off is None:
        return {"x_in": None, "y_in": None}

    return {
        "x_in": _emu_to_in(off.get("x")),
        "y_in": _emu_to_in(off.get("y")),
    }


def _get_placeholder_type(shape):
    ph = shape.find(".//p:nvPr/p:ph", NS)
    if ph is None:
        return None
    return ph.get("type") or "body"


def _extract_paragraphs(shape):
    paragraphs = []

    for para in shape.findall(".//a:p", NS):
        parts = []

        for node in para:
            tag = node.tag.split("}")[-1]

            if tag == "r":
                text_node = node.find("a:t", NS)
                if text_node is not None and text_node.text:
                    parts.append(text_node.text)

            elif tag == "br":
                parts.append("\n")

        paragraph_text = "".join(parts).strip()

        if paragraph_text:
            paragraphs.append(paragraph_text)

    return paragraphs


def _extract_text_blocks(slide_root):
    text_blocks = []

    sp_tree = slide_root.find(".//p:spTree", NS)
    if sp_tree is None:
        return text_blocks

    for shape in sp_tree:
        tag = shape.tag.split("}")[-1]

        if tag != "sp":
            continue

        paragraphs = _extract_paragraphs(shape)

        if not paragraphs:
            continue

        c_nv_pr = shape.find(".//p:cNvPr", NS)
        shape_name = c_nv_pr.get("name") if c_nv_pr is not None else None

        text_blocks.append(
            {
                "shape_name": shape_name,
                "placeholder": _get_placeholder_type(shape),
                "position": _get_position(shape),
                "paragraphs": paragraphs,
                "text": "\n".join(paragraphs),
            }
        )

    text_blocks.sort(
        key=lambda block: (
            block["position"]["y_in"] if block["position"]["y_in"] is not None else 999,
            block["position"]["x_in"] if block["position"]["x_in"] is not None else 999,
        )
    )

    return text_blocks


def _guess_title(text_blocks):
    for block in text_blocks:
        if block.get("placeholder") in {"title", "ctrTitle"}:
            return block["paragraphs"][0]

    if text_blocks:
        return text_blocks[0]["paragraphs"][0]

    return ""


def _guess_subtitle(text_blocks):
    for block in text_blocks:
        if block.get("placeholder") == "subTitle":
            return block["text"]

    return ""


def _extract_body_lines(text_blocks, title, subtitle):
    lines = []

    for block in text_blocks:
        if block.get("placeholder") in {"title", "ctrTitle", "subTitle"}:
            continue

        for paragraph in block["paragraphs"]:
            if paragraph != title and paragraph != subtitle:
                lines.append(paragraph)

    return lines


def _parse_slide(slide_xml_bytes, slide_number):
    root = ET.fromstring(slide_xml_bytes)
    text_blocks = _extract_text_blocks(root)

    title = _guess_title(text_blocks)
    subtitle = _guess_subtitle(text_blocks)
    body_lines = _extract_body_lines(text_blocks, title, subtitle)

    return {
        "slide_number": slide_number,
        "title": title,
        "subtitle": subtitle,
        "body_lines": body_lines,
        "text_blocks": text_blocks,
    }


def extract_pptx(file_bytes: bytes) -> dict:
    """Extract slide content from raw .pptx bytes. Returns a dict."""
    result = {
        "source_type": "pptx",
        "slide_count": 0,
        "slides": [],
    }

    with zipfile.ZipFile(io.BytesIO(file_bytes)) as z:
        slide_files = sorted(
            [
                name
                for name in z.namelist()
                if name.startswith("ppt/slides/slide") and name.endswith(".xml")
            ],
            key=_slide_number,
        )

        for slide_file in slide_files:
            with z.open(slide_file) as f:
                slide_xml_bytes = f.read()

            result["slides"].append(
                _parse_slide(slide_xml_bytes, _slide_number(slide_file))
            )

    result["slide_count"] = len(result["slides"])
    return result


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage: python extract_pptx.py <input.pptx>", file=sys.stderr)
        sys.exit(1)

    with open(sys.argv[1], "rb") as f:
        print(json.dumps(extract_pptx(f.read()), ensure_ascii=False, indent=2))
