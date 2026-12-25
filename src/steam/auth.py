"""Steam AuthenticationService credentials/Guard flow and CM token login."""

import base64
import json
import logging
import time
from typing import Optional

import gevent
import requests
from Cryptodome.Cipher import PKCS1_v1_5
from Cryptodome.PublicKey import RSA
from steam.client import SteamClient
from steam.core.msg import MsgProto
from steam.enums import EResult, EOSType
from steam.enums.emsg import EMsg
from steam.steamid import SteamID
from steam.utils import ip4_to_int

from ..i18n import Text

logger = logging.getLogger(__name__)


# Steam is busy or throttling; the same request is worth repeating later without user action.
TRANSIENT_CODES = frozenset({2, 3, 10, 16, 20, 44, 48, 84, 87})
THROTTLE_CODES = frozenset({84, 87})
THROTTLE_DELAY = 300.0
LOGON_TIMEOUT = 45.0


class AuthError(Exception):
    def __init__(self, message: object, code: int = 0, transient: bool = False, retry_after: float = 0.0):
        # ``message`` is usually a lazily resolved Text; ``str(error)`` renders it in the active language.
        super().__init__(message)
        self.code = code
        self.transient = transient
        self.retry_after = retry_after


def refresh_token_expiry(token: str) -> Optional[int]:
    """Unix expiry from the unverified JWT payload of a refresh token, if it carries one."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return int(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except (IndexError, KeyError, TypeError, ValueError, AttributeError):
        return None


class SteamAuth:
    def __init__(self):
        self.http = requests.Session()
        self.client_id = None
        self.request_id = None
        self.steam_id = None
        self.interval = 2.0
        self.code_type = None

    def close(self):
        self.http.close()
        self.client_id = self.request_id = None

    def _call(self, method, payload, get=False):
        url = "https://api.steampowered.com/IAuthenticationService/{0}/v1/".format(method)
        try:
            if get:
                response = self.http.get(url, params=payload, timeout=15)
            else:
                response = self.http.post(url, data={"input_json": json.dumps(payload)}, timeout=15)
            code = int(response.headers.get("x-eresult", "1"))
            if code != 1:
                messages = {
                    5: Text("steam.auth.bad_credentials"),
                    65: Text("steam.auth.bad_code"),
                    88: Text("steam.auth.bad_code"),
                    84: Text("steam.auth.throttled"),
                    27: Text("steam.auth.request_expired"),
                }
                raise AuthError(
                    messages.get(code) or Text("steam.auth.rejected", code=code), code,
                    transient=code in TRANSIENT_CODES,
                    retry_after=THROTTLE_DELAY if code in THROTTLE_CODES else 0.0,
                )
            response.raise_for_status()
            body = response.json()["response"]
            if not isinstance(body, dict):
                raise ValueError
            return body
        except (requests.RequestException, ValueError, KeyError):
            # HTTP exceptions may include request URLs; never expose auth payloads.
            raise AuthError(Text("steam.auth.unreachable"), transient=True) from None

    def begin(self, username, password):
        key = self._call("GetPasswordRSAPublicKey", {"account_name": username}, get=True)
        rsa = RSA.construct((int(key["publickey_mod"], 16), int(key["publickey_exp"], 16)))
        encrypted = PKCS1_v1_5.new(rsa).encrypt(password.encode("utf-8"))
        body = self._call("BeginAuthSessionViaCredentials", {
            "account_name": username,
            "encrypted_password": base64.b64encode(encrypted).decode("ascii"),
            "encryption_timestamp": key["timestamp"],
            "platform_type": 1,
            "persistence": 1,
            "website_id": "Client",
            "device_friendly_name": "Steam Hour Booster",
            "device_details": {"device_friendly_name": "Steam Hour Booster", "platform_type": 1,
                               "os_type": int(EOSType.Windows10)},
        })
        self.client_id, self.request_id = body["client_id"], body["request_id"]
        self.steam_id = int(body["steamid"])
        self.interval = max(1.0, min(float(body.get("interval", 2)), 10.0))
        methods = {item["confirmation_type"] for item in body.get("allowed_confirmations", [])}
        self.code_type = 3 if 3 in methods else 2 if 2 in methods else None
        if self.code_type == 3:
            return "mobile"
        if self.code_type == 2:
            return "email"
        if 1 in methods:
            return None
        if methods & {4, 5}:
            return "confirmation"
        raise AuthError(Text("steam.auth.unsupported_confirmation"))

    def submit_code(self, code):
        if self.code_type is None:
            raise AuthError(Text("steam.auth.confirm_in_app"))
        self._call("UpdateAuthSessionWithSteamGuardCode", {
            "client_id": self.client_id, "steamid": str(self.steam_id),
            "code": code, "code_type": self.code_type,
        })

    def poll(self):
        body = self._call("PollAuthSessionStatus", {
            "client_id": self.client_id, "request_id": self.request_id,
        })
        self.client_id = body.get("new_client_id") or self.client_id
        refresh_token = body.get("refresh_token")
        access_token = body.get("access_token")
        if not refresh_token or not access_token:
            raise AuthError(Text("steam.auth.unreachable"), transient=True)
        return refresh_token, access_token

    def generate_access_token(self, refresh_token, steam_id):
        """Exchange the durable refresh token for a short-lived CM access token."""
        body = self._call("GenerateAccessTokenForApp", {
            "refresh_token": refresh_token,
            "steamid": str(steam_id),
            "renewal_type": 1,
        })
        access_token = body.get("access_token")
        if not access_token:
            raise AuthError(Text("steam.auth.unreachable"), transient=True)
        return access_token


class TokenSteamClient(SteamClient):
    def set_played_games(self, app_ids, custom_name=""):
        if not custom_name:
            self.games_played(list(app_ids))
            return
        # Non-Steam shortcut ID used by node-steam-user for named games.
        games = [{"game_id": 15190414816125648896, "game_extra_info": custom_name}]
        games.extend({"game_id": int(app_id)} for app_id in app_ids)
        self.current_games_played = list(app_ids)
        self.send(MsgProto(EMsg.ClientGamesPlayed), {"games_played": games})

    def login_token(self, username, steam_id, refresh_token, cancelled=None):
        """Log on over the CM; gives up after ``LOGON_TIMEOUT`` or as soon as ``cancelled`` is set."""
        job = gevent.spawn(self._logon_job, username, steam_id, refresh_token)
        deadline = time.monotonic() + LOGON_TIMEOUT
        while not job.ready() and time.monotonic() < deadline and not (cancelled is not None and cancelled.is_set()):
            gevent.sleep(0.1)
        if not job.ready():
            job.kill(block=True, timeout=5)
            return EResult.Timeout
        outcome = job.get()
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def _logon_job(self, username, steam_id, refresh_token):
        try:
            return self._logon(username, steam_id, refresh_token)
        except Exception as error:  # handed back so gevent does not print a traceback for a failed logon
            return error

    def _logon(self, username, steam_id, refresh_token):
        # Log the handshake stage so CM connection failures can be separated from logon rejection.
        # Never log credentials, refresh tokens, Guard codes, or auth payloads.
        self.last_logon_stage = "pre_login"
        self.last_logon_result = None
        result = self._pre_login()
        if result != EResult.OK:
            self.last_logon_result = int(result)
            logger.warning("Steam CM pre-login failed: result=%s (%s), connected=%s",
                           getattr(result, "name", str(result)), int(result), self.connected)
            return result
        self.username = username
        message = MsgProto(EMsg.ClientLogon)
        # ValvePython's normal login uses a generic Individual/Public header SteamID.
        message.header.steamid = SteamID(type='Individual', universe='Public')
        # Match ValvePython's regular SteamClient.login() handshake fields.
        message.body.account_name = username
        message.body.obfuscated_private_ip.v4 = ip4_to_int(self.connection.local_address) ^ 0xF00DBAAD
        message.body.protocol_version = 65580
        message.body.client_package_version = 1561159470
        message.body.client_os_type = EOSType.Windows10
        message.body.client_language = "english"
        message.body.should_remember_password = False
        message.body.supports_rate_limit_response = True
        message.body.chat_mode = self.chat_mode
        message.body.eresult_sentryfile = EResult.FileNotFound
        # Use the access token returned by PollAuthSessionStatus for the initial logon.
        # Reconnects exchange the durable refresh token for a fresh app access token.
        access_token = getattr(self, "_pending_access_token", None)
        self._pending_access_token = None
        if not access_token:
            token_auth = SteamAuth()
            try:
                access_token = token_auth.generate_access_token(refresh_token, steam_id)
            finally:
                token_auth.close()
        message.body.access_token = access_token
        self.send(message)
        self.last_logon_stage = "client_logon_response"
        response = self.wait_msg(EMsg.ClientLogOnResponse, timeout=30)
        if response is None:
            self.last_logon_result = int(EResult.Timeout)
            logger.warning("Steam CM logon response timed out: connected=%s", self.connected)
            return EResult.Timeout
        result = EResult(response.body.eresult)
        self.last_logon_result = int(result)
        if result == EResult.OK:
            self.sleep(0.5)
        else:
            logger.warning("Steam CM rejected ClientLogon: result=%s (%s), connected=%s",
                           getattr(result, "name", str(result)), int(result), self.connected)
        return result
