package shortestpath.route;

import com.google.gson.Gson;
import com.google.gson.GsonBuilder;
import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.google.gson.JsonParser;
import java.io.IOException;
import java.lang.reflect.Field;
import java.lang.reflect.Method;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.function.Consumer;
import net.runelite.api.Quest;
import net.runelite.api.QuestState;
import net.runelite.api.Skill;
import net.runelite.api.gameval.ItemID;
import net.runelite.api.gameval.VarPlayerID;
import net.runelite.api.gameval.VarbitID;
import shortestpath.WorldPointUtil;
import shortestpath.accounts.Account;
import shortestpath.accounts.Diary;
import shortestpath.accounts.Unlock;
import shortestpath.pathfinder.BankVisitState;
import shortestpath.pathfinder.PathStep;
import shortestpath.pathfinder.PathfinderConfig;
import shortestpath.pathfinder.TransportAvailability;
import shortestpath.profiles.PluginSettings;
import shortestpath.profiles.Profile;
import shortestpath.profiles.ProfileContext;
import shortestpath.profiles.Profiles;
import shortestpath.profiles.Setup;
import shortestpath.requirement.model.VarCheckType;
import shortestpath.requirement.model.VarRequirement;
import shortestpath.route.RouteCli.MatchedTransport;
import shortestpath.scenarios.Observation;
import shortestpath.scenarios.Scenario;
import shortestpath.scenarios.ScenarioRunner;
import shortestpath.transport.Transport;

/**
 * Replays a quest itinerary: an account and an ordered list of steps, each routed from where the
 * previous one ended, the way Quest Helper asks Shortest Path for one path per active step (start =
 * the player's tile, target = the step's tile, the player's own settings).
 *
 * <p>The account state carries forward: each step's {@code after} applies item, quest and variable
 * changes only once that step's route was found, and an {@code after.transport} interaction moves
 * the player to that transport's landing. A used transport with a varplayer cooldown
 * ({@code id@minutes}, e.g. the home teleport) starts its cooldown, and the clock advances by each
 * leg's cost in ticks. See {@code docs/quest-itineraries.md} for the file format.
 *
 * <p>Usage: {@code ItineraryCli FILE [--json] [--algorithm legacy|astar] [--capture] [--maps DIR]}.
 * {@code --maps} draws each leg on the map ({@link LegMaps}). With an
 * {@code FILE.expected.json} next to the itinerary, the run is compared with it; {@code --capture}
 * rewrites it. Exits 1 when a step's expectation or the snapshot does not match.
 */
public final class ItineraryCli {
    private static final double MINUTES_PER_TICK = 0.6 / 60.0;
    private static final long DEFAULT_NOW_MINUTES = 100_000_000L;
    private static final Gson GSON = new GsonBuilder().serializeNulls().setPrettyPrinting().create();

    private ItineraryCli() { }

    public static void main(String[] args) throws Exception {
        try {
            System.exit(run(args) ? 0 : 1);
        } catch (IllegalArgumentException exception) {
            System.err.println(exception.getMessage());
            System.exit(2);
        }
    }

