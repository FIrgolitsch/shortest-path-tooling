package shortestpath.pathfinder.sailing;

import java.io.IOException;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import net.runelite.api.Perspective;
import shortestpath.WorldPointUtil;
import shortestpath.pathfinder.CollisionMap;
import shortestpath.sailing.BoatSpeed;
import shortestpath.sailing.SeaArea;

/**
 * Builds the sailing layer's {@link SeaFlags}: per sea tile its area and, per boat kind, whether a boat can be there and
 * whether the tile is wide for it.
 * <p>
 * Both come from the tile's clearance: the distance from its centre to the centre of the nearest tile a boat can't be
 * over (not sea, blocked, or walled on a side, as {@link BoatHull} treats it), computed exactly with Felzenszwalb and
 * Huttenlocher's distance transform. A kind fits where the clearance exceeds its reach plus half a tile's diagonal, or
 * else where its hull is clear facing some heading. A tile is wide for a kind where the hull cannot touch anything from
 * anywhere within half a tile of it. Finally, fit and wide tiles that a boat of the kind with every part cannot sail to
 * from any berth are cleared ({@link #sailedTo}), so the plugin knows at once that a target there is out of reach.
 */
final class SeaFlagsBuilder
{
	/** Half a tile's diagonal: the farthest a point of a tile is from its centre. */
	private static final double HALF_DIAGONAL = Math.sqrt(0.5);
	/** Clearance beyond a kind's reach that makes a tile wide: half a tile's diagonal plus the most a sample strays. */
	private static final double WIDE_MARGIN = HALF_DIAGONAL + 0.96;
	private static final int MARGIN = 16;

	private final CollisionMap map;
	private final int minX, minY, width, height;
	// Each tile's area code, 0 off the sea, and its clearance in tiles, 0 where a boat can't be over it
	private final byte[] area;
	private final float[] clearance;

	private SeaFlagsBuilder(CollisionMap map, Map<Integer, Integer> sea)
	{
		this.map = map;
		int[] box = {Integer.MAX_VALUE, Integer.MAX_VALUE, Integer.MIN_VALUE, Integer.MIN_VALUE};
		for (int tile : sea.keySet())
		{
			int x = WorldPointUtil.unpackWorldX(tile), y = WorldPointUtil.unpackWorldY(tile);
			box[0] = Math.min(box[0], x);
			box[1] = Math.min(box[1], y);
			box[2] = Math.max(box[2], x);
			box[3] = Math.max(box[3], y);
		}
		minX = box[0] - MARGIN;
		minY = box[1] - MARGIN;
		width = box[2] - box[0] + 1 + 2 * MARGIN;
		height = box[3] - box[1] + 1 + 2 * MARGIN;
		area = new byte[width * height];
		clearance = new float[width * height];
		boolean[] free = new boolean[width * height];
		for (Map.Entry<Integer, Integer> tile : sea.entrySet())
		{
			int x = WorldPointUtil.unpackWorldX(tile.getKey()), y = WorldPointUtil.unpackWorldY(tile.getKey());
			int i = (x - minX) + (y - minY) * width;
			area[i] = (byte) (int) tile.getValue();
			free[i] = !blocksBoat(x, y);
		}
		distances(free);
	}

