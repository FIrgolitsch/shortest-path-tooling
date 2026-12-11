# Sailing data

How the `sailingData` task builds the data the plugin's sailing routes need, and why it is built that way. The plugin's `docs/astar-pathfinder.md` describes the model the routes implement; this page is for changing or regenerating the data. [Sailing mechanics](mechanics.md) describes how boats move in the game.

```
./gradlew sailingData -PshortestPathDir=<plugin checkout>
```

The task writes into the plugin's `collision-map.zip`. Almost all of its time goes on sailing the legs (below). Run it after the collision map dumper and before `routingCuts`, whose fingerprint covers the whole zip. The plugin's `SailingDataTest` fails while the committed data is stale.

## The layers

| Entry | Written by | Read by | What |
|---|---|---|---|
| `sea/<region>`, `sea/legend` | the collision map dumper | this task only | A byte per plane-0 tile: 0 off the sea, else its area. The collision flags can't tell water from land, so the sea is read from the floor's water textures. Each restricted area (Tempor Tantrum, the icy seas, crystal-flecked, fetid and kelp water) has its own family of textures. Coastal shallows and the dark water past the world edge count as open sea. The plugin doesn't keep this layer at runtime. |
| `sailing/flags` | `SeaFlagsBuilder` | the plugin, per tile | A number per sea tile (`SeaFlags`). It packs the tile's area and, for each boat kind, whether a boat can be there and whether the water is wide. |
| `sailing/legs` | `SailingLegsBuilder` | the plugin | Every leg between moorings, per kind and set of parts, as runs of headings (`SailingLegs`). |
| `sailing/inputs` | `SailingDataGenerator` | `SailingDataTest` | The fingerprint of what the layer was made from. |

The fingerprint (`SailingDataFingerprint`, compiled from the plugin's test sources) covers three things: the collision map except its sailing layer, the moorings, and the legs' settings (top speed, slow speed, turning weight and estimate weight). A new map, a changed mooring or a new setting marks the data stale.

## The sea

The sea is every tile of sea water reachable, by open tile edges between water tiles, from the water within 3 tiles of a berth (`SailingLayerBuilder`). It decides which targets are at sea: the plugin ends a route aboard only at a target in it.

## Flags

Each sea tile's *clearance* is the straight-line distance from its centre to the centre of the nearest tile a boat can't be over: one that isn't sea, is blocked, or has a wall on a side. It is computed exactly with Felzenszwalb and Huttenlocher's distance transform. Clearance is the same for every boat; a kind's size only sets how much it needs.

- **A kind fits** on a tile where its hull reaches nothing from any heading (its reach, a quarter tile of room to spare, and half a tile's diagonal come to less than the clearance), or else where the hull is clear facing some heading, as the plugin's `BoatHull` checks it: with room to spare to one side (#1030).
- **A tile is wide** for a kind where the hull reaches nothing from anywhere within the tile and the half tile round it: a clearance above its reach plus 1.67 tiles. A move whose line, sampled every half tile, stays on wide tiles needs no hull check, so most moves at sea skip it.
- **Water no boat of the kind can sail to is no water for it.** From every berth the kind fits, with every part fitted, the boat sails every way it can, by the plugin's own moves (`SeaFlagsBuilder.sailedTo`): bow first, the hull swept along each move facing its way, as `SeaSearch` sails. A tile it never gets to loses its fit and wide bits for that kind. `SeaFlood` isn't used here: it lets the boat back along a step, so it reaches spots where the hull only fits facing out from a shore, which no trip can get to. Such tiles include coastal pockets, and the Elid Delta and the Lum lagoon for boats bigger than a raft. A target there has no clear spot for the hull over it, so the plugin knows at once that it is out of reach.

## Legs

`SailingLegsBuilder` sails every leg from one mooring to another, for each kind, with the plugin's own `SteeredSearch`, at the fastest hull speed. A leg goes from where the boat casts off until it is within docking range, guided by a flood from the docking box. The search's state is a tile and a heading. Moves hold a heading for 1, 2 or 4 ticks, at full speed or slowed to a tile a tick, and turn at most a heading a tick. Every move's hull is checked unless its line is in wide water. A way costs its ticks plus a quarter tick per unit of turning, where a move's turning is the square of the headings it turns. So a boat holds a course and prefers a gentle curve to a sharp corner.

A leg is sailed for each set of parts that changes the way. The search runs first with every part the kind can take. A smaller set of parts gets its own search only if no leg found for a larger set keeps to the areas it allows. When such a leg exists, it is the smaller set's leg too, since no way open to the smaller set was cheaper. When a larger set can't get there at all, no smaller set can either. Each leg records the restricted areas it crosses, and the plugin sails the cheapest leg whose areas the boat's parts allow.

A leg is stored as where in the docking box it casts off, its heading there, and its runs (a heading held, at full or slowed speed, for some ticks), as varints. A slower boat follows the same line, taking longer in proportion: the turns are never sharper than at full speed.
