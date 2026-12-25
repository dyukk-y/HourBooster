"""Access token and owned games over the signed-in Steam connection; card drops from the community site.

Steam refuses to make web tokens for a client refresh token over plain HTTPS, so that goes through the CM.
"""

import re
from typing import Dict

import requests

COMMUNITY = "https://steamcommunity.com/"
MAX_BADGE_PAGES = 50
TIMEOUT = 20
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
    """A web access token. Runs in the client's own gevent thread."""
    token = _ask(client, "Authentication.GenerateAccessTokenForApp#1",
                 {"refresh_token": refresh_token, "steamid": steam_id}).access_token
    if not token:
        raise LibraryError("no access token")
    return token


def owned_games(client, steam_id: int) -> Dict[int, int]:
    """App ID -> minutes played. Runs in the client's own gevent thread."""
    body = _ask(client, "Player.GetOwnedGames#1", {"steamid": steam_id, "include_played_free_games": True})
    return {int(game.appid): int(game.playtime_forever) for game in body.games}


def parse_badges(page: str) -> Dict[int, int]:
    """App ID -> card drops left, from one English badges page."""
    drops = {}
    for row in _ROW.split(page)[1:]:
        game, left = _GAME.search(row), _DROPS.search(row)
        if game and left and int(left.group(1)):
            drops[int(game.group(1))] = int(left.group(1))
    return drops


def _read_badges(http: requests.Session, steam_id: int, token: str) -> Dict[int, int]:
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


def card_drops(steam_id: int, token: str) -> Dict[int, int]:
    """App ID -> drops left. Blocking ``requests``: run it outside the Steam client's thread."""
    try:
        with requests.Session() as http:
            return _read_badges(http, steam_id, token)
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as error:
        raise LibraryError(type(error).__name__) from None
