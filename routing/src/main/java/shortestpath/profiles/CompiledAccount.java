package shortestpath.profiles;

import net.runelite.api.Client;
import shortestpath.accounts.Account;
import shortestpath.accounts.AccountCompiler;
import shortestpath.accounts.ClientState;
import shortestpath.accounts.HeadlessClient;
import shortestpath.accounts.Unlock;
import shortestpath.items.ItemStateService;
import shortestpath.settings.RespawnPoint;

/** An account and plugin settings compiled into a refreshed pathfinder config. */
public final class CompiledAccount {
    private final AccountPathfinderConfig config;
    private final Client client;
    private final PluginSettings settings;
    private final ItemStateService itemState;

    private CompiledAccount(AccountPathfinderConfig config, Client client, PluginSettings settings,
        ItemStateService itemState) {
        this.config = config;
        this.client = client;
        this.settings = settings;
        this.itemState = itemState;
    }

    /**
     * Compiles the account and refreshes a pathfinder config for it on the calling thread, which the
     * plugin treats as the client thread; run the pathfinder on the same thread.
     */
    public static CompiledAccount of(Account account, PluginSettings settings) {
        applyUnlockSettings(account, settings);
        ClientState state = AccountCompiler.compile(account);
        Client client = HeadlessClient.of(state);
        AccountPathfinderConfig config = new AccountPathfinderConfig(client, settings, state);
        ItemStateService itemState = new ItemStateService(null, null);
        config.setItemStateService(itemState);
        itemState.noteBankContainer(HeadlessClient.container(state.bank()));
        if (state.plantedSpiritTrees() != null) {
            config.getSpiritTrees().setAvailableSpiritTreesForTest(state.plantedSpiritTrees());
        }
        config.refresh();
        return new CompiledAccount(config, client, settings, itemState);
    }

    private static void applyUnlockSettings(Account account, PluginSettings settings) {
        applyRespawnPoint(account, settings);
        for (Unlock unlock : account.unlocks()) {
            if (unlock.kind != Unlock.Kind.SETTING || unlock.group == Unlock.Group.RESPAWN) {
                continue;
            }
            switch (unlock.setting) {
                case "unlockCanoeAxe": settings.setUnlockCanoeAxe(true); break;
                case "unlockXericsHonour": settings.setUnlockXericsHonour(true); break;
                case "unlockDragontoothPassage": settings.setUnlockDragontoothPassage(true); break;
                case "unlockBalloonLogBasket": settings.setUnlockBalloonLogBasket(true); break;
                default: throw new IllegalStateException("no plugin setting for unlock " + unlock);
            }
        }
    }

    /**
     * The plugin gates its respawn rows on its Respawn Point setting, which follows the game's respawn varbits in
     * game, or is chosen for a point the game doesn't expose (Prifddinas). A player respawns at one place, so an
     * account declares at most one respawn unlock; with none, the setting keeps its default, Lumbridge.
     */
    private static void applyRespawnPoint(Account account, PluginSettings settings) {
        Unlock respawn = null;
        for (Unlock unlock : account.unlocks()) {
            if (unlock.group != Unlock.Group.RESPAWN) {
                continue;
            }
            if (respawn != null) {
                throw new IllegalStateException("an account respawns at one place, not both " + respawn + " and " + unlock);
            }
            respawn = unlock;
        }
        if (respawn != null) {
            settings.setRespawnPoint(RespawnPoint.valueOf(respawn.name().substring("RESPAWN_".length())));
        }
    }

    public AccountPathfinderConfig getConfig() { return config; }
    public Client getClient() { return client; }
    public PluginSettings getSettings() { return settings; }
    public ItemStateService getItemState() { return itemState; }
}
