package com.questhelper;

import com.google.gson.Gson;
import com.google.gson.GsonBuilder;
import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonNull;
import com.google.gson.JsonObject;
import com.google.gson.JsonPrimitive;
import com.questhelper.panel.PanelDetails;
import com.questhelper.questhelpers.QuestHelper;
import com.questhelper.questinfo.QuestHelperQuest;
import com.questhelper.requirements.Requirement;
import com.questhelper.requirements.zone.Zone;
import com.questhelper.steps.ConditionalStep;
import com.questhelper.steps.DetailedQuestStep;
import com.questhelper.steps.OwnerStep;
import com.questhelper.steps.QuestStep;
import java.io.IOException;
import java.lang.reflect.Array;
import java.lang.reflect.Field;
import java.lang.reflect.Modifier;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.ArrayList;
import java.util.Collection;
import java.util.IdentityHashMap;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.regex.Pattern;
import net.runelite.api.Quest;
import net.runelite.api.coords.WorldPoint;

/**
 * Dumps Quest Helper quests as JSON without a game client: each helper is built and initialised in
 * Quest Helper's own mocked test harness ({@link MockedTest}), then its step graph is read back.
 *
 * <p>For each quest: the quest var and its value-to-step map, every reachable step (class, text,
 * world point, NPC/object/item ids, requirements, sub-steps, and for a {@link ConditionalStep} its
 * branches in evaluation order), the sidebar panels, and the quest's requirements. Requirements
 * are described by their display text plus their simple fields (ids, values, zones, nested
 * requirements). With {@code --draft FILE} it also writes a draft itinerary for the tooling's
 * {@code questRoute} runner: the panel steps that have a world point, in panel order.
 *
 * <p>Usage: {@code QuestHelperDump (--quest NAME)... | --all [--output FILE] [--draft FILE]}, NAME
 * being a {@link QuestHelperQuest} constant such as {@code COOKS_ASSISTANT}.
 */
public class QuestHelperDump extends MockedTest
{
	private static final Gson GSON = new GsonBuilder().serializeNulls().setPrettyPrinting().disableHtmlEscaping().create();
	private static final Pattern ID_FIELD = Pattern.compile("(?i).*(id|ids|name)$");
	private static final int MAX_DEPTH = 8;
	/** Display and bookkeeping state that says nothing about the route or the quest's logic. */
	private static final Set<String> NOISE = Set.of("conditionToHide", "hasPassed", "hasFiredWarning",
		"shouldCountForFilter", "highlightInInventory", "displayMatchedItemName", "shouldAggregate");

	private final IdentityHashMap<QuestStep, String> stepIds = new IdentityHashMap<>();
	private final Map<String, JsonObject> stepTable = new LinkedHashMap<>();
	private final IdentityHashMap<Object, String> fieldNames = new IdentityHashMap<>();

	public static void main(String[] args) throws Exception
	{
		List<String> quests = new ArrayList<>();
		boolean all = false;
		String output = null;
		String draft = null;
		for (int i = 0; i < args.length; i++)
		{
			switch (args[i])
			{
				case "--quest":
					quests.add(args[++i]);
					break;
				case "--all":
					all = true;
					break;
				case "--output":
					output = args[++i];
					break;
				case "--draft":
					draft = args[++i];
					break;
				default:
					throw new IllegalArgumentException("usage: QuestHelperDump (--quest NAME)... | --all [--output FILE] [--draft FILE]");
			}
		}
		if (all == !quests.isEmpty())
		{
			throw new IllegalArgumentException("pass --all or at least one --quest NAME");
		}
		if (draft != null && quests.size() != 1)
		{
			throw new IllegalArgumentException("--draft needs exactly one --quest");
		}

		List<QuestHelperQuest> selected = new ArrayList<>();
		if (all)
		{
			selected.addAll(List.of(QuestHelperQuest.values()));
		}
		else
		{
			for (String name : quests)
			{
				selected.add(QuestHelperQuest.valueOf(name));
			}
		}

		JsonObject root = new JsonObject();
		root.addProperty("questHelperRevision", System.getProperty("questHelper.revision"));
		JsonArray dumped = new JsonArray();
		JsonObject draftItinerary = null;
		for (QuestHelperQuest quest : selected)
		{
			QuestHelperDump dump = new QuestHelperDump();
			dump.setUp();
			try
			{
				JsonObject questJson = dump.dumpQuest(quest);
				dumped.add(questJson);
				if (draft != null)
				{
					draftItinerary = draft(questJson);
				}
			}
			catch (Exception | LinkageError e)
			{
				JsonObject failed = new JsonObject();
				failed.addProperty("quest", quest.name());
				failed.addProperty("error", e.toString());
				dumped.add(failed);
			}
			finally
			{
				dump.cleanUp();
			}
		}
		root.add("quests", dumped);

		write(output, GSON.toJson(root));
		if (draft != null)
		{
			if (draftItinerary == null)
			{
				throw new IllegalStateException("could not dump " + quests.get(0) + "; see the dump's error");
			}
			write(draft, GSON.toJson(draftItinerary));
		}
		System.exit(0);
	}

