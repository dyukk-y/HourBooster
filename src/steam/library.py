"""Access token and owned games over the signed-in Steam connection; card drops from the community site.

Steam refuses to make web tokens for a client refresh token over plain HTTPS, so that goes through the CM.
"""

import logging
import re
import secrets
import time
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

import requests

from .auth import refresh_token_expiry

logger = logging.getLogger(__name__)

COMMUNITY = "https://steamcommunity.com/"
STORE = "https://store.steampowered.com/"
API = "https://api.steampowered.com/"
REWARDS = API + "ISaleItemRewardsService/"
ALREADY_OWNED = 9
MAX_CLAIMS = 10   # per check; Steam allows 30 activations in an hour and a half
MAX_CRAFTS = 20
MAX_QUEUE = 15
SHOP_PAGES = 40   # of 1000 items per check; the next check goes on from there
SHOP_REST = 7 * 86400  # after the whole catalogue was seen
WEB_PAUSE = 1.0
MAX_BADGE_PAGES = 50
TIMEOUT = 20
TOKEN_MARGIN = 1800  # a web token this close to its end is replaced
_queue_walked: Dict[int, float] = {}  # Steam ID -> when
_shop: Dict[int, dict] = {}
_claimed_packages: Dict[int, set] = {}
_web_tokens: Dict[int, Tuple[str, str]] = {}  # Steam ID -> (refresh token, web token); memory only
_ROW = re.compile(r'class="badge_row[ "]')
_GAME = re.compile(r"/gamecards/(\d+)")
_DROPS = re.compile(r"(\d+)\s+card drops?\s+remaining")


class LibraryError(Exception):
    """Steam did not give the data; the message never carries tokens or URLs."""


def _ask(client, method: str, params: dict):
    answer = client.send_um_and_wait(method, params, timeout=TIMEOUT)
    if answer is None or answer.header.eresult != 1:
        raise LibraryError("{0}: {1}".format(method, "no answer" if answer is None else answer.header.eresult))
    return answer.body


def access_token(client, steam_id: int, refresh_token: str) -> str:
    """A web access token, reused while it is valid. Runs in the client's own gevent thread."""
    refresh, token = _web_tokens.get(steam_id, ("", ""))
    if refresh == refresh_token and (refresh_token_expiry(token) or 0) - time.time() > TOKEN_MARGIN:
        return token
    token = _ask(client, "Authentication.GenerateAccessTokenForApp#1",
                 {"refresh_token": refresh_token, "steamid": steam_id}).access_token
    if not token:
        raise LibraryError("no access token")
    _web_tokens[steam_id] = (refresh_token, token)
    return token


def forget_access(steam_id: int) -> None:
    """The site did not accept the web token, or something else failed: take a new one next time."""
    _web_tokens.pop(steam_id, None)


def owned_games(client, steam_id: int, unplayed_free: bool = False) -> Dict[int, int]:
    """App ID -> minutes played. Runs in the client's own gevent thread."""
    body = _ask(client, "Player.GetOwnedGames#1", {
        "steamid": steam_id, "include_played_free_games": True,
        "include_free_sub": unplayed_free, "skip_unvetted_apps": not unplayed_free})
    return {int(game.appid): int(game.playtime_forever) for game in body.games}


def parse_badges(page: str) -> Dict[int, int]:
    """App ID -> card drops left, from one English badges page."""
    drops = {}
    for row in _ROW.split(page)[1:]:
        game, left = _GAME.search(row), _DROPS.search(row)
        if game and left and int(left.group(1)):
            drops[int(game.group(1))] = int(left.group(1))
    return drops


def parse_craftable(page: str) -> List[int]:
    """App IDs whose ordinary badge can be crafted now; foil sets are left alone."""
    games = []
    for tag in re.findall(r"<a\b[^>]*\bbadge_craft_button\b[^>]*>", page):
        game = _GAME.search(tag)
        if game and "border=1" not in tag:
            games.append(int(game.group(1)))
    return list(dict.fromkeys(games))


def _web(steam_id: int, token: str) -> requests.Session:
    http = requests.Session()
    for domain in ("steamcommunity.com", "store.steampowered.com"):
        http.cookies.set("steamLoginSecure", "{0}%7C%7C{1}".format(steam_id, token), domain=domain)
        http.cookies.set("sessionid", secrets.token_hex(12), domain=domain)
    return http


def _session_id(http: requests.Session, domain: str) -> str:
    return http.cookies.get("sessionid", domain=domain)


def _badge_pages(http: requests.Session, steam_id: int) -> Iterator[str]:
    page, pages = 1, 1
    while page <= min(pages, MAX_BADGE_PAGES):
        response = http.get(COMMUNITY + "profiles/{0}/badges/".format(steam_id),
                            params={"p": page, "l": "english"}, timeout=30)
        response.raise_for_status()
        # Without the signed-in marker the page would silently show no drops at all.
        if 'g_steamID = "{0}"'.format(steam_id) not in response.text:
            raise LibraryError("not signed in to the community site")
        yield response.text
        pages = max([pages] + [int(number) for number in re.findall(r"[?&]p=(\d+)", response.text)])
        page += 1