    /** Runs the itinerary; {@code true} when every expectation and the snapshot (if any) match. */
    static boolean run(String[] args) throws IOException {
        String file = null;
        boolean json = false;
        boolean capture = false;
        String algorithm = "legacy";
        String maps = null;
        String tileStyle = "tactical";
        String tileVersion = LegMaps.DEFAULT_VERSION;
        for (int i = 0; i < args.length; i++) {
            switch (args[i]) {
                case "--json": json = true; break;
                case "--capture": capture = true; break;
                case "--algorithm":
                    if (++i >= args.length) throw usage();
                    algorithm = args[i];
                    break;
                case "--maps":
                    if (++i >= args.length) throw usage();
                    maps = args[i];
                    break;
                case "--tile-style":
                    if (++i >= args.length) throw usage();
                    tileStyle = args[i];
                    break;
                case "--tile-version":
                    if (++i >= args.length) throw usage();
                    tileVersion = args[i];
                    break;
                default:
                    if (args[i].startsWith("--") || file != null) throw usage();
                    file = args[i];
            }
        }
        if (file == null) throw usage();
        Path path = Paths.get(file);
        JsonObject itinerary = JsonParser.parseString(Files.readString(path, StandardCharsets.UTF_8)).getAsJsonObject();
        Result result = replay(itinerary, new ScenarioRunner(ScenarioRunner.Backend.parse(algorithm)));

        if (maps != null) {
            List<String> summary = List.of(
                "Itinerary: " + path.toAbsolutePath(),
                "Profile: " + result.json.get("profile").getAsString() + "   algorithm: " + algorithm,
                "Total cost: " + result.json.get("totalCost").getAsInt() + " ticks   failures: " + result.failures);
            List<Path> images = new LegMaps(Paths.get(maps), tileStyle, tileVersion)
                .render(string(itinerary, "name", path.getFileName().toString()), summary, result.maps);
            Path page = Paths.get(maps).toAbsolutePath().resolve("index.html");
            String list = "maps: " + (images.size() - 1) + " images and " + page;
            if (json) System.err.println(list); else result.human.append(list).append('\n');
        }

        Path snapshotPath = snapshotPath(path);
        List<String> snapshotDiffs = new ArrayList<>();
        JsonArray snapshot = result.snapshot();
        if (capture) {
            Files.writeString(snapshotPath, GSON.toJson(snapshot) + "\n", StandardCharsets.UTF_8);
        } else if (Files.exists(snapshotPath)) {
            JsonArray expected = JsonParser.parseString(Files.readString(snapshotPath, StandardCharsets.UTF_8))
                .getAsJsonArray();
            snapshotDiffs = diff(expected, snapshot);
        }

        if (json) {
            JsonObject output = result.json;
            output.addProperty("algorithm", algorithm);
            output.addProperty("snapshot", capture ? "captured" : Files.exists(snapshotPath)
                ? (snapshotDiffs.isEmpty() ? "matched" : "mismatched") : "none");
            JsonArray diffs = new JsonArray();
            snapshotDiffs.forEach(diffs::add);
            output.add("snapshotDiffs", diffs);
            System.out.println(GSON.toJson(output));
        } else {
            System.out.print(result.human);
            if (capture) {
                System.out.println("snapshot: captured " + snapshotPath);
            } else if (Files.exists(snapshotPath)) {
                System.out.println("snapshot: " + (snapshotDiffs.isEmpty() ? "matched" : "MISMATCHED") + " " + snapshotPath);
                snapshotDiffs.forEach(line -> System.out.println("  " + line));
            } else {
                System.out.println("snapshot: none (run with --capture to write " + snapshotPath + ")");
            }
        }
        return result.failures == 0 && snapshotDiffs.isEmpty();
    }

    private static IllegalArgumentException usage() {
        return new IllegalArgumentException("usage: ItineraryCli FILE [--json] [--algorithm legacy|astar] [--capture] [--maps DIR"
            + " [--tile-style tactical|standard] [--tile-version V]]");
    }

    static Path snapshotPath(Path itinerary) {
        String name = itinerary.getFileName().toString();
        String base = name.endsWith(".json") ? name.substring(0, name.length() - ".json".length()) : name;
        return itinerary.resolveSibling(base + ".expected.json");
    }

    /** The outcome of one replay. */
    static final class Result {
        final JsonObject json = new JsonObject();
        final StringBuilder human = new StringBuilder();
        final JsonArray legs = new JsonArray();
        final List<LegMaps.Leg> maps = new ArrayList<>();
        int failures;

        JsonArray snapshot() {
            JsonArray rows = new JsonArray();
            for (JsonElement element : legs) {
                JsonObject leg = element.getAsJsonObject();
                JsonObject row = new JsonObject();
                for (String key : List.of("step", "start", "target", "reached", "end", "cost", "landing")) {
                    row.add(key, leg.get(key));
                }
                JsonArray labels = new JsonArray();
                for (JsonElement transport : leg.getAsJsonArray("transports")) {
                    labels.add(transport.getAsJsonObject().get("label"));
                }
                row.add("transports", labels);
                rows.add(row);
            }
            return rows;
        }
    }

