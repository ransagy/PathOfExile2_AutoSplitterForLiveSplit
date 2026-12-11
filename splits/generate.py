#!/usr/bin/env python3
"""Generate the port's .lss split files and keep the WASM area table in sync.

``splits/areas.json`` is the source of truth for the WASM port. It is derived
from ExileData's PoE2 ``1.0.0.1`` ``world_areas.json``; the upstream C#
component is used only as a curated reference for the Acts 1-4 route order and
Any% flags. No C# source is fetched at generation time.

  - Campaign-100.lss         every area, areas.json order
  - Campaign-AnyPercent.lss  mandatory-only subset, same order
  - Levels-2-100.lss         "Level 2".."Level 100"

Icons are embedded as base64 PNGs exactly like GenerateWithIcons=true does
(mapping from Properties/Resources.resx). They are cached in ``.icon-cache/``;
when a file is missing it is fetched from the upstream ``Resources/`` folder
(assets only).

Usage:
  python3 generate.py                 regenerate the .lss files, after
                                      checking wasm/src/lib.rs AREAS
  python3 generate.py --write-wasm    rewrite the AREAS block from areas.json
  python3 generate.py --check-wasm    check only (no files written)
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import re
import sys
import urllib.request
import xml.sax.saxutils as sax
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AREAS_JSON = Path(__file__).parent / "areas.json"
WASM_LIB = ROOT / "wasm" / "src" / "lib.rs"

GAME_NAME = "Path of Exile 2"
LSS_VERSION = "1.7.0"
UPSTREAM_RESOURCES = (
    "https://raw.githubusercontent.com/SavageOranges/"
    "PathOfExile2_AutoSplitterForLiveSplit/main/Resources"
)

# EnIconType -> resource name (from GetIconForType) -> PNG file (from resx)
ICON_FILES = {
    "Town": "Town_WorldMapIcon.png",
    "Waypoint": "Waypoint_WorldMapIcon.png",
    "NoWaypoint": "NoWaypoint_WorldMapIcon.png",
    "InteriorWaypoint": "UndergroundWaypoint_WorldMapIcon.png",
    "InteriorNoWaypoint": "UndergroundNoWaypoint_WorldMapIcon.png",
    "Level": "LevelUp.png",  # resource LevelUp_Icon
}

AREAS_START = "static AREAS: &[Area] = areas! {"


class Area:
    __slots__ = ("id", "name", "icon", "mandatory", "act")

    def __init__(self, record: dict) -> None:
        self.id = record["id"]
        self.name = record["name"]
        self.icon = record["icon"]
        self.mandatory = bool(record["mandatory"])
        self.act = record.get("act")


def load_areas() -> list[Area]:
    data = json.loads(AREAS_JSON.read_text(encoding="utf-8"))
    records = data.get("areas")
    if not isinstance(records, list) or not records:
        raise SystemExit(f"{AREAS_JSON}: no areas")

    areas = [Area(r) for r in records]
    ids = [a.id for a in areas]
    names = [a.name for a in areas]
    if len(set(ids)) != len(ids):
        dupes = sorted({i for i in ids if ids.count(i) > 1})
        raise SystemExit(f"{AREAS_JSON}: duplicate area ids: {dupes}")
    if len(set(names)) != len(names):
        dupes = sorted({n for n in names if names.count(n) > 1})
        raise SystemExit(f"{AREAS_JSON}: duplicate area names: {dupes}")
    for a in areas:
        if a.icon not in ICON_FILES:
            raise SystemExit(f"{AREAS_JSON}: {a.id}: unknown icon {a.icon!r}")
    return areas


def icon_b64(png_name: str) -> str:
    cache = Path(__file__).parent / ".icon-cache"
    cache.mkdir(exist_ok=True)
    f = cache / png_name
    if not f.exists():
        try:
            data = urllib.request.urlopen(f"{UPSTREAM_RESOURCES}/{png_name}").read()
        except Exception as exc:  # noqa: BLE001 - surfaced to the user
            raise SystemExit(
                f"missing {f} and could not fetch it from {UPSTREAM_RESOURCES}: {exc}"
            ) from exc
        f.write_bytes(data)
    return base64.b64encode(f.read_bytes()).decode("ascii")


def write_lss(
    path: Path,
    category: str,
    segments: list[tuple[str, str]],
    icons: dict[str, str],
) -> None:
    out = io.StringIO()
    w = out.write
    w('<?xml version="1.0" encoding="UTF-8"?>\n')
    w(f'<Run version="{LSS_VERSION}">\n')
    w("  <GameIcon />\n")
    w("  <PlatformName />\n")
    w(f"  <GameName>{sax.escape(GAME_NAME)}</GameName>\n")
    w(f"  <CategoryName>{sax.escape(category)}</CategoryName>\n")
    w("  <Metadata>\n")
    w('    <Run id="" />\n')
    w("    <Variables />\n")
    w("  </Metadata>\n")
    w("  <Offset>00:00:00</Offset>\n")
    w("  <AttemptCount>0</AttemptCount>\n")
    w("  <AttemptHistory />\n")
    w("  <Segments>\n")
    for name, icon in segments:
        w("    <Segment>\n")
        w(f"      <Name>{sax.escape(name)}</Name>\n")
        if icon:
            w(f"      <IconImage>{icons[icon]}</IconImage>\n")
        else:
            w("      <IconImage />\n")
        w("    </Segment>\n")
    w("  </Segments>\n")
    w("  <AutoSplitterSettings />\n")
    w("</Run>\n")
    path.write_text(out.getvalue(), encoding="utf-8")
    print(f"wrote {path} ({len(segments)} segments)")


def wasm_body(areas: list[Area]) -> str:
    """Render the inside of the ``areas! { ... }`` macro."""
    lines: list[str] = []
    act_titles = {
        1: "Act 1",
        2: "Act 2",
        3: "Act 3",
        4: "Act 4",
        5: "Act 5",
        6: "Act 6",
        10: "Endgame",
    }
    current_act = None
    for a in areas:
        if a.act != current_act:
            if lines:
                lines.append("")
            lines.append(f"    // {act_titles.get(a.act, f'Act {a.act}')}")
            current_act = a.act
        mandatory = "true" if a.mandatory else "false"
        lines.append(f'    "{a.id}", "{a.name}", {mandatory};')
    return "\n".join(lines)


def generated_block(areas: list[Area]) -> str:
    return f"{AREAS_START}\n{wasm_body(areas)}\n}};"


def parse_wasm_areas(source: str) -> list[tuple[str, str, bool]]:
    start = source.find(AREAS_START)
    if start < 0:
        raise SystemExit(f"{WASM_LIB}: could not find the AREAS block")
    end = source.find("\n};", start)
    if end < 0:
        raise SystemExit(f"{WASM_LIB}: could not find the end of the AREAS block")
    block = source[start:end]
    found = re.findall(
        r'"([^"]+)",\s*"([^"]+)",\s*(true|false)\s*;', block
    )
    if not found:
        raise SystemExit(f"{WASM_LIB}: no areas found in the AREAS block")
    return [(i, n, m == "true") for i, n, m in found]


def check_wasm(areas: list[Area]) -> bool:
    source = WASM_LIB.read_text(encoding="utf-8")
    actual = parse_wasm_areas(source)
    expected = [(a.id, a.name, a.mandatory) for a in areas]
    if actual == expected:
        print(f"wasm AREAS matches {AREAS_JSON.name} ({len(expected)} areas)")
        return True

    print(f"wasm AREAS does NOT match {AREAS_JSON.name}:", file=sys.stderr)
    for n, (want, got) in enumerate(zip(expected, actual), start=1):
        if want != got:
            print(f"  #{n}: areas.json={want!r}  lib.rs={got!r}", file=sys.stderr)
    if len(expected) != len(actual):
        print(
            f"  length: areas.json={len(expected)}  lib.rs={len(actual)}",
            file=sys.stderr,
        )
    print(
        "  run `python3 splits/generate.py --write-wasm` to regenerate the table",
        file=sys.stderr,
    )
    return False


def write_wasm(areas: list[Area]) -> None:
    source = WASM_LIB.read_text(encoding="utf-8")
    start = source.find(AREAS_START)
    if start < 0:
        raise SystemExit(f"{WASM_LIB}: could not find the AREAS block")
    end = source.find("\n};", start)
    if end < 0:
        raise SystemExit(f"{WASM_LIB}: could not find the end of the AREAS block")
    end += len("\n};")
    new_source = source[:start] + generated_block(areas) + source[end:]
    if new_source == source:
        print(f"wasm AREAS already up to date ({len(areas)} areas)")
        return
    WASM_LIB.write_text(new_source, encoding="utf-8")
    print(f"wrote {WASM_LIB} AREAS block ({len(areas)} areas)")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check-wasm",
        action="store_true",
        help="only check that wasm/src/lib.rs AREAS matches areas.json",
    )
    parser.add_argument(
        "--write-wasm",
        action="store_true",
        help="rewrite the wasm/src/lib.rs AREAS block from areas.json",
    )
    parser.add_argument(
        "--skip-wasm-check",
        action="store_true",
        help="write .lss files even if the WASM table is out of date",
    )
    args = parser.parse_args()

    areas = load_areas()
    if args.write_wasm:
        write_wasm(areas)
    if args.check_wasm:
        raise SystemExit(0 if check_wasm(areas) else 1)
    if not args.skip_wasm_check and not check_wasm(areas):
        raise SystemExit(1)

    full = [(a.name, a.icon) for a in areas]
    any_percent = [(a.name, a.icon) for a in areas if a.mandatory]
    levels = [(f"Level {i}", "Level") for i in range(2, 101)]

    needed_icons = {icon for _, icon in full + any_percent + levels}
    icons = {k: icon_b64(ICON_FILES[k]) for k in sorted(needed_icons)}

    out_dir = Path(__file__).parent
    write_lss(out_dir / "Campaign-100.lss", "Campaign (100%)", full, icons)
    write_lss(out_dir / "Campaign-AnyPercent.lss", "Campaign (Any%)", any_percent, icons)
    write_lss(out_dir / "Levels-2-100.lss", "Level", levels, icons)
    print(
        f"areas: {len(full)} total, {len(any_percent)} mandatory, "
        f"{len(full) - len(any_percent)} optional"
    )


if __name__ == "__main__":
    main()