	/**
	 * The flags of the sea {@code sea} (each tile's area code, by packed tile) on {@code map}, as the layer entry
	 * {@link SeaFlags#ENTRY} holds them, made into a layer by {@code layer}.
	 */
	static byte[] build(CollisionMap map, Map<Integer, Integer> sea, List<SailingMooring> moorings, Layer layer) throws IOException
	{
		SeaFlagsBuilder builder = new SeaFlagsBuilder(map, sea);
		int[] numbers = new int[builder.area.length];
		for (SailingVessel.Kind kind : SailingVessel.Kind.values())
		{
			long started = System.nanoTime();
			int fits = builder.addFits(kind, numbers);
			System.err.printf("%s fits %d tiles at %.1f s%n", kind, fits, (System.nanoTime() - started) / 1e9);
		}
		byte[] all = builder.layer(numbers, layer);
		// Then only where a boat of the kind gets to from a berth
		SeaFlags flags = SeaFlags.of(map, all);
		for (SailingVessel.Kind kind : SailingVessel.Kind.values())
		{
			SailingVessel vessel = SailingVessel.of(kind, BoatSpeed.FASTEST).withAreas(SeaArea.ALL);
			List<Integer> berths = new ArrayList<>();
			for (SailingMooring mooring : moorings)
			{
				if (mooring.fits(vessel)) for (int tile : flags.castOff(mooring, vessel)) berths.add(tile);
			}
			boolean[] reached = builder.sailedTo(flags, vessel, berths);
			int bits = 1 << (SeaFlags.FITS_SHIFT + kind.ordinal()) | 1 << (SeaFlags.WIDE_SHIFT + kind.ordinal());
			int cut = 0;
			for (int i = 0; i < numbers.length; i++)
			{
				if ((numbers[i] & bits) == 0 || reached[i]) continue;
				numbers[i] &= ~bits;
				cut++;
			}
			System.err.printf("%s: %d tiles no berth gets to%n", kind, cut);
		}
		return builder.layer(numbers, layer);
	}

	/** Makes a tile layer's bytes from each tile's number, by packed tile. */
	interface Layer
	{
		byte[] of(Map<Integer, Integer> numbers) throws IOException;
	}

	private byte[] layer(int[] numbers, Layer layer) throws IOException
	{
		Map<Integer, Integer> byTile = new HashMap<>();
		for (int i = 0; i < area.length; i++) if (area[i] != 0) byTile.put(tileAt(i), area[i] | numbers[i]);
		return layer.of(byTile);
	}

	// Sets the kind's fits and wide bits in numbers; the count of tiles it fits on
	private int addFits(SailingVessel.Kind kind, int[] numbers)
	{
		BoatHull hull = BoatHull.of(SailingVessel.of(kind, BoatSpeed.FASTEST));
		// The hull is taken larger all round, as BoatHull takes it
		double reach = kind.reach() + BoatHull.MARGIN / (double) Perspective.LOCAL_TILE_SIZE;
		int fits = 1 << (SeaFlags.FITS_SHIFT + kind.ordinal()), wide = 1 << (SeaFlags.WIDE_SHIFT + kind.ordinal()), count = 0;
		for (int i = 0; i < clearance.length; i++)
		{
			if (area[i] == 0 || clearance[i] < 1) continue;
			if (clearance[i] > reach + WIDE_MARGIN) numbers[i] |= wide;
			boolean fit = clearance[i] > reach + HALF_DIAGONAL;
			int x = minX + i % width, y = minY + i / width;
			for (int h = 0; h < 16 && !fit; h++) fit = hull.canMove(map, x, y, 0, h, 0, 0);
			if (!fit) continue;
			numbers[i] |= fits;
			count++;
		}
		hull.release();
		return count;
	}

	// Each tile's clearance: the exact distance transform of the tiles a boat can't be over, columns then rows
	private void distances(boolean[] free)
	{
		double[] f = new double[Math.max(width, height)];
		double[] d = new double[f.length];
		double[] squared = new double[width * height];
		for (int i = 0; i < squared.length; i++) squared[i] = free[i] ? 1e20 : 0;
		int[] v = new int[f.length];
		double[] z = new double[f.length + 1];
		for (int x = 0; x < width; x++)
		{
			for (int y = 0; y < height; y++) f[y] = squared[x + y * width];
			transform(f, height, d, v, z);
			for (int y = 0; y < height; y++) squared[x + y * width] = d[y];
		}
		for (int y = 0; y < height; y++)
		{
			System.arraycopy(squared, y * width, f, 0, width);
			transform(f, width, d, v, z);
			System.arraycopy(d, 0, squared, y * width, width);
		}
		for (int i = 0; i < squared.length; i++) clearance[i] = (float) Math.sqrt(squared[i]);
	}

