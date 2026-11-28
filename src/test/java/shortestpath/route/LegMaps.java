package shortestpath.route;

import com.google.gson.JsonObject;
import com.google.gson.JsonParser;
import java.awt.BasicStroke;
import java.awt.Color;
import java.awt.Font;
import java.awt.FontMetrics;
import java.awt.Graphics2D;
import java.awt.RenderingHints;
import java.awt.geom.Path2D;
import java.awt.image.BufferedImage;
import java.io.ByteArrayInputStream;
import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.TreeMap;
import javax.imageio.ImageIO;
import shortestpath.WorldPointUtil;

/**
 * Draws an itinerary's legs on CollisionLab's cache-rendered map tiles
 * (https://tiles.collisionlab.world, layout {@code explv-tms-v1}: one 256px PNG per 64×64 map
 * square, 4px per tile, TMS rows from the south).
 *
 * <p>One image per leg, with one panel per walking section: a leg breaks at each transport and each
 * plane change. Each panel marks the section's start S, its end E, and the step's target T when T is
 * nearby on that plane. Transport origins are numbered, and the numbers are listed under the
 * panels. One overview per plane shows every leg's walking on it, numbered by step. Tiles are
 * checked against the version's {@code index.json} hashes and cached under the output directory. A
 * square absent from the index is intentionally black; a listed square that fails to download is an
 * error.
 */
final class LegMaps {
    static final String BASE = "https://tiles.collisionlab.world";
    static final String DEFAULT_VERSION = "2746-07d92fc06f50";
    private static final int TILE_PX = 4;
    private static final int PANEL_TARGET_PX = 640;
    private static final int MAX_PANEL_TILES = 420;
    private static final Color PATH = new Color(232, 52, 210);
    private static final Color START = new Color(40, 200, 70);
    private static final Color END = new Color(230, 40, 40);
    private static final Color TARGET = new Color(255, 200, 0);
    private static final Color TRANSPORT = new Color(255, 140, 0);
    private static final Color[] LEG_COLOURS = {
        new Color(232, 52, 210), new Color(0, 200, 255), new Color(255, 200, 0), new Color(120, 255, 80),
        new Color(255, 90, 60), new Color(170, 120, 255), new Color(255, 255, 255), new Color(0, 255, 170)};

    /** One routed step, as the runner saw it. */
    static final class Leg {
        final int index;
        final String name;
        /** The itinerary step's note, or null. */
        final String note;
        final int target;
        final boolean reached;
        final Integer cost;
        /** Packed tiles from the leg's start to its end. */
        final List<Integer> path;
        /** Path index of each transport's landing, with its label. */
        final Map<Integer, String> transports;
        /** Where the step's interaction left the player, or null. */
        final Integer landing;
        /** The step's failed expectations. */
        final List<String> failures;

        Leg(int index, String name, String note, int target, boolean reached, Integer cost, List<Integer> path,
                Map<Integer, String> transports, Integer landing, List<String> failures) {
            this.index = index;
            this.name = name;
            this.note = note;
            this.landing = landing;
            this.failures = failures;
            this.target = target;
            this.reached = reached;
            this.cost = cost;
            this.path = path;
            this.transports = transports;
        }
    }

    /**
     * A walking section: path tiles on one plane joined by walking or by a short transport (a door,
     * a stile: same plane, at most two tiles), which is drawn inline.
     */
    private static final class Section {
        final List<Integer> tiles = new ArrayList<>();
        /** Short transports inside the section: tile index (the landing) to transport number. */
        final Map<Integer, Integer> inline = new TreeMap<>();
        /** Transport number taken at the end of the section, or 0. */
        int leavesBy;
        int plane() { return WorldPointUtil.unpackWorldPlane(tiles.get(0)); }
    }

    private final Path dir;
    private final String style;
    private final String version;
    private final HttpClient http = HttpClient.newBuilder().followRedirects(HttpClient.Redirect.NORMAL).build();
    private Map<String, String> index;
    private final Map<String, BufferedImage> squares = new HashMap<>();
    private final Set<String> missing = new LinkedHashSet<>();

    LegMaps(Path dir, String style, String version) {
        this.dir = dir;
        this.style = style;
        this.version = version;
    }

