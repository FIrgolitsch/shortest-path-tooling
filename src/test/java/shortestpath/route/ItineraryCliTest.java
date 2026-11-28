package shortestpath.route;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;

import com.google.gson.JsonArray;
import com.google.gson.JsonObject;
import com.google.gson.JsonParser;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import org.junit.Test;
import shortestpath.scenarios.ScenarioRunner;

public class ItineraryCliTest {
    private static final ScenarioRunner RUNNER = new ScenarioRunner(ScenarioRunner.Backend.LEGACY);

    @Test
    public void cooksAssistantMatchesItsSnapshot() throws Exception {
        for (String name : new String[] {"cooks-assistant", "cooks-assistant-home-teleport-cooldown"}) {
            Path path = Paths.get("quests", name + ".json");
            ItineraryCli.Result result = ItineraryCli.replay(read(path), RUNNER);
            assertEquals(name + ":\n" + result.human, 0, result.failures);
            JsonArray expected = JsonParser.parseString(
                Files.readString(ItineraryCli.snapshotPath(path), StandardCharsets.UTF_8)).getAsJsonArray();
            assertEquals(name, expected, result.snapshot());
        }
    }

    @Test
    public void ladderLandingMovesThePlayerUpAFloor() {
        JsonObject itinerary = parse("{\"profile\": \"fresh\", \"start\": [3166, 3302, 0], \"steps\": ["
            + "{\"name\": \"up\", \"target\": [3164, 3307, 0], \"after\": {\"transport\": \"Climb-up Ladder\"}},"
            + "{\"name\": \"hopper\", \"target\": [3166, 3307, 1]}]}");
        ItineraryCli.Result result = ItineraryCli.replay(itinerary, RUNNER);
        assertEquals(result.human.toString(), 0, result.failures);
        JsonObject second = result.legs.get(1).getAsJsonObject();
        assertTrue(second.get("start").getAsString().endsWith("/1"));
    }

    @Test
    public void usingTheHomeTeleportStartsItsCooldown() {
        String leg = "{\"name\": \"%s\", \"target\": [3221, 3218, 0], \"expect\": {\"%s\": [\"Home Teleport\"]},"
            + " \"after\": {\"position\": [3173, 3317, 0]}}";
        JsonObject itinerary = parse("{\"profile\": \"fresh\", \"start\": [3173, 3317, 0], \"steps\": ["
            + String.format(leg, "first", "uses") + "," + String.format(leg, "second", "avoids") + "]}");
        ItineraryCli.Result result = ItineraryCli.replay(itinerary, RUNNER);
        assertEquals(result.human.toString(), 0, result.failures);
    }

    @Test
    public void unmetExpectationsAreFailures() {
        JsonObject itinerary = parse("{\"profile\": \"fresh\", \"start\": [3173, 3317, 0], \"steps\": ["
            + "{\"name\": \"home\", \"target\": [3221, 3218, 0], \"expect\": {\"walkOnly\": true, \"maxCost\": 5}}]}");
        assertEquals(2, ItineraryCli.replay(itinerary, RUNNER).failures);
    }

    private static JsonObject read(Path path) throws Exception {
        return parse(Files.readString(path, StandardCharsets.UTF_8));
    }

    private static JsonObject parse(String json) {
        return JsonParser.parseString(json).getAsJsonObject();
    }
}
