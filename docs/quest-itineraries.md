# Quest itineraries

Tools for checking that Shortest Path routes a quest the way Quest Helper asks for it:

- **`quest-helper-dump/`**: dumps a Quest Helper quest's steps as JSON, and can write a draft
  itinerary from them.
- **`questPoints`**: the cheap check. Can a route ever end at each step's point?
- **`questRoute`**: replays an itinerary leg by leg, with the account changing as the quest goes.
  `--maps DIR` draws each leg on the map.

## How Quest Helper calls Shortest Path

When a step becomes active, `DetailedQuestStep.setShortestPath()` posts
`PluginMessage("shortestpath", "path", {start, target})`. The fields are:

- `start`: the player's tile (`getWorldLocation()`).
- `target`: the step's `WorldPoint`. For an object or NPC step this is the object's or NPC's own
  tile, and the plugin routes to its fallback tiles when that tile is blocked.

Quest Helper sends no config override, so the route uses the player's own Shortest Path
settings. Each step is one leg, from wherever the player is when the step starts.

## Dump a quest

```bash
./gradlew -p quest-helper-dump dump -PquestHelperDir=PATH/TO/quest-helper \
    -PdumpArgs="--quest COOKS_ASSISTANT --output cooks.json --draft quests/cooks-assistant.draft.json"
./gradlew -p quest-helper-dump dump -PquestHelperDir=PATH/TO/quest-helper -PdumpArgs="--all --output all.json"
```

`quest-helper-dump` is a separate Gradle build. It compiles the Quest Helper checkout's sources
and test harness together with the dumper, so the tooling build never depends on Quest Helper.
Quest Helper tracks RuneLite's `gameval` names, so use a checkout that is current with upstream:
an old checkout fails to compile against the latest RuneLite. `NAME` is a `QuestHelperQuest`
constant. Each helper is built and `init()`ed in Quest Helper's mocked harness (`MockedTest`),
with no game client.

For each quest the dump contains:

- `questVar`: the varbit or varplayer that holds the quest's progress.
- `stepsByVar`: which step Quest Helper starts at each value of that variable.
- `panels`: the sidebar sections, in order.
- `steps`: a table of every reachable step. Each step has a `class` and `text`, plus:
  - `point`: the tile Quest Helper sends as the target.
  - `ids`: `npcID`, `objectID`, the alternate ids and `npcName`.
  - `requirements` and `recommended`.
  - `substeps`.
  - For a `ConditionalStep`, `branches` and `default`. Quest Helper starts the first branch, in
    the order listed, whose condition passes; otherwise it starts the default.
- The quest's general and item requirements.

Requirements carry their display `text` and their simple fields: item ids and quantities,
varbit ids and values, zones, logic type, and nested conditions. Steps and requirements are
named after the helper's fields where it has one (`climbLadderOne`, `controlsUsed`). A step held
only in a local variable is named `Class#n`.

`--draft` writes an itinerary that runs as it is, but its step order often needs fixing. It lists the panel steps in panel order,
each followed by its sub-steps, keeping only steps that have a point. Steps without a point are
listed in `skippedWithoutPoint`. It has no `after` or `expect` blocks. Before relying on it:

- Check the order against the branches.
- Add the item, quest and variable changes and the floor changes after each step.
- Set the start tile.

Panel order is not quest order. Quest Helper often attaches a travel step (`goUpToHoracio`,
`goDownToSedridor`) as a sub-step of the step it leads to, so the draft lists it after that step.
Quest Helper itself picks the active step by evaluating each `ConditionalStep`'s branches against
the player's zone, items and variables. The dump exports these branches, but the runner does not
evaluate them yet.

Without `after.transport`, the leg after a ladder step still reaches the next floor: it routes
up the ladder itself. That is a different leg from the one Quest Helper sends after the climb.

## Check every step point (cheap)

```bash
./gradlew -p quest-helper-dump dump -PquestHelperDir=DIR -PdumpArgs="--all --output all.json"
./gradlew questPoints -PquestDump=all.json -PquestPointsArgs="--output points.json --list 50"
```

Each step point gets one of four verdicts from `TargetReachability`, the snapping rule that
clue and point-of-interest reachability use:

- **`ON_TARGET`**: the point is a reachable walkable tile.
- **`SNAPPED`**: the point is blocked, but snaps to reachable tiles beside it, as the plugin does
  for a target on an object.
- **`NO_MAP`**: the collision map has no walkable tile on that plane of the 64×64 map square.
- **`UNREACHABLE`**: none of the above.

*Reachable* ignores requirements: the tile is in a walking area that a chain of transports
reaches from Lumbridge. So a failure is a point that no account can route to. A failure has one
of these causes:

- a wrong Quest Helper point;
- an area the plugin does not connect (a missing transport, a puzzle or a key door);
- an area the plugin can't reach by design (an instance or a cutscene).

The report groups failures by **walking area**: the walking component of the point, or of the
nearest walkable tile within two tiles of it. One missing connection usually explains a whole
area. `NOTHING_WALKABLE_NEAR` means no walkable tile within two tiles, which is the usual sign of
a wrong point.

On Quest Helper 077d2357, all 280 quests gave 9,340 step points:

| Verdict | Points |
|---|---|
| ON_TARGET | 3,250 |
| SNAPPED | 3,418 |
| UNREACHABLE | 2,667, in 615 areas |
| NO_MAP | 5 |

Example: Ernest the Chicken's `talkToOddenstein` is at 3116/3364/2, inside the wall of Draynor
Manor's top floor. The wiki has Professor Oddenstein at 3111/3367/2.

## Run an itinerary

