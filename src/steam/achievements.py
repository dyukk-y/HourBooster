"""Unlock the achievements of one game through the CM connection (what Steam Achievement Manager does)."""

from typing import Dict, Tuple

import vdf
from steam.core.msg import MsgProto
from steam.enums.emsg import EMsg

TIMEOUT = 20


class AchievementError(Exception):
    pass


def plan(schema: bytes, app_id: int, values: Dict[int, int],
         limit: int = 1) -> Tuple[Dict[int, int], int, int, int]:
    """(new stat values, how many they unlock, server-only ones, unlockable ones still left after that).

    Achievements are taken in the order the game lists them.
    """
    stats = vdf.binary_loads(schema).get(str(app_id), {}).get("stats", {})
    changed, unlocked, protected, left = {}, 0, 0, 0
    for stat_id, stat in sorted(stats.items(), key=lambda item: int(item[0])):
        bits = stat.get("bits") if isinstance(stat, dict) else None
        if not bits:
            continue
        old = new = values.get(int(stat_id), 0)
        for key, bit in sorted(bits.items(), key=lambda item: int(item[1].get("bit", item[0]))):
            mask = 1 << int(bit.get("bit", key))
            if old & mask:
                continue
            if (int(bit.get("permission", 0)) | int(stat.get("permission", 0))) & 3:
                protected += 1
                continue
            if unlocked >= limit:
                left += 1
                continue
            new |= mask
            unlocked += 1
        if new != old:
            changed[int(stat_id)] = new
    return changed, unlocked, protected, left


def unlock(client, steam_id: int, app_id: int, limit: int = 1) -> Tuple[int, int, int]:
    """(unlocked, protected, still left) for one game; ``limit`` 0 only looks.

    Runs in the client's own gevent thread.
    """
    request = MsgProto(EMsg.ClientGetUserStats)
    request.body.game_id = app_id
    request.body.schema_local_version = -1
    request.body.steam_id_for_user = steam_id
    answer = client.send_job_and_wait(request, timeout=TIMEOUT)
    if answer is None:
        raise AchievementError("no answer")
    if answer.eresult != 1 or not answer.schema:
        return 0, 0, 0  # the game has no stats
    values = {item.stat_id: item.stat_value for item in answer.stats}
    changed, unlocked, protected, left = plan(answer.schema, app_id, values, limit)
    if not changed:
        return 0, protected, left

    store = MsgProto(EMsg.ClientStoreUserStats2)
    store.body.game_id = app_id
    store.body.settor_steam_id = store.body.settee_steam_id = steam_id
    store.body.crc_stats = answer.crc_stats
    for stat_id, value in changed.items():
        entry = store.body.stats.add()
        entry.stat_id, entry.stat_value = stat_id, value
    result = client.send_job_and_wait(store, timeout=TIMEOUT)
    if result is None or result.eresult != 1:
        raise AchievementError("not stored")
    for failed in result.stats_failed_validation:  # Steam put the old value back
        kept = bin(changed.get(failed.stat_id, 0) & ~failed.reverted_stat_value).count("1")
        unlocked -= min(unlocked, kept)
        protected += kept
    return unlocked, protected, left
