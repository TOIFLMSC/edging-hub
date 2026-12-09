"""Select authored dialogue independently of gameplay randomness."""

import json
from importlib.resources import files
from random import Random


CATALOG = json.loads(files("edging_hub").joinpath("dialogue.json").read_text(encoding="utf-8"))


def select_line(game_id, sequence, last_line, trigger, *groups):
    variants = [line for group in groups for line in CATALOG[group]]
    choices = [line for line in variants if line["id"] != last_line] or variants
    line = Random(f"{game_id}:{sequence}:{trigger}").choice(choices)
    return {"trigger": trigger, "sequence": sequence, **line}


def chance(game_id, sequence, label, probability):
    return Random(f"{game_id}:{sequence}:{label}").random() < probability
