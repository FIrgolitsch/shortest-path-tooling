/*
 * Copyright (c) 2016-2017, Adam <Adam@sigterm.info>
 * Copyright (c) 2022, Skretzo <https://github.com/Skretzo>
 * All rights reserved.
 *
 * Redistribution and use in source and binary forms, with or without
 * modification, are permitted provided that the following conditions are met:
 *
 * 1. Redistributions of source code must retain the above copyright notice, this
 *    list of conditions and the following disclaimer.
 * 2. Redistributions in binary form must reproduce the above copyright notice,
 *    this list of conditions and the following disclaimer in the documentation
 *    and/or other materials provided with the distribution.
 *
 * THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND
 * ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED
 * WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
 * DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER OR CONTRIBUTORS BE LIABLE FOR
 * ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES
 * (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES;
 * LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND
 * ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
 * (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS
 * SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
 */
package net.runelite.cache;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.BitSet;
import java.util.Collection;
import java.util.Collections;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ForkJoinPool;
import java.util.concurrent.atomic.AtomicInteger;
import net.runelite.cache.definitions.ObjectDefinition;
import net.runelite.cache.definitions.OverlayDefinition;
import net.runelite.cache.fs.Store;
import net.runelite.cache.region.Location;
import net.runelite.cache.region.Position;
import net.runelite.cache.region.Region;
import net.runelite.cache.region.RegionLoader;
import net.runelite.cache.util.KeyProvider;
import net.runelite.cache.util.XteaKeyManager;
import org.apache.commons.cli.CommandLine;
import org.apache.commons.cli.CommandLineParser;
import org.apache.commons.cli.DefaultParser;
import org.apache.commons.cli.Option;
import org.apache.commons.cli.Options;
import org.apache.commons.cli.ParseException;

/**
 * Collision map dumper
 *
 * Cache and XTEA keys can be downloaded from:
 * https://archive.openrs2.org/caches
 * and replace "mapsquare" with "region" and "key" with "keys".
 * Compile the client with "mvn install -f pom.xml -DskipTests -U".
 * Run "java net.runelite.cache.CollisionMapDumper --cachedir ../cache --xteapath ../keys.json --outputdir ../output"
 */
public class CollisionMapDumper
{
	// ========================================
	// Object Type Constants
	// ========================================
	
	/**
	 * Straight wall types (types 0-3)
	 */
	private static final int OBJECT_TYPE_WALL_STRAIGHT = 0;
	private static final int OBJECT_TYPE_WALL_DIAGONAL_CORNER = 1;
	private static final int OBJECT_TYPE_WALL_ENTIRE_CORNER = 2;
	private static final int OBJECT_TYPE_WALL_SQUARE_CORNER = 3;
	private static final int OBJECT_TYPE_WALL_MAX = 3;
	
	/**
	 * Diagonal wall type
	 */
	private static final int OBJECT_TYPE_WALL_DIAGONAL = 9;
	
	/**
	 * Interactable diagonal objects (types 10-11)
	 */
	private static final int OBJECT_TYPE_DIAGONAL_INTERACTABLE_MIN = 10;
	private static final int OBJECT_TYPE_DIAGONAL_INTERACTABLE_MAX = 11;
	
	/**
	 * Game objects / scenery (types 12-21)
	 */
	private static final int OBJECT_TYPE_GAME_OBJECT_MIN = 12;
	private static final int OBJECT_TYPE_GAME_OBJECT_MAX = 21;
	
	/**
	 * Ground decoration type
	 */
	private static final int OBJECT_TYPE_GROUND_DECORATION = 22;

	// ========================================
	// Orientation Constants
	// ========================================
	
	private static final int ORIENTATION_WEST = 0;
	private static final int ORIENTATION_NORTH = 1;
	private static final int ORIENTATION_EAST = 2;
	private static final int ORIENTATION_SOUTH = 3;

	// ========================================
	// Tile Setting Constants
	// ========================================
	
	/**
	 * Tile setting indicating blocked movement (water, rooftop walls)
	 */
	private static final int TILE_SETTING_BLOCKED = 1;
	
	/**
	 * Tile setting flag for bridge tiles
	 */
	private static final int TILE_SETTING_BRIDGE_FLAG = 2;
	
	/**
	 * Tile setting indicating bridge wall
	 */
	private static final int TILE_SETTING_BRIDGE_WALL = 3;
	
	/**
	 * Tile setting indicating house wall/roof
	 */
	private static final int TILE_SETTING_HOUSE_ROOF = 5;
	
	/**
	 * Tile setting indicating house wall
	 */
	private static final int TILE_SETTING_HOUSE_WALL = 7;

	// ========================================
	// Object Definition Constants
	// ========================================
	
	/**
	 * InteractType value indicating no interaction/blocking
	 */
	private static final int INTERACT_TYPE_NONE = 0;
	
	/**
	 * InteractType value indicating the object blocks movement
	 */
	private static final int INTERACT_TYPE_BLOCKS_MOVEMENT = 1;
	
	/**
	 * InteractType default value - interactable but walkable
	 */
	private static final int INTERACT_TYPE_DEFAULT = 2;
	
	/**
	 * MapSceneID value indicating no map scene
	 */
	private static final int MAP_SCENE_ID_NONE = -1;
	
	/**
	 * WallOrDoor value indicating not a wall/door (passable)
	 */
	private static final int WALL_OR_DOOR_NONE = 0;
	
	/**
	 * WallOrDoor value indicating a wall or door (may block)
	 */
	private static final int WALL_OR_DOOR_PRESENT = 1;

	// ========================================
	// Plane Constants
	// ========================================
	
	/**
	 * The plane used for checking bridge tiles
	 */
	private static final int BRIDGE_CHECK_PLANE = 1;
	
	/**
	 * Maximum plane for applying tileZ adjustments
	 */
	private static final int MAX_PLANE_FOR_TILE_Z_ADJUSTMENT = 3;

	// ========================================
	// Underlay/Overlay Constants
	// ========================================
	
	/**
	 * Underlay/Overlay ID indicating no floor
	 */
	private static final int NO_UNDERLAY_OVERLAY_ID = 0;

	// ========================================
	// Sea Area Constants
	// ========================================

