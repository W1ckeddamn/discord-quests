# quest_runner.py — Discord quest completer for the Phoenix (native Rust) desktop client.
# Python 3.10+, Windows 11, stdlib only.
#
# Phoenix dropped Electron/webpack, so discord_quest_completer.js has no runtime to
# load into. This talks to the same REST API the client itself uses, with the account
# token Phoenix stores in Windows Credential Manager. No client files are touched.

from __future__ import annotations

import argparse
import base64
import ctypes
import ctypes.wintypes as wt
import json
import os
import random
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone

API_BASE = "https://discord.com/api/v9"
CLIENT_VERSION = "1.0.9220"
CHROME_VERSION = "168.0.7204.251"
ELECTRON_VERSION = "57.6.0"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) discord/{CLIENT_VERSION} Chrome/{CHROME_VERSION} "
    f"Electron/{ELECTRON_VERSION} Safari/537.36"
)

HEARTBEAT_TASKS = {"PLAY_ON_DESKTOP", "STREAM_ON_DESKTOP"}
VIDEO_TASKS = {"WATCH_VIDEO", "WATCH_VIDEO_ON_MOBILE"}
TASK_PRIORITY = ["PLAY_ON_DESKTOP", "WATCH_VIDEO", "WATCH_VIDEO_ON_MOBILE", "STREAM_ON_DESKTOP"]

CRED_SUFFIX = ":token.com.discord.libdiscord.storage.discord"


# --------------------------------------------------------------------------- token


class _FILETIME(ctypes.Structure):
    _fields_ = [("low", wt.DWORD), ("high", wt.DWORD)]


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wt.DWORD),
        ("Type", wt.DWORD),
        ("TargetName", wt.LPWSTR),
        ("Comment", wt.LPWSTR),
        ("LastWritten", _FILETIME),
        ("CredentialBlobSize", wt.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wt.DWORD),
        ("AttributeCount", wt.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wt.LPWSTR),
        ("UserName", wt.LPWSTR),
    ]


def _enumerate_credential_tokens() -> list[tuple[str, str]]:
    """Return [(account_id, token)] from Phoenix entries in Windows Credential Manager."""
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    adv.CredEnumerateW.argtypes = [
        wt.LPCWSTR,
        wt.DWORD,
        ctypes.POINTER(wt.DWORD),
        ctypes.POINTER(ctypes.POINTER(ctypes.POINTER(_CREDENTIALW))),
    ]
    adv.CredEnumerateW.restype = wt.BOOL
    adv.CredFree.argtypes = [ctypes.c_void_p]

    count = wt.DWORD()
    creds = ctypes.POINTER(ctypes.POINTER(_CREDENTIALW))()
    if not adv.CredEnumerateW(None, 0, ctypes.byref(count), ctypes.byref(creds)):
        return []

    found: list[tuple[str, str]] = []
    try:
        for index in range(count.value):
            cred = creds[index].contents
            target = cred.TargetName or ""
            if not target.endswith(CRED_SUFFIX) or target.startswith("multi:"):
                continue
            account = target[: -len(CRED_SUFFIX)]
            blob = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
            token = blob.decode("utf-8", "replace").strip("\x00 \t\r\n")
            if token:
                found.append((account, token))
    finally:
        adv.CredFree(creds)
    return found


def _preferred_account_id() -> str | None:
    """Read the account id Phoenix recorded for the active desktop session."""
    base = os.path.join(os.environ.get("APPDATA", ""), "discord", "phoenix")
    try:
        with open(os.path.join(base, "session.json"), "r", encoding="utf-8") as handle:
            user_id = (json.load(handle) or {}).get("user_id")
        if user_id:
            return str(user_id)
    except OSError:
        pass
    try:
        with open(os.path.join(base, "accounts.json"), "r", encoding="utf-8") as handle:
            accounts = json.load(handle)
        if accounts:
            return str(accounts[0].get("id"))
    except OSError:
        pass
    return None


def read_token(explicit: str | None = None, account: str | None = None) -> str:
    if explicit:
        return explicit.strip()
    env_token = os.environ.get("DISCORD_TOKEN")
    if env_token:
        return env_token.strip()

    entries = _enumerate_credential_tokens()
    if not entries:
        raise RuntimeError(
            "No Phoenix token found in Windows Credential Manager. "
            "Pass --token or set DISCORD_TOKEN."
        )

    wanted = account or _preferred_account_id()
    if wanted:
        for entry_account, token in entries:
            if entry_account == wanted:
                return token
    return entries[0][1]


# --------------------------------------------------------------------------- http


