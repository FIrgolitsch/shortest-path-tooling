package shortestpath.pathfinder.sailing;

import java.io.ByteArrayOutputStream;
import java.io.DataOutputStream;
import java.io.IOException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Comparator;
import java.util.EnumSet;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.stream.Collectors;
import shortestpath.WorldPointUtil;
import shortestpath.pathfinder.CollisionMap;
import shortestpath.sailing.BoatSpeed;
import shortestpath.sailing.SeaArea;

/**
 * Builds the sailing layer's {@link SailingLegs}: for each boat kind, every leg from one mooring to another, sailed by
 * the plugin's {@link SteeredSearch} on the layer's {@link SeaFlags} at the fastest hull speed, from where the boat
 * casts off until it is in docking range, guided by a {@link SeaFlood} from the docking box.
 * <p>
 * Sets of parts are tried largest first. A set gets its own search only when no leg found for a larger set keeps to
 * the areas it allows; otherwise that leg is also its cheapest, since every path open to the smaller set was open to
 * the larger one. When a set's boat cannot make the trip, no smaller set's can.
 */
final class SailingLegsBuilder
{
	/** The most tiles a leg's search may number before it gives up. */
	private static final int MAX_TILES = 400_000;

	/** A leg, and the restricted areas it crosses, a bit per {@link SeaArea}. */
	private static final class Built
	{
		final SailingMooring from, to;
		final SteeredSearch.Path path;
		final int areas;

		Built(SailingMooring from, SailingMooring to, SteeredSearch.Path path, int areas)
		{
			this.from = from;
			this.to = to;
			this.path = path;
			this.areas = areas;
		}
	}

	private SailingLegsBuilder()
	{
	}

	/** The legs between {@code moorings}, sailed on {@code flags}, in the format of {@link SailingLegs}. */
	static byte[] build(CollisionMap map, SeaFlags flags, List<SailingMooring> moorings, int threads) throws Exception
	{
		ByteArrayOutputStream bytes = new ByteArrayOutputStream();
		DataOutputStream out = new DataOutputStream(bytes);
		out.writeByte(SailingVessel.Kind.values().length);
		ExecutorService pool = Executors.newFixedThreadPool(threads);
		try
		{
			for (SailingVessel.Kind kind : SailingVessel.Kind.values())
			{
				long started = System.nanoTime();
				SailingVessel boat = SailingVessel.of(kind, BoatSpeed.FASTEST);
				List<SailingMooring> fit = moorings.stream().filter(m -> m.fits(boat)).collect(Collectors.toList());
				List<Future<List<Built>>> tasks = new ArrayList<>();
				for (SailingMooring to : fit) tasks.add(pool.submit(() -> into(map, flags, boat, fit, to)));
				List<Built> legs = new ArrayList<>();
				for (Future<List<Built>> task : tasks) legs.addAll(task.get());
				out.writeByte(kind.ordinal());
				out.writeInt(legs.size());
				for (Built leg : legs) write(out, leg);
				long pairs = legs.stream().map(b -> b.from.id() << 8 | b.to.id()).distinct().count();
				System.err.printf("%s: %d legs between %d pairs of moorings at %.1f s%n", kind, legs.size(), pairs,
					(System.nanoTime() - started) / 1e9);
			}
		}
		finally
		{
			pool.shutdownNow();
		}
		out.flush();
		return bytes.toByteArray();
	}

	// Every leg into `to` from each other mooring in `fit`, for each set of parts that needs its own
	private static List<Built> into(CollisionMap map, SeaFlags flags, SailingVessel boat, List<SailingMooring> fit,
		SailingMooring to)
	{
		// Each origin's leg by the set of parts it was found for, null where that set's boat can't get there
		Map<SailingMooring, Map<Integer, Built>> found = new HashMap<>();
		List<Built> legs = new ArrayList<>();
		for (int parts : partSets(boat.kind()))
		{
			SailingVessel vessel = boat.withAreas(areas(parts));
			SeaFlood flood = null;
			SteeredSearch search = null;
			for (SailingMooring from : fit)
			{
				if (from == to) continue;
				Map<Integer, Built> known = found.computeIfAbsent(from, k -> new HashMap<>());
				Built leg = null;
				boolean unreachable = false;
				for (Map.Entry<Integer, Built> larger : known.entrySet())
				{
					if ((larger.getKey() & parts) != parts) continue;
					Built other = larger.getValue();
					if (other == null) unreachable = true;
					else if ((other.areas & ~parts) == 0 && (leg == null || other.path.ticks < leg.path.ticks)) leg = other;
				}
				if (leg == null && !unreachable)
				{
					if (flood == null)
					{
						flood = SeaFlood.from(map, flags, vessel, to.dockingTiles());
						search = new SteeredSearch(map, flags, vessel, SeaGate.NONE);
					}
					SteeredSearch.Path path = sail(flags, vessel, flood, search, from, to);
					if (path != null)
					{
						leg = new Built(from, to, path, areas(flags, path));
						legs.add(leg);
					}
				}
				known.put(parts, leg);
			}
			if (search != null) search.release();
		}
		legs.sort(Comparator.comparingInt((Built b) -> b.from.id()));
		return legs;
	}