def card_drops(steam_id: int, token: str) -> Dict[int, int]:
    """App ID -> drops left. Blocking ``requests``: run it outside the Steam client's thread."""
    drops: Dict[int, int] = {}
    try:
        with _web(steam_id, token) as http:
            for page in _badge_pages(http, steam_id):
                drops.update(parse_badges(page))
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as error:
        raise LibraryError(type(error).__name__) from None
    return drops


# ------------------------------------------------------------------ bonuses

def _claim_sale_items(http: requests.Session, token: str) -> int:
    """Take the free items of a seasonal sale until none is offered; returns how many."""
    params, headers = {"access_token": token}, {"Referer": STORE}
    taken = 0
    while taken < 5:
        answer = http.get(REWARDS + "CanClaimItem/v1", params=params, headers=headers, timeout=20)
        answer.raise_for_status()
        if not answer.json().get("response", {}).get("can_claim"):
            break
        answer = http.post(REWARDS + "ClaimItem/v1", params=params, headers=headers, timeout=20)
        answer.raise_for_status()
        if not answer.json().get("response", {}).get("communityitemid"):
            break
        taken += 1
    return taken


def _walk_queue(http: requests.Session, token: str) -> None:
    """Go through the store's discovery queue: sale stickers are handed out at its end."""
    answer = http.get(API + "IStoreService/GetDiscoveryQueue/v1/", timeout=30, params={
        "access_token": token, "country_code": "US", "rebuild_queue": 1, "queue_type": 0,
        "ignore_user_preferences": 1})
    answer.raise_for_status()
    for app_id in answer.json().get("response", {}).get("appids", [])[:MAX_QUEUE]:
        http.post(API + "IStoreService/SkipDiscoveryQueueItem/v1/", timeout=20,
                  params={"access_token": token, "appid": app_id}).raise_for_status()
        time.sleep(WEB_PAUSE)


def _claim_free_shop_items(http: requests.Session, steam_id: int, token: str) -> int:
    """Take the Points Shop items that cost nothing; a part of the huge catalogue at a time, newest first."""
    state = _shop.setdefault(steam_id, {"cursor": "", "tried": set(), "rest_until": 0.0})
    if time.time() < state["rest_until"]:
        return 0
    taken = 0
    for _ in range(SHOP_PAGES):
        answer = http.get(API + "ILoyaltyRewardsService/QueryRewardItems/v1/", timeout=30,
                          params={"count": 1000, "cursor": state["cursor"]})
        answer.raise_for_status()
        page = answer.json().get("response", {})
        for item in page.get("definitions", []):
            # Strictly free single items: Steam Points are never spent.
            if (str(item.get("point_cost")) != "0" or item.get("type") != 1 or not item.get("active")
                    or item["defid"] in state["tried"]):
                continue
            reply = http.post(API + "ILoyaltyRewardsService/RedeemPoints/v1/", timeout=20,
                              headers={"Referer": STORE}, data={"access_token": token, "defid": item["defid"]})
            if reply.status_code in (401, 403, 429):
                raise LibraryError("HTTP {0}".format(reply.status_code))  # not about the item: try it again later
            state["tried"].add(item["defid"])
            if reply.ok and reply.json().get("response", {}).get("communityitemid"):
                taken += 1
            time.sleep(WEB_PAUSE)
        following = page.get("next_cursor") or ""
        ended = not page.get("definitions") or following == state["cursor"]
        state["cursor"] = "" if ended else following
        if not state["cursor"]:
            state["rest_until"] = time.time() + SHOP_REST
            break
    return taken


def claim_gifts(http: requests.Session, steam_id: int, token: str) -> int:
    """Everything Steam gives for nothing except games; returns how many items were taken."""
    taken = _claim_sale_items(http, token)
    if time.time() - _queue_walked.get(steam_id, 0) >= 86400:
        try:
            _walk_queue(http, token)
            _queue_walked[steam_id] = time.time()
            taken += _claim_sale_items(http, token)
        except (requests.RequestException, ValueError) as error:
            logger.warning("Discovery queue failed: %s", type(error).__name__)
    try:
        taken += _claim_free_shop_items(http, steam_id, token)
    except (LibraryError, requests.RequestException, ValueError, KeyError) as error:
        logger.warning("Free shop items failed: %s", type(error).__name__)
    return taken


