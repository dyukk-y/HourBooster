"""Web side of the account: access token, owned games and remaining trading card drops.

Blocking ``requests`` calls: run them outside the thread that holds the connected Steam client.
"""

import re
from typing import Dict, Tuple

import requests

API = "https://api.steampowered.com/"
COMMUNITY = "https://steamcommunity.com/"
MAX_BADGE_PAGES = 50
_ROW = re.compile(r'class="badge_row[ "]')
_GAME = re.compile(r"/gamecards/(\d+)")
_DROPS = re.compile(r"(\d+)\s+card drops?\s+remaining")


class LibraryError(Exception):
    """Steam did not give the data; the message never carries tokens or URLs."""


def access_token(http: requests.Session, steam_id: int, refresh_token: str) -> str:
    response = http.post(API + "IAuthenticationService/GenerateAccessTokenForApp/v1/",
                         data={"refresh_token": refresh_token, "steamid": str(steam_id)}, timeout=20)
    response.raise_for_status()
    token = response.json().get("response", {}).get("access_token")
    if not token:
        raise LibraryError("no access token")
    return token


def _owned(http: requests.Session, steam_id: int, token: str) -> Dict[int, int]:
    response = http.get(API + "IPlayerService/GetOwnedGames/v1/", params={
        "access_token": token, "steamid": str(steam_id), "include_played_free_games": 1}, timeout=30)
    response.raise_for_status()
    return {int(game["appid"]): int(game.get("playtime_forever", 0))
            for game in response.json()["response"].get("games", [])}


def parse_badges(page: str) -> Dict[int, int]:
    """App ID -> card drops left, from one English badges page."""
    drops = {}
    for row in _ROW.split(page)[1:]:
        game, left = _GAME.search(row), _DROPS.search(row)
        if game and left and int(left.group(1)):
            drops[int(game.group(1))] = int(left.group(1))
    return drops


def _drops(http: requests.Session, steam_id: int, token: str) -> Dict[int, int]:
    http.cookies.set("steamLoginSecure", "{0}%7C%7C{1}".format(steam_id, token), domain="steamcommunity.com")
    drops, page, pages = {}, 1, 1
    while page <= min(pages, MAX_BADGE_PAGES):
        response = http.get(COMMUNITY + "profiles/{0}/badges/".format(steam_id),
                            params={"p": page, "l": "english"}, timeout=30)
        response.raise_for_status()
        # Without the signed-in marker the page would silently show no drops at all.
        if 'g_steamID = "{0}"'.format(steam_id) not in response.text:
            raise LibraryError("not signed in to the community site")
        drops.update(parse_badges(response.text))
        pages = max([pages] + [int(number) for number in re.findall(r"[?&]p=(\d+)", response.text)])
        page += 1
    return drops


def _call(function, steam_id: int, refresh_token: str):
    try:
        with requests.Session() as http:
            return function(http, steam_id, access_token(http, steam_id, refresh_token))
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as error:
        raise LibraryError(type(error).__name__) from None


def owned_games(steam_id: int, refresh_token: str) -> Dict[int, int]:
    """App ID -> minutes played."""
    return _call(_owned, steam_id, refresh_token)


def card_drops(steam_id: int, refresh_token: str) -> Dict[int, Tuple[int, int]]:
    """App ID -> (drops left, minutes played), only games that still have drops."""
    def both(http, steam, token):
        drops, played = _drops(http, steam, token), _owned(http, steam, token)
        return {app_id: (left, played.get(app_id, 0)) for app_id, left in drops.items()}
    return _call(both, steam_id, refresh_token)
