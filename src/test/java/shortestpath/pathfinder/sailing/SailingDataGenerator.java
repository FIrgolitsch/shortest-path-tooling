package shortestpath.pathfinder.sailing;

import java.io.ByteArrayInputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;
import java.util.SortedMap;
import java.util.TreeMap;
import shortestpath.pathfinder.CollisionMap;
import shortestpath.pathfinder.SplitFlagMap;

/**
 * Writes the collision map's sailing layer ({@link SeaFlags#LAYER}) from the collision map and the moorings: the sea
 * ({@link SailingLayerBuilder}), the per-tile {@link SeaFlags} ({@link SeaFlagsBuilder}), the legs between moorings
 * ({@link SailingLegsBuilder}) and a fingerprint
 * of the inputs. Run it with the {@code sailingData} task whenever the
 * collision map, the moorings or the sailing rules change, and before the routing cuts, whose fingerprint covers the
 * whole collision map. The plugin's {@code SailingDataTest} fails while the committed data is stale.
 */
public final class SailingDataGenerator
{
	private SailingDataGenerator()
	{
	}

	public static void main(String[] args) throws Exception
	{
		Path resources = Path.of(args.length > 0 ? args[0] : "src/main/resources");
		Path zipPath = resources.resolve("collision-map.zip");
		byte[] zip = Files.readAllBytes(zipPath);
		List<SailingMooring> moorings = SailingMoorings.all();
		long started = System.nanoTime();
		int threads = Math.max(1, Runtime.getRuntime().availableProcessors());
		SplitFlagMap split = SplitFlagMap.fromZip(new ByteArrayInputStream(zip));
		CollisionMap map = new CollisionMap(split);
		Map<Integer, Integer> sea = SailingLayerBuilder.sea(split, moorings);
		System.err.printf("sea: %d tiles at %.1f s%n", sea.size(), (System.nanoTime() - started) / 1e9);
		byte[] flags = SeaFlagsBuilder.build(map, sea, moorings, SailingLayerBuilder::tileLayer);
		System.err.printf("flags: %d bytes at %.1f s%n", flags.length, (System.nanoTime() - started) / 1e9);
		SeaFlags seaFlags = SeaFlags.of(map, flags);
		byte[] legs = SailingLegsBuilder.build(map, seaFlags, moorings, threads);
		SortedMap<String, byte[]> layer = new TreeMap<>();
		layer.put(SeaFlags.ENTRY, flags);
		layer.put(SailingLegs.ENTRY, legs);
		layer.put(SeaFlags.INPUTS, SailingDataFingerprint.of(zip, moorings).getBytes(StandardCharsets.UTF_8));
		byte[] written = SailingLayerBuilder.withLayer(zip, layer);
		Files.write(zipPath, written);
		System.err.printf("wrote %s (%d KB; legs %d KB) at %.1f s%n", zipPath, written.length / 1024, legs.length / 1024,
			(System.nanoTime() - started) / 1e9);
	}
}
