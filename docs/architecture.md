# Plugin architecture

How the `shortest-path` plugin is put together: a service graph of
injected singletons reading immutable per-refresh snapshots, with the
plugin shell reduced to lifecycle ordering and event forwarding.

This shape is implemented. The extraction stack that produced it landed
directly on upstream `master` in the 1.22.x release line (first tagged in
`v1.22.2`); the individual stack pull requests were closed rather than
merged. Everything below describes upstream `master` as of 2026-12-07
(`46d876fb`).

Historical records of how it got here: the pre-extraction inventory in
[architecture-survey.md](architecture-survey.md), the move order in
[extraction-sequence.md](extraction-sequence.md), and the stack and merge
plan in [refactor-stack-handoff.md](refactor-stack-handoff.md).

## Layering rules

A pragmatic Guice service graph, not a strict layer cake. New code
follows the same rules:

- Services constructor-inject each other's narrow read interfaces. Pulling
  an immutable snapshot is how facts are published — `RequirementContext`
  is the model: facts are values, not events.
- Change notification flows inward only. Producers declare "what changed"
  to `RefreshCoordinator` as method calls (`configChanged`,
  `gameStateChanged`, `spellbookChanged`, ...); the coordinator is the only
  caller of `PathScheduler`'s restart policy. No service reaches sideways
  to trigger a sibling's recompute.
- The plugin shell keeps lifecycle ordering, thin `@Subscribe` forwarders,
  and overlay, panel and key-listener registration. Menu verbs
  (`api/MenuVerbs`) and plugin messages (`api/PluginMessageHandler`) live
  in their own services.
- Construction: `@Singleton`/`@Inject` for every plugin-lifetime service —
  Guice fails fast on constructor cycles, which keeps the dependency graph
  honest. `new` for per-refresh objects (`Requirements`,
  `RequirementContext`) and for anything the test twins subclass —
  `PathfinderConfig` stays `new`-able for `TestPathfinderConfig`.
- Every service and published fact has a producer thread and a consumer
  thread (client / worker / render), shown on the diagram below.
  Requirement gates read player state only through `PlayerStateSource`;
  its `ClientPlayerStateSource` implementation throws when called off the
  client thread. Producers that own a fact (items, spirit trees, sailing,
  widgets) read `Client` themselves, on the client thread.

### Rejected alternatives

- **Strict layered decomposition** — every call would route through the
  layer below, so the refresh coordinator would broker all cross-service
  traffic and become the next god object. Constructor injection of narrow
  interfaces gives the same isolation without the bottleneck.
- **Self-subscribing services** — each service registering on the RuneLite
  event bus reintroduces implicit tick ordering. The shell's handler
  sequence (snapshot capture before invalidation, scheduler calls last) is
  deliberate; spreading it across subscriber registration order would
  lose it.
- **Internal domain-event bus** — a second publish/subscribe layer adds
  infrastructure nothing else needs and muddies the thread story (which
  thread publishes, which consumes). The client already has an event bus.

## Dependency rule

> Leaf packages — `api/`, `items/`, `leagues/`, `overlay/`, `pathfinder/`,
> `poh/`, `presentation/`, `requirement/`, `sailing/`, `scheduler/`,
> `settings/`, `spirittree/`, `transport/`, `widgets/`, subpackages
> included — must not depend on `ShortestPathPlugin`. Cross-cutting
> configuration and world-geometry access goes through owned services (the
> settings service, the POH service) or root-package utilities. New
> coupling arrives through an injected seam.

The rule covers the leaf packages only. Root-package files (the shell,
`ShortestPathConfig`, the config panel classes, the utilities) sit outside
it.

There are no exceptions left. The allowlist of pre-existing violations
emptied as each extraction landed: the `ShortestPathPlugin.class` resource
anchors moved into the self-anchored `ResourceLoader`, the `override()`
reads folded into the settings service, and the `isInsidePoh`/`POH_*`
statics moved into `PohService`. The last residual, `DebugOverlayPanel`'s
`super(plugin)` call, went when the panel switched to the no-arg
`OverlayPanel` constructor; the debug overlays now live in a local dev
plugin in the test tree (`src/test/java/shortestpath/debug/`), so they do
not ship.

`PluginDependencyRuleTest` enforces the rule. It lives in the plugin's own
test tree and runs in upstream CI (`tests.yml` runs `./gradlew test`), so
it fails for anyone working in the plugin repo, not only through the
tooling harness. Run it alone from `shortest-path/` with
`./gradlew test --tests '*DependencyRule*'`. Its scans:

- the `ShortestPathPlugin.` dotted-token census against the (empty)
  allowlist;