def _super_properties() -> str:
    props = {
        "os": "Windows",
        "browser": "Discord Client",
        "release_channel": "stable",
        "client_version": CLIENT_VERSION,
        "os_version": "10.0.19045",
        "os_arch": "x64",
        "app_arch": "x64",
        "system_locale": "en-US",
        "has_client_mods": False,
        "client_launch_id": str(uuid.uuid4()),
        "browser_user_agent": USER_AGENT,
        "browser_version": CLIENT_VERSION,
        "client_build_number": 987047,
        "native_build_number": 973818,
        "client_event_source": None,
        "launch_signature": str(uuid.uuid4()),
        "client_heartbeat_session_id": str(uuid.uuid4()),
        "client_app_state": "focused",
    }
    return base64.b64encode(json.dumps(props, separators=(",", ":")).encode()).decode()


class DiscordApi:
    def __init__(self, token: str):
        self.token = token
        self._super_props = _super_properties()
        self._install_id = f"{random.randrange(10**17, 10**18)}.{uuid.uuid4().hex}"

    def _headers(self) -> dict[str, str]:
        return {
            "accept": "*/*",
            "accept-language": "en-US,en;q=0.9",
            "authorization": self.token,
            "content-type": "application/json",
            "origin": "https://discord.com",
            "referer": "https://discord.com/quest-home",
            "priority": "u=1, i",
            "user-agent": USER_AGENT,
            "x-debug-options": "bugReporterEnabled",
            "x-discord-locale": "en-US",
            "x-installation-id": self._install_id,
            "x-super-properties": self._super_props,
        }

    def request(self, method: str, path: str, body: dict | None = None, retries: int = 4) -> tuple[int, object]:
        data = json.dumps(body, separators=(",", ":")).encode() if body is not None else None
        failures = 0
        rate_hits = 0
        while True:
            request = urllib.request.Request(
                API_BASE + path, data=data, method=method, headers=self._headers()
            )
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    raw = response.read()
                    return response.status, (json.loads(raw) if raw else None)
            except urllib.error.HTTPError as error:
                raw = error.read()
                try:
                    payload = json.loads(raw) if raw else None
                except ValueError:
                    payload = raw[:300].decode("utf-8", "replace")
                if error.code == 429 and rate_hits < 10:
                    rate_hits += 1
                    retry_after = 1.0
                    if isinstance(payload, dict):
                        retry_after = float(payload.get("retry_after") or 1.0)
                    elif error.headers.get("retry-after"):
                        retry_after = float(error.headers["retry-after"])
                    time.sleep(retry_after + random.uniform(0.3, 1.2))
                    continue
                if error.code >= 500 and failures < retries - 1:
                    failures += 1
                    time.sleep(1.5 * failures)
                    continue
                return error.code, payload
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                if failures < retries - 1:
                    failures += 1
                    time.sleep(1.5 * failures)
                    continue
                return 0, {"network_error": str(error)}

    def get(self, path: str) -> tuple[int, object]:
        return self.request("GET", path)

    def post(self, path: str, body: dict) -> tuple[int, object]:
        return self.request("POST", path, body)


# --------------------------------------------------------------------------- quest model


def quest_tasks(quest: dict) -> dict:
    config = quest.get("config") or {}
    task_config = config.get("task_config_v2") or config.get("task_config") or {}
    return task_config.get("tasks") or {}


def quest_name(quest: dict) -> str:
    config = quest.get("config") or {}
    return (
        (config.get("messages") or {}).get("quest_name")
        or (config.get("application") or {}).get("name")
        or str(quest.get("id"))
    )


def quest_status(quest: dict) -> dict:
    return quest.get("user_status") or {}


def task_progress(quest: dict, task_id: str) -> dict:
    return (quest_status(quest).get("progress") or {}).get(task_id) or {}


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def is_expired(quest: dict) -> bool:
    config = quest.get("config") or {}
    expires = parse_time(config.get("expires_at") or config.get("expiresAt"))
    return expires is not None and expires <= datetime.now(timezone.utc)


def is_completed(quest: dict) -> bool:
    return bool(quest_status(quest).get("completed_at"))


def is_enrolled(quest: dict) -> bool:
    return bool(quest_status(quest).get("enrolled_at"))


def pick_task(quest: dict) -> tuple[str, int, int] | None:
    """Return (task_id, current, target) for the best solvable unfinished task."""
    tasks = quest_tasks(quest)
    for task_id in TASK_PRIORITY:
        if task_id not in tasks:
            continue
        progress = task_progress(quest, task_id)
        if progress.get("completed_at"):
            continue
        target = int((tasks.get(task_id) or {}).get("target") or 0)
        current = int(progress.get("value") or 0)
        if target <= 0:
            continue
        return task_id, current, target
    return None