	// The leg from where the boat casts off at `from` until it is in docking range of `to`, or null
	private static SteeredSearch.Path sail(SeaFlags flags, SailingVessel vessel, SeaFlood flood, SteeredSearch search,
		SailingMooring from, SailingMooring to)
	{
		int[] castOff = flags.castOff(from, vessel);
		int least = flood.least(castOff);
		if (castOff.length == 0 || least == SeaFlood.UNREACHED) return null;
		int[] anyHeading = new int[castOff.length];
		Arrays.fill(anyHeading, -1);
		return search.sailNear(castOff, anyHeading, new int[castOff.length], flood::at, (tile, h) -> to.inDockingRange(tile),
			SeaFlood.ticks(least), MAX_TILES, () -> false);
	}

	// The sets of parts a kind can fit, as masks of areas, the largest first
	private static List<Integer> partSets(SailingVessel.Kind kind)
	{
		int fittable = 0;
		for (SeaArea area : SeaArea.values()) if (kind.fits(area)) fittable |= 1 << area.ordinal();
		List<Integer> sets = new ArrayList<>();
		for (int parts = fittable; ; parts = (parts - 1) & fittable)
		{
			sets.add(parts);
			if (parts == 0) break;
		}
		sets.sort(Comparator.comparingInt(Integer::bitCount).reversed());
		return sets;
	}

	private static Set<SeaArea> areas(int mask)
	{
		Set<SeaArea> areas = EnumSet.noneOf(SeaArea.class);
		for (SeaArea area : SeaArea.values()) if ((mask & 1 << area.ordinal()) != 0) areas.add(area);
		return areas;
	}

	// The restricted areas the leg's tiles are in, a bit per SeaArea
	private static int areas(SeaFlags flags, SteeredSearch.Path path)
	{
		int mask = 0;
		for (int tile : path.tiles)
		{
			SeaArea area = flags.area(tile);
			if (area != null) mask |= 1 << area.ordinal();
		}
		return mask;
	}

	private static void write(DataOutputStream out, Built b) throws IOException
	{
		SteeredSearch.Path path = b.path;
		out.writeByte(b.from.id());
		out.writeByte(b.to.id());
		out.writeShort(path.ticks);
		out.writeByte(b.areas);
		int berth = b.from.berthTile(), start = path.tiles[0];
		out.writeByte(WorldPointUtil.unpackWorldX(start) - WorldPointUtil.unpackWorldX(berth) + SailingMooring.DOCKING_RANGE);
		out.writeByte(WorldPointUtil.unpackWorldY(start) - WorldPointUtil.unpackWorldY(berth) + SailingMooring.DOCKING_RANGE);
		out.writeByte(path.headings[0]);
		List<Integer> runs = runs(path);
		writeVarint(out, runs.size());
		for (int run : runs) writeVarint(out, run);
	}

	// The leg's moves, merged into runs of one heading at one speed
	private static List<Integer> runs(SteeredSearch.Path path)
	{
		SailingMoves full = SailingMoves.forSpeed(BoatSpeed.tilesPerTick(BoatSpeed.FASTEST));
		SailingMoves moves = full.withSlow();
		List<int[]> runs = new ArrayList<>();
		for (int s = 1; s < path.tiles.length; s++)
		{
			int dx = WorldPointUtil.unpackWorldX(path.tiles[s]) - WorldPointUtil.unpackWorldX(path.tiles[s - 1]);
			int dy = WorldPointUtil.unpackWorldY(path.tiles[s]) - WorldPointUtil.unpackWorldY(path.tiles[s - 1]);
			int heading = path.headings[s], move = -1;
			for (int m = 0; m < moves.size(); m++)
			{
				if (moves.heading(m) == heading && moves.dx(m) == dx && moves.dy(m) == dy)
				{
					move = m;
					break;
				}
			}
			if (move < 0) throw new IllegalStateException("no move " + dx + "," + dy + " heading " + heading);
			boolean slow = move >= full.size();
			int[] last = runs.isEmpty() ? null : runs.get(runs.size() - 1);
			if (last != null && last[0] == heading && (last[1] == 1) == slow) last[2] += moves.ticks(move);
			else runs.add(new int[] {heading, slow ? 1 : 0, moves.ticks(move)});
		}
		return runs.stream().map(r -> SailingLegs.run(r[0], r[1] == 1, r[2])).collect(Collectors.toList());
	}

	private static void writeVarint(DataOutputStream out, int value) throws IOException
	{
		while ((value & ~0x7F) != 0)
		{
			out.writeByte(value & 0x7F | 0x80);
			value >>>= 7;
		}
		out.writeByte(value);
	}
}