    static Result replay(JsonObject itinerary, ScenarioRunner runner) {
        Result result = new Result();
        State state = new State();
        state.now = itinerary.has("nowMinutes") ? itinerary.get("nowMinutes").getAsLong() : DEFAULT_NOW_MINUTES;
        if (itinerary.has("account")) state.apply(itinerary.getAsJsonObject("account"), false);
        Profile base = profile(string(itinerary, "profile", "fresh"));
        List<Consumer<PluginSettings>> settings = settings(itinerary.getAsJsonObject("settings"));
        int position = point(required(itinerary, "start"));

        result.json.addProperty("name", string(itinerary, "name", null));
        result.json.addProperty("profile", base.name());
        result.json.add("questHelper", itinerary.get("questHelper"));
        result.human.append("itinerary: ").append(string(itinerary, "name", "?")).append('\n');
        result.human.append("profile: ").append(base.name()).append('\n');

        int index = 0;
        for (JsonElement element : required(itinerary, "steps").getAsJsonArray()) {
            JsonObject step = element.getAsJsonObject();
            String name = string(step, "name", "step-" + index);
            index++;
            int target = point(required(step, "target"));
            Map<String, Object> snapshotOfState = state.describe();
            State legState = state.copy();
            Scenario scenario = Scenario.scenario(name, "itinerary")
                .fromTile(position).toTile(target)
                .profile(base)
                .account(legState::applyTo)
                .settings(s -> settings.forEach(override -> override.accept(s)))
                .build();
            Observation observation = runner.run(scenario);
            boolean reached = observation.isReached();
            List<PathStep> path = reached ? observation.getResult().getPathSteps() : List.of();
            PathfinderConfig config = observation.getAccount().getConfig();
            List<MatchedTransport> transports = reached ? RouteCli.transports(path, config) : List.of();
            int end = path.isEmpty() ? position : path.get(path.size() - 1).getPackedPosition();

            JsonObject leg = new JsonObject();
            leg.addProperty("step", name);
            if (step.has("note")) leg.add("note", step.get("note"));
            leg.addProperty("start", coordinate(position));
            leg.addProperty("target", coordinate(target));
            leg.addProperty("reached", reached);
            leg.addProperty("end", reached ? coordinate(end) : null);
            leg.addProperty("cost", observation.getCost());
            leg.add("state", GSON.toJsonTree(snapshotOfState));
            JsonArray transportJson = new JsonArray();
            for (MatchedTransport transport : transports) {
                JsonObject value = new JsonObject();
                value.addProperty("label", transport.label());
                value.addProperty("type", transport.type);
                value.addProperty("origin", coordinate(transport.origin));
                value.addProperty("destination", coordinate(transport.destination));
                transportJson.add(value);
            }
            leg.add("transports", transportJson);
            JsonArray pathJson = new JsonArray();
            for (int i = 1; i < path.size(); i++) pathJson.add(coordinate(path.get(i).getPackedPosition()));
            leg.add("path", pathJson);

            List<Integer> tiles = new ArrayList<>();
            for (PathStep pathStep : path) tiles.add(pathStep.getPackedPosition());
            if (tiles.isEmpty()) tiles.add(position);
            Map<Integer, String> transportLabels = new LinkedHashMap<>();
            for (MatchedTransport transport : transports) transportLabels.put(transport.stepIndex, transport.label());
            List<String> failed = checkExpectations(step.getAsJsonObject("expect"), reached, observation.getCost(),
                transports);

            // The interaction succeeds only when its route was found; then its effects apply.
            Integer landing = null;
            if (reached) {
                for (MatchedTransport transport : transports) startCooldowns(transport.transport, state);
                Integer cost = observation.getCost();
                state.now += Math.round((cost == null ? 0 : cost) * MINUTES_PER_TICK * 1000) / 1000.0;
                position = end;
                JsonObject after = step.getAsJsonObject("after");
                if (after != null) {
                    state.apply(after, true);
                    landing = landing(after, end, path, config, failed);
                    if (landing != null) position = landing;
                }
            }
            // An unreached step leaves the player where they were and applies none of its effects.
            leg.addProperty("landing", landing == null ? null : coordinate(landing));
            result.maps.add(new LegMaps.Leg(index, name, string(step, "note", null), target, reached,
                observation.getCost(), tiles, transportLabels, landing, failed));
            JsonArray failures = new JsonArray();
            failed.forEach(failures::add);
            leg.add("failures", failures);
            result.failures += failed.size();
            result.legs.add(leg);

            result.human.append(String.format(Locale.ROOT, "%-24s %s -> %s  %s", name, leg.get("start").getAsString(),
                leg.get("target").getAsString(),
                reached ? "reached " + coordinate(end) + " cost " + observation.getCost() : "UNREACHED"));
            if (!transports.isEmpty()) {
                List<String> labels = new ArrayList<>();
                for (MatchedTransport transport : transports) labels.add(transport.label());
                result.human.append("  via ").append(String.join(", ", labels));
            }
            if (landing != null) result.human.append("  landing ").append(coordinate(landing));
            result.human.append('\n');
            for (String failure : failed) result.human.append("    FAIL ").append(failure).append('\n');
        }
        int total = 0;
        for (JsonElement leg : result.legs) {
            JsonElement cost = leg.getAsJsonObject().get("cost");
            if (!cost.isJsonNull()) total += cost.getAsInt();
        }
        result.json.add("legs", result.legs);
        result.json.addProperty("totalCost", total);
        result.json.addProperty("failures", result.failures);
        result.human.append("total cost: ").append(total).append(" ticks, failures: ").append(result.failures).append('\n');
        return result;
    }

