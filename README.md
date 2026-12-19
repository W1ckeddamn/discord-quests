# Discord Quest Automation Tool

Automates Discord Quests for the **Phoenix** desktop client (Rust/GPUI, `phoenix-2.x`).

The old Electron approach in this repo (`discord_injector.py` + `discord_quest_completer.js`) targeted
`discord_desktop_core/index.js` and `webpackChunkdiscord_app`. Phoenix has neither: no Electron, no
webpack, no DevTools console. Those files do not work against Phoenix. `quest_runner.py` replaces them
by talking to Discord's REST API directly.

---

## What works: `quest_runner.py`

Standalone Python script. Stdlib only, Python 3.10+, Windows. Does not touch Discord's install files.

- **Token**: read from Windows Credential Manager, entry
  `<account_id>:token.com.discord.libdiscord.storage.discord` that Phoenix itself writes.
  Falls back to `--token` or the `DISCORD_TOKEN` environment variable.
- **Enroll**: `POST /quests/{id}/enroll` for every active uncompleted quest.
- **Play / Stream quests**: `POST /quests/{id}/heartbeat` every ~30s with `stream_key: "call:{id}:1"`.
  The server credits elapsed seconds per beat (up to 2 minutes), so a 900s quest takes ~15 minutes.
  All quests run concurrently.
- **Video quests**: `POST /quests/{id}/video-progress` with a wall-clock `timestamp`, paced ~0.8s
  between posts across threads so the global route bucket doesn't 429.
- **Claim**: attempts `POST /quests/{id}/claim-reward` when a task completes. Discord gates this
  behind hCaptcha on most accounts; a `captcha-required` response is reported and the reward is
  listed for manual claim in the Discord client (Quests -> Claim Reward).

### Usage

```powershell
python quest_runner.py --status    # active quests, progress, completed-but-unclaimed
python quest_runner.py             # enroll + complete everything active
python quest_runner.py --quests <quest_id>
python quest_runner.py --token <token> --account <account_id>
```

Progress is stored server-side. Stop and rerun at any time; enrolled quests resume from their current value.

---

## Legacy files (do not use on Phoenix installs)

- `discord_injector.py` — patches `<LOCALAPPDATA>\Discord\app-*\modules\discord_desktop_core-*\discord_desktop_core\index.js`
  and restarts `Discord.exe`. On a Phoenix install that directory is the dead Electron tree; the live
  client runs from `<LOCALAPPDATA>\Discord\phoenix-2.x\Discord.exe` and never loads `index.js`.
  `python discord_injector.py uninstall` restores the Electron file if needed.
- `discord_quest_completer.js` — requires `webpackChunkdiscord_app`, `RunningGameStore`, `QuestsStore`,
  and `FluxDispatcher` in an Electron renderer. None of those exist in Phoenix.
