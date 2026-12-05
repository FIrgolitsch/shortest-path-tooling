"""Tests for scripts/classify_transport_durations.py.

Uses fixture rows shaped like real transports.tsv lines to pin down the
classifier's precedence rules and row coverage behaviour.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "classify_transport_durations.py"

spec = importlib.util.spec_from_file_location("classify_transport_durations", SCRIPT)
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)

parse_object = mod.parse_object
classify = mod.classify
iter_data_rows = mod.iter_data_rows


def classify_obj(obj_field: str):
    """Classify a raw 'menuOption menuTarget objectID' cell."""
    option, target, object_id = parse_object(obj_field)
    return classify(option, target, object_id)


class TestParseObject:
    def test_standard_three_part(self):
        assert parse_object("Open Door 9398") == ("open", "door", "9398")

    def test_multiword_target(self):
        assert parse_object("Enter Cave entrance 1234") == (
            "enter",
            "cave entrance",
            "1234",
        )

    def test_missing_object_id(self):
        assert parse_object("Open Odd-looking wall") == (
            "open",
            "odd-looking wall",
            "",
        )

    def test_blank(self):
        assert parse_object("") == ("", "", "")
        assert parse_object("   ") == ("", "", "")

    def test_case_normalised(self):
        assert parse_object("Climb-UP Ladder 5") == ("climb-up", "ladder", "5")


# Every former case is a named row: the id is the old test name, and each row
# lists the raw `menuOption menuTarget objectID` cells it classifies together
# with the class each must get.
def _all(cls, *objs):
    return [(obj, cls) for obj in objs]


CLASSIFY_CASES = [
    pytest.param(_all("door", "Open Door 9398"), id="plain_door"),
    pytest.param(_all("door", "Open Large door 1234"), id="large_door"),
    pytest.param(
        _all(
            "door",
            "Open Magic guild door 100",
            "Open Prison door 100",
            "Open Tree Door 100",
            "Open Guild door 100",
            "Open Temple Door 100",
            "Open Door of Dinh 100",
        ),
        id="named_doors",
    ),
    pytest.param(_all("door", "Walk-through Doorway 50"), id="doorway"),
    pytest.param(
        _all("door", "Open Trapdoor 60", "Climb-down Trapdoor 60"), id="trapdoor_is_a_door"
    ),
    pytest.param(
        _all(
            "door",
            "Push Wall 1597",
            "Push Odd looking wall 1736",
            "Open Odd-looking wall",
            "Search Bookcase 156",
            "Open Strange wall 60",
        ),
        id="secret_panels",
    ),
    pytest.param(
        _all("other", "Climb-up Wall 60", "Crawl-under Wall 60"), id="wall_climb_is_not_a_door"
    ),
    pytest.param(_all("gate", "Open Gate 9470"), id="plain_gate"),
    pytest.param(
        _all(
            "gate",
            "Open Ice gate 100",
            "Open Huge Gate 100",
            "Open Colony gate 100",
            "Open City Gate 100",
        ),
        id="gate_variants",
    ),
    pytest.param(_all("gate", "Open Portcullis 100"), id="portcullis"),
    # Toll checkpoint boundary behaves like a gate, not a cave entrance.
    pytest.param(_all("gate", "Go-through Shantay pass 4031"), id="shantay_pass"),
    pytest.param(_all("ladder", "Climb-up Ladder 300", "Climb-down Ladder 300"), id="plain_ladder"),
    pytest.param(
        _all(
            "ladder",
            "Climb-up Ship's ladder 100",
            "Climb-up Bamboo Ladder 100",
            "Climb-up Stone Ladder 100",
            "Climb-up Vine ladder 100",
            "Climb-up Tower ladder 100",
            "Climb-up Troll ladder 100",
            "Climb-up Up Ladder 100",
            "Climb-up Down Ladder 100",
        ),
        id="ladder_variants",
    ),
    pytest.param(
        _all(
            "ladder",
            "Climb-up Rope 100",
            "Climb Climbing rope 100",
            "Climb-up Vine 100",
            "Climb-down Dripping vine 100",
            "Climb Trellis 100",
            "Climb-up Bone Chain 100",
            "Climb Rocky handholds 100",
            "Climb Handholds 100",
        ),
        id="rope_climbs_count_as_ladders",
    ),
    pytest.param(
        _all("other", "Climb Climbing rocks 100", "Climb-up Rock 100"),
        id="climbed_rocks_are_not_ladders",
    ),
    # 'Ship' smells like a vehicle but the object is a ladder.
    pytest.param(
        _all("ladder", "Climb-up Ship's ladder 100"), id="ship_ladder_beats_any_ride_hint"
    ),
    pytest.param(
        _all("stairs", "Climb-up Staircase 34816", "Climb-down Staircase 34816"), id="staircase"
    ),
    pytest.param(
        _all(
            "stairs",
            "Climb Stairs 100",
            "Climb-up Stairs up 100",
            "Climb-down Stairs down 100",
            "Climb Steps 100",
            "Climb-up Stone Staircase 100",
            "Climb Spooky stairs 100",
            "Top-floor Staircase 4568",
            "Bottom-floor Staircase 4570",
        ),
        id="stairs_and_steps",
    ),
    pytest.param(_all("other", "Cross Stepping stone 100"), id="stepping_stone_is_not_stairs"),
    pytest.param(
        _all(
            "cave-entrance",
            "Enter Cave entrance 100",
            "Enter Cave 100",
            "Exit Cave Exit 100",
            "Enter Cavern 100",
            "Enter Ice Cavern 100",
            "Enter Tunnel 100",
            "Climb-down Tunnel entrance 100",
            "Enter Passageway 100",
            "Leave Old passageway 31892",
            "Enter Grotto 100",
            "Enter Hole 100",
            "Climb-down Dark hole 100",
            "Use Crevice 100",
            "Climb-down Crevice 100",
            "Enter Dungeon entrance 100",
            "Climb-down Secret entrance 11046",
            "Enter Pyramid entrance 100",
            "Enter Colosseum entrance 100",
            "Enter Crypt Entrance 100",
            "Exit Opening 100",
            "Climb-down Manhole 100",
            "Enter Law rift 100",
            "Jump-into Whirlpool 25274",
            "Climb-down Well 100",
            "Climb-down Smokey well 100",
            "Enter Crevasse 100",
            "Push Memorial 5167",
        ),
        id="cave_targets",
    ),
    pytest.param(
        _all(
            "cave-entrance",
            "Enter Centre of crop circle 24991",
            "Enter Blocked tunnel 100",
            "Enter Rock 100",
        ),
        id="enter_option_fallback",
    ),
    pytest.param(
        _all("cave-entrance", "Leave exit 20878", "Pass-through Entryway"),
        id="exit_option_fallback",
    ),
    pytest.param(
        _all(
            "other",
            "Crawl-under Wall 100",
            "Squeeze-through Loose Railing 100",
            "Climb-over Mud pile 100",
        ),
        id="obstacles_not_entrances",
    ),
    # Walkable boundary barriers are single-obstacle crossings like the
    # Pass/Quick-pass barrier rows, not area entrances; a named entryway
    # still counts as an entrance.
    pytest.param(
        _all(
            "other",
            "Pass-through Barrier 39653",
            "Pass-through Magic barrier 11005",
            "Pass-through Holy barrier 3443",
        )
        + _all("cave-entrance", "Pass-through Entryway"),
        id="barrier_pass_throughs_are_other",
    ),
    pytest.param(
        _all(
            "ride",
            "Board Travel cart 2230",
            "Board Log raft 1987",
            "Ride Aged log 25216",
            "Travel Mountain Guide 7600",
            "Follow Mountain Guide 14529",
            "Follow Elkoy 4968",
            "Travel Primio 12888",
            "Travel Daero 1445",
            "Travel Waydar 1446",
            "Transport Brother Tranquility 550",
            "Talk-to Dondakan the Dwarf 4891",
        ),
        id="board_and_travel_options",
    ),
    # Option slot holds the destination name; target is the guide NPC.
    pytest.param(
        _all(
            "ride",
            "Mines Kazgar 7301",
            "Watermill Kazgar 7301",
            "Cellar Mistag 7299",
            "Mines Dartog 7301",
            "Cellar Dartog 997",
        ),
        id="guided_tunnels",
    ),
    pytest.param(
        _all(
            "ride",
            "Go-down Lift 4940",
            "Go-up Lift 4942",
            "Use-Lift Lift Platform 15242",
            "Use-Lift Platform 15239",
            "Turn Iron Winch 23104",
        ),
        id="mechanical_lifts",
    ),
    pytest.param(
        _all(
            "ride",
            "Swim River 10283",
            "Swim to Rock 1996",
            "Get in Barrel 2022",
            "Slide Slope 5015",
        ),
        id="scripted_water_traversal",
    ),
    pytest.param(
        _all(
            "other",
            "Teleport Mage of Zamorak 2581",
            "Operate Teleportation Device 4869",
            "Use Fairy ring 12094",
        ),
        id="teleports_are_not_rides",
    ),
    pytest.param(
        _all("other", "Climb-over Mine cart 4918", "Climb-over over Broken cart 100"),
        id="climb_over_cart_is_not_a_ride",
    ),
    pytest.param(
        _all(
            "other",
            "Cross Wilderness Ditch 100",
            "Cross Bridge 100",
            "Climb-over Stile 100",
            "Chop-down Jungle Bush 100",
            "Chop-down Jungle tree 100",
            "Jump-to Pillar 100",
            "Jump-to Ledge 100",
            "Jump-to Floorboards 100",
            "Jump Gap 100",
            "Pass Barrier 100",
            "Quick-pass Barrier 100",
            "Pay-toll(2-Ecto) Energy Barrier 100",
            "Cross Gangplank 2085",
            "Slash Web 733",
            "Swing-on Ropeswing 23568",
            "Walk-across Rope bridge 100",
            "Climb-over Crushed barricade 100",
            "Jump-across Basalt rock 100",
            "Pray-at Altar 412",
            "Investigate Statue 27785",
            "Operate Appendage 27027",
            "Walk-across Washing line 100",
        ),
        id="clear_obstacles",
    ),
    pytest.param(_all("other", ""), id="blank_object"),
]


@pytest.mark.parametrize("pairs", CLASSIFY_CASES)
def test_classify_class(pairs):
    for obj, expected in pairs:
        assert classify_obj(obj)[0] == expected, obj


class TestRuleNames:
    def test_rule_names_documented(self):
        # Every classification carries a stable rule tag for auditability.
        valid = {
            "ladder:target",
            "ladder:climb-rope",
            "stairs:target",
            "door:target",
            "door:secret-panel",
            "gate:target",
            "ride:option",
            "ride:target",
            "ride:lift-option",
            "cave:target",
            "cave:option",
            "other",
        }
        samples = [
            "Open Door 1",
            "Open Gate 1",
            "Climb-up Ladder 1",
            "Climb-up Staircase 1",
            "Enter Cave 1",
            "Board Travel cart 1",
            "Cross Bridge 1",
            "",
        ]
        for obj in samples:
            cls, rule = classify_obj(obj)
            assert rule in valid, (obj, rule)
            assert cls in {
                "door",
                "gate",
                "ladder",
                "stairs",
                "cave-entrance",
                "ride",
                "other",
            }


class TestIterDataRows:
    def test_skips_comments_and_blanks(self, tmp_path):
        src = tmp_path / "t.tsv"
        src.write_text(
            "# header\n"
            "\n"
            "1 2 0\t3 4 0\tOpen Door 1\t\t\t\t\t\t1\t\n"
            "# another comment\n"
            "5 6 0\t7 8 0\t\t\t\t\t\t\t\t\n"
        )
        rows = list(iter_data_rows(src))
        assert len(rows) == 2
        assert rows[0][0] == 3  # 1-based source line number
        assert rows[1][0] == 5

    def test_fields_preserved(self, tmp_path):
        src = tmp_path / "t.tsv"
        line = "1 2 0\t3 4 0\tOpen Door 1\tA\tB\tC\tD\tE\t1\tF\tG\n"
        src.write_text(line)
        rows = list(iter_data_rows(src))
        lineno, fields = rows[0]
        assert fields[0] == "1 2 0"
        assert fields[2] == "Open Door 1"
        assert fields[8] == "1"
        assert len(fields) == 11