- a comment-aware leaf→plugin type-reference scan (imports, parameter
  types, `plugin.` reads) against an (empty) exception table;
- a subpackage→plugin static-coupling scan (empty exception table);
- a public-mutable-field scan over every leaf package (empty exception
  table) — `@Inject`-annotated fields are exempt;
- a leaf-package census — a new `shortestpath/*` directory fails until it
  is enrolled in `LEAF_PACKAGES`;
- a frozen census of leaf-to-leaf import edges (59 today), each with a
  written justification — the designed seams such as `overlay → scheduler`
  render-state reads and the `pathfinder → items` projection. A new
  sideways edge fails the build, and so does a stale entry.

Every exception table fails on stale entries too, so none can outlive the
code it covers. `requirement/RequirementPackageBoundaryTest` and the
A* `package-info` (no RuneLite mutable client state in
`pathfinder/astar/`) guard the two inner boundaries.

## Design decisions

### The gate-verdict contract stays test-only

`Requirements.check(...)` stays package-private and the `RejectionReason`
enum (nineteen constants) stays internal instrumentation. Any consumer
outside tests widens the API. The cheapest legitimate future consumer is
per-gate rejection tallies in the local debug plugin. "Why can't I use
this" tooltips built on the verdicts are rejected: the tooltip overlay
walks only the computed path, which holds transports that passed every
gate, so the feature would first need rejected-transport rendering and
hit-testing. Exposing verdicts over the plugin-message API belongs to any
future protocol design, not here.

### `BankVisitState` replaces the positional `boolean` at seams

The banked/unbanked flag that crosses package boundaries is an enum at API
surfaces — `BankVisitState.CARRIED` and `BankVisitState.BANKED` — in the
availability views (`getTransportsPacked`, `getUsableTeleports`,
`getTransportAvailability`), `TransportEligibility.usable`, `PathStep`,
and the search-state signatures. Internals stay primitive: `state & 1`,
the visited-bit encoding and the twin visited arrays are storage, not
readability problems. There is no general flags container — league,
free-to-play and sailing status are per-refresh account facts (snapshot
inputs), not mid-search state transitions; the bank visit is the only
confirmed second search dimension. It landed as its own mechanical change
because it crossed the engine, the middleware, the shell and the test
twins.

## Diagram

Producers watch game state on the client thread and publish immutable
facts; the coordinator hears "what changed" and drives the scheduler; the
engine consumes snapshots on the worker thread; presentation reads
published handles on the render thread. Edge labels that cross threads
carry the producer-thread to consumer-thread pair.

