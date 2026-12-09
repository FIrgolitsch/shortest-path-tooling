package shortestpath.pathfinder.sailing;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.DataOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.SortedMap;
import java.util.TreeMap;
import java.util.TreeSet;
import java.util.zip.ZipEntry;
import java.util.zip.ZipInputStream;
import java.util.zip.ZipOutputStream;
import static net.runelite.api.Constants.REGION_SIZE;
import shortestpath.WorldPointUtil;
import shortestpath.pathfinder.CollisionMap;
import shortestpath.pathfinder.IntDeque;
import shortestpath.pathfinder.SplitFlagMap;
import shortestpath.sailing.SeaArea;

/**
 * Finds the sea and writes the collision map's sailing layer ({@link SeaFlags#LAYER}). The sea is every tile of sea
 * water, from the dumper's {@value #DUMPER_LAYER} layer (the floor textures), reachable by open tile edges from the
 * water within a few tiles of a berth. The collision flags alone can't tell water from land, as open sea is as
 * walkable as a beach.
 */
final class SailingLayerBuilder
{
	/** The collision map's layer of sea water the dumper writes, from the floor textures. */
	private static final String DUMPER_LAYER = "sea";
	/** That layer's entry naming its numbers: a line per number, {@value #OPEN} or a {@link SeaArea}. */
	private static final String LEGEND = "legend", OPEN = "OPEN";
	// The formats of a region in a tile layer: see the plugin's TileLayer
	private static final int UNIFORM = 0, PALETTE = 1, FULL = 2, MOST_IN_PALETTE = 255;

	private static final int REGION_SHIFT = Integer.numberOfTrailingZeros(REGION_SIZE);
	private static final int REGION_MASK = REGION_SIZE - 1;
	private static final int TILES = REGION_SIZE * REGION_SIZE;
	// How far around a berth the water starts, in tiles: the berth and the jetty can stand between them
	private static final int BERTH_REACH = 3;
	// Entries' times, so the same layers make the same zip
	private static final long ENTRY_TIME = 315532800000L;

	private SailingLayerBuilder()
	{
	}

	/** The sea of the collision map {@code flags}: each sea tile's area code ({@link SeaFlags#areaCode}), by packed tile. */
	static Map<Integer, Integer> sea(SplitFlagMap flags, List<SailingMooring> moorings)
	{
		Map<Integer, Integer> water = water(flags.layers(DUMPER_LAYER));
		Map<Integer, Integer> sea = new HashMap<>();
		for (int tile : flood(new CollisionMap(flags), water, moorings)) sea.put(tile, water.get(tile));
		return sea;
	}

	/** A tile layer of {@code numbers}, by packed plane-0 tile, as the plugin's {@code TileLayer} reads it. */
	static byte[] tileLayer(Map<Integer, Integer> numbers) throws IOException
	{
		SortedMap<Integer, int[]> byRegion = new TreeMap<>();
		for (Map.Entry<Integer, Integer> tile : numbers.entrySet())
		{
			if (tile.getValue() == 0) continue;
			int x = WorldPointUtil.unpackWorldX(tile.getKey()), y = WorldPointUtil.unpackWorldY(tile.getKey());
			byRegion.computeIfAbsent((x >> REGION_SHIFT) << 16 | (y >> REGION_SHIFT), k -> new int[TILES])
				[(y & REGION_MASK) << REGION_SHIFT | (x & REGION_MASK)] = tile.getValue();
		}
		ByteArrayOutputStream bytes = new ByteArrayOutputStream();
		try (DataOutputStream out = new DataOutputStream(bytes))
		{
			writeTileLayer(out, byRegion);
		}
		return bytes.toByteArray();
	}

	// Writes the numbers of each region's tiles, by its coordinates (x << 16 | y), each in the smallest format it fits
	private static void writeTileLayer(DataOutputStream out, SortedMap<Integer, int[]> regions) throws IOException
	{
		out.writeInt(regions.size());
		for (Map.Entry<Integer, int[]> region : regions.entrySet())
		{
			out.writeShort(region.getKey() >>> 16);
			out.writeShort(region.getKey() & 0xFFFF);
			int[] numbers = region.getValue();
			TreeSet<Integer> distinct = new TreeSet<>();
			for (int number : numbers) if (number != 0) distinct.add(number);
			if (distinct.size() <= 1)
			{
				out.writeByte(UNIFORM);
				out.writeInt(distinct.isEmpty() ? 0 : distinct.first());
				byte[] bits = new byte[TILES / Byte.SIZE];
				for (int index = 0; index < TILES; index++) if (numbers[index] != 0) bits[index >>> 3] |= 1 << (index & 7);
				out.write(bits);
			}
			else if (distinct.size() <= MOST_IN_PALETTE)
			{
				out.writeByte(PALETTE);
				out.writeByte(distinct.size());
				Integer[] palette = distinct.toArray(new Integer[0]);
				for (int number : palette) out.writeInt(number);
				for (int number : numbers) out.writeByte(number == 0 ? 0 : Arrays.binarySearch(palette, number) + 1);
			}
			else
			{
				out.writeByte(FULL);
				for (int number : numbers) out.writeInt(number);
			}
		}
	}