	// The 1D squared distance transform of f[0..n) into d
	private static void transform(double[] f, int n, double[] d, int[] v, double[] z)
	{
		int k = 0;
		v[0] = 0;
		z[0] = Double.NEGATIVE_INFINITY;
		z[1] = Double.POSITIVE_INFINITY;
		for (int q = 1; q < n; q++)
		{
			double s = ((f[q] + (double) q * q) - (f[v[k]] + (double) v[k] * v[k])) / (2.0 * q - 2.0 * v[k]);
			while (s <= z[k])
			{
				k--;
				s = ((f[q] + (double) q * q) - (f[v[k]] + (double) v[k] * v[k])) / (2.0 * q - 2.0 * v[k]);
			}
			k++;
			v[k] = q;
			z[k] = s;
			z[k + 1] = Double.POSITIVE_INFINITY;
		}
		k = 0;
		for (int q = 0; q < n; q++)
		{
			while (z[k + 1] < q) k++;
			d[q] = (double) (q - v[k]) * (q - v[k]) + f[v[k]];
		}
	}

	// BoatHull's rule: a tile blocks a boat if it's blocked or a side can't be crossed into an open tile
	private boolean blocksBoat(int x, int y)
	{
		if (map.isBlocked(x, y, 0)) return true;
		return (!map.n(x, y, 0) && !map.isBlocked(x, y + 1, 0)) || (!map.s(x, y, 0) && !map.isBlocked(x, y - 1, 0))
			|| (!map.e(x, y, 0) && !map.isBlocked(x + 1, y, 0)) || (!map.w(x, y, 0) && !map.isBlocked(x - 1, y, 0));
	}

	/**
	 * Each tile vessel sails to from berths, by the moves the plugin's {@link SeaSearch} makes: bow first, the hull swept
	 * along each move facing its way. Not {@link SeaFlood}, which lets the boat back along a step: a tile the hull fits on
	 * only facing out from a shore is backed into, never sailed to.
	 */
	private boolean[] sailedTo(SeaFlags flags, SailingVessel vessel, List<Integer> berths)
	{
		SailingMoves moves = vessel.moves().withSlow();
		BoatHull hull = BoatHull.of(vessel);
		boolean[] reached = new boolean[width * height];
		int[] queue = new int[width * height];
		int head = 0, tail = 0;
		for (int tile : berths)
		{
			int x = WorldPointUtil.unpackWorldX(tile), y = WorldPointUtil.unpackWorldY(tile), i = indexOf(x, y);
			if (i < 0 || reached[i] || !flags.water(vessel, x, y)) continue;
			reached[i] = true;
			queue[tail++] = i;
		}
		while (head < tail)
		{
			int i = queue[head++], x = minX + i % width, y = minY + i / width;
			for (int m = 0; m < moves.size(); m++)
			{
				int dx = moves.dx(m), dy = moves.dy(m), j = indexOf(x + dx, y + dy);
				if (j < 0 || reached[j] || !flags.water(vessel, x + dx, y + dy)) continue;
				if (!flags.wideAlong(vessel.kind(), x, y, dx, dy) && !hull.canMove(map, x, y, 0, moves.heading(m), dx, dy)) continue;
				reached[j] = true;
				queue[tail++] = j;
			}
		}
		hull.release();
		return reached;
	}

	private int indexOf(int x, int y)
	{
		x -= minX;
		y -= minY;
		return x < 0 || y < 0 || x >= width || y >= height ? -1 : x + y * width;
	}

	private int tileAt(int i)
	{
		return WorldPointUtil.packWorldPoint(minX + i % width, minY + i / width, 0);
	}
}