```mermaid
flowchart TD
    subgraph RL["RuneLite host"]
        Client["Client - mutable game state"]
        Events["event bus"]
        ConfigMgr["ConfigManager"]
    end

    subgraph Shell["Plugin shell - root package"]
        Plugin["ShortestPathPlugin - lifecycle ordering, thin event forwarders, overlay panel and key-listener registration"]
        Panel["config panel - ShortestPathPanel, RestrictionListPanel, TransportFamilyCard"]
        CfgDecl["ShortestPathConfig - @ConfigItem declarations"]
    end

    Util["root-package utilities - WorldPointUtil, Util, primitive collections"]

    subgraph Prod["Client-thread producers"]
        Cfg["settings/ - Settings service, ConfigChange"]
        PSS["requirement/ - PlayerStateSource, gate state reader"]
        Resp["requirement/ - RespawnService"]
        Items["items/ - ItemStateService"]
        Trees["spirittree/ - SpiritTreeService"]
        POH["poh/ - PohService"]
        Sail["sailing/ - SailingService"]
        Geo["widgets/ - WidgetGeometry, GameWidgets"]
    end

    subgraph Coord["Coordination - notification flows inward only"]
        RCO["scheduler/ - RefreshCoordinator"]
        Sched["scheduler/ - PathScheduler"]
        Render["scheduler/ - PathRenderState"]
        Diag["scheduler/ - DebugState"]
    end

    subgraph Engine["Engine - immutable per-refresh inputs"]
        RC["requirement/ - RequirementContext snapshot"]
        RP["requirement/ - RoutingPolicy settings view"]
        Gates["requirement/ - Requirements gates and TransportEligibility"]
        Skills["requirement/model/ - SkillLevels"]
        TSV["transport/ - ResourceLoader"]
        Parser["transport/parser/ - TSV grammar"]
        Leagues["leagues/ - league mode and regions"]
        PF["pathfinder/ - PathfinderConfig, AStarPathfinder, ActiveSearch"]
        AStar["pathfinder/astar/ - A* core"]
        SailEng["pathfinder/sailing/ - sailing search"]
    end

    subgraph Present["Presentation"]
        API["api/ - PluginMessageHandler, PluginMessageTargets, MenuVerbs"]
        TPres["presentation/ - PathAnnotator, BankPickupRequirements"]
        PathOv["overlay/ - path rendering overlays"]
        HighOv["overlay/ - highlight overlays"]
    end

    Events --> Plugin
    Plugin --> Client
    Plugin --> ConfigMgr
    Plugin -->|thin event forwarders| Prod
    Plugin -->|forwards client events| RCO
    Plugin --> Util
    Panel -->|read write listen| Cfg
    Panel -->|owned items| Items
    PSS -->|captures snapshot - client to worker| RC
    Resp -->|respawn point| RC
    Items -->|item pools| RC
    Trees -->|tree set| RC
    POH -->|region facts| RC
    Sail -->|boat state| RC
    Cfg -->|projects| RP
    Cfg -->|config changed| RCO
    Items -->|items changed| RCO
    Trees -->|tree set changed| RCO
    POH -->|POH facts changed| RCO
    Sail -->|sailing changed| RCO
    Trees -->|menu scrape| Geo
    RCO -->|sole policy caller - client to worker| Sched
    Sched -->|submit search| PF
    Sched -->|submit search| SailEng
    PF --> AStar
    Sched -->|records outcomes| Diag
    RC --> Gates
    RP --> Gates
    Skills --> Gates
    Parser --> TSV
    TSV -->|destinations and transports| Gates
    Leagues --> Gates
    Gates -->|availability views| PF
    API -->|queries restarts and menu verbs| Sched
    API -->|config payload| Cfg
    TPres -->|display strings| API
    PathOv -->|annotated display| TPres
    HighOv -->|pickup facts| Items
    Sched -->|publishes ActiveSearch - worker to render| PathOv
    Sched -->|published search state| Render
    Render -->|render-side read seam| PathOv
    PathOv -->|settings view| Cfg
    PathOv -->|geometry| Geo
    PathOv -->|POH facts| POH

    classDef shell fill:#f8e3e3,stroke:#a33,color:#000
    class Plugin shell
```

The local debug plugin (`src/test/java/shortestpath/debug/`, not shipped)
reads `DebugState` through its own `DebugOverlayPanel`; it is not part of
the shipped graph.

## Package map

| Subsystem | Package | Main types |
|-----------|---------|------------|
| Requirement middleware | `requirement/`, `requirement/model/` | `RequirementContext`, `Requirements`, `TransportEligibility`, `RoutingPolicy`, `PlayerStateSource`, `RejectionReason` |
| Player skill levels | `requirement/model/` | `SkillLevels` |
| Respawn point | `requirement/` | `RespawnService` |
| Config access and settings | `settings/` | `Settings`, `ConfigChange`, `ConfigKey`, `TeleportationItem` |
| Player item state | `items/` | `ItemStateService`, `OwnedItems` |
| Spirit trees | `spirittree/` | `SpiritTreeService` |
| POH | `poh/` | `PohService`, `PohNexusPortal`, `PohMountedItem`, `JewelleryBoxTier` |
| Sailing state | `sailing/` | `SailingService`, `SailingState` |
| Widget geometry and scraping | `widgets/` | `WidgetGeometry`, `GameWidgets` |
| Refresh coordination | `scheduler/` | `RefreshCoordinator` |
| Path scheduler and diagnostics | `scheduler/` | `PathScheduler`, `PathRenderState`, `QueryResponder`, `DebugState` |
| Plugin-message API and menu verbs | `api/` | `PluginMessageHandler`, `PluginMessageTargets`, `MenuVerbs` |
| Transport presentation | `presentation/` | `PathAnnotator`, `BankPickupRequirements` |
| Path and highlight overlays | `overlay/` | `PluginOverlays`, `PathTileOverlay`, `PathMinimapOverlay`, `PathMapOverlay`, `*HighlightOverlay` |
| TSV data loading | `transport/`, `transport/parser/` | `ResourceLoader`, `Transport`, `TransportType`, `TsvParser` |
| Pathfinder | `pathfinder/`, `pathfinder/astar/` | `PathfinderConfig`, `AStarPathfinder`, `ActiveSearch`, `BankVisitState` |
| Sailing search | `pathfinder/sailing/` | `SailingPathfinder` |
| Leagues | `leagues/` | `LeagueModeState`, `LeagueRegionChecker` |
| Config panel | root package | `ShortestPathPanel`, `RestrictionListPanel`, `TransportFamilyCard` |
| Plugin shell | root package | `ShortestPathPlugin`, `ShortestPathConfig` |
