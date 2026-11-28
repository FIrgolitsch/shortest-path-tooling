package shortestpath.route;

import static org.junit.Assert.assertEquals;

import com.google.gson.JsonObject;
import com.google.gson.JsonParser;
import org.junit.Test;
import shortestpath.candidates.PluginWalking;
import shortestpath.candidates.Walking;
import shortestpath.pathfinder.CollisionMap;
import shortestpath.pathfinder.PluginResources;
import shortestpath.pathfinder.TargetReachability;
import shortestpath.pathfinder.astar.RoutingStaticBuilder;
import shortestpath.transport.ResourceLoader;

public class QuestPointCheckTest {
    @Test
    public void classifiesStepPoints() {
        // Lumbridge spawn (walkable), the mill flour bin (blocked, snaps), Quest Helper's
        // Professor Oddenstein (in the wall east of Draynor Manor's top floor) and a tile with no map.
        JsonObject dump = JsonParser.parseString("{\"quests\": [{\"quest\": \"Q\", \"steps\": {"
            + "\"spawn\": {\"class\": \"DetailedQuestStep\", \"point\": [3222, 3218, 0]},"
            + "\"bin\": {\"class\": \"ObjectStep\", \"point\": [3166, 3306, 0]},"
            + "\"oddenstein\": {\"class\": \"NpcStep\", \"point\": [3116, 3364, 2]},"
            + "\"void\": {\"class\": \"NpcStep\", \"point\": [6400, 6400, 0]},"
            + "\"dialog\": {\"class\": \"DetailedQuestStep\", \"point\": null}}}]}").getAsJsonObject();
        CollisionMap map = new CollisionMap(PluginResources.map());
        Walking walking = PluginWalking.of(RoutingStaticBuilder.walkingGraph(map, ResourceLoader.transports()));
        TargetReachability reachability = new TargetReachability(map, walking, PluginResources.transports(),
            TargetReachability.DEFAULT_UNREACHABLE_DISTANCE);

        JsonObject report = QuestPointCheck.check(dump, reachability, QuestPointCheck.mappedSquares(walking), walking);

        JsonObject verdicts = report.getAsJsonObject("stepsByVerdict");
        assertEquals(1, verdicts.get("ON_TARGET").getAsInt());
        assertEquals(1, verdicts.get("SNAPPED").getAsInt());
        assertEquals(1, verdicts.get("UNREACHABLE").getAsInt());
        assertEquals(1, verdicts.get("NO_MAP").getAsInt());
        assertEquals(2, report.getAsJsonArray("failures").size());
    }
}