	/**
	 * The restricted sea areas, which a boat enters only with a part fitted, by
	 * the family of sailing water textures their floor overlays use: textures
	 * 130-189 come in families of five shades, one family per sea area, and
	 * every family not listed is open water. Named as the plugin's SeaArea.
	 */
	private static final String[] SEA_AREA_FAMILIES = {
		null, "TEMPOR_TANTRUM", null, null, null, null, "NORTHERN", null, "CRYSTALLINE", "FETID", "KELP", null
	};
	private static final int SEA_TEXTURE_MIN = 130;
	private static final int SEA_TEXTURE_MAX = 189;
	/**
	 * The dark water beyond the world edge: sea, but open, behind a blocked
	 * border line.
	 */
	private static final int WORLD_EDGE_TEXTURE = 208;
	/**
	 * Floor overlays of the coastal shallows (an older water texture): open
	 * sea.
	 */
	private static final int[] SHALLOWS_OVERLAYS = {442, 444};
	/**
	 * Sea area code of a tile that is not sea; open sea is 0, a restricted
	 * area its index in SEA_AREA_FAMILIES.
	 */
	private static final int NOT_SEA = -1;
	/**
	 * The directory, in the output and so in the zip, of the sea layer: one
	 * file per region with any sea water, named like the region's collision
	 * file, holding a byte per plane-0 tile (row by row from the south-west,
	 * x fastest): 0 where the floor is not sea water, else the number LEGEND
	 * names for its area, open water or a restricted one. The collision flags
	 * can't tell water from land (open sea is as walkable as a beach), so the
	 * sailingData task reads the sea from here.
	 */
	private static final String SEA_LAYER = "sea";
	private static final String LEGEND = "legend";
	/** The legend's name for open water; the restricted areas are named as the plugin's SeaArea. */
	private static final String OPEN_WATER = "OPEN";

	private final RegionLoader regionLoader;
	private final ObjectManager objectManager;
	private final OverlayManager overlayManager;
	/**
	 * Sea area code per floor overlay as regions store it (1-based, 0 for no
	 * overlay): NOT_SEA, 0 for open sea or a restricted area's index.
	 */
	private int[] overlaySeaAreas = new int[0];

	/**
	 * Per-source-region index of locations keyed by packed absolute position,
	 * shared across the repeated addCollisions passes over the same region.
	 */
	private final Map<Integer, Map<Long, List<Location>>> locationsByRegion = new ConcurrentHashMap<>();

	public CollisionMapDumper(Store store, KeyProvider keyProvider)
	{
		this(store, new RegionLoader(store, keyProvider));
	}

	public CollisionMapDumper(Store store, RegionLoader regionLoader)
	{
		this.regionLoader = regionLoader;
		this.objectManager = new ObjectManager(store);
		this.overlayManager = new OverlayManager(store);
	}

	public CollisionMapDumper load() throws IOException
	{
		objectManager.load();
		overlayManager.load();
		overlaySeaAreas = overlaySeaAreas(overlayManager.getOverlays());
		regionLoader.loadRegions();
		regionLoader.calculateBounds();

		return this;
	}

	private ObjectDefinition findObject(int id)
	{
		return objectManager.getObject(id);
	}

	public static void main(String[] args) throws IOException, InterruptedException, ExecutionException
	{
		Options options = new Options();
		options.addOption(Option.builder().longOpt("cachedir").hasArg().required().build());
		options.addOption(Option.builder().longOpt("xteapath").hasArg().required().build());
		options.addOption(Option.builder().longOpt("outputdir").hasArg().required().build());

		CommandLineParser parser = new DefaultParser();
		CommandLine cmd;
		try
		{
			cmd = parser.parse(options, args);
		}
		catch (ParseException ex)
		{
			System.err.println("Error parsing command line options: " + ex.getMessage());
			System.exit(-1);
			return;
		}

		final String cacheDirectory = cmd.getOptionValue("cachedir");
		final String xteaJSONPath = cmd.getOptionValue("xteapath");
		final String outputDirectory = cmd.getOptionValue("outputdir");

		XteaKeyManager xteaKeyManager = new XteaKeyManager();
		try (FileInputStream fin = new FileInputStream(xteaJSONPath))
		{
			xteaKeyManager.loadKeys(fin);
		}

		File base = new File(cacheDirectory);
		File outDir = new File(outputDirectory);
		outDir.mkdirs();

		try (Store store = new Store(base))
		{
			store.load();

			CollisionMapDumper dumper = new CollisionMapDumper(store, xteaKeyManager);
			dumper.load();

			Collection<Region> regions = dumper.regionLoader.getRegions();

			final int total = regions.size();
			final AtomicInteger counter = new AtomicInteger();
			// Keep two cores free on a developer's machine; CI (CI set) uses them all.
			final int cores = Runtime.getRuntime().availableProcessors();
			final String ci = System.getenv("CI");
			final int threads = ci != null && !ci.isEmpty() ? cores : Math.max(1, cores - 2);
			System.out.println("Generating collision map for " + total + " regions using " + threads + " threads");

			// A parallel stream started from a task in this pool runs on the pool, not the common one.
			ForkJoinPool pool = new ForkJoinPool(threads);
			try
			{
				pool.submit(() -> regions.parallelStream().forEach(region ->
					dumper.makeCollisionMap(region, outputDirectory, counter.incrementAndGet(), total))).get();
			}
			finally
			{
				pool.shutdown();
			}

			Exclusion.warnUnmatched();

			writeSeaLegend(Path.of(outputDirectory, SEA_LAYER, LEGEND));
		}
	}

	private void makeCollisionMap(Region region, String outputDirectory, int n, int total)
	{
		int baseX = region.getBaseX();
		int baseY = region.getBaseY();

		FlagMap flagMap = new FlagMap(baseX, baseY, baseX + Region.X - 1, baseY + Region.Y - 1);

		addCollisions(flagMap, region);
		addNeighborCollisions(flagMap, region, -1, -1);
		addNeighborCollisions(flagMap, region, -1, 0);
		addNeighborCollisions(flagMap, region, -1, 1);
		addNeighborCollisions(flagMap, region, 0, -1);
		addNeighborCollisions(flagMap, region, 0, 1);
		addNeighborCollisions(flagMap, region, 1, -1);
		addNeighborCollisions(flagMap, region, 1, 0);
		addNeighborCollisions(flagMap, region, 1, 1);

		String name = region.getRegionX() + "_" + region.getRegionY();
		writeSea(region, Path.of(outputDirectory, SEA_LAYER, name));

		byte[] buf = flagMap.toBytes();
		if (buf.length > 0)
		{
			try (FileOutputStream out = new FileOutputStream(outputDirectory + "/" + name))
			{
				out.write(buf, 0, buf.length);
				System.out.println("Exporting region " + name + " (" + n + " / " + total + ")");
			}
			catch (IOException e)
			{
				System.out.println("Unable to write compressed output bytes for " + name + ". " + e);
			}
		}
	}