	private static void write(String path, String text) throws IOException
	{
		if (path == null)
		{
			System.out.println(text);
		}
		else
		{
			java.nio.file.Path file = Paths.get(path).toAbsolutePath();
			Files.createDirectories(file.getParent());
			Files.writeString(file, text + "\n", StandardCharsets.UTF_8);
			System.err.println("wrote " + path);
		}
	}

	JsonObject dumpQuest(QuestHelperQuest quest) throws Exception
	{
		QuestHelper helper = quest.getQuestHelper();
		helper.setQuest(quest);
		injector.injectMembers(helper);
		helper.setQuestHelperPlugin(questHelperPlugin);
		helper.setConfig(questHelperConfig);
		helper.init();

		collectFieldNames(helper);

		JsonObject json = new JsonObject();
		json.addProperty("quest", quest.name());
		json.addProperty("name", quest.getName());
		json.addProperty("id", quest.getId());
		json.addProperty("class", helper.getClass().getName());
		json.addProperty("source", sourcePath(helper.getClass()));
		json.addProperty("type", String.valueOf(quest.getQuestType()));
		json.addProperty("difficulty", String.valueOf(quest.getDifficulty()));
		json.addProperty("runeliteQuest", runeliteQuest(quest.getId()));
		json.add("questVar", questVar(quest));

		json.add("generalRequirements", requirements(helper.getGeneralRequirements()));
		json.add("itemRequirements", requirements(helper.getItemRequirements()));
		json.add("generalRecommended", requirements(helper.getGeneralRecommended()));
		json.add("itemRecommended", requirements(helper.getItemRecommended()));

		// Quest var value -> the step Quest Helper starts at that value.
		JsonObject byVar = new JsonObject();
		Map<Integer, QuestStep> steps = stepsByVar(helper);
		for (Map.Entry<Integer, QuestStep> entry : steps.entrySet())
		{
			byVar.addProperty(String.valueOf(entry.getKey()), stepId(entry.getValue()));
		}
		json.add("stepsByVar", byVar);

		JsonArray panels = new JsonArray();
		List<PanelDetails> panelDetails = helper.getPanels();
		if (panelDetails != null)
		{
			for (PanelDetails panel : panelDetails)
			{
				JsonObject panelJson = new JsonObject();
				panelJson.addProperty("header", panel.getHeader());
				JsonArray panelSteps = new JsonArray();
				for (QuestStep step : panel.getSteps())
				{
					panelSteps.add(stepId(step));
				}
				panelJson.add("steps", panelSteps);
				panelJson.add("requirements", requirements(panel.getRequirements()));
				panelJson.add("recommended", requirements(panel.getRecommended()));
				panels.add(panelJson);
			}
		}
		json.add("panels", panels);

		JsonObject table = new JsonObject();
		stepTable.forEach(table::add);
		json.add("steps", table);
		return json;
	}

	@SuppressWarnings("unchecked")
	private static Map<Integer, QuestStep> stepsByVar(QuestHelper helper) throws IllegalAccessException
	{
		for (Class<?> type = helper.getClass(); type != null; type = type.getSuperclass())
		{
			for (Field field : type.getDeclaredFields())
			{
				if (field.getName().equals("steps") && Map.class.isAssignableFrom(field.getType()))
				{
					field.setAccessible(true);
					Object value = field.get(helper);
					if (value != null)
					{
						return new java.util.TreeMap<>((Map<Integer, QuestStep>) value);
					}
				}
			}
		}
		return Map.of();
	}

