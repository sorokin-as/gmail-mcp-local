import json
import sys
from pathlib import Path
from webbrowser import Error as BrowserError

from google.auth.exceptions import GoogleAuthError
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow, WSGITimeoutError
from keyring.errors import KeyringError
from oauthlib.oauth2 import OAuth2Error
from requests.exceptions import RequestException

GMAIL_READONLY = "https://www.googleapis.com/auth/gmail.readonly"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
KEYRING_SERVICE = "gmail-mcp-local"
KEYRING_ACCOUNT = "gmail-readonly"


class ConnectorError(Exception):
    """A connector error safe to display to the user."""


def _keyring():
    try:
        if sys.platform == "darwin":
            from keyring.backends.macOS import Keyring
        elif sys.platform == "win32":
            from keyring.backends.Windows import WinVaultKeyring as Keyring
        elif sys.platform == "linux":
            from keyring.backends.SecretService import Keyring
        else:
            raise ConnectorError("This platform has no supported credential store.")

        backend = Keyring()
        # Accessing priority tests whether the native backend is available.
        if backend.priority <= 0:
            raise RuntimeError("Credential store unavailable")
        return backend
    except (ImportError, RuntimeError, KeyringError):
        raise ConnectorError("Start and unlock your OS credential store, then retry.") from None


def _stored_credentials(backend) -> str | None:
    try:
        return backend.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
    except KeyringError:
        raise ConnectorError("Could not read your OS credential store. Unlock it and retry.") from None


def _desktop_client(path: Path) -> dict[str, str]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        installed = raw["installed"]
        client_id = installed["client_id"]
        client_secret = installed["client_secret"]
        if (
            not isinstance(client_id, str)
            or not client_id.endswith(".apps.googleusercontent.com")
            or not isinstance(client_secret, str)
            or not client_secret
        ):
            raise ValueError("Invalid OAuth client")
    except (OSError, ValueError, KeyError, TypeError):
        raise ConnectorError("Provide the OAuth JSON for a Google Desktop app.") from None
    return {"client_id": client_id, "client_secret": client_secret}


def login(client_path: Path) -> None:
    client = _desktop_client(client_path)
    backend = _keyring()
    flow = InstalledAppFlow.from_client_config(
        {"installed": {**client, "auth_uri": AUTH_URL, "token_uri": TOKEN_URL}},
        scopes=[GMAIL_READONLY],
        autogenerate_code_verifier=True,
    )
    flow.oauth2session.trust_env = False
    try:
        with flow.oauth2session:
            credentials = flow.run_local_server(
                host="127.0.0.1",
                port=0,
                prompt="consent select_account",
                timeout_seconds=180,
                success_message="Google returned to Gmail MCP Local. Check the terminal for the result.",
            )
    except (OAuth2Error, GoogleAuthError, OSError, BrowserError, RequestException, WSGITimeoutError):
        raise ConnectorError(
            "Google authorization did not complete. Check the consent screen and retry login."
        ) from None

    if credentials.granted_scopes is not None and set(credentials.granted_scopes) != {GMAIL_READONLY}:
        raise ConnectorError("Google granted unexpected permissions. Use a dedicated Desktop OAuth client.")
    if not credentials.refresh_token:
        raise ConnectorError("Google did not return a refresh token. Retry login and approve access.")
    try:
        backend.set_password(
            KEYRING_SERVICE,
            KEYRING_ACCOUNT,
            json.dumps({**client, "refresh_token": credentials.refresh_token}),
        )
    except KeyringError:
        raise ConnectorError("Could not save access in your OS credential store.") from None


def credentials() -> Credentials:
    stored = _stored_credentials(_keyring())
    if stored is None:
        raise ConnectorError("Run gmail-mcp-local login --client <desktop-client.json> first.")
    try:
        data = json.loads(stored)
        if not all(isinstance(data[key], str) and data[key] for key in (
            "refresh_token", "client_id", "client_secret"
        )):
            raise ValueError("Invalid credential record")
        return Credentials(
            token=None,
            refresh_token=data["refresh_token"],
            client_id=data["client_id"],
            client_secret=data["client_secret"],
            token_uri=TOKEN_URL,
            scopes=[GMAIL_READONLY],
        )
    except (ValueError, TypeError, KeyError):
        raise ConnectorError("Invalid credentials in the OS store. Run login again.") from None


def logout() -> bool:
    backend = _keyring()
    if _stored_credentials(backend) is None:
        return False
    try:
        backend.delete_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
    except KeyringError:
        raise ConnectorError("Could not remove the saved credential. Check your OS credential store.") from None
    return True