    private static List<String> checkExpectations(JsonObject expect, boolean reached, Integer cost,
            List<MatchedTransport> transports) {
        List<String> failed = new ArrayList<>();
        boolean expectReached = expect == null || !expect.has("reachable") || expect.get("reachable").getAsBoolean();
        if (reached != expectReached) {
            failed.add(expectReached ? "expected reachable, was unreached" : "expected unreachable, was reached");
        }
        if (expect == null || !reached) return failed;
        if (expect.has("maxCost") && cost != null && cost > expect.get("maxCost").getAsInt()) {
            failed.add("cost " + cost + " > maxCost " + expect.get("maxCost").getAsInt());
        }
        if (expect.has("uses")) {
            for (JsonElement wanted : expect.getAsJsonArray("uses")) {
                if (transports.stream().noneMatch(t -> matches(t.transport, wanted.getAsString()))) {
                    failed.add("did not use a transport matching \"" + wanted.getAsString() + "\"");
                }
            }
        }
        if (expect.has("avoids")) {
            for (JsonElement unwanted : expect.getAsJsonArray("avoids")) {
                for (MatchedTransport t : transports) {
                    if (matches(t.transport, unwanted.getAsString())) {
                        failed.add("used \"" + t.label() + "\", which matches avoided \"" + unwanted.getAsString() + "\"");
                    }
                }
            }
        }
        if (expect.has("walkOnly") && expect.get("walkOnly").getAsBoolean() && !transports.isEmpty()) {
            failed.add("expected walking only, used " + transports.size() + " transport(s)");
        }
        return failed;
    }

    /**
     * Where an interaction leaves the player: {@code after.position}, or the landing of the one
     * transport from the leg's end tile (or, when the route stopped next to the object, a tile next
     * to it) whose label contains {@code after.transport}.
     */
    private static Integer landing(JsonObject after, int end, List<PathStep> path, PathfinderConfig config,
            List<String> failed) {
        if (after.has("position")) return point(after.get("position"));
        if (!after.has("transport")) return null;
        String wanted = after.get("transport").getAsString();
        BankVisitState bank = path.isEmpty() ? BankVisitState.CARRIED : path.get(path.size() - 1).getBankVisitState();
        Set<Integer> destinations = new LinkedHashSet<>();
        for (Transport transport : config.getTransportsPacked(bank).getOrDefault(end, TransportAvailability.EMPTY_TRANSPORTS)) {
            if (matches(transport, wanted)) destinations.add(transport.getDestination());
        }
        if (destinations.size() == 1) return destinations.iterator().next();
        failed.add(destinations.isEmpty()
            ? "no usable transport matching \"" + wanted + "\" at " + coordinate(end)
            : "several transports matching \"" + wanted + "\" at " + coordinate(end) + "; set after.position");
        return null;
    }