```bash
./gradlew questRoute -PquestItinerary=quests/cooks-assistant.json
./gradlew questRoute -PquestItinerary=quests/cooks-assistant.json -PquestArgs="--json"
./gradlew questRoute -PquestItinerary=quests/cooks-assistant.json -PquestArgs="--capture"
./gradlew questRoute -PquestItinerary=quests/cooks-assistant.json -PquestArgs="--algorithm astar"
./gradlew questRoute -PquestItinerary=quests/cooks-assistant.json -PquestArgs="--maps build/quest-maps/cooks"
```

`--maps DIR` writes `DIR/index.html`, a page to open in a browser. It shows:

- the run's summary;
- the failed steps, each linked to its section;
- the overviews;
- then each step with its result line, note, failures and map.

The images are also written as separate files:

- **One image per step (`NN-step.png`).** A step has one panel per walking section, and a section
  ends at each transport that changes plane or moves the player more than two tiles. Doors and
  stiles stay inline, numbered. Each panel marks:
  - S, the start, and E, the end;
  - T, Quest Helper's target, outlined when it is nearby on that plane;
  - transport origins, numbered, with the numbers listed in the header.

  An unreached step also gets a panel of its target on the target's own plane.
- **One overview per plane (`overview-planeP[-a].png`).** It shows every step's walking, numbered
  by step. A plane is split into several images when its walking is far apart, for example the
  surface and a dungeon.

The basemap is CollisionLab's cache-rendered tiles: style `tactical`, or `--tile-style standard`
for the icons, at version `2746-07d92fc06f50` (`--tile-version`). Tiles are checked against
the version's `index.json` and cached in `DIR/.tiles`. Squares absent from the index are drawn
black, and each image's footer lists them.

The runner replays the itinerary through `ScenarioRunner`, the same as every other runner:

- **Legs.** Each step is one route from where the previous step left the player to the step's
  `target`.
- **Account changes.** A step's `after` block applies only when its route was found. An
  unreached step leaves the player and the account as they were.
- **Landings.** `after.transport` moves the player to the landing of the one usable transport
  at the tile the leg ended on whose label contains that text, for example
  `"Climb-up Ladder"`. If no transport or more than one matches, the step fails. Set
  `after.position` instead in that case, or for a cutscene or an NPC teleport.
- **Cooldowns.** A used transport with a varplayer cooldown (`id@minutes` in its TSV, such as
  the home teleport's `892@30`) starts that cooldown.
- **Clock.** Each leg's cost advances the clock at 0.6 s per tick.

If `FILE.expected.json` exists, the per-leg results are compared with it. The compared fields
are start, target, reached, end, cost, landing and transport labels. `--capture` rewrites the
file. The task exits non-zero when an expectation fails or the snapshot differs.

## Itinerary format

```json
{
  "name": "Cook's Assistant (fresh account, shop bucket and pot)",
  "questHelper": {"quest": "COOKS_ASSISTANT", "class": "...CooksAssistant", "revision": "077d2357"},
  "profile": "fresh",
  "account": {"quests": {"COOKS_ASSISTANT": "IN_PROGRESS"}, "inventory": {"COINS": 25}},
  "settings": {"useTeleportationSpells": true},
  "start": [3208, 3215, 0],
  "steps": [
    {"name": "climbLadderOne", "target": [3164, 3307, 0], "after": {"transport": "Climb-up Ladder"}},
    {"name": "milkCow", "target": [3172, 3317, 0], "expect": {"walkOnly": true},
     "after": {"inventory": {"BUCKET_EMPTY": -1, "BUCKET_MILK": 1}}}
  ]
}
```

- **`profile`**: `fresh` (the default) or any profile or preset name (`early`, `NONE`, ...).
  `fresh` is a new account at the start tile: every skill level 1 except 10 Hitpoints, no
  quests, nothing carried, and the plugin's default settings. Varbit and varplayer requirements
  are checked, not bypassed (the presets bypass them).
- **`account`**: the starting facts. The fields are:
  - `levels` (`{"MAGIC": 25}`), `quests` (`{QUEST: NOT_STARTED|IN_PROGRESS|FINISHED}`),
    `diaries`.
  - `unlock` and `lock` (`Unlock` names).
  - `varbits` and `varplayers`, keyed by id or `gameval` name.
  - `inventory`, `equipment` and `bank`, keyed by id or `ItemID` name.
  - `varplayerUsedMinutesAgo` (`{"AIDE_TELE_TIMER": 10}`: home teleport used 10 minutes ago).
  - `minutesElapsed`.
- **`nowMinutes`** (top level): the clock's starting value. The default is 100,000,000.
- **`settings`**: `PluginSettings` setters by property name.
- **`start`** and **`target`**: `[x, y, plane]` or `"x/y/plane"`.
- **`steps[].after`**: the same fields as `account`. There, item quantities are added (a negative
  quantity removes items) and everything else replaces. Plus `transport` or `position`.
- **`steps[].expect`**: all fields are optional.
  - `reachable`: the default is true. Use false for a negative case.
  - `maxCost`: in ticks.
  - `walkOnly`.
  - `uses` and `avoids`: lists of substrings matched against a transport's display info,
    object info or type.
- **`steps[].note`**: free text, copied into the report.

For a branch, such as an item obtained another way or an optional shortcut locked or unlocked,
write a separate itinerary instead of merging inventories or unlocks. Example:
`quests/cooks-assistant-home-teleport-cooldown.json` is the same quest with the home teleport on
cooldown, and its last leg must avoid it.

What this checks: reachability and the chosen transports in the modelled account state, through
the production pathfinder and requirement checks. It does not check what happens in the game:
dialogue, NPCs that wander, an instance's coordinates (Quest Helper sends instance tiles
unconverted), or whether the collision map matches the game.
