import re
from pathlib import Path

from edging_hub.dialogue import CATALOG, select_line


def test_dialogue_catalog_keeps_documented_ids_and_russian_text():
    doc = Path(__file__).parents[1] / "docs/dialogue.md"
    expected = {}
    for line in doc.read_text(encoding="utf-8").splitlines():
        if re.match(r"^\| \d+ \|", line):
            number, group, _, text = line[2:-2].split(" | ")
            expected.setdefault(group, []).append({"id": int(number), "text": text})
    assert CATALOG == expected
    assert len({line["id"] for group in CATALOG.values() for line in group}) == 98


def test_dialogue_selection_does_not_repeat_previous_variant():
    first = select_line("session", 1, None, "edge_approach", "Edge")
    assert first == select_line("session", 1, None, "edge_approach", "Edge")
    second = select_line("session", 2, first["id"], "edge_approach", "Edge")
    assert first["id"] != second["id"]