    /** A used transport's varplayer cooldowns start now, e.g. the home teleport's {@code 892@30}. */
    private static void startCooldowns(Transport transport, State state) {
        for (VarRequirement requirement : transport.getVarRequirements()) {
            if (requirement.isVarPlayer() && requirement.getCheckType() == VarCheckType.COOLDOWN_MINUTES) {
                state.varplayers.put(requirement.getId(), (int) Math.floor(state.now));
            }
        }
    }

    private static boolean matches(Transport transport, String text) {
        String needle = text.toLowerCase(Locale.ROOT);
        for (String value : new String[] {transport.getDisplayInfo(), transport.getObjectInfo(),
                transport.getType() == null ? null : transport.getType().name()}) {
            if (value != null && value.toLowerCase(Locale.ROOT).contains(needle)) return true;
        }
        return false;
    }

    /**
     * {@code fresh} is a new account at the start tile: level 1 (10 Hitpoints), no quests, nothing
     * carried, and the plugin's default settings with every requirement checked. Any other name is
     * a canonical profile or preset.
     */
    static Profile profile(String name) {
        if (!name.equals("fresh")) return Profiles.get(name);
        return new Profile() {
            @Override public String name() { return "fresh"; }
            @Override public Setup setup(ProfileContext context) {
                Account.Builder account = Account.builder()
                    .defaultLevel(1).level(Skill.HITPOINTS, 10).totalLevel(32)
                    .defaultQuestState(QuestState.NOT_STARTED)
                    .inventoryContainer().equipmentContainer().bankContainer()
                    .location(WorldPointUtil.unpackWorldX(context.start), WorldPointUtil.unpackWorldY(context.start),
                        WorldPointUtil.unpackWorldPlane(context.start));
                PluginSettings settings = new PluginSettings();
                settings.setBypassVarbitChecks(false);
                settings.setBypassVarPlayerChecks(false);
                return new Setup(account, settings);
            }
        };
    }

    /** {@code {"useTeleportationSpells": false, ...}}: each key is a {@code PluginSettings} setter. */
    private static List<Consumer<PluginSettings>> settings(JsonObject settings) {
        List<Consumer<PluginSettings>> overrides = new ArrayList<>();
        if (settings == null) return overrides;
        for (Map.Entry<String, JsonElement> entry : settings.entrySet()) {
            String setter = "set" + Character.toUpperCase(entry.getKey().charAt(0)) + entry.getKey().substring(1);
            Method method = null;
            for (Method candidate : PluginSettings.class.getMethods()) {
                if (candidate.getName().equals(setter) && candidate.getParameterCount() == 1) method = candidate;
            }
            if (method == null) throw new IllegalArgumentException("unknown setting: " + entry.getKey());
            Object value = settingValue(method.getParameterTypes()[0], entry.getValue(), entry.getKey());
            Method chosen = method;
            overrides.add(s -> {
                try {
                    chosen.invoke(s, value);
                } catch (ReflectiveOperationException e) {
                    throw new IllegalStateException("cannot apply setting " + entry.getKey(), e);
                }
            });
        }
        return overrides;
    }

    @SuppressWarnings({"unchecked", "rawtypes"})
    private static Object settingValue(Class<?> type, JsonElement value, String key) {
        if (type == boolean.class) return value.getAsBoolean();
        if (type == int.class) return value.getAsInt();
        if (type == String.class) return value.getAsString();
        if (type.isEnum()) return Enum.valueOf((Class<Enum>) type, value.getAsString());
        throw new IllegalArgumentException("setting " + key + " has unsupported type " + type.getSimpleName());
    }

    /** The account facts an itinerary carries from step to step. */
    static final class State {
        final Map<Skill, Integer> levels = new LinkedHashMap<>();
        final Map<Quest, QuestState> quests = new LinkedHashMap<>();
        final Map<Diary, Diary.Tier> diaries = new LinkedHashMap<>();
        final Set<Unlock> unlocks = new LinkedHashSet<>();
        final Set<Unlock> locks = new LinkedHashSet<>();
        final Map<Integer, Integer> varbits = new LinkedHashMap<>();
        final Map<Integer, Integer> varplayers = new LinkedHashMap<>();
        final Map<Integer, Integer> inventory = new LinkedHashMap<>();
        final Map<Integer, Integer> equipment = new LinkedHashMap<>();
        final Map<Integer, Integer> bank = new LinkedHashMap<>();
        double now;