	/** Field names of the helper's steps and requirements, so the dump can name them. */
	private void collectFieldNames(QuestHelper helper) throws IllegalAccessException
	{
		for (Class<?> type = helper.getClass(); type != null && type != Object.class; type = type.getSuperclass())
		{
			if (type.getName().equals("com.questhelper.questhelpers.QuestHelper"))
			{
				break;
			}
			for (Field field : type.getDeclaredFields())
			{
				if (Modifier.isStatic(field.getModifiers()))
				{
					continue;
				}
				field.setAccessible(true);
				Object value = field.get(helper);
				if (value instanceof QuestStep || value instanceof Requirement)
				{
					fieldNames.putIfAbsent(value, field.getName());
				}
			}
		}
	}

	/** The step's id in the dump, describing it (and everything under it) on first sight. */
	private String stepId(QuestStep step)
	{
		if (step == null)
		{
			return null;
		}
		String existing = stepIds.get(step);
		if (existing != null)
		{
			return existing;
		}
		String field = fieldNames.get(step);
		String id = field != null && !stepTable.containsKey(field) ? field
			: step.getClass().getSimpleName() + "#" + stepIds.size();
		stepIds.put(step, id);
		JsonObject json = new JsonObject();
		stepTable.put(id, json);
		describeStep(step, json);
		return id;
	}

	private void describeStep(QuestStep step, JsonObject json)
	{
		json.addProperty("class", step.getClass().getSimpleName());
		json.addProperty("field", fieldNames.get(step));
		List<String> text = step.getText();
		json.add("text", text == null ? JsonNull.INSTANCE : GSON.toJsonTree(text));

		if (step instanceof DetailedQuestStep)
		{
			DetailedQuestStep detailed = (DetailedQuestStep) step;
			WorldPoint point = detailed.getDefinedPoint() == null ? null : detailed.getDefinedPoint().getWorldPoint();
			json.add("point", point(point));
			json.add("requirements", requirements(detailed.getRequirements()));
			json.add("recommended", requirements(detailed.getRecommended()));
		}

		// Ids and names declared below QuestStep: objectID, alternateObjectIDs, npcID, npcName, ...
		JsonObject ids = new JsonObject();
		for (Class<?> type = step.getClass(); type != null && type != QuestStep.class; type = type.getSuperclass())
		{
			for (Field field : type.getDeclaredFields())
			{
				if (Modifier.isStatic(field.getModifiers()) || !ID_FIELD.matcher(field.getName()).matches())
				{
					continue;
				}
				JsonElement value = simpleValue(read(field, step));
				if (informative(value) && !ids.has(field.getName()))
				{
					ids.add(field.getName(), value);
				}
			}
		}
		json.add("ids", ids);

		JsonArray substeps = new JsonArray();
		for (QuestStep substep : step.getSubsteps())
		{
			substeps.add(stepId(substep));
		}
		json.add("substeps", substeps);

		if (step instanceof ConditionalStep)
		{
			// Quest Helper starts the first branch whose condition passes (in this order), else the default.
			JsonArray branches = new JsonArray();
			String fallback = null;
			for (Map.Entry<Requirement, QuestStep> entry : ((ConditionalStep) step).getStepsMap().entrySet())
			{
				if (entry.getKey() == null)
				{
					fallback = stepId(entry.getValue());
					continue;
				}
				JsonObject branch = new JsonObject();
				branch.add("condition", requirement(entry.getKey(), 0, new IdentityHashMap<>()));
				branch.addProperty("step", stepId(entry.getValue()));
				branches.add(branch);
			}
			json.add("branches", branches);
			json.addProperty("default", fallback);
		}
		else if (step instanceof OwnerStep)
		{
			JsonArray children = new JsonArray();
			for (QuestStep child : ((OwnerStep) step).getSteps())
			{
				children.add(stepId(child));
			}
			json.add("children", children);
		}
	}

	private JsonArray requirements(Collection<? extends Requirement> requirements)
	{
		JsonArray array = new JsonArray();
		if (requirements != null)
		{
			for (Requirement requirement : requirements)
			{
				array.add(requirement == null ? JsonNull.INSTANCE : requirement(requirement, 0, new IdentityHashMap<>()));
			}
		}
		return array;
	}

