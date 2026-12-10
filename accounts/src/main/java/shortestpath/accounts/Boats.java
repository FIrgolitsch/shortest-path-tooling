package shortestpath.accounts;

import java.util.Collections;
import java.util.EnumSet;
import java.util.Map;
import java.util.Set;

/**
 * The boats an account owns, where they can be boarded and what they are fitted with, declared rather than derived:
 * owning a boat is not a Sailing level. The router sails them only where {@link #moored} allows, and into the
 * restricted sea areas only as {@link #fitted} says.
 */
public final class Boats {
    public enum Kind { RAFT, SKIFF, SLOOP }

    /**
     * The hulls, by the Sailing level each needs (the cache's sailing hull table), and the base speed each gives in
     * tiles per tick.
     */
    public enum Hull {
        WOODEN(1, 1.5), OAK(20, 1.5), TEAK(31, 2.0), MAHOGANY(48, 2.0), CAMPHOR(67, 2.5), IRONWOOD(81, 2.5),
        ROSEWOOD(93, 3.0);

        private final int sailingLevel;
        private final double speed;

        Hull(int sailingLevel, double speed) {
            this.sailingLevel = sailingLevel;
            this.speed = speed;
        }

        public int sailingLevel() { return sailingLevel; }
        /** Base speed in tiles per tick. */
        public double speed() { return speed; }
    }

    public enum Moored {
        /** Where the boats are is not known, so none is boarded on foot. */
        UNKNOWN,
        /**
         * Each boat is taken to be at whichever mooring a route boards at: an assumption for benchmark accounts,
         * whose boat positions are not modelled.
         */
        EVERY_MOORING,
        /** Each boat at its own dock ({@link #dock}), and brought elsewhere only by a shipwright or Summon Boat. */
        AT_DOCKS
    }

    /** The parts the boats have for the restricted sea areas (Tempor Tantrum, fetid, crystal-flecked, kelp, icy). */
    public enum Fitted {
        /** None: they keep to open water. */
        NONE,
        /**
         * The best the account's Sailing and Construction levels can build: an assumption for benchmark accounts,
         * whose boats' parts are not modelled.
         */
        BEST_FOR_LEVELS,
        /** Every part, so only a boat's hull limits where it goes: as the plugin takes the boat a player is on. */
        ALL
    }

    /**
     * The game's teleport focus values: a basic focus lets Summon Boat bring a boat to the player's mooring, a greater
     * one also lets the player teleport to it.
     */
    public static final int NO_FOCUS = 0, BASIC_FOCUS = 1, GREATER_FOCUS = 2;

    /** Each kind's price, a share of which is a shipwright's fee to recover it (OSRS Wiki 'Shipwright'). */
    private static final Map<Kind, Integer> PRICES = Map.of(Kind.RAFT, 1_000, Kind.SKIFF, 15_000, Kind.SLOOP, 200_000);

    /** No boats. */
    public static final Boats NONE = new Boats(EnumSet.noneOf(Kind.class), Moored.UNKNOWN, Fitted.NONE, Hull.WOODEN, 0,
        null, -1, Map.of(), NO_FOCUS);

    /** The boats' speed when none is declared, in tiles per tick: the plugin's estimate of a base speed. */
    public static final double ESTIMATED_SPEED = 2.0;

    private final Set<Kind> owned;
    private final Moored moored;
    private final Fitted fitted;
    private final Hull hull;
    private final double speed;
    private final Kind aboard;
    private final int aboardTile;
    private final Map<Kind, Integer> docks;
    private final int focus;

    private Boats(Set<Kind> owned, Moored moored, Fitted fitted, Hull hull, double speed, Kind aboard, int aboardTile,
            Map<Kind, Integer> docks, int focus) {
        this.owned = Collections.unmodifiableSet(owned.isEmpty() ? EnumSet.noneOf(Kind.class) : EnumSet.copyOf(owned));
        this.moored = moored;
        this.fitted = fitted;
        this.hull = hull;
        this.speed = speed;
        this.aboard = aboard;
        this.aboardTile = aboardTile;
        this.docks = Map.copyOf(docks);
        this.focus = focus;
    }