def sealed_metadata(quest: dict) -> str | None:
    return quest.get("traffic_metadata_sealed") or quest.get("trafficMetadataSealed")


# --------------------------------------------------------------------------- runner


class Runner:
    def __init__(self, api: DiscordApi):
        self.api = api
        self._print_lock = threading.Lock()
        # Video progress is submitted by every video solver at once; Discord buckets
        # the route globally, so space posts ~0.8s apart instead of letting them 429.
        self._video_pace_lock = threading.Lock()
        self._next_video_at = 0.0

    def log(self, message: str) -> None:
        with self._print_lock:
            print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)

    def fetch_quests(self) -> list[dict]:
        status, payload = self.api.get("/quests/@me")
        if status != 200 or not isinstance(payload, dict):
            raise RuntimeError(f"GET /quests/@me failed: status={status} payload={str(payload)[:300]}")
        return [q for q in (payload.get("quests") or []) if isinstance(q, dict)]

    def fetch_quest(self, quest_id: str) -> dict | None:
        status, payload = self.api.get(f"/quests/{quest_id}")
        return payload if status == 200 and isinstance(payload, dict) else None

    def enroll(self, quest: dict) -> bool:
        quest_id = str(quest["id"])
        metadata = sealed_metadata(quest)
        bodies = [
            {"location": 11, "is_targeted": False, "metadata_raw": None},
            {
                "location": 1,
                "is_targeted": False,
                "metadata_sealed": None,
                "traffic_metadata_sealed": metadata,
            },
            {
                "location": 11,
                "is_targeted": False,
                "metadata_sealed": None,
                "traffic_metadata_sealed": metadata,
            },
        ]
        last_status, last_payload = 0, None
        for body in bodies:
            status, payload = self.api.post(f"/quests/{quest_id}/enroll", body)
            last_status, last_payload = status, payload
            if status == 200 and isinstance(payload, dict) and payload.get("enrolled_at"):
                return True
            if status in (401, 403):
                break
        self.log(f"  [!] enroll failed for {quest_name(quest)}: status={last_status} {str(last_payload)[:160]}")
        return False

    def claim(self, quest: dict) -> tuple[str, object]:
        """Try to claim a completed quest. Returns (state, last_payload).

        state: "claimed" | "captcha" | "failed". Discord gates claim-reward behind
        hCaptcha on most accounts; when that fires, the reward is left for the user
        to click in the Discord UI.
        """
        quest_id = str(quest["id"])
        metadata = sealed_metadata(quest)
        bodies = [
            {
                "location": 11,
                "platform": 0,
                "is_targeted": False,
                "metadata_sealed": None,
                "traffic_metadata_sealed": metadata,
            },
            {"location": 1, "platform": 0},
        ]
        last_status, last_payload = 0, None
        for body in bodies:
            status, payload = self.api.post(f"/quests/{quest_id}/claim-reward", body)
            last_status, last_payload = status, payload
            if status == 200:
                return "claimed", payload
            if isinstance(payload, dict) and (payload.get("captcha_key") or payload.get("captcha_sitekey")):
                return "captcha", payload
            if status in (401, 403):
                break
        return "failed", {"status": last_status, "payload": last_payload}

    # -- solvers ------------------------------------------------------------

    def run_heartbeat(self, quest: dict, task_id: str, current: int, target: int) -> bool:
        quest_id = str(quest["id"])
        label = quest_name(quest)
        stream_key = f"call:{quest_id}:1"
        task_config = (quest_tasks(quest).get(task_id) or {})
        application_id = None
        apps = task_config.get("applications") or []
        if apps and isinstance(apps[0], dict):
            application_id = apps[0].get("id")

        value = current
        failures = 0
        self.log(f"[beat] {label} ({task_id}) {value}/{target}s started")

        while value < target:
            # Server credits elapsed seconds since the previous heartbeat, so the
            # cadence itself is the progress; beating faster does not speed it up.
            time.sleep(30.0 + random.uniform(0.0, 1.5))
            body = {"stream_key": stream_key, "terminal": False}
            status, payload = self.api.post(f"/quests/{quest_id}/heartbeat", body)
            if status == 400 and application_id:
                body = {"stream_key": stream_key, "terminal": False, "application_id": application_id}
                status, payload = self.api.post(f"/quests/{quest_id}/heartbeat", body)

            if status != 200 or not isinstance(payload, dict):
                failures += 1
                self.log(f"[beat] {label} heartbeat error status={status} {str(payload)[:160]} ({failures}/3)")
                if status in (401, 403, 404) or failures >= 3:
                    return False
                time.sleep(5.0)
                continue

            failures = 0
            progress = (payload.get("progress") or {}).get(task_id) or {}
            value = int(progress.get("value") or value)
            done = bool(progress.get("completed_at")) or value >= target
            self.log(f"[beat] {label}: {value}/{target}s")
            if done:
                self.api.post(
                    f"/quests/{quest_id}/heartbeat",
                    {"stream_key": stream_key, "terminal": True},
                )
                return True
        return True

    def run_video(self, quest: dict, task_id: str, current: int, target: int) -> bool:
        quest_id = str(quest["id"])
        label = quest_name(quest)
        # timestamp is seconds since the quest video started: anchor wall clock to
        # the already-recorded progress so a resumed quest continues seamlessly.
        started_wall = time.time() - current
        value = current
        failures = 0
        self.log(f"[video] {label} ({task_id}) {value}/{target}s started")

        while value < target:
            with self._video_pace_lock:
                wait = self._next_video_at - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                timestamp = max(0, int(time.time() - started_wall))
                status, payload = self.api.post(
                    f"/quests/{quest_id}/video-progress", {"timestamp": timestamp}
                )
                self._next_video_at = time.monotonic() + 0.8
            if status == 429:
                time.sleep(2.0)
                continue
            if status != 200 or not isinstance(payload, dict):
                failures += 1
                self.log(f"[video] {label} progress error status={status} {str(payload)[:160]} ({failures}/3)")
                if status in (401, 403, 404) or failures >= 3:
                    return False
                time.sleep(5.0)
                continue

            failures = 0
            progress = (payload.get("progress") or {}).get(task_id) or {}
            value = int(progress.get("value") or value)
            self.log(f"[video] {label}: {value}/{target}s")
            if progress.get("completed_at") or value >= target:
                return True
            time.sleep(5.0)
        return True

    def solve(self, quest: dict) -> tuple[dict, bool, str, str]:
        """Return (quest, completed, claim_state, detail)."""
        task = pick_task(quest)
        if task is None:
            return quest, False, "failed", "no solvable unfinished task"
        task_id, current, target = task

        if task_id in HEARTBEAT_TASKS:
            ok = self.run_heartbeat(quest, task_id, current, target)
        elif task_id in VIDEO_TASKS:
            ok = self.run_video(quest, task_id, current, target)
        else:
            ok = False

        if not ok:
            return quest, False, "failed", f"{task_id} solver stopped with errors"

        # Refresh before claiming so the server sees the completed quest.
        fresh = self.fetch_quest(str(quest["id"]))
        claim_state, payload = self.claim(fresh or quest)
        if claim_state == "claimed":
            return quest, True, "claimed", "completed; reward claimed"
        if claim_state == "captcha":
            return quest, True, "captcha", "completed; claim needs hCaptcha — click Claim Reward in Discord"
        return quest, True, "failed", f"completed; auto-claim failed ({str(payload)[:120]}) — claim manually in Discord"