    /**
     * Writes the leg images, the plane overviews and {@code index.html}, which shows them in order
     * with each step's result; returns the files written, the page last.
     */
    List<Path> render(String title, List<String> summary, List<Leg> legs) throws IOException {
        Files.createDirectories(dir);
        List<Path> written = new ArrayList<>();
        List<Path> legFiles = new ArrayList<>();
        for (Leg leg : legs) {
            Path file = dir.resolve(String.format(Locale.ROOT, "%02d-%s.png", leg.index, slug(leg.name)));
            ImageIO.write(legImage(leg), "png", file.toFile());
            written.add(file);
            legFiles.add(file);
        }
        List<Path> overviews = new ArrayList<>();
        Map<Integer, List<Object[]>> byPlane = new TreeMap<>();
        for (Leg leg : legs) {
            for (Section section : sections(leg)) {
                byPlane.computeIfAbsent(section.plane(), p -> new ArrayList<>()).add(new Object[] {leg, section});
            }
        }
        for (Map.Entry<Integer, List<Object[]>> plane : byPlane.entrySet()) {
            List<List<Object[]>> groups = nearbyGroups(plane.getValue());
            for (int g = 0; g < groups.size(); g++) {
                BufferedImage overview = overview(title, plane.getKey(), groups.get(g));
                if (overview == null) continue;
                String suffix = groups.size() == 1 ? "" : "-" + (char) ('a' + g);
                Path file = dir.resolve("overview-plane" + plane.getKey() + suffix + ".png");
                ImageIO.write(overview, "png", file.toFile());
                written.add(file);
                overviews.add(file);
            }
        }
        Path page = dir.resolve("index.html");
        Files.writeString(page, page(title, summary, legs, legFiles, overviews), java.nio.charset.StandardCharsets.UTF_8);
        written.add(page);
        return written;
    }