        State copy() {
            State copy = new State();
            copy.levels.putAll(levels);
            copy.quests.putAll(quests);
            copy.diaries.putAll(diaries);
            copy.unlocks.addAll(unlocks);
            copy.locks.addAll(locks);
            copy.varbits.putAll(varbits);
            copy.varplayers.putAll(varplayers);
            copy.inventory.putAll(inventory);
            copy.equipment.putAll(equipment);
            copy.bank.putAll(bank);
            copy.now = now;
            return copy;
        }

        /**
         * Applies an {@code account} block, or an {@code after} block ({@code delta}): there, item
         * quantities add to what is held (negative removes) and everything else replaces.
         */
        void apply(JsonObject block, boolean delta) {
            for (Map.Entry<String, JsonElement> entry : block.entrySet()) {
                JsonElement value = entry.getValue();
                switch (entry.getKey()) {
                    case "levels":
                        for (Map.Entry<String, JsonElement> level : value.getAsJsonObject().entrySet()) {
                            levels.put(Skill.valueOf(level.getKey().toUpperCase(Locale.ROOT)), level.getValue().getAsInt());
                        }
                        break;
                    case "quests":
                        for (Map.Entry<String, JsonElement> quest : value.getAsJsonObject().entrySet()) {
                            quests.put(Quest.valueOf(quest.getKey()), QuestState.valueOf(quest.getValue().getAsString()));
                        }
                        break;
                    case "diaries":
                        for (Map.Entry<String, JsonElement> diary : value.getAsJsonObject().entrySet()) {
                            diaries.put(Diary.valueOf(diary.getKey()), Diary.Tier.valueOf(diary.getValue().getAsString()));
                        }
                        break;
                    case "unlock":
                        for (JsonElement unlock : value.getAsJsonArray()) {
                            Unlock u = Unlock.valueOf(unlock.getAsString());
                            unlocks.add(u);
                            locks.remove(u);
                        }
                        break;
                    case "lock":
                        for (JsonElement lock : value.getAsJsonArray()) {
                            Unlock u = Unlock.valueOf(lock.getAsString());
                            locks.add(u);
                            unlocks.remove(u);
                        }
                        break;
                    case "varbits": ids(value, VarbitID.class, varbits, false); break;
                    case "varplayers": ids(value, VarPlayerID.class, varplayers, false); break;
                    case "inventory": ids(value, ItemID.class, inventory, delta); break;
                    case "equipment": ids(value, ItemID.class, equipment, delta); break;
                    case "bank": ids(value, ItemID.class, bank, delta); break;
                    case "minutesElapsed": now += value.getAsDouble(); break;
                    case "varplayerUsedMinutesAgo":
                        // A varplayer cooldown (TSV "id@minutes") last started this many minutes ago.
                        for (Map.Entry<String, JsonElement> used : value.getAsJsonObject().entrySet()) {
                            varplayers.put(resolve(VarPlayerID.class, used.getKey()),
                                (int) Math.floor(now - used.getValue().getAsDouble()));
                        }
                        break;
                    case "transport": case "position": case "note": break; // handled by the runner
                    default: throw new IllegalArgumentException("unknown account field: " + entry.getKey());
                }
            }
        }

        void applyTo(Account.Builder account) {
            levels.forEach(account::level);
            quests.forEach(account::quest);
            diaries.forEach(account::diary);
            if (!unlocks.isEmpty()) account.unlock(unlocks.toArray(new Unlock[0]));
            if (!locks.isEmpty()) account.lock(locks.toArray(new Unlock[0]));
            inventory.forEach((id, quantity) -> { if (quantity > 0) account.inventory(id, quantity); });
            equipment.forEach((id, quantity) -> { if (quantity > 0) account.equipment(id, quantity); });
            bank.forEach((id, quantity) -> { if (quantity > 0) account.bank(id, quantity); });
            account.nowMinutes((long) Math.floor(now));
            varbits.forEach(account::varbit);
            varplayers.forEach(account::varplayer);
        }