def check_store(steam_id: int, token: str) -> bool:
    """Whether the store takes the web token; claims nothing. The result says if a sticker is waiting."""
    try:
        with _web(steam_id, token) as http:
            answer = http.get(REWARDS + "CanClaimItem/v1", params={"access_token": token},
                              headers={"Referer": STORE}, timeout=20)
            answer.raise_for_status()
            return bool(answer.json().get("response", {}).get("can_claim"))
    except requests.HTTPError as error:
        raise LibraryError("HTTP {0}".format(error.response.status_code)) from None
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as error:
        raise LibraryError(type(error).__name__) from None


def craft_badges(http: requests.Session, steam_id: int) -> int:
    """Every ordinary badge whose card set is complete; returns how many were made.

    Looks again after crafting: spare cards may make another level, and a sale adds its own cards for each badge.
    """
    made, refused = 0, set()
    profile = COMMUNITY + "profiles/{0}/".format(steam_id)
    while made < MAX_CRAFTS:
        games = [game for page in _badge_pages(http, steam_id) for game in parse_craftable(page)]
        games = [game for game in dict.fromkeys(games) if game not in refused][:MAX_CRAFTS - made]
        if not games:
            break
        for game in games:
            answer = http.post(profile + "ajaxcraftbadge/", timeout=30, headers={
                "Referer": profile + "gamecards/{0}/".format(game)}, data={
                "appid": game, "series": 1, "border_color": 0, "levels": 1,
                "sessionid": _session_id(http, "steamcommunity.com")})
            answer.raise_for_status()
            if answer.json().get("success") == 1:
                made += 1
            else:
                refused.add(game)
            time.sleep(WEB_PAUSE)
    return made


def parse_giveaways(results_html: str) -> List[int]:
    """App IDs shown with a 100% discount in the store search."""
    apps = []
    for row in results_html.split("<a ")[1:]:
        app = re.search(r'data-ds-appid="(\d+)"', row)
        if app and re.search(r'data-discount="100"', row):
            apps.append(int(app.group(1)))
    return apps


def giveaway_package(details: dict, owned: Iterable[int] = ()) -> Optional[int]:
    """The package that gives something paid away for good: a game, or a DLC of a game that is owned."""
    if details.get("type") == "dlc":
        if int((details.get("fullgame") or {}).get("appid") or 0) not in owned:
            return None
    elif details.get("type") != "game":
        return None
    for group in details.get("package_groups") or ():
        for sub in group.get("subs", ()):
            if (sub.get("is_free_license") and sub.get("price_in_cents_with_discount") == 0
                    and "100%" in str(sub.get("percent_savings_text"))):
                return int(sub["packageid"])
    return None


def claim_giveaways(http: requests.Session, owned: Iterable[int], steam_id: int = 0) -> List[str]:
    """Add paid games and DLC that are free to keep right now; returns the names of the added ones."""
    claimed = _claimed_packages.setdefault(steam_id, set())
    answer = http.get(STORE + "search/results/", timeout=30, params={
        "specials": 1, "maxprice": "free", "infinite": 1, "start": 0, "count": 50})
    answer.raise_for_status()
    owned, added = set(owned), []
    for app_id in [app for app in parse_giveaways(answer.json()["results_html"]) if app not in owned][:MAX_CLAIMS]:
        time.sleep(WEB_PAUSE)
        entry = http.get(STORE + "api/appdetails", params={"appids": app_id}, timeout=20)
        entry.raise_for_status()
        details = (entry.json() or {}).get(str(app_id), {}).get("data") or {}
        package = giveaway_package(details, owned)
        if package is None or package in claimed:
            continue
        reply = http.post(STORE + "freelicense/addfreelicense/{0}".format(package), timeout=30, data={
            "ajax": "true", "sessionid": _session_id(http, "store.steampowered.com")})
        body = reply.json() if reply.ok else None
        refused = body.get("purchaseresultdetail") or body.get("error") if isinstance(body, dict) else None
        if reply.ok and not refused:
            claimed.add(package)
            added.append(str(details.get("name") or app_id))
        elif refused == ALREADY_OWNED:
            claimed.add(package)
        else:
            logger.warning("Giveaway %s was not added: HTTP %s, %s", app_id, reply.status_code, refused)
    return added


def bonuses(steam_id: int, token: str, wanted: Tuple[str, ...], owned: Iterable[int]) -> dict:
    """Do the ``wanted`` chores: {chore: result}, None for one that failed. Blocking ``requests``."""
    chores = {
        "sticker": lambda http: claim_gifts(http, steam_id, token),
        "free_games": lambda http: claim_giveaways(http, owned, steam_id),
        "craft_badges": lambda http: craft_badges(http, steam_id),
    }
    results = {}
    with _web(steam_id, token) as http:
        for name in wanted:
            try:
                results[name] = chores[name](http)
            except (LibraryError, requests.RequestException, ValueError, KeyError, TypeError,
                    AttributeError) as error:  # the text could carry the token: log the type only
                logger.warning("Bonus %s failed: %s", name, type(error).__name__)
                results[name] = None
    return results