	private void addNeighborCollisions(FlagMap flagMap, Region region, int dx, int dy)
	{
		Region neighbor = regionLoader.findRegionForRegionCoordinates(region.getRegionX() + dx, region.getRegionY() + dy);
		if (neighbor == null)
		{
			return;
		}
		addCollisions(flagMap, neighbor);
	}

	/**
	 * Writes the region's sea layer (see SEA_LAYER), if it has any sea water:
	 * a tile's number is its sea area code plus one, so 0 is not sea.
	 */
	private void writeSea(Region region, Path path)
	{
		byte[] sea = new byte[Region.X * Region.Y];
		boolean any = false;
		for (int localY = 0; localY < Region.Y; localY++)
		{
			for (int localX = 0; localX < Region.X; localX++)
			{
				int area = seaArea(region, localX, localY);
				if (area != NOT_SEA)
				{
					sea[localY * Region.X + localX] = (byte) (area + 1);
					any = true;
				}
			}
		}
		if (!any)
		{
			return;
		}
		try
		{
			Files.createDirectories(path.getParent());
			Files.write(path, sea);
		}
		catch (IOException e)
		{
			System.out.println("Unable to write the sea of " + path.getFileName() + ". " + e);
		}
	}

	/**
	 * Writes the legend of the sea layer: one line per number, the number and
	 * its area, OPEN_WATER or the plugin's SeaArea name.
	 */
	private static void writeSeaLegend(Path path) throws IOException
	{
		StringBuilder out = new StringBuilder("1\t" + OPEN_WATER + "\n");
		for (int area = 1; area < SEA_AREA_FAMILIES.length; area++)
		{
			if (SEA_AREA_FAMILIES[area] != null)
			{
				out.append(area + 1).append('\t').append(SEA_AREA_FAMILIES[area]).append('\n');
			}
		}
		Files.createDirectories(path.getParent());
		Files.writeString(path, out.toString(), StandardCharsets.UTF_8);
	}

	/**
	 * The sea area of a region's plane-0 tile, from its floor overlay; under
	 * a bridge the floor is stored one plane up.
	 */
	private int seaArea(Region region, int localX, int localY)
	{
		boolean isBridge = (region.getTileSetting(BRIDGE_CHECK_PLANE, localX, localY) & TILE_SETTING_BRIDGE_FLAG) != 0;
		int overlay = region.getOverlayId(isBridge ? 1 : 0, localX, localY) & 0xFFFF;
		return overlay < overlaySeaAreas.length ? overlaySeaAreas[overlay] : NOT_SEA;
	}

	/** The sea area code of each floor overlay, by its id as regions store it. */
	private static int[] overlaySeaAreas(Collection<OverlayDefinition> overlays)
	{
		int max = 0;
		for (OverlayDefinition overlay : overlays)
		{
			max = Math.max(max, overlay.getId());
		}
		int[] areas = new int[max + 2];
		java.util.Arrays.fill(areas, NOT_SEA);
		for (OverlayDefinition overlay : overlays)
		{
			int texture = overlay.getTexture();
			int area = NOT_SEA;
			if (texture >= SEA_TEXTURE_MIN && texture <= SEA_TEXTURE_MAX)
			{
				area = SEA_AREA_FAMILIES[(texture - SEA_TEXTURE_MIN) / 5] == null ? 0 : (texture - SEA_TEXTURE_MIN) / 5;
			}
			else if (texture == WORLD_EDGE_TEXTURE)
			{
				area = 0;
			}
			for (int shallows : SHALLOWS_OVERLAYS)
			{
				if (overlay.getId() + 1 == shallows)
				{
					area = 0;
				}
			}
			areas[overlay.getId() + 1] = area;
		}
		return areas;
	}

	private static long packPos(int x, int y, int z)
	{
		return ((long) x << 32) | ((long) y << 4) | (long) z;
	}

	private Map<Long, List<Location>> indexLocations(Region region)
	{
		Map<Long, List<Location>> map = new HashMap<>();
		List<Location> locations = region.getLocations();
		if (locations == null)
		{
			return map;
		}
		for (Location loc : locations)
		{
			Position pos = loc.getPosition();
			map.computeIfAbsent(packPos(pos.getX(), pos.getY(), pos.getZ()), k -> new ArrayList<>()).add(loc);
		}
		return map;
	}