def claimable_quests(quests: list[dict]) -> list[dict]:
    """Completed but not yet claimed. Expired ones stay claimable too."""
    return [q for q in quests if is_completed(q) and not quest_status(q).get("claimed_at")]


def print_status(quests: list[dict]) -> None:
    rows = []
    for quest in quests:
        if is_expired(quest) or is_completed(quest):
            continue
        tasks = quest_tasks(quest)
        supported = [t for t in TASK_PRIORITY if t in tasks]
        if not supported:
            continue
        enrolled = is_enrolled(quest)
        task = pick_task(quest)
        if task:
            task_id, current, target = task
            progress_text = f"{task_id} {current}/{target}"
        else:
            progress_text = "no unfinished supported task"
        config = quest.get("config") or {}
        expires = config.get("expires_at") or ""
        rows.append((quest_name(quest), "enrolled" if enrolled else "not enrolled", progress_text, expires[:16]))
    print(f"Active quests: {len(rows)}")
    for name, state, progress_text, expires in rows:
        print(f"  - {name} | {state} | {progress_text} | expires {expires}")
    if not rows:
        print("  (none)")

    claimable = claimable_quests(quests)
    print(f"Completed, unclaimed rewards: {len(claimable)}")
    for quest in claimable:
        print(f"  - {quest_name(quest)} | click Claim Reward in Discord")
    if not claimable:
        print("  (none)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Complete Discord quests via REST (Phoenix client compatible).")
    parser.add_argument("--status", action="store_true", help="list active quests and exit")
    parser.add_argument("--token", help="Discord user token (default: read from Phoenix Credential Manager entry)")
    parser.add_argument("--account", help="account id to pick if several Phoenix accounts are stored")
    parser.add_argument("--quests", help="comma-separated quest ids to limit the run")
    args = parser.parse_args(argv)

    try:
        token = read_token(args.token, args.account)
    except RuntimeError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    api = DiscordApi(token)
    status, me = api.get("/users/@me")
    if status != 200 or not isinstance(me, dict):
        print(f"error: token rejected: status={status} {str(me)[:200]}", file=sys.stderr)
        return 2
    print(f"Account: {me.get('username')} ({me.get('id')})")

    runner = Runner(api)
    try:
        quests = runner.fetch_quests()
    except RuntimeError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    if args.status:
        print_status(quests)
        return 0

    wanted_ids = {part.strip() for part in (args.quests or "").split(",") if part.strip()}

    # Completed-but-unclaimed quests (earlier runs, or quests finished in the client):
    # one claim attempt each. Discord normally answers with an hCaptcha challenge.
    pre_claimable = [
        q for q in claimable_quests(quests)
        if not wanted_ids or str(q["id"]) in wanted_ids
    ]
    if pre_claimable:
        print(f"\nCompleted, unclaimed rewards: {len(pre_claimable)}")
        for quest in pre_claimable:
            claim_state, payload = runner.claim(quest)
            if claim_state == "claimed":
                runner.log(f"[claim] {quest_name(quest)}: reward claimed")
            elif claim_state == "captcha":
                runner.log(f"[claim] {quest_name(quest)}: completed; claim needs hCaptcha -> click Claim Reward in Discord")
            else:
                runner.log(f"[claim] {quest_name(quest)}: completed; auto-claim failed ({str(payload)[:120]}) -> claim in Discord")

    candidates = [
        q for q in quests
        if not is_expired(q)
        and not is_completed(q)
        and pick_task(q) is not None
        and (not wanted_ids or str(q["id"]) in wanted_ids)
    ]
    if not candidates:
        print("\nNo active uncompleted supported quests.")
        return 0

    print(f"\nActive quests to run: {len(candidates)}")
    for quest in candidates:
        task_summary = ", ".join(
            f"{name} {int((cfg or {}).get('target') or 0)}s"
            for name, cfg in quest_tasks(quest).items()
            if name in TASK_PRIORITY
        )
        print(f"  - {quest_name(quest)}: {task_summary}")

    # Enroll everything first.
    for quest in candidates:
        if not is_enrolled(quest):
            if runner.enroll(quest):
                runner.log(f"[enroll] {quest_name(quest)} accepted")
                time.sleep(0.5)
            refreshed = runner.fetch_quest(str(quest["id"]))
            if refreshed:
                quest.update(refreshed)
        else:
            runner.log(f"[enroll] {quest_name(quest)} already enrolled")

    # Launch one solver thread per quest.
    results: list[tuple[dict, bool, str, str]] = []
    results_lock = threading.Lock()

    def worker(quest: dict) -> None:
        try:
            result = runner.solve(quest)
        except Exception as error:  # keep one bad quest from killing the pool
            result = (quest, False, "failed", f"exception: {error}")
        with results_lock:
            results.append(result)
        q, completed, claim_state, detail = result
        tag = "DONE" if completed else "FAIL"
        runner.log(f"[{tag}] {quest_name(q)}: {detail}")

    threads = [threading.Thread(target=worker, args=(q,), daemon=True) for q in candidates]
    for thread in threads:
        thread.start()
    try:
        for thread in threads:
            thread.join()
    except KeyboardInterrupt:
        print("\nInterrupted. Progress already sent to Discord is kept; rerun later to continue.")
        return 130

    completed_count = sum(1 for _, completed, _, _ in results if completed)
    claimed_count = sum(1 for _, _, state, _ in results if state == "claimed")
    manual = [q for q, completed, state, _ in results if completed and state != "claimed"]
    print(f"\nSummary: {completed_count}/{len(candidates)} quests completed, {claimed_count} rewards auto-claimed.")
    if manual:
        print("Claim these rewards manually in Discord (Quest Home -> Claim Reward):")
        for quest in manual:
            print(f"  - {quest_name(quest)}")
    for quest, completed, _, detail in results:
        if not completed:
            print(f"  FAIL {quest_name(quest)}: {detail}")
    return 0 if completed_count == len(candidates) else 1


if __name__ == "__main__":
    sys.exit(main())
