from __future__ import annotations

import json
import sys
from pathlib import Path

from packages.knowledge.parser_limits import limit_child


def main() -> None:
    limit_child(float(sys.argv[9]))
    from packages.knowledge.parser import DocumentParseError, _parse_content

    input_path = Path(sys.argv[1])
    result_path = Path(sys.argv[2])
    media_type = sys.argv[3]
    max_pdf_pages = int(sys.argv[4])
    max_parsed_chars = int(sys.argv[5])
    try:
        expected = int(sys.argv[10])
        with sys.stdin.buffer if sys.argv[1] == "-" else input_path.open("rb") as source:
            content = source.read(expected + 1)
        if len(content) != expected:
            raise DocumentParseError("PARSE_FAILED", "The source size changed during parsing.")
        parsed = _parse_content(
            content,
            media_type,
            max_pdf_pages=max_pdf_pages,
            max_parsed_chars=max_parsed_chars,
            office_enabled=sys.argv[6] == "1",
            pdf_mode=sys.argv[7],
            ocr_language=sys.argv[8],
        )
        result = {
            "ok": True,
            "blocks": [{"text": block.text, "locator": block.locator} for block in parsed.blocks],
        }
    except DocumentParseError as exc:
        result = {"ok": False, "code": exc.code, "message": exc.message}
    except MemoryError:
        result = {
            "ok": False,
            "code": "RESOURCE_LIMIT_EXCEEDED",
            "message": "Parser memory limit exceeded.",
        }
    except Exception:
        result = {
            "ok": False,
            "code": "PARSE_FAILED",
            "message": "The document could not be parsed.",
        }
    result_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