	private void addCollisions(FlagMap flagMap, Region region)
	{
		int baseX = region.getBaseX();
		int baseY = region.getBaseY();

		Map<Long, List<Location>> byPos = locationsByRegion.computeIfAbsent(
			(region.getRegionX() << 16) | region.getRegionY(), k -> indexLocations(region));

		for (int z = 0; z < Region.Z; z++)
		{
			for (int localX = 0; localX < Region.X; localX++)
			{
				int regionX = baseX + localX;
				for (int localY = 0; localY < Region.Y; localY++)
				{
					int regionY = baseY + localY;

					boolean isBridge = (region.getTileSetting(BRIDGE_CHECK_PLANE, localX, localY) & TILE_SETTING_BRIDGE_FLAG) != 0;
					int tileZ = z + (isBridge ? 1 : 0);

					for (Location loc : byPos.getOrDefault(packPos(regionX, regionY, tileZ), Collections.emptyList()))
					{
						Position pos = loc.getPosition();
						boolean tile = FlagMap.TILE_BLOCKED;
						Boolean exclusion = Exclusion.matches(loc.getId(), pos.getX(), pos.getY(), pos.getZ());

						int X = loc.getPosition().getX();
						int Y = loc.getPosition().getY();
						int Z = z;

						int type = loc.getType();
						int orientation = loc.getOrientation();

						ObjectDefinition object = findObject(loc.getId());

						int sizeX = (orientation == 1 || orientation == 3) ? object.getSizeY() : object.getSizeX();
						int sizeY = (orientation == 1 || orientation == 3) ? object.getSizeX() : object.getSizeY();

						// Walls
						if (type >= OBJECT_TYPE_WALL_STRAIGHT && type <= OBJECT_TYPE_WALL_MAX)
						{
							Z = z != tileZ ? z : loc.getPosition().getZ();

							boolean door = object.getWallOrDoor() != WALL_OR_DOOR_NONE;
							boolean doorway = !door && object.getInteractType() == INTERACT_TYPE_NONE && type == OBJECT_TYPE_WALL_STRAIGHT;
							tile = door ? FlagMap.TILE_DEFAULT : FlagMap.TILE_BLOCKED;
							if (exclusion != null)
							{
								tile = exclusion;
							}
							else if (doorway)
							{
								continue;
							}

							if (type == OBJECT_TYPE_WALL_STRAIGHT || type == OBJECT_TYPE_WALL_ENTIRE_CORNER)
							{
								if (orientation == ORIENTATION_WEST) // wall on west
								{
									flagMap.setBoundary(X - 1, Y, Z, FlagMap.FLAG_WEST, tile);
								}
								else if (orientation == ORIENTATION_NORTH) // wall on north
								{
									flagMap.setBoundary(X, Y, Z, FlagMap.FLAG_NORTH, tile);
								}
								else if (orientation == ORIENTATION_EAST) // wall on east
								{
									flagMap.setBoundary(X, Y, Z, FlagMap.FLAG_EAST, tile);
								}
								else if (orientation == ORIENTATION_SOUTH) // wall on south
								{
									flagMap.setBoundary(X, Y - 1, Z, FlagMap.FLAG_SOUTH, tile);
								}
							}

							// OBJECT_TYPE_WALL_SQUARE_CORNER (type 3) is intentionally NOT
							// handled. In the OSRS engine these are decorative corner posts
							// that do not block player movement — enabling collision here
							// blocks edges around buildings (verified by Catherby/Wilderness
							// regression tests). If this assumption ever changes, see the
							// commented-out reference implementation in the git history of
							// this file.

							if (type == OBJECT_TYPE_WALL_ENTIRE_CORNER) // double walls
							{
								if (orientation == ORIENTATION_SOUTH)
								{
									flagMap.setBoundary(X - 1, Y, Z, FlagMap.FLAG_WEST, tile);
								}
								else if (orientation == ORIENTATION_WEST)
								{
									flagMap.setBoundary(X, Y, Z, FlagMap.FLAG_NORTH, tile);
								}
								else if (orientation == ORIENTATION_NORTH)
								{
									flagMap.setBoundary(X, Y, Z, FlagMap.FLAG_EAST, tile);
								}
								else if (orientation == ORIENTATION_EAST)
								{
									flagMap.setBoundary(X, Y - 1, Z, FlagMap.FLAG_SOUTH, tile);
								}
							}
						}

						// Diagonal walls
						if (type == OBJECT_TYPE_WALL_DIAGONAL)
						{
							boolean door = object.getWallOrDoor() != WALL_OR_DOOR_NONE;
							tile = door ? FlagMap.TILE_DEFAULT : FlagMap.TILE_BLOCKED;
							if (exclusion != null)
							{
								tile = exclusion;
							}

							if (orientation != ORIENTATION_WEST && orientation != ORIENTATION_EAST) // diagonal wall pointing north-east
							{
								flagMap.setBoundary(X, Y, Z, FlagMap.FLAG_NORTH, tile);
								flagMap.setBoundary(X, Y, Z, FlagMap.FLAG_EAST, tile);
								flagMap.setBoundary(X, Y - 1, Z, FlagMap.FLAG_NORTH, tile);
								flagMap.setBoundary(X - 1, Y, Z, FlagMap.FLAG_EAST, tile);
							}
							else // diagonal wall pointing north-west
							{
								flagMap.setBoundary(X, Y, Z, FlagMap.FLAG_NORTH, tile);
								flagMap.setBoundary(X, Y, Z, FlagMap.FLAG_WEST, tile);
								flagMap.setBoundary(X, Y - 1, Z, FlagMap.FLAG_NORTH, tile);
								flagMap.setBoundary(X - 1, Y, Z, FlagMap.FLAG_WEST, tile);
							}
						}

						// Remaining objects
						if (type == OBJECT_TYPE_GROUND_DECORATION || (type >= OBJECT_TYPE_WALL_DIAGONAL && type <= OBJECT_TYPE_DIAGONAL_INTERACTABLE_MAX) || (type >= OBJECT_TYPE_GAME_OBJECT_MIN && type <= OBJECT_TYPE_GAME_OBJECT_MAX))
						{
							if (object.getInteractType() != INTERACT_TYPE_NONE && (object.getWallOrDoor() == WALL_OR_DOOR_PRESENT || (type >= OBJECT_TYPE_DIAGONAL_INTERACTABLE_MIN && type <= OBJECT_TYPE_GAME_OBJECT_MAX)))
							{
								// A non-blocking decal contributes no collision of its
								// own, so it must write nothing at all. Unlike an ordinary
								// TILE_DEFAULT exclusion — which actively reopens the
								// object's edges and is needed for markers painted onto
								// blocking walls (hunter trails) — skipping the write also
								// keeps the blocks that neighbouring objects and floor
								// settings place on the shared edges.
								if (type == OBJECT_TYPE_GROUND_DECORATION && isNonBlockingDecal(loc.getId()))
								{
									continue;
								}
								if (exclusion != null)
								{
									tile = exclusion;
								}

								for (int sx = 0; sx < sizeX; sx++)
								{
									for (int sy = 0; sy < sizeY; sy++)
									{
										flagMap.set(X + sx, Y + sy, Z, FlagMap.FLAG_NORTH, tile);
										flagMap.set(X + sx, Y + sy, Z, FlagMap.FLAG_EAST, tile);
										flagMap.set(X + sx, Y + sy - 1, Z, FlagMap.FLAG_NORTH, tile);
										flagMap.set(X + sx - 1, Y + sy, Z, FlagMap.FLAG_EAST, tile);
									}
								}
							}
						}
					}

					int floorZ = z < MAX_PLANE_FOR_TILE_Z_ADJUSTMENT ? tileZ : z;

					// Tile without floor / floating in the air ("noclip" tiles, typically found where z > 0)
					int underlayId = region.getUnderlayId(floorZ, localX, localY);
					int overlayId = region.getOverlayId(floorZ, localX, localY);
					boolean noFloor = underlayId == NO_UNDERLAY_OVERLAY_ID && overlayId == NO_UNDERLAY_OVERLAY_ID;

					// Nomove
					int floorType = region.getTileSetting(floorZ, localX, localY);
					// Tile-level blocking (water, roof walls, missing floor)
					// marks the tile impassable rather than a directional
					// boundary, so it must not set the boundary flags -- void
					// tiles occur at high plane indices in most regions and
					// would inflate the bitset past the point of trimming.
					if (floorType == TILE_SETTING_BLOCKED || // water, rooftop wall
						floorType == TILE_SETTING_BRIDGE_WALL || // bridge wall
						floorType == TILE_SETTING_HOUSE_ROOF || // house wall/roof
						floorType == TILE_SETTING_HOUSE_WALL || // house wall
						noFloor)
					{
						flagMap.set(regionX, regionY, z, FlagMap.FLAG_NORTH, FlagMap.TILE_BLOCKED);
						flagMap.set(regionX, regionY, z, FlagMap.FLAG_EAST, FlagMap.TILE_BLOCKED);
						flagMap.set(regionX, regionY - 1, z, FlagMap.FLAG_NORTH, FlagMap.TILE_BLOCKED);
						flagMap.set(regionX - 1, regionY, z, FlagMap.FLAG_EAST, FlagMap.TILE_BLOCKED);
					}

					// Exact tiles sealed in-game despite standable object/floor data
					if (isBlockedTile(regionX, regionY, z))
					{
						flagMap.set(regionX, regionY, z, FlagMap.FLAG_NORTH, FlagMap.TILE_BLOCKED);
						flagMap.set(regionX, regionY, z, FlagMap.FLAG_EAST, FlagMap.TILE_BLOCKED);
						flagMap.set(regionX, regionY - 1, z, FlagMap.FLAG_NORTH, FlagMap.TILE_BLOCKED);
						flagMap.set(regionX - 1, regionY, z, FlagMap.FLAG_EAST, FlagMap.TILE_BLOCKED);
					}
				}
			}
		}
	}