	/** A requirement's type, field name, display text and simple fields, nested requirements included. */
	private JsonElement requirement(Requirement requirement, int depth, IdentityHashMap<Object, Boolean> visiting)
	{
		JsonObject json = new JsonObject();
		json.addProperty("type", requirement.getClass().getSimpleName());
		String field = fieldNames.get(requirement);
		if (field != null)
		{
			json.addProperty("field", field);
		}
		try
		{
			String text = requirement.getDisplayText();
			if (text != null && !text.isEmpty())
			{
				json.addProperty("text", text);
			}
		}
		catch (RuntimeException e)
		{
			// Some display texts need live client state.
		}
		if (depth >= MAX_DEPTH || visiting.containsKey(requirement))
		{
			json.addProperty("truncated", true);
			return json;
		}
		visiting.put(requirement, true);
		for (Class<?> type = requirement.getClass(); type != null && type != Object.class; type = type.getSuperclass())
		{
			for (Field f : type.getDeclaredFields())
			{
				if (Modifier.isStatic(f.getModifiers()) || f.isSynthetic() || json.has(f.getName())
					|| NOISE.contains(f.getName()))
				{
					continue;
				}
				JsonElement value = value(read(f, requirement), depth, visiting);
				if (informative(value))
				{
					json.add(f.getName(), value);
				}
			}
		}
		visiting.remove(requirement);
		return json;
	}

	/** Leaves out nulls, false flags, -1 "unset" ids and empty lists, which are most fields. */
	private static boolean informative(JsonElement value)
	{
		if (value == null || value.isJsonNull())
		{
			return false;
		}
		if (value.isJsonArray())
		{
			return value.getAsJsonArray().size() > 0;
		}
		if (value.isJsonPrimitive())
		{
			JsonPrimitive primitive = value.getAsJsonPrimitive();
			if (primitive.isBoolean())
			{
				return primitive.getAsBoolean();
			}
			if (primitive.isNumber())
			{
				return primitive.getAsDouble() != -1;
			}
			if (primitive.isString())
			{
				return !primitive.getAsString().isEmpty();
			}
		}
		return true;
	}

	private JsonElement value(Object value, int depth, IdentityHashMap<Object, Boolean> visiting)
	{
		JsonElement simple = simpleValue(value);
		if (simple != null)
		{
			return simple;
		}
		if (value instanceof Requirement)
		{
			return requirement((Requirement) value, depth + 1, visiting);
		}
		if (value instanceof Collection)
		{
			JsonArray array = new JsonArray();
			for (Object element : (Collection<?>) value)
			{
				JsonElement described = value(element, depth, visiting);
				if (described != null)
				{
					array.add(described);
				}
			}
			return array.size() == 0 && !((Collection<?>) value).isEmpty() ? null : array;
		}
		return null;
	}

	/** Numbers, strings, booleans, enums, world points, zones and arrays/lists of them; else null. */
	private static JsonElement simpleValue(Object value)
	{
		if (value == null)
		{
			return null;
		}
		if (value instanceof Number)
		{
			return new JsonPrimitive((Number) value);
		}
		if (value instanceof String)
		{
			return new JsonPrimitive((String) value);
		}
		if (value instanceof Boolean)
		{
			return new JsonPrimitive((Boolean) value);
		}
		if (value instanceof Enum)
		{
			return new JsonPrimitive(((Enum<?>) value).name());
		}
		if (value instanceof WorldPoint)
		{
			return point((WorldPoint) value);
		}
		if (value instanceof Zone)
		{
			JsonObject zone = new JsonObject();
			for (Field field : Zone.class.getDeclaredFields())
			{
				if (!Modifier.isStatic(field.getModifiers()) && field.getType() == int.class)
				{
					zone.add(field.getName(), new JsonPrimitive((Number) read(field, value)));
				}
			}
			return zone;
		}
		if (value.getClass().isArray() && value.getClass().getComponentType().isPrimitive())
		{
			JsonArray array = new JsonArray();
			for (int i = 0; i < Array.getLength(value); i++)
			{
				array.add(simpleValue(Array.get(value, i)));
			}
			return array;
		}
		if (value instanceof Collection && !((Collection<?>) value).isEmpty()
			&& ((Collection<?>) value).stream().allMatch(e -> e instanceof Number || e instanceof String
			|| e instanceof WorldPoint || e instanceof Zone || e instanceof Enum))
		{
			JsonArray array = new JsonArray();
			for (Object element : (Collection<?>) value)
			{
				array.add(simpleValue(element));
			}
			return array;
		}
		return null;
	}

	private static Object read(Field field, Object owner)
	{
		try
		{
			field.setAccessible(true);
			return field.get(owner);
		}
		catch (ReflectiveOperationException | RuntimeException e)
		{
			return null;
		}
	}

