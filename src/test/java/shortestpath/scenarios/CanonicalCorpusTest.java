package shortestpath.scenarios;

import static org.junit.Assert.assertTrue;

import java.io.IOException;
import java.util.HashSet;
import java.util.Set;
import org.junit.Test;
import shortestpath.WorldPointUtil;
import shortestpath.accounts.canonical.CanonicalAccounts;

/** The canonical routes in {@code corpus/corpus/routes-v1.json}. */
public class CanonicalCorpusTest {
    private static final Set<String> TIERS = Set.of("smoke", "standard", "full");
    /**
     * The sailing tiers, each kept out of the others: hand-picked sailing routes, and routes the scripts write to every
     * sea-charting spot at sea (sea_target_routes.py), from each aboard (aboard_start_routes.py) and between pairs of
     * them (sea_to_sea_routes.py). See the README's sailing benchmarks.
     */
    private static final Set<String> SAILING = Set.of("sailing", "sailing-sea", "sailing-aboard", "sailing-sea-to-sea",
        "sailing-aboard-to-mooring");

    @Test
    public void routesAreWellFormed() throws IOException {
        Set<String> ids = new HashSet<>();
        for (Route route : CanonicalCorpus.routes(CanonicalCorpus.dir())) {
            String id = route.getId();
            assertTrue("route IDs must be unique: " + id, ids.add(id));
            assertTrue(id + ": has a start", route.getStart() != WorldPointUtil.UNDEFINED);
            assertTrue(id + ": invalid tiers " + route.getTiers(),
                route.getTiers().size() == 1 && SAILING.containsAll(route.getTiers())
                    || route.getTiers().contains("full") && TIERS.containsAll(route.getTiers()));
            assertTrue(id + ": invalid negative profiles " + route.getNegativeProfiles(),
                CanonicalAccounts.NAMES.containsAll(route.getNegativeProfiles()));
        }
    }
}