	/**
	 * Exact tiles that are sealed off in-game even though the object and
	 * floor data marks them standable. On Crandor the only entries are the
	 * stray shelf tiles that no route reaches: the pockets the west-coast
	 * boat landing area, the volcano dungeon climbing-rope landing, and the
	 * other surface transports actually open up stay walkable, so the
	 * table is limited to rows whose tiles are disconnected from every
	 * transport-anchored component (and therefore from the real game
	 * world). Each entry is a closed x-range on a single row:
	 * {y, firstX, lastX} on plane 0.
	 */
	private static final int[][] CRANDOR_SEALED_TILES = new int[][]
	{
		{3228, 2824, 2825},
		{3229, 2825, 2825},
		{3235, 2848, 2849},
		{3243, 2859, 2859},
		{3244, 2859, 2859},
		{3245, 2859, 2859},
		{3267, 2827, 2827},
		{3267, 2850, 2850},
		{3268, 2827, 2827},
		{3268, 2850, 2850},
		{3269, 2826, 2827},
		{3277, 2859, 2860},
		{3280, 2780, 2787},
		{3281, 2780, 2787},
		{3282, 2780, 2787},
		{3283, 2780, 2787},
		{3283, 2844, 2844},
		{3284, 2782, 2787},
		{3284, 2844, 2844}
	};

	// Elder Guards block ordinary walking; dialogue transports model passage.
	private static final int[][] KING_AWOWOGEI_ENTRANCES = new int[][]
	{
		{2762, 2799, 2799},
		{2759, 2802, 2802}
	};

	private static final Set<Long> BLOCKED_TILES = blockedTiles(CRANDOR_SEALED_TILES, KING_AWOWOGEI_ENTRANCES);

	private static Set<Long> blockedTiles(int[][]... groups)
	{
		Set<Long> tiles = new HashSet<>();
		for (int[][] rows : groups)
		{
			for (int[] row : rows)
			{
				for (int x = row[1]; x <= row[2]; x++)
				{
					tiles.add(((long) x << 32) | (row[0] & 0xffffffffL));
				}
			}
		}
		return tiles;
	}

	private static boolean isBlockedTile(int x, int y, int z)
	{
		return z == 0 && BLOCKED_TILES.contains(((long) x << 32) | (y & 0xffffffffL));
	}

	/**
	 * Ground decorations that are painted on top of the floor and carry no
	 * collision of their own, even though the cache definition flags them
	 * {@code wallOrDoor=1}. Unlike an ordinary {@code TILE_DEFAULT} exclusion
	 * these objects must be skipped rather than written open: a skip leaves
	 * every flag untouched, so edges the decal shares with real blockers
	 * (walls, altars, floor settings) stay blocked.
	 */
	private static boolean isNonBlockingDecal(int id)
	{
		// Bloodsplatter decals (issue #621): blood stains defined with
		// wallOrDoor=1, which the blocking branch otherwise treats as solid.
		// The cluster around the Chaos altar seals the Ourania Cave entrance.
		return id >= 652 && id <= 654;
	}

	private static class FlagMap
	{
		/**
		 * The default value of a tile in the compressed collision map
		 */
		public static final boolean TILE_DEFAULT = true;

		/**
		 * The value of a blocked tile in the compressed collision map
		 */
		public static final boolean TILE_BLOCKED = false;

		/**
		 * Number of possible z-planes: 0, 1, 2, 3
		 */
		private static final int PLANE_COUNT = 4;

		/**
		 * Number of possible flags per tile: 0 = north/south edge open for
		 * movement, 1 = east/west edge open, 2 = north/south edge is a
		 * structural boundary, 3 = east/west edge is a structural boundary.
		 * The boundary flags are written alongside the movement flags by
		 * every wall and door write, so consumers can tell a real wall edge
		 * from an edge that is merely blocked by an object's footprint or
		 * by a tile-level floor/seal block.
		 */
		private static final int FLAG_COUNT = 4;
		public static final int FLAG_NORTH = 0;
		public static final int FLAG_SOUTH = 0;
		public static final int FLAG_EAST = 1;
		public static final int FLAG_WEST = 1;
		public static final int FLAG_WALL_NORTH = 2;
		public static final int FLAG_WALL_SOUTH = 2;
		public static final int FLAG_WALL_EAST = 3;
		public static final int FLAG_WALL_WEST = 3;

		public final BitSet flags;
		private final int minX;
		private final int minY;
		private final int maxX;
		private final int maxY;
		private final int width;
		private final int height;