    /** One page: the run's summary, its failures linked to their steps, the overviews, then each step. */
    private String page(String title, List<String> summary, List<Leg> legs, List<Path> legFiles, List<Path> overviews) {
        StringBuilder html = new StringBuilder();
        html.append("<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">")
            .append("<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">")
            .append("<title>").append(escape(title)).append("</title><style>")
            .append("body{background:#18181c;color:#e8e8ea;font:14px/1.45 system-ui,sans-serif;margin:16px;max-width:1800px}")
            .append("a{color:#8cc8ff}h1{font-size:20px;margin:0 0 6px}h2{font-size:16px;border-top:1px solid #3a3a42;padding-top:14px;margin-top:28px}")
            .append("img{max-width:100%;display:block;margin:8px 0}.meta{color:#a8a8b0}.fail{color:#ff7a7a}.ok{color:#7ae08a}")
            .append("code{background:#26262c;padding:1px 4px;border-radius:3px}ul{margin:4px 0 8px}nav a{margin-right:10px}")
            .append("</style></head><body>\n");
        html.append("<h1>").append(escape(title)).append("</h1>\n");
        for (String line : summary) html.append("<div class=\"meta\">").append(escape(line)).append("</div>\n");

        List<Leg> failing = new ArrayList<>();
        for (Leg leg : legs) if (!leg.failures.isEmpty()) failing.add(leg);
        if (failing.isEmpty()) {
            html.append("<p class=\"ok\">Every step met its expectations.</p>\n");
        } else {
            html.append("<p class=\"fail\">").append(failing.size()).append(" step(s) failed:</p><ul>\n");
            for (Leg leg : failing) {
                html.append("<li><a href=\"#").append(anchor(leg)).append("\">").append(leg.index).append(". ")
                    .append(escape(leg.name)).append("</a>: ").append(escape(String.join("; ", leg.failures))).append("</li>\n");
            }
            html.append("</ul>\n");
        }

        html.append("<nav>");
        if (!overviews.isEmpty()) html.append("<a href=\"#overviews\">Overviews</a>");
        for (Leg leg : legs) {
            html.append("<a href=\"#").append(anchor(leg)).append("\"").append(leg.failures.isEmpty() ? "" : " class=\"fail\"")
                .append(">").append(leg.index).append(". ").append(escape(leg.name)).append("</a>");
        }
        html.append("</nav>\n");

        if (!overviews.isEmpty()) {
            html.append("<h2 id=\"overviews\">Overviews</h2>\n");
            for (Path file : overviews) image(html, file);
        }
        for (int i = 0; i < legs.size(); i++) {
            Leg leg = legs.get(i);
            html.append("<h2 id=\"").append(anchor(leg)).append("\">").append(leg.index).append(". ").append(escape(leg.name))
                .append("</h2>\n<div>").append(escape(coordinate(leg.path.get(0)))).append(" → ").append(escape(coordinate(leg.target)))
                .append(": ");
            if (leg.reached) {
                html.append("<span class=\"ok\">reached</span> ").append(escape(coordinate(leg.path.get(leg.path.size() - 1))))
                    .append(", ").append(leg.cost).append(" ticks");
            } else {
                html.append("<span class=\"fail\">not reached</span>");
            }
            if (!leg.transports.isEmpty()) html.append(", via ").append(escape(String.join(", ", leg.transports.values())));
            if (leg.landing != null) html.append(", then lands at ").append(escape(coordinate(leg.landing)));
            html.append("</div>\n");
            if (leg.note != null) html.append("<div class=\"meta\">").append(escape(leg.note)).append("</div>\n");
            for (String failure : leg.failures) html.append("<div class=\"fail\">✗ ").append(escape(failure)).append("</div>\n");
            image(html, legFiles.get(i));
        }
        html.append("</body></html>\n");
        return html.toString();
    }

    private static void image(StringBuilder html, Path file) {
        String name = file.getFileName().toString();
        html.append("<a href=\"").append(escape(name)).append("\"><img src=\"").append(escape(name))
            .append("\" alt=\"").append(escape(name)).append("\"></a>\n");
    }

    private static String anchor(Leg leg) {
        return "step-" + leg.index;
    }

    private static String escape(String text) {
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\"", "&quot;");
    }

    /**
     * Sections grouped so each group fits one overview: a section joins the first group whose box,
     * grown to include it, stays within the overview size (the surface and a dungeon below it, on
     * the same plane, end up apart).
     */
    private static List<List<Object[]>> nearbyGroups(List<Object[]> sections) {
        List<List<Object[]>> groups = new ArrayList<>();
        List<int[]> boxes = new ArrayList<>();
        for (Object[] entry : sections) {
            int[] box = bounds(((Section) entry[1]).tiles);
            int joined = -1;
            for (int g = 0; g < groups.size() && joined < 0; g++) {
                int[] union = union(boxes.get(g), box);
                if (union[2] - union[0] <= MAX_PANEL_TILES && union[3] - union[1] <= MAX_PANEL_TILES) {
                    boxes.set(g, union);
                    joined = g;
                }
            }
            if (joined < 0) {
                groups.add(new ArrayList<>());
                boxes.add(box);
                joined = groups.size() - 1;
            }
            groups.get(joined).add(entry);
        }
        return groups;
    }

    private static List<Section> sections(Leg leg) {
        List<Section> sections = new ArrayList<>();
        if (leg.path.isEmpty()) return sections;
        Section current = new Section();
        current.tiles.add(leg.path.get(0));
        int transportNumber = 0;
        for (int i = 1; i < leg.path.size(); i++) {
            int from = leg.path.get(i - 1);
            int to = leg.path.get(i);
            boolean transport = leg.transports.containsKey(i);
            if (transport) transportNumber++;
            boolean samePlane = WorldPointUtil.unpackWorldPlane(from) == WorldPointUtil.unpackWorldPlane(to);
            int distance = WorldPointUtil.distanceBetween2D(from, to);
            if (samePlane && (transport ? distance <= 2 : distance <= 1)) {
                if (transport) current.inline.put(current.tiles.size(), transportNumber);
                current.tiles.add(to);
            } else {
                current.leavesBy = transport ? transportNumber : 0;
                sections.add(current);
                current = new Section();
                current.tiles.add(to);
            }
        }
        sections.add(current);
        return sections;
    }

    private BufferedImage legImage(Leg leg) throws IOException {
        missing.clear();
        List<Section> sections = sections(leg);
        List<BufferedImage> panels = new ArrayList<>();
        for (int s = 0; s < sections.size(); s++) {
            Section section = sections.get(s);
            int arriving = s == 0 ? 0 : sections.get(s - 1).leavesBy;
            String caption = (s == 0 ? "start" : arriving > 0 ? "after transport " + arriving : "after a jump")
                + (section.leavesBy > 0 ? " → transport " + section.leavesBy : s == sections.size() - 1 ? " → end" : "");
            boolean last = s == sections.size() - 1;
            panels.add(panel(section, last ? leg.target : WorldPointUtil.UNDEFINED, caption));
        }

        if (!leg.reached) {
            // Where the step wanted to go, on its own plane, for comparison with where the player stood.
            panels.add(panel(new Section(), leg.target, "Quest Helper target (no route)"));
        }

        List<String> header = new ArrayList<>();
        header.add(String.format(Locale.ROOT, "Step %d: %s   %s → %s   %s", leg.index, leg.name,
            coordinate(leg.path.isEmpty() ? leg.target : leg.path.get(0)), coordinate(leg.target),
            leg.reached ? "reached " + coordinate(leg.path.get(leg.path.size() - 1)) + ", " + leg.cost + " ticks"
                : "NOT REACHED"));
        int n = 0;
        for (Map.Entry<Integer, String> transport : new TreeMap<>(leg.transports).entrySet()) {
            n++;
            int i = transport.getKey();
            header.add(String.format(Locale.ROOT, "  %d: %s   %s → %s", n, transport.getValue(),
                coordinate(leg.path.get(i - 1)), coordinate(leg.path.get(i))));
        }
        header.add("S start   E end   T Quest Helper target   pink: walking   numbered: transport origin"
            + " (doors and stiles stay in their walking panel)");
        return compose(header, panels);
    }

    /** A panel around {@code tiles} (and {@code target} when nearby on the same plane). */
    private BufferedImage panel(Section section, int target, String caption) throws IOException {
        List<Integer> tiles = section.tiles;
        int leavesBy = section.leavesBy;
        int plane = tiles.isEmpty() ? WorldPointUtil.unpackWorldPlane(target) : WorldPointUtil.unpackWorldPlane(tiles.get(0));
        int[] box = bounds(tiles);
        boolean showTarget = target != WorldPointUtil.UNDEFINED && WorldPointUtil.unpackWorldPlane(target) == plane
            && (box == null || near(box, target, 40));
        if (showTarget) box = extend(box, target);
        box = pad(box, 5, 16);
        int scale = scaleFor(box);
        BufferedImage image = basemap(box, plane, scale);
        Graphics2D g = graphics(image);
        drawPath(g, box, scale, tiles, PATH);
        for (Map.Entry<Integer, Integer> inline : section.inline.entrySet()) {
            outline(g, box, scale, tiles.get(inline.getKey() - 1), TRANSPORT, String.valueOf(inline.getValue()), false);
        }
        if (showTarget) outline(g, box, scale, target, TARGET, "T", true);
        if (!tiles.isEmpty()) {
            outline(g, box, scale, tiles.get(0), START, "S", false);
            int last = tiles.get(tiles.size() - 1);
            if (leavesBy > 0) {
                outline(g, box, scale, last, TRANSPORT, String.valueOf(leavesBy), false);
            } else {
                outline(g, box, scale, last, END, "E", false);
            }
        }
        label(g, 6, 18, caption + "   plane " + plane + "   " + box[0] + "/" + box[1] + " – " + (box[2] - 1) + "/" + (box[3] - 1));
        g.dispose();
        return image;
    }

    private BufferedImage overview(String title, int plane, List<Object[]> sections) throws IOException {
        missing.clear();
        int[] box = null;
        for (Object[] entry : sections) box = union(box, bounds(((Section) entry[1]).tiles));
        box = pad(box, 8, 32);
        if (box[2] - box[0] > 3 * MAX_PANEL_TILES || box[3] - box[1] > 3 * MAX_PANEL_TILES) return null;
        int scale = Math.max(TILE_PX, TILE_PX * Math.min(4, (2 * PANEL_TARGET_PX) / (TILE_PX * Math.max(box[2] - box[0], box[3] - box[1]))));
        BufferedImage image = basemap(box, plane, scale);
        Graphics2D g = graphics(image);
        for (Object[] entry : sections) {
            Leg leg = (Leg) entry[0];
            Section section = (Section) entry[1];
            Color colour = LEG_COLOURS[(leg.index - 1) % LEG_COLOURS.length];
            drawPath(g, box, scale, section.tiles, colour);
            int[] c = centre(box, scale, section.tiles.get(0));
            g.setColor(colour);
            g.fillOval(c[0] - 9, c[1] - 9, 18, 18);
            g.setColor(Color.BLACK);
            g.setFont(new Font(Font.SANS_SERIF, Font.BOLD, 12));
            String number = String.valueOf(leg.index);
            FontMetrics m = g.getFontMetrics();
            g.drawString(number, c[0] - m.stringWidth(number) / 2, c[1] + 4);
        }
        g.dispose();
        List<String> header = new ArrayList<>();
        header.add(title + "   overview, plane " + plane);
        header.add("Each step's walking on this plane, numbered at its start (step numbers as in the leg images).");
        return compose(header, List.of(image));
    }

    // --- layout ---------------------------------------------------------------------------------

    private BufferedImage compose(List<String> header, List<BufferedImage> panels) {
        int columns = Math.min(3, panels.size());
        int rows = (panels.size() + columns - 1) / columns;
        int[] colWidth = new int[columns];
        int[] rowHeight = new int[rows];
        for (int i = 0; i < panels.size(); i++) {
            colWidth[i % columns] = Math.max(colWidth[i % columns], panels.get(i).getWidth());
            rowHeight[i / columns] = Math.max(rowHeight[i / columns], panels.get(i).getHeight());
        }
        int gap = 8;
        int headerHeight = 10 + 17 * header.size();
        int footerHeight = 22 + (missing.isEmpty() ? 0 : 17);
        int width = gap;
        for (int w : colWidth) width += w + gap;
        int height = headerHeight + footerHeight;
        for (int h : rowHeight) height += h + gap;
        BufferedImage probe = new BufferedImage(1, 1, BufferedImage.TYPE_INT_RGB);
        Graphics2D measure = probe.createGraphics();
        measure.setFont(new Font(Font.SANS_SERIF, Font.BOLD, 13));
        for (String line : header) width = Math.max(width, measure.getFontMetrics().stringWidth(line) + 2 * gap);
        measure.dispose();
        width = Math.max(width, 720);
        BufferedImage image = new BufferedImage(width, height, BufferedImage.TYPE_INT_RGB);
        Graphics2D g = graphics(image);
        g.setColor(new Color(24, 24, 28));
        g.fillRect(0, 0, width, height);
        g.setColor(Color.WHITE);
        g.setFont(new Font(Font.SANS_SERIF, Font.BOLD, 13));
        int y = 20;
        for (int i = 0; i < header.size(); i++) {
            if (i == 1) g.setFont(new Font(Font.SANS_SERIF, Font.PLAIN, 12));
            g.drawString(header.get(i), gap, y);
            y += 17;
        }
        int top = headerHeight;
        for (int r = 0; r < rows; r++) {
            int left = gap;
            for (int c = 0; c < columns; c++) {
                int i = r * columns + c;
                if (i < panels.size()) g.drawImage(panels.get(i), left, top, null);
                left += colWidth[c] + gap;
            }
            top += rowHeight[r] + gap;
        }
        g.setColor(new Color(180, 180, 180));
        g.setFont(new Font(Font.SANS_SERIF, Font.PLAIN, 11));
        g.drawString("North up. Basemap: CollisionLab " + style + " " + version + " (" + BASE + ").", gap, height - 8
            - (missing.isEmpty() ? 0 : 17));
        if (!missing.isEmpty()) {
            g.setColor(new Color(255, 120, 120));
            g.drawString("Squares not in the tile index (drawn black): " + String.join(", ", missing), gap, height - 8);
        }
        g.dispose();
        return image;
    }

    private static Graphics2D graphics(BufferedImage image) {
        Graphics2D g = image.createGraphics();
        g.setRenderingHint(RenderingHints.KEY_ANTIALIASING, RenderingHints.VALUE_ANTIALIAS_ON);
        g.setRenderingHint(RenderingHints.KEY_TEXT_ANTIALIASING, RenderingHints.VALUE_TEXT_ANTIALIAS_ON);
        return g;
    }

    private static void drawPath(Graphics2D g, int[] box, int scale, List<Integer> tiles, Color colour) {
        if (tiles.size() < 2) return;
        Path2D.Double line = new Path2D.Double();
        for (int i = 0; i < tiles.size(); i++) {
            int[] c = centre(box, scale, tiles.get(i));
            if (i == 0) line.moveTo(c[0], c[1]); else line.lineTo(c[0], c[1]);
        }
        g.setStroke(new BasicStroke(Math.max(3f, scale / 3f), BasicStroke.CAP_ROUND, BasicStroke.JOIN_ROUND));
        g.setColor(new Color(0, 0, 0, 160));
        g.draw(line);
        g.setStroke(new BasicStroke(Math.max(2f, scale / 5f), BasicStroke.CAP_ROUND, BasicStroke.JOIN_ROUND));
        g.setColor(colour);
        g.draw(line);
    }

    private static void outline(Graphics2D g, int[] box, int scale, int tile, Color colour, String letter, boolean dashed) {
        int left = (WorldPointUtil.unpackWorldX(tile) - box[0]) * scale;
        int upper = (box[3] - WorldPointUtil.unpackWorldY(tile) - 1) * scale;
        g.setStroke(dashed ? new BasicStroke(3f, BasicStroke.CAP_BUTT, BasicStroke.JOIN_MITER, 10f, new float[] {5f, 3f}, 0f)
            : new BasicStroke(3f));
        g.setColor(Color.BLACK);
        g.drawRect(left - 1, upper - 1, scale + 2, scale + 2);
        g.setColor(colour);
        g.drawRect(left, upper, scale, scale);
        g.setFont(new Font(Font.SANS_SERIF, Font.BOLD, 14));
        int x = left + scale + 3;
        int y = upper + 4;
        g.setColor(Color.BLACK);
        g.drawString(letter, x + 1, y + 1);
        g.setColor(colour);
        g.drawString(letter, x, y);
    }

    private static void label(Graphics2D g, int x, int y, String text) {
        g.setFont(new Font(Font.SANS_SERIF, Font.BOLD, 12));
        FontMetrics m = g.getFontMetrics();
        g.setColor(new Color(0, 0, 0, 170));
        g.fillRect(x - 3, y - m.getAscent() - 1, m.stringWidth(text) + 6, m.getHeight() + 2);
        g.setColor(Color.WHITE);
        g.drawString(text, x, y);
    }

    private static int[] centre(int[] box, int scale, int tile) {
        return new int[] {(WorldPointUtil.unpackWorldX(tile) - box[0]) * scale + scale / 2,
            (box[3] - WorldPointUtil.unpackWorldY(tile) - 1) * scale + scale / 2};
    }

    /** Half-open {x0, y0, x1, y1}, or null for no tiles. */
    private static int[] bounds(List<Integer> tiles) {
        int[] box = null;
        for (int tile : tiles) box = extend(box, tile);
        return box;
    }

    private static int[] extend(int[] box, int tile) {
        int x = WorldPointUtil.unpackWorldX(tile), y = WorldPointUtil.unpackWorldY(tile);
        if (box == null) return new int[] {x, y, x + 1, y + 1};
        return new int[] {Math.min(box[0], x), Math.min(box[1], y), Math.max(box[2], x + 1), Math.max(box[3], y + 1)};
    }

    private static int[] union(int[] a, int[] b) {
        if (a == null) return b;
        if (b == null) return a;
        return new int[] {Math.min(a[0], b[0]), Math.min(a[1], b[1]), Math.max(a[2], b[2]), Math.max(a[3], b[3])};
    }

    private static boolean near(int[] box, int tile, int distance) {
        int x = WorldPointUtil.unpackWorldX(tile), y = WorldPointUtil.unpackWorldY(tile);
        return x >= box[0] - distance && x < box[2] + distance && y >= box[1] - distance && y < box[3] + distance;
    }

    /** Pads by {@code padding} and grows to at least {@code minimum} tiles a side, capped in size. */
    private static int[] pad(int[] box, int padding, int minimum) {
        int x0 = box[0] - padding, y0 = box[1] - padding, x1 = box[2] + padding, y1 = box[3] + padding;
        int growX = Math.max(0, minimum - (x1 - x0)), growY = Math.max(0, minimum - (y1 - y0));
        x0 -= growX / 2; x1 += growX - growX / 2;
        y0 -= growY / 2; y1 += growY - growY / 2;
        if (x1 - x0 > MAX_PANEL_TILES * 3 || y1 - y0 > MAX_PANEL_TILES * 3) {
            throw new IllegalStateException("section too large to draw: " + (x1 - x0) + "×" + (y1 - y0) + " tiles");
        }
        return new int[] {x0, y0, x1, y1};
    }

    private static int scaleFor(int[] box) {
        int tiles = Math.max(box[2] - box[0], box[3] - box[1]);
        return TILE_PX * Math.max(1, Math.min(9, PANEL_TARGET_PX / (TILE_PX * tiles)));
    }

    // --- tiles ----------------------------------------------------------------------------------

    /** The basemap for {@code box} at {@code scale} pixels per tile (nearest-neighbour enlarged). */
    private BufferedImage basemap(int[] box, int plane, int scale) throws IOException {
        int x0 = box[0], y0 = box[1], x1 = box[2], y1 = box[3];
        BufferedImage native4 = new BufferedImage((x1 - x0) * TILE_PX, (y1 - y0) * TILE_PX, BufferedImage.TYPE_INT_RGB);
        Graphics2D g = native4.createGraphics();
        for (int sx = Math.floorDiv(x0, 64); sx <= Math.floorDiv(x1 - 1, 64); sx++) {
            for (int sy = Math.floorDiv(y0, 64); sy <= Math.floorDiv(y1 - 1, 64); sy++) {
                BufferedImage square = square(sx, sy, plane);
                if (square != null) {
                    g.drawImage(square, (sx * 64 - x0) * TILE_PX, (y1 - (sy + 1) * 64) * TILE_PX, null);
                }
            }
        }
        g.dispose();
        if (scale == TILE_PX) return native4;
        BufferedImage scaled = new BufferedImage(native4.getWidth() * scale / TILE_PX, native4.getHeight() * scale / TILE_PX,
            BufferedImage.TYPE_INT_RGB);
        Graphics2D s = scaled.createGraphics();
        s.setRenderingHint(RenderingHints.KEY_INTERPOLATION, RenderingHints.VALUE_INTERPOLATION_NEAREST_NEIGHBOR);
        s.drawImage(native4, 0, 0, scaled.getWidth(), scaled.getHeight(), null);
        s.dispose();
        return scaled;
    }

    private BufferedImage square(int sx, int sy, int plane) throws IOException {
        String key = (plane == 0 ? "" : "p" + plane + "/") + "8/" + (sx - 15) + "/" + (sy - 19) + ".png";
        if (squares.containsKey(key)) return squares.get(key);
        String hash = index().get(key);
        BufferedImage image = null;
        if (hash == null) {
            missing.add(key);
        } else {
            Path cached = dir.resolve(".tiles").resolve(style).resolve(version).resolve(key);
            byte[] bytes = Files.exists(cached) ? Files.readAllBytes(cached) : null;
            if (bytes == null || !hash.equals(sha256(bytes))) {
                bytes = fetch(BASE + "/" + style + "/" + version + "/" + key);
                if (!hash.equals(sha256(bytes))) throw new IOException("tile " + key + " does not match index.json");
                Files.createDirectories(cached.getParent());
                Files.write(cached, bytes);
            }
            image = ImageIO.read(new ByteArrayInputStream(bytes));
        }
        squares.put(key, image);
        return image;
    }

    private Map<String, String> index() throws IOException {
        if (index != null) return index;
        JsonObject manifest = JsonParser.parseString(new String(fetch(BASE + "/" + style + "/" + version + "/manifest.json"),
            java.nio.charset.StandardCharsets.UTF_8)).getAsJsonObject();
        if (!"explv-tms-v1".equals(manifest.get("layout").getAsString())) {
            throw new IOException("unsupported tile layout " + manifest.get("layout"));
        }
        JsonObject json = JsonParser.parseString(new String(fetch(BASE + "/" + style + "/" + version + "/index.json"),
            java.nio.charset.StandardCharsets.UTF_8)).getAsJsonObject();
        index = new HashMap<>();
        json.entrySet().forEach(e -> index.put(e.getKey(), e.getValue().getAsString()));
        return index;
    }

    private byte[] fetch(String url) throws IOException {
        try {
            HttpResponse<byte[]> response = http.send(HttpRequest.newBuilder(URI.create(url))
                .header("User-Agent", "shortest-path-tooling").build(), HttpResponse.BodyHandlers.ofByteArray());
            if (response.statusCode() != 200) throw new IOException("GET " + url + " -> HTTP " + response.statusCode());
            return response.body();
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new IOException("interrupted fetching " + url, e);
        }
    }

    private static String sha256(byte[] bytes) {
        try {
            StringBuilder hex = new StringBuilder();
            for (byte b : MessageDigest.getInstance("SHA-256").digest(bytes)) hex.append(String.format("%02x", b));
            return hex.toString();
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException(e);
        }
    }

    private static String coordinate(int packed) {
        return ItineraryCli.coordinate(packed);
    }

    private static String slug(String name) {
        return name.replaceAll("[^A-Za-z0-9_-]+", "-");
    }
}