        /** The state a leg ran with, for the report. */
        Map<String, Object> describe() {
            Map<String, Object> description = new LinkedHashMap<>();
            if (!levels.isEmpty()) description.put("levels", levels);
            if (!quests.isEmpty()) description.put("quests", quests);
            if (!diaries.isEmpty()) description.put("diaries", diaries);
            if (!unlocks.isEmpty()) description.put("unlock", unlocks);
            if (!locks.isEmpty()) description.put("lock", locks);
            if (!varbits.isEmpty()) description.put("varbits", new LinkedHashMap<>(varbits));
            if (!varplayers.isEmpty()) description.put("varplayers", new LinkedHashMap<>(varplayers));
            if (!inventory.isEmpty()) description.put("inventory", new LinkedHashMap<>(inventory));
            if (!equipment.isEmpty()) description.put("equipment", new LinkedHashMap<>(equipment));
            if (!bank.isEmpty()) description.put("bank", new LinkedHashMap<>(bank));
            description.put("nowMinutes", now);
            return description;
        }

        /** Keys are numbers or {@code gameval} constant names ({@code "BUCKET_EMPTY"}). */
        private static void ids(JsonElement value, Class<?> gameval, Map<Integer, Integer> into, boolean delta) {
            for (Map.Entry<String, JsonElement> entry : value.getAsJsonObject().entrySet()) {
                int id = resolve(gameval, entry.getKey());
                int amount = entry.getValue().getAsInt();
                if (delta) {
                    int next = into.getOrDefault(id, 0) + amount;
                    if (next < 0) throw new IllegalArgumentException("removes more " + entry.getKey() + " than held");
                    if (next == 0) into.remove(id); else into.put(id, next);
                } else {
                    into.put(id, amount);
                }
            }
        }
    }

    static int resolve(Class<?> gameval, String key) {
        if (key.matches("-?\\d+")) return Integer.parseInt(key);
        try {
            Field field = gameval.getField(key);
            return field.getInt(null);
        } catch (ReflectiveOperationException e) {
            throw new IllegalArgumentException("unknown " + gameval.getSimpleName() + " name: " + key);
        }
    }

    private static List<String> diff(JsonArray expected, JsonArray actual) {
        List<String> diffs = new ArrayList<>();
        int n = Math.max(expected.size(), actual.size());
        for (int i = 0; i < n; i++) {
            if (i >= expected.size()) {
                diffs.add("new leg " + actual.get(i));
                continue;
            }
            if (i >= actual.size()) {
                diffs.add("missing leg " + expected.get(i));
                continue;
            }
            JsonObject e = expected.get(i).getAsJsonObject();
            JsonObject a = actual.get(i).getAsJsonObject();
            for (String key : a.keySet()) {
                if (!a.get(key).equals(e.get(key))) {
                    diffs.add(a.get("step").getAsString() + "." + key + ": " + e.get(key) + " -> " + a.get(key));
                }
            }
        }
        return diffs;
    }

    private static JsonElement required(JsonObject object, String key) {
        if (!object.has(key)) throw new IllegalArgumentException("missing field: " + key);
        return object.get(key);
    }

    private static String string(JsonObject object, String key, String fallback) {
        return object.has(key) && !object.get(key).isJsonNull() ? object.get(key).getAsString() : fallback;
    }

    /** {@code [x, y, plane]} or {@code "x/y/plane"}. */
    static int point(JsonElement value) {
        int x, y, plane;
        if (value.isJsonArray()) {
            JsonArray array = value.getAsJsonArray();
            x = array.get(0).getAsInt();
            y = array.get(1).getAsInt();
            plane = array.get(2).getAsInt();
        } else {
            String[] parts = value.getAsString().split("[/,\\s]+");
            x = Integer.parseInt(parts[0]);
            y = Integer.parseInt(parts[1]);
            plane = Integer.parseInt(parts[2]);
        }
        return WorldPointUtil.packWorldPoint(x, y, plane);
    }

    static String coordinate(int packed) {
        return WorldPointUtil.unpackWorldX(packed) + "/" + WorldPointUtil.unpackWorldY(packed) + "/"
            + WorldPointUtil.unpackWorldPlane(packed);
    }
}