		public FlagMap(int minX, int minY, int maxX, int maxY)
		{
			this(minX, minY, maxX, maxY, TILE_DEFAULT);
		}

		public FlagMap(int minX, int minY, int maxX, int maxY, boolean value)
		{
			this.minX = minX;
			this.minY = minY;
			this.maxX = maxX;
			this.maxY = maxY;
			width = (maxX - minX + 1);
			height = (maxY - minY + 1);
			flags = new BitSet(width * height * PLANE_COUNT * FLAG_COUNT);
			// Only the movement flags take the default value; the boundary
			// flags must stay unset until an actual boundary write.
			for (int i = 0; i < flags.size(); i += FLAG_COUNT)
			{
				flags.set(i, value);
				flags.set(i + 1, value);
			}
		}

		public byte[] toBytes()
		{
			return flags.toByteArray();
		}

		public void set(int x, int y, int z, int flag, boolean value)
		{
			if (isValidIndex(x, y, z, flag))
			{
				flags.set(index(x, y, z, flag), value);
			}
		}

		/**
		 * Writes a structural boundary edge: the movement flag records
		 * whether the edge can be crossed (doors still write it open),
		 * while the paired boundary flag marks that a wall or door sits on
		 * it. Only wall-object writes should use this; tile-level floor and
		 * seal blocks describe impassable tiles, not edges.
		 */
		public void setBoundary(int x, int y, int z, int flag, boolean value)
		{
			set(x, y, z, flag, value);
			set(x, y, z, flag + FLAG_WALL_NORTH, true);
		}

		private boolean isValidIndex(int x, int y, int z, int flag)
		{
			return x >= minX && x <= maxX && y >= minY && y <= maxY && z >= 0 && z <= PLANE_COUNT - 1 && flag >= 0 && flag <= FLAG_COUNT - 1;
		}

		private int index(int x, int y, int z, int flag)
		{
			return (z * width * height + (y - minY) * width + (x - minX)) * FLAG_COUNT + flag;
		}
	}

	private enum Exclusion
	{
		AMETHYST_CRYSTALS_EMPTY_WALL_11393(11393),

		APE_ATOLL_JAIL_DOOR_4800(4800),
		APE_ATOLL_JAIL_DOOR_4801(4801),

		ARDOUGNE_BASEMENT_CELL_DOOR_35795(35795),

		// The Ardeaglais doors require solving the Fallen From Grace lock.
		ARDEAGLAIS_CATHEDRAL_DOOR_62368(62368),
		ARDEAGLAIS_CATHEDRAL_DOOR_62369(62369),

		BRIMHAVEN_DUNGEON_EXIT_20878(20878),

		// Locked house north of the Shrimp and Parrot in Brimhaven (issue #273).
		// Both exterior doors are closed in-game. The door ids are shared with
		// unrelated placements, so the exclusions are scoped to these exact tiles.
		BRIMHAVEN_SHRIMP_AND_PARROT_DOOR_1535(1535, 2789, 3197, 0),
		BRIMHAVEN_SHRIMP_AND_PARROT_DOOR_1722(1722, 2794, 3199, 0),

		BURGH_DE_ROTT_GATE_12816(12816),
		BURGH_DE_ROTT_GATE_12817(12817),
		BURGH_DE_ROTT_LOW_FENCE_12776(12776),

		// The non-blocking diagonal tent opening (interactType=0) is otherwise
		// treated as a solid wall, sealing off the Burthorpe clue boxes.
		BURTHORPE_TENT_OPENING_3673(3673, FlagMap.TILE_DEFAULT, 2887, 3539, 0),

		// These Lassar Undercity doors cannot be crossed by ordinary walking.
		LASSAR_UNDERCITY_DOOR_48266(48266, 2669, 6433, 0),
		LASSAR_UNDERCITY_DOOR_48267(48267, 2669, 6432, 0),

		CELL_DOOR_9562(9562),

		// The guild's bank room door (10045 at 3144 3452) is an ordinary door: anyone inside the
		// guild can use the bank, so only the front door (24958, gated by its transport rows) needs
		// the exclusion. The bank room door's only other placement keeps it.
		COOKING_GUILD_DOOR_10045(10045, 3848, 4924, 0),
		COOKING_GUILD_DOOR_24958(24958),

		CRAFTING_GUILD_DOOR_14910(14910),

		CRANDOR_WALL_2606(2606),

		DARKMEYER_CELL_DOOR_38014(38014),

		DESERT_MINING_CAMP_PRISON_DOOR_2689(2689),

		DIGSITE_GATE_24560(24560),
		DIGSITE_GATE_24561(24561),

		DRAYNOR_MANOR_LARGE_DOOR_134(134),
		DRAYNOR_MANOR_LARGE_DOOR_135(135),

		// Broken fence on the west side of Draynor Manor (issue #622). It is a
		// wallOrDoor=1 wall so the dumper treats it as a passable door, but the
		// Squeeze-through action requires 49 Agility and membership.
		DRAYNOR_MANOR_BROKEN_FENCE_62422(62422, 3085, 3352, 0),

		DRUIDS_ROBES_4035(4035),
		DRUIDS_ROBES_4036(4036),

		EDGEVILLE_DUNGEON_DOOR_1804(1804),

		FALADOR_GRAPPLE_WALL_17049(17049),
		FALADOR_GRAPPLE_WALL_17050(17050),
		FALADOR_GRAPPLE_WALL_17051(17051),
		FALADOR_GRAPPLE_WALL_17052(17052),

		FEROX_ENCLAVE_BARRIER_39652(39652),
		FEROX_ENCLAVE_BARRIER_39653(39653),

		FIGHT_ARENA_PRISON_DOOR_79(79),
		FIGHT_ARENA_PRISON_DOOR_80(80),

		FISHING_TRAWLER_RAIL_41400(41400),

		FORTHOS_DUNGEON_TEMPLE_DOOR_34843(34843),
		FORTHOS_DUNGEON_WALL_34854(34854),

		GOBLIN_TEMPLE_PRISON_DOOR_43457(43457),

		GRAND_EXCHANGE_BOOTH_10060(10060),
		GRAND_EXCHANGE_BOOTH_10061(10061),
		GRAND_EXCHANGE_BOOTH_30390(30390),

		GREAT_KOUREND_CELL_DOOR_41801(41801),

		GRIM_TALES_DOOR_24759(24759),

