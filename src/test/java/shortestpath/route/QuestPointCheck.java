package shortestpath.route;

import com.google.gson.GsonBuilder;
import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.google.gson.JsonParser;
import java.io.IOException;
import java.io.Reader;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.EnumMap;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;
import shortestpath.WorldPointUtil;
import shortestpath.candidates.PluginWalking;
import shortestpath.candidates.Walking;
import shortestpath.pathfinder.CollisionMap;
import shortestpath.pathfinder.PluginResources;
import shortestpath.pathfinder.TargetReachability;
import shortestpath.pathfinder.astar.RoutingStaticBuilder;
import shortestpath.transport.ResourceLoader;

/**
 * The cheap check over a Quest Helper dump ({@code quest-helper-dump}): does every step's world
 * point resolve to a tile a route can end on? A point counts when it is a reachable walkable tile,
 * or when it snaps, as the plugin snaps a blocked target, to reachable tiles beside it.
 * <i>Reachable</i> is {@link TargetReachability}'s: in a walking area that a chain of transports
 * reaches from Lumbridge, ignoring every requirement. So this finds points no account can ever
 * route to, not points the quest's account cannot reach yet.
 *
 * <p>A point that never resolves is classed further: {@code NO_MAP} when the collision map has no
 * walkable tile on that plane of its map square (an instance, or a region missing from the map),
 * else {@code UNREACHABLE} (a disconnected area, or a point too far from anything walkable).
 *
 * <p>Usage: {@code QuestPointCheck DUMP [--output FILE] [--list N]}.
 */
public final class QuestPointCheck {
    enum Verdict { ON_TARGET, SNAPPED, NO_MAP, UNREACHABLE }

    private QuestPointCheck() { }

    public static void main(String[] args) throws IOException {
        String dump = null;
        String output = null;
        int list = 40;
        for (int i = 0; i < args.length; i++) {
            switch (args[i]) {
                case "--output": output = args[++i]; break;
                case "--list": list = Integer.parseInt(args[++i]); break;
                default:
                    if (dump != null) throw new IllegalArgumentException("usage: QuestPointCheck DUMP [--output FILE] [--list N]");
                    dump = args[i];
            }
        }
        if (dump == null) throw new IllegalArgumentException("usage: QuestPointCheck DUMP [--output FILE] [--list N]");

        JsonObject root;
        try (Reader reader = Files.newBufferedReader(Paths.get(dump), StandardCharsets.UTF_8)) {
            root = JsonParser.parseReader(reader).getAsJsonObject();
        }
        CollisionMap map = new CollisionMap(PluginResources.map());
        Walking walking = PluginWalking.of(RoutingStaticBuilder.walkingGraph(map, ResourceLoader.transports()));
        TargetReachability reachability = new TargetReachability(map, walking, PluginResources.transports(),
            TargetReachability.DEFAULT_UNREACHABLE_DISTANCE);
        Set<Long> mappedSquares = mappedSquares(walking);

        JsonObject report = check(root, reachability, mappedSquares, walking);
        report.addProperty("questHelperRevision", root.has("questHelperRevision")
            ? root.get("questHelperRevision").getAsString() : null);
        if (output != null) {
            Files.writeString(Paths.get(output), new GsonBuilder().setPrettyPrinting().disableHtmlEscaping().create()
                .toJson(report) + "\n", StandardCharsets.UTF_8);
        }
        print(report, list);
        if (output != null) System.out.println("report: " + output);
    }