    /** {@code kinds}, each at every mooring, at the estimated speed, with no parts for the restricted areas. */
    public static Boats atEveryMooring(Kind... kinds) {
        return new Boats(Set.of(kinds), Moored.EVERY_MOORING, Fitted.NONE, Hull.WOODEN, ESTIMATED_SPEED, null, -1,
            Map.of(), NO_FOCUS);
    }

    /**
     * One boat of each kind in {@code docks}, moored at the dock with that game id (the plugin's moorings.tsv Dock
     * column), at the estimated speed, with no parts for the restricted areas and no teleport focus.
     */
    public static Boats atDocks(Map<Kind, Integer> docks) {
        return new Boats(docks.keySet(), Moored.AT_DOCKS, Fitted.NONE, Hull.WOODEN, ESTIMATED_SPEED, null, -1, docks,
            NO_FOCUS);
    }

    /**
     * Aboard a {@code kind} at sea on {@code tile} (packed), sailing at {@code speed} tiles per tick, as the plugin
     * sees a player at the helm: the only boat, and no other boarded on the way. Like the plugin, it is taken to have
     * every part.
     */
    public static Boats aboard(Kind kind, double speed, int tile) {
        return new Boats(EnumSet.noneOf(Kind.class), Moored.UNKNOWN, Fitted.ALL, Hull.WOODEN, speed, kind, tile,
            Map.of(), NO_FOCUS);
    }

    /**
     * These boats with the player aboard their {@code kind} at sea on {@code tile} (packed), as the plugin sees a player
     * at the helm of one of their own boats: the others stay where they are moored.
     */
    public Boats boardedAt(Kind kind, int tile) {
        Set<Kind> others = EnumSet.noneOf(Kind.class);
        others.addAll(owned);
        others.remove(kind);
        return new Boats(others, moored, fitted, hull, speed, kind, tile, docks, focus);
    }

    /** These boats with {@code hull}, sailing at its base speed. */
    public Boats hull(Hull value) {
        return new Boats(owned, moored, fitted, value, value.speed(), aboard, aboardTile, docks, focus);
    }

    /** These boats with {@code fitted} parts. */
    public Boats fitted(Fitted value) {
        return new Boats(owned, moored, value, hull, speed, aboard, aboardTile, docks, focus);
    }

    /** These boats, each with the teleport focus {@code value}: {@link #NO_FOCUS}, {@link #BASIC_FOCUS} or {@link #GREATER_FOCUS}. */
    public Boats focus(int value) {
        return new Boats(owned, moored, fitted, hull, speed, aboard, aboardTile, docks, value);
    }

    public Set<Kind> owned() { return owned; }
    public Moored moored() { return moored; }
    /** The parts the boats have for the restricted sea areas. */
    public Fitted fitted() { return fitted; }
    /** Base speed in tiles per tick. */
    public double speed() { return speed; }
    /** The boat the player is aboard, or {@code null} on foot. */
    public Kind aboard() { return aboard; }
    /** Where the boat aboard is (packed); meaningless on foot. */
    public int aboardTile() { return aboardTile; }
    /** The game id of the dock {@code kind}'s boat is moored at, or -1 unless {@link Moored#AT_DOCKS}. */
    public int dock(Kind kind) { return docks.getOrDefault(kind, -1); }
    /** The teleport focus on every boat. */
    public int focus() { return focus; }

    /**
     * What a shipwright charges to bring {@code kind}'s boat to their mooring: a quarter of its price with a wooden
     * hull, and 1.25% of its price more for each better hull (OSRS Wiki 'Shipwright', Boat And Recovery Costs).
     */
    public int recoveryFee(Kind kind) {
        return PRICES.get(kind) * (200 + 10 * hull.ordinal()) / 800;
    }
}
