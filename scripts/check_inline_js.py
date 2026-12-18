#!/usr/bin/env python3
"""Extract inline JavaScript from an HTML file and validate it with Node.js."""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from html.parser import HTMLParser
from pathlib import Path


class InlineScriptExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.scripts: list[str] = []
        self._current: list[str] | None = None
        self._external = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "script":
            return
        self._external = any(name.lower() == "src" for name, _ in attrs)
        self._current = [] if not self._external else None

    def handle_data(self, data: str) -> None:
        if self._current is not None:
            self._current.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "script":
            return
        if self._current is not None:
            self.scripts.append("".join(self._current))
        self._current = None
        self._external = False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("html_file", type=Path)
    args = parser.parse_args()

    try:
        html = args.html_file.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"Could not read {args.html_file}: {exc}", file=sys.stderr)
        return 2

    extractor = InlineScriptExtractor()
    extractor.feed(html)
    extractor.close()

    if not extractor.scripts:
        print(f"No inline JavaScript found in {args.html_file}", file=sys.stderr)
        return 1

    for index, script in enumerate(extractor.scripts, start=1):
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".js"
        ) as temporary:
            temporary.write(script)
            temporary.flush()
            result = subprocess.run(
                ["node", "--check", temporary.name],
                text=True,
                capture_output=True,
                check=False,
            )
        if result.returncode:
            print(
                f"JavaScript syntax check failed in {args.html_file} "
                f"(inline script {index}):",
                file=sys.stderr,
            )
            print(result.stderr, file=sys.stderr)
            return result.returncode

    print(
        f"JavaScript syntax OK: {len(extractor.scripts)} inline script(s) "
        f"checked in {args.html_file}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