		HARDWOOD_GROVE_DOORS_9038(9038),
		HARDWOOD_GROVE_DOORS_9039(9039),

		HAUNTED_MINE_DOOR_4963(4963),
		HAUNTED_MINE_DOOR_4964(4964),

		HOSIDIUS_VINES_41814(41814),
		HOSIDIUS_VINES_41815(41815),
		HOSIDIUS_VINES_41816(41816),
		HOSIDIUS_VINES_46380(46380),
		HOSIDIUS_VINES_46381(46381),
		HOSIDIUS_VINES_46382(46382),

		KENDAL_STANDING_SPEARS_5860(5860),

		KRUKS_DUNGEON_WALL_28681(28681),
		KRUKS_DUNGEON_WALL_28798(28798),

		LUMBRIDGE_RECIPE_FOR_DISASTER_DOOR_12348(12348),
		LUMBRIDGE_RECIPE_FOR_DISASTER_DOOR_12349(12349),
		LUMBRIDGE_RECIPE_FOR_DISASTER_DOOR_12350(12350),

		MAGIC_AXE_HUT_DOOR_11726(11726),

		MCGRUBORS_WOOD_GATE_52(52),
		MCGRUBORS_WOOD_GATE_53(53),

		MEIYERDITCH_DOOR_17973(17973),

		MELZARS_MAZE_BLUE_DOOR_2599(2599),
		MELZARS_MAZE_DOOR_2595(2595),
		MELZARS_MAZE_EXIT_DOOR_2602(2602),
		MELZARS_MAZE_GREEN_DOOR_2601(2601),
		MELZARS_MAZE_MAGENTA_DOOR_2600(2600),
		MELZARS_MAZE_ORANGE_DOOR_2597(2597),
		MELZARS_MAZE_RED_DOOR_2596(2596),
		MELZARS_MAZE_YELLOW_DOOR_2598(2598),

		// MEMBERS_GATE_1727(1727), // Taverley, Falador, Brimhaven, Wilderness, Edgeville Dungeon
		// MEMBERS_GATE_1728(1728), // Taverley, Falador, Brimhaven, Wilderness, Edgeville Dungeon

		MORYTANIA_BROKEN_FENCE_18411(18411),

		OLD_SCHOOL_MUSEUM_CURTAIN_31885(31885), // type = 9 is full blocked diagonal, type = 0 is wall

		PATERDOMUS_TEMPLE_CELL_DOOR_3463(3463),

		PEST_CONTROL_WALL_14216(14216),
		PEST_CONTROL_WALL_14217(14217),
		PEST_CONTROL_WALL_14218(14218),
		PEST_CONTROL_WALL_14219(14219),
		PEST_CONTROL_WALL_14225(14225),
		PEST_CONTROL_WALL_14226(14226),
		PEST_CONTROL_WALL_14228(14228),
		PEST_CONTROL_WALL_14229(14229),
		PEST_CONTROL_WALL_25636(25636), // type = 9 is full blocked diagonal, type = 0 is wall

		PORT_SARIM_PRISON_DOOR_9563(9563),
		PORT_SARIM_PRISON_DOOR_9565(9565),

		PRINCE_ALI_RESCUE_PRISON_GATE_2881(2881),

		RANGING_GUILD_DOOR_11665(11665),

		RAT_PITS_RAT_WALL_10335(10335), // type = 9 is full blocked diagonal, type = 2 is wall
		RAT_PITS_RAT_WALL_10337(10337), // type = 9 is full blocked diagonal, type = 2 is wall
		RAT_PITS_RAT_WALL_10342(10342), // type = 9 is full blocked diagonal, type = 2 is wall
		RAT_PITS_RAT_WALL_10344(10344), // type = 9 is full blocked diagonal, type = 2 is wall

		// Vampyrium (Sangvesti) doors that stay locked during The Blood Moon Rises until a key, the
		// crank wheel or an inside latch unlocks them; the plugin crosses them as transports gated on
		// each door's unlock varbit or its key.
		SANGVESTI_BLACKSMITH_DOOR_61821(61821),
		SANGVESTI_BASIC_HOUSE_1_DOOR_61822(61822),
		SANGVESTI_PUB_DOOR_61825(61825),
		SANGVESTI_PUB_BACK_DOOR_61826(61826),
		SANGVESTI_MYRMEL_MANOR_DOOR_61827(61827),
		SANGVESTI_MYRMEL_MANOR_BACK_DOOR_61828(61828),
		SANGVESTI_BANK_DOOR_61829(61829),
		SANGVESTI_SHADUM_MANOR_DOOR_61830(61830),
		SANGVESTI_SHADUM_MANOR_DOOR_M_61831(61831),
		SANGVESTI_FANCY_HOUSE_1_DOOR_61832(61832),
		SANGVESTI_FANCY_HOUSE_1_BACK_DOOR_61833(61833),
		SANGVESTI_VITUR_MANOR_DOOR_61834(61834),
		SANGVESTI_VITUR_MANOR_DOOR_M_61835(61835),
		SANGVESTI_FANCY_HOUSE_2_DOOR_61836(61836),
		SANGVESTI_FANCY_HOUSE_2_BACK_DOOR_61837(61837),
		SANGVESTI_FOOD_SHOP_DOOR_61838(61838),
		SANGVESTI_FOOD_SHOP_BACK_DOOR_61839(61839),
		SANGVESTI_CLOTHES_SHOP_DOOR_61840(61840),
		SANGVESTI_CLOTHES_SHOP_BACK_DOOR_61843(61843),
		SANGVESTI_FANCY_HOUSE_3_DOOR_61844(61844),
		SANGVESTI_FANCY_HOUSE_3_BACK_DOOR_61845(61845),
		SANGVESTI_CHAPEL_BACK_DOOR_1_61846(61846),
		SANGVESTI_CHAPEL_BACK_DOOR_2_61847(61847),
		SANGVESTI_INTERIOR_BANK_DOOR_61854(61854),

		SCRUBFOOTS_CAVE_CREVICE_40889(40889),

		SHANTAY_PASS_PRISON_DOOR_2692(2692),

		TAI_BWO_WANNAI_ROTTEN_VILLAGE_FENCE_9025(9025),
		TAI_BWO_WANNAI_PARTIAL_FENCE_9026(9026),
		TAI_BWO_WANNAI_SHORT_FENCE_9027(9027),
		TAI_BWO_WANNAI_MEDIUM_FENCE_9028(9028),
		TAI_BWO_WANNAI_VILLAGE_FENCE_9029(9029),