	private static JsonElement point(WorldPoint point)
	{
		if (point == null)
		{
			return JsonNull.INSTANCE;
		}
		JsonArray array = new JsonArray();
		array.add(point.getX());
		array.add(point.getY());
		array.add(point.getPlane());
		return array;
	}

	private static String runeliteQuest(int id)
	{
		for (Quest quest : Quest.values())
		{
			if (quest.getId() == id)
			{
				return quest.name();
			}
		}
		return null;
	}

	/** The varbit or varplayer Quest Helper reads the quest's progress from. */
	private static JsonElement questVar(QuestHelperQuest quest)
	{
		JsonObject json = new JsonObject();
		for (String name : new String[] {"varbit", "varPlayer"})
		{
			try
			{
				Field field = QuestHelperQuest.class.getDeclaredField(name);
				Object value = read(field, quest);
				if (value != null)
				{
					Field id = value.getClass().getDeclaredField("id");
					json.addProperty("kind", name.equals("varbit") ? "varbit" : "varplayer");
					json.addProperty("name", ((Enum<?>) value).name());
					json.add("id", simpleValue(read(id, value)));
				}
			}
			catch (NoSuchFieldException e)
			{
				// Not every quest has both.
			}
		}
		return json.size() == 0 ? JsonNull.INSTANCE : json;
	}

	private static String sourcePath(Class<?> type)
	{
		String dir = System.getProperty("questHelper.dir");
		String relative = "src/main/java/" + type.getName().replace('.', '/') + ".java";
		return dir == null ? relative : Paths.get(dir).resolve(relative).toString();
	}

	/**
	 * A draft itinerary: the panel steps (each followed by its sub-steps) that have a world point,
	 * in panel order. The draft has no {@code after} or {@code expect} blocks: the agent adds the
	 * item, quest and landing changes, and checks the order against the quest's branches.
	 */
	static JsonObject draft(JsonObject quest)
	{
		JsonObject steps = quest.getAsJsonObject("steps");
		Set<String> order = new LinkedHashSet<>();
		for (JsonElement panel : quest.getAsJsonArray("panels"))
		{
			for (JsonElement step : panel.getAsJsonObject().getAsJsonArray("steps"))
			{
				addWithSubsteps(step.getAsString(), steps, order);
			}
		}

		JsonArray itinerarySteps = new JsonArray();
		JsonArray skipped = new JsonArray();
		for (String id : order)
		{
			JsonObject step = steps.getAsJsonObject(id);
			JsonElement point = step.get("point");
			if (point == null || point.isJsonNull())
			{
				skipped.add(id);
				continue;
			}
			JsonObject itineraryStep = new JsonObject();
			itineraryStep.addProperty("name", id);
			itineraryStep.add("target", point);
			JsonElement text = step.get("text");
			if (text != null && text.isJsonArray() && text.getAsJsonArray().size() > 0)
			{
				itineraryStep.addProperty("note", text.getAsJsonArray().get(0).getAsString());
			}
			itinerarySteps.add(itineraryStep);
		}

		JsonObject draft = new JsonObject();
		draft.addProperty("name", quest.get("name").getAsString() + " (draft from Quest Helper panels)");
		JsonObject questHelper = new JsonObject();
		questHelper.add("quest", quest.get("quest"));
		questHelper.add("class", quest.get("class"));
		questHelper.addProperty("revision", System.getProperty("questHelper.revision"));
		draft.add("questHelper", questHelper);
		draft.addProperty("profile", "fresh");
		JsonObject account = new JsonObject();
		if (!quest.get("runeliteQuest").isJsonNull())
		{
			JsonObject quests = new JsonObject();
			quests.addProperty(quest.get("runeliteQuest").getAsString(), "IN_PROGRESS");
			account.add("quests", quests);
		}
		draft.add("account", account);
		draft.add("start", itinerarySteps.size() > 0
			? itinerarySteps.get(0).getAsJsonObject().get("target") : JsonNull.INSTANCE);
		draft.add("steps", itinerarySteps);
		draft.add("skippedWithoutPoint", skipped);
		return draft;
	}

	private static void addWithSubsteps(String id, JsonObject steps, Set<String> order)
	{
		if (id == null || !order.add(id))
		{
			return;
		}
		JsonObject step = steps.getAsJsonObject(id);
		if (step == null)
		{
			return;
		}
		for (JsonElement substep : step.getAsJsonArray("substeps"))
		{
			addWithSubsteps(substep.getAsString(), steps, order);
		}
	}
}
