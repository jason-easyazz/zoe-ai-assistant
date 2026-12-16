#!/usr/bin/env python3
"""Rewrite the `line` of every knob in surface.json from the current source.

Run after main moves: `python3 refresh_surface.py` (offline, no network).
It only updates lines for knobs that resolve to exactly one AST match; it
never loosens load_surface()'s strict check, which is re-run at the end.
"""
import json
import sys
from pathlib import Path

import loop

SURFACE = loop.HERE / 'surface.json'


def main():
    text = SURFACE.read_text()
    data = json.loads(text)
    changed = 0
    for knob in data['knobs']:
        _, _, matches = loop.find_source(knob)
        if len(matches) != 1:
            sys.exit(f"{knob['name']}: {len(matches)} source matches, refusing to guess")
        new = matches[0].lineno
        if new != knob['line']:
            old_frag = f'"file":"{knob["file"]}","line":{knob["line"]}'
            anchor = text.index(f'"name":"{knob["name"]}"')
            at = text.index(old_frag, anchor)
            text = text[:at] + f'"file":"{knob["file"]}","line":{new}' + text[at + len(old_frag):]
            print(f"{knob['name']}: {knob['line']} -> {new}")
            changed += 1
    SURFACE.write_text(text)
    loop.load_surface()
    print(f"{changed} refs changed; load_surface() ok")


if __name__ == '__main__':
    main()