		// Quest-gated lever and urn-riddle doors; passage is modelled by transports.
		SCABARAS_LEVER_DOOR_43961(43961, 3405, 9248, 0),
		SCABARAS_URN_RIDDLE_DOOR_43962(43962, 3389, 9248, 0),

		TAVERLEY_DUNGEON_PRISON_DOOR_2143(2143),
		TAVERLEY_DUNGEON_PRISON_DOOR_2144(2144),
		TAVERLEY_DUNGEON_DUSTY_KEY_DOOR_2623(2623),
		TAVERLEY_DUNGEON_LOOSE_RAILING_28849(28849),

		TEMPLE_OF_IKOV_DOOR_102(102),

		TEMPLE_OF_MARIMBO_DUNGEON_EXIT_16061(16061),
		TEMPLE_OF_MARIMBO_DUNGEON_EXIT_16100(16100),

		TREE_GNOME_STRONGHOLD_PRISON_DOOR_3367(3367),
		
		TRELLIS_2149(2149),

		TROLL_STRONGHOLD_CELL_DOOR_3763(3763),
		TROLL_STRONGHOLD_CELL_DOOR_3765(3765),
		TROLL_STRONGHOLD_CELL_DOOR_3767(3767),
		TROLL_STRONGHOLD_EXIT_3772(3772),
		TROLL_STRONGHOLD_EXIT_3773(3773),
		TROLL_STRONGHOLD_EXIT_3774(3774),
		TROLL_STRONGHOLD_PRISON_DOOR_3780(3780),

		VARROCK_FENCE_SHORTCUT_16518(16518),

		VIYELDI_CAVES_CREVICE_2918(2918),

		WATERFALL_DUNGEON_DOOR_2002(2002),

		CLOCK_TOWER_BOARDED_UP_DOOR_34932(34932),

		WEISS_BROKEN_FENCE_46815(46815),
		WEISS_BROKEN_FENCE_46816(46816),
		WEISS_BROKEN_FENCE_46817(46817),

		WILDERNESS_RESOURCE_AREA_GATE_26760(26760),

		YANILLE_DUNGEON_DOOR_11728(11728),
		YANILLE_GRAPPLE_WALL_17047(17047),
		YANILLE_GRAPPLE_WALL_17048(17058),
		YANILLE_MAGIC_GUILD_DOOR_1732(1732),
		YANILLE_MAGIC_GUILD_DOOR_1733(1733),

		// Market entrances require a diamond; model passage with transports.
		ZANARIS_MARKET_DOOR_12045(12045, 2469, 4438, 0),
		ZANARIS_MARKET_DOOR_12047(12047, 2469, 4437, 0),
		ZANARIS_MARKET_SOUTH_DOOR_12045(12045, 2466, 4434, 0),
		ZANARIS_MARKET_SOUTH_DOOR_12047(12047, 2465, 4434, 0),

		ZANARIS_SHED_DOOR_2406(2406),
		;

		/**
		 * The object ID to be excluded
		 */
		private final int id;

		/**
		 * Whether the exclusion tile should be blocked or empty
		 */
		private final boolean tile;

		/**
		 * Optional placement coordinates. When x >= 0 the exclusion only applies
		 * to the object placed at exactly (x, y, z); shared object ids such as
		 * generic doors must use this so other placements stay untouched.
		 */
		private final int x;
		private final int y;
		private final int z;

		/**
		 * Coordinate-scoped exclusions that actually matched a placement during
		 * this dump. A scoped exclusion that never matches is almost always a
		 * stale coordinate after a cache revision moved the object, which
		 * silently re-opens whatever it was blocking.
		 */
		private static final Set<Exclusion> MATCHED = Collections.synchronizedSet(new HashSet<>());

		/**
		 * Exclusions grouped by object id, preserving declaration order within
		 * each bucket so first-match semantics are unchanged.
		 */
		private static final Map<Integer, List<Exclusion>> BY_ID = new HashMap<>();

		static
		{
			for (Exclusion exclusion : values())
			{
				BY_ID.computeIfAbsent(exclusion.id, k -> new ArrayList<>()).add(exclusion);
			}
		}

		Exclusion(int id)
		{
			this(id, FlagMap.TILE_BLOCKED);
		}

		Exclusion(int id, boolean tile)
		{
			this(id, tile, -1, -1, -1);
		}

		Exclusion(int id, int x, int y, int z)
		{
			this(id, FlagMap.TILE_BLOCKED, x, y, z);
		}

		Exclusion(int id, boolean tile, int x, int y, int z)
		{
			this.id = id;
			this.tile = tile;
			this.x = x;
			this.y = y;
			this.z = z;
		}

		public static Boolean matches(int id, int x, int y, int z)
		{
			// Hunter footprint trail objects (Fossil Island, Death Plateau, etc.).
			// These are decorative trail tiles that the dumper otherwise treats as
			// blocking. See issues #233 and #270; ID range from Owain94's enumeration
			// of HUNTING_TRAIL9_* through HUNTING_TRAIL12_* in the gameval cache.
			if (id >= 31303 && id <= 31419)
			{
				return FlagMap.TILE_DEFAULT;
			}
			// Dwarf Cannon damaged railings (issue #203). The 17 variants 15589-15603
			// are wallOrDoor=1 so the dumper otherwise treats them as a passable door.
			// All variants must block — the railings are only crossed via the quest's
			// inspect action, not by ordinary movement. 15604 and 15605 are legitimate gates.
			if (id >= 15589 && id <= 15603)
			{
				return FlagMap.TILE_BLOCKED;
			}
			for (Exclusion exclusion : BY_ID.getOrDefault(id, Collections.emptyList()))
			{
				if (exclusion.x >= 0
					&& (exclusion.x != x || exclusion.y != y || exclusion.z != z))
				{
					continue;
				}
				MATCHED.add(exclusion);
				return exclusion.tile;
			}
			return null;
		}

		public static void warnUnmatched()
		{
			for (Exclusion exclusion : values())
			{
				if (exclusion.x >= 0 && !MATCHED.contains(exclusion))
				{
					System.out.println("Warning: scoped exclusion " + exclusion.name()
						+ " matched no object at (" + exclusion.x + ", " + exclusion.y + ", " + exclusion.z + ")");
				}
			}
		}
	}
}