	/**
	 * {@code zip} with its sailing layer replaced by {@code layer}: the entries in name order, with fixed times, so the
	 * same contents make the same bytes.
	 */
	static byte[] withLayer(byte[] zip, SortedMap<String, byte[]> layer) throws IOException
	{
		SortedMap<String, byte[]> entries = new TreeMap<>();
		try (ZipInputStream in = new ZipInputStream(new ByteArrayInputStream(zip)))
		{
			ZipEntry entry;
			while ((entry = in.getNextEntry()) != null)
			{
				if (entry.isDirectory() || entry.getName().startsWith(SeaFlags.LAYER + "/")) continue;
				entries.put(entry.getName(), in.readAllBytes());
			}
		}
		for (Map.Entry<String, byte[]> entry : layer.entrySet())
			entries.put(SeaFlags.LAYER + "/" + entry.getKey(), entry.getValue());
		ByteArrayOutputStream bytes = new ByteArrayOutputStream();
		try (ZipOutputStream out = new ZipOutputStream(bytes))
		{
			for (Map.Entry<String, byte[]> entry : entries.entrySet())
			{
				ZipEntry written = new ZipEntry(entry.getKey());
				written.setTime(ENTRY_TIME);
				out.putNextEntry(written);
				out.write(entry.getValue());
				out.closeEntry();
			}
		}
		return bytes.toByteArray();
	}

	// The dumper's layer as each sea water tile's area code (SeaFlags.areaCode), by packed plane-0 tile
	private static Map<Integer, Integer> water(Map<String, byte[]> layer)
	{
		byte[] legend = layer.get(LEGEND);
		if (legend == null) throw new IllegalStateException("the collision map has no sea layer");
		int[] codes = new int[256];
		for (String line : new String(legend, StandardCharsets.UTF_8).split("\n"))
		{
			if (line.isBlank()) continue;
			String[] fields = line.split("\t");
			String name = fields[1].trim();
			codes[Integer.parseInt(fields[0].trim())] = SeaFlags.areaCode(name.equals(OPEN) ? null
				: SeaArea.valueOf(name));
		}
		Map<Integer, Integer> water = new HashMap<>();
		for (Map.Entry<String, byte[]> region : layer.entrySet())
		{
			if (region.getKey().equals(LEGEND)) continue;
			String[] name = region.getKey().split("_");
			int baseX = Integer.parseInt(name[0]) << REGION_SHIFT, baseY = Integer.parseInt(name[1]) << REGION_SHIFT;
			byte[] bytes = region.getValue();
			for (int i = 0; i < bytes.length; i++)
			{
				int code = codes[bytes[i] & 0xFF];
				if (code != 0) water.put(WorldPointUtil.packWorldPoint(baseX + (i & REGION_MASK), baseY + (i >> REGION_SHIFT), 0), code);
			}
		}
		return water;
	}

	// The sea: every water tile reachable by open edges between water tiles from the water round a berth, sorted
	private static int[] flood(CollisionMap map, Map<Integer, Integer> water, List<SailingMooring> moorings)
	{
		Set<Integer> sea = new HashSet<>();
		IntDeque queue = new IntDeque(4096);
		for (SailingMooring mooring : moorings)
		{
			int berth = mooring.berthTile();
			int x = WorldPointUtil.unpackWorldX(berth), y = WorldPointUtil.unpackWorldY(berth);
			int plane = WorldPointUtil.unpackWorldPlane(berth);
			for (int dy = -BERTH_REACH; dy <= BERTH_REACH; dy++)
			{
				for (int dx = -BERTH_REACH; dx <= BERTH_REACH; dx++)
				{
					int tile = WorldPointUtil.packWorldPoint(x + dx, y + dy, plane);
					if (map.isBlocked(x + dx, y + dy, plane) || !water.containsKey(tile) || !sea.add(tile)) continue;
					queue.addLast(tile);
					while (!queue.isEmpty())
					{
						int next = queue.pollFirst();
						int tx = WorldPointUtil.unpackWorldX(next), ty = WorldPointUtil.unpackWorldY(next);
						int tz = WorldPointUtil.unpackWorldPlane(next);
						if (map.w(tx, ty, tz)) add(water, sea, queue, tx - 1, ty, tz);
						if (map.e(tx, ty, tz)) add(water, sea, queue, tx + 1, ty, tz);
						if (map.s(tx, ty, tz)) add(water, sea, queue, tx, ty - 1, tz);
						if (map.n(tx, ty, tz)) add(water, sea, queue, tx, ty + 1, tz);
					}
				}
			}
		}
		int[] tiles = sea.stream().mapToInt(Integer::intValue).toArray();
		Arrays.sort(tiles);
		for (int tile : tiles)
		{
			if (WorldPointUtil.unpackWorldPlane(tile) != 0) throw new IllegalStateException("sea off plane 0 at " + tile);
		}
		return tiles;
	}

	private static void add(Map<Integer, Integer> water, Set<Integer> sea, IntDeque queue, int x, int y, int z)
	{
		int tile = WorldPointUtil.packWorldPoint(x, y, z);
		if (water.containsKey(tile) && sea.add(tile)) queue.addLast(tile);
	}
}