    static JsonObject check(JsonObject root, TargetReachability reachability, Set<Long> mappedSquares, Walking walking) {
        Map<Verdict, Integer> steps = new EnumMap<>(Verdict.class);
        Map<Integer, Verdict> byPoint = new LinkedHashMap<>();
        JsonArray failures = new JsonArray();
        Map<Integer, Area> areas = new LinkedHashMap<>();
        JsonObject perQuest = new JsonObject();
        int questCount = 0;
        int skipped = 0;
        for (JsonElement element : root.getAsJsonArray("quests")) {
            JsonObject quest = element.getAsJsonObject();
            if (!quest.has("steps")) {
                skipped++;
                continue;
            }
            questCount++;
            int questSteps = 0;
            int questFailures = 0;
            for (Map.Entry<String, JsonElement> entry : quest.getAsJsonObject("steps").entrySet()) {
                JsonObject step = entry.getValue().getAsJsonObject();
                JsonElement point = step.get("point");
                if (point == null || point.isJsonNull()) continue;
                JsonArray xyz = point.getAsJsonArray();
                int packed = WorldPointUtil.packWorldPoint(xyz.get(0).getAsInt(), xyz.get(1).getAsInt(), xyz.get(2).getAsInt());
                Verdict verdict = byPoint.computeIfAbsent(packed, p -> verdict(p, reachability, mappedSquares));
                steps.merge(verdict, 1, Integer::sum);
                questSteps++;
                if (verdict == Verdict.NO_MAP || verdict == Verdict.UNREACHABLE) {
                    questFailures++;
                    JsonObject failure = new JsonObject();
                    failure.addProperty("quest", quest.get("quest").getAsString());
                    failure.addProperty("step", entry.getKey());
                    failure.addProperty("class", step.get("class").getAsString());
                    failure.add("point", point);
                    failure.addProperty("verdict", verdict.name());
                    failure.add("ids", step.get("ids"));
                    JsonElement text = step.get("text");
                    if (text != null && text.isJsonArray() && text.getAsJsonArray().size() > 0) {
                        failure.addProperty("text", text.getAsJsonArray().get(0).getAsString());
                    }
                    failure.add("source", quest.get("source"));
                    int component = verdict == Verdict.UNREACHABLE ? nearbyComponent(packed, walking) : -2;
                    failure.addProperty("area", component);
                    failures.add(failure);
                    areas.computeIfAbsent(component, Area::new).add(packed, quest.get("quest").getAsString(), entry.getKey());
                }
            }
            if (questFailures > 0) {
                JsonObject counts = new JsonObject();
                counts.addProperty("steps", questSteps);
                counts.addProperty("failing", questFailures);
                perQuest.add(quest.get("quest").getAsString(), counts);
            }
        }
        Map<Verdict, Integer> points = new EnumMap<>(Verdict.class);
        byPoint.values().forEach(v -> points.merge(v, 1, Integer::sum));

        JsonObject report = new JsonObject();
        report.addProperty("quests", questCount);
        report.addProperty("questsNotDumped", skipped);
        report.add("stepsByVerdict", counts(steps));
        report.add("uniquePointsByVerdict", counts(points));
        report.add("questsWithFailures", perQuest);
        List<Area> sorted = new ArrayList<>(areas.values());
        sorted.sort(Comparator.comparingInt((Area a) -> -a.steps));
        JsonArray areaJson = new JsonArray();
        for (Area area : sorted) areaJson.add(area.json());
        report.add("areas", areaJson);
        report.add("failures", failures);
        return report;
    }

    private static Verdict verdict(int point, TargetReachability reachability, Set<Long> mappedSquares) {
        TargetReachability.Result result = reachability.resolve(point);
        switch (result.outcome) {
            case ON_TARGET: return Verdict.ON_TARGET;
            case SNAPPED: return Verdict.SNAPPED;
            default:
                return mappedSquares.contains(square(point)) ? Verdict.UNREACHABLE : Verdict.NO_MAP;
        }
    }

    /**
     * The walking area of the point, or of the nearest walkable tile within two tiles of it; -1 when
     * nothing within two tiles is walkable. Points in one area share one missing connection.
     */
    private static int nearbyComponent(int point, Walking walking) {
        int x = WorldPointUtil.unpackWorldX(point), y = WorldPointUtil.unpackWorldY(point);
        int plane = WorldPointUtil.unpackWorldPlane(point);
        for (int r = 0; r <= 2; r++) {
            for (int dx = -r; dx <= r; dx++) {
                for (int dy = -r; dy <= r; dy++) {
                    if (Math.max(Math.abs(dx), Math.abs(dy)) != r) continue;
                    int index = walking.indexOf(WorldPointUtil.packWorldPoint(x + dx, y + dy, plane));
                    if (index >= 0) return walking.naturalComponent(index);
                }
            }
        }
        return -1;
    }

    /** Failing points grouped by walking area: -2 is NO_MAP, -1 nothing walkable within two tiles. */
    private static final class Area {
        final int component;
        int steps;
        final Set<Integer> points = new HashSet<>();
        final Set<String> quests = new TreeSet<>();
        int minX = Integer.MAX_VALUE, minY = Integer.MAX_VALUE, maxX = Integer.MIN_VALUE, maxY = Integer.MIN_VALUE;
        final Set<Integer> planes = new TreeSet<>();
        String sample;

        Area(int component) {
            this.component = component;
        }

        void add(int point, String quest, String step) {
            steps++;
            quests.add(quest);
            if (points.add(point) && component >= 0) {
                minX = Math.min(minX, WorldPointUtil.unpackWorldX(point));
                maxX = Math.max(maxX, WorldPointUtil.unpackWorldX(point));
                minY = Math.min(minY, WorldPointUtil.unpackWorldY(point));
                maxY = Math.max(maxY, WorldPointUtil.unpackWorldY(point));
                planes.add(WorldPointUtil.unpackWorldPlane(point));
            }
            if (sample == null) sample = quest + "/" + step;
        }

        JsonObject json() {
            JsonObject json = new JsonObject();
            json.addProperty("area", component == -2 ? "NO_MAP" : component == -1 ? "NOTHING_WALKABLE_NEAR"
                : "component-" + component);
            json.addProperty("steps", steps);
            json.addProperty("points", points.size());
            if (component >= 0) {
                json.addProperty("bbox", minX + "/" + minY + " - " + maxX + "/" + maxY + " planes " + planes);
            }
            JsonArray questArray = new JsonArray();
            quests.forEach(questArray::add);
            json.add("quests", questArray);
            json.addProperty("sample", sample);
            return json;
        }
    }

    /** Map squares (64×64, per plane) with at least one walkable tile. */
    static Set<Long> mappedSquares(Walking walking) {
        Set<Long> squares = new HashSet<>();
        for (int i = 0; i < walking.tileCount(); i++) squares.add(square(walking.tile(i)));
        return squares;
    }

    private static long square(int packed) {
        return ((long) WorldPointUtil.unpackWorldPlane(packed) << 32)
            | ((long) (WorldPointUtil.unpackWorldX(packed) >> 6) << 16)
            | (WorldPointUtil.unpackWorldY(packed) >> 6);
    }

    private static JsonObject counts(Map<Verdict, Integer> counts) {
        JsonObject json = new JsonObject();
        for (Verdict verdict : Verdict.values()) json.addProperty(verdict.name(), counts.getOrDefault(verdict, 0));
        return json;
    }

    private static void print(JsonObject report, int list) {
        System.out.println("quests: " + report.get("quests") + " (not dumped: " + report.get("questsNotDumped") + ")");
        System.out.println("steps with a point, by verdict: " + report.get("stepsByVerdict"));
        System.out.println("unique points, by verdict: " + report.get("uniquePointsByVerdict"));
        JsonArray failures = report.getAsJsonArray("failures");
        JsonArray areas = report.getAsJsonArray("areas");
        System.out.println("failing steps: " + failures.size() + " in "
            + report.getAsJsonObject("questsWithFailures").size() + " quests, " + areas.size() + " areas");
        System.out.println("areas by failing steps (one missing connection usually explains a whole area):");
        for (int i = 0; i < Math.min(list, areas.size()); i++) {
            JsonObject a = areas.get(i).getAsJsonObject();
            JsonArray quests = a.getAsJsonArray("quests");
            System.out.printf("  %4d steps %4d points  %-22s %-36s %s%s%n", a.get("steps").getAsInt(),
                a.get("points").getAsInt(), a.get("area").getAsString(),
                a.has("bbox") ? a.get("bbox").getAsString() : "", a.get("sample").getAsString(),
                quests.size() > 1 ? " (+" + (quests.size() - 1) + " quests)" : "");
        }
        if (areas.size() > list) System.out.println("  ... " + (areas.size() - list) + " more areas in the report");
    }

}
