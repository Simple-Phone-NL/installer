"""Login, download and update check for the flash files.

Shared by main_gui.py and installer.py. Nothing in here talks to the user, and
no message or exception raised from here ever contains the login.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

BASE_URL = "https://updates.simplephone.nl"  # the only origin that gets the login
PARTS_PATH = "/builds/parts/"
PART_NAMES = ("splash.img", "recovery.img", "software.zip")

ENV_USER = "SIMPLEOTA_PARTS_USER"
ENV_PASS = "SIMPLEOTA_PARTS_PASS"
KEYRING_SERVICE = "SimpleOTA parts"

DOWNLOAD_TIMEOUT = (10, 60)  # connect, read (seconds)
CHECK_TIMEOUT = (5, 10)


class DownloadError(Exception):
    """A request or download failed; the message can be shown to the user."""


class LoginRejected(DownloadError):
    """The server answered HTTP 401."""


class ServerUnreachable(DownloadError):
    """No usable connection to the server."""


class DownloadCancelled(DownloadError):
    """The user cancelled the download."""


# --------------------------------------------------------------------------- #
# Login
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Login:
    user: str = field(repr=False)
    password: str = field(repr=False)


def login_from_env() -> Optional[Login]:
    user = os.environ.get(ENV_USER)
    password = os.environ.get(ENV_PASS)
    return Login(user, password) if user and password else None


def find_login() -> Optional[Login]:
    """Look in the environment first, then in the Windows Credential Manager."""
    login = login_from_env()
    if login is not None:
        return login
    try:
        import keyring
        stored = keyring.get_credential(KEYRING_SERVICE, None)
    except Exception:  # noqa: BLE001 - no usable store: the user is asked instead
        return None
    if stored is None or not stored.username or not stored.password:
        return None
    return Login(stored.username, stored.password)


def save_login(login: Login) -> bool:
    """Store a login that the server has accepted, replacing the previous one."""
    try:
        import keyring
        old = keyring.get_credential(KEYRING_SERVICE, None)
        if old is not None:
            # Without this, the Windows backend keeps a copy of the old password.
            keyring.delete_password(KEYRING_SERVICE, old.username)
        keyring.set_password(KEYRING_SERVICE, login.user, login.password)
    except Exception:  # noqa: BLE001 - backends raise their own error types
        return False
    return True


# --------------------------------------------------------------------------- #
# Requests
# --------------------------------------------------------------------------- #

def part_files() -> Dict[str, str]:
    """Return {filename: url} for all flash files."""
    return {name: BASE_URL + PARTS_PATH + name for name in PART_NAMES}


def _auth_for(url: str, login: Optional[Login]) -> Optional[Tuple[bytes, bytes]]:
    """Return the auth tuple, but only for a URL on our own server."""
    if login is None or urlsplit(url)[:2] != urlsplit(BASE_URL)[:2]:
        return None
    # Bytes, because requests cannot encode every character of a str login.
    return login.user.encode("utf-8"), login.password.encode("utf-8")


def _request(method: str, url: str, login: Optional[Login], timeout):
    """Send one request; return a 200 response or raise a DownloadError.

    On a redirect to another origin, requests itself drops the login.
    """
    try:
        import requests
    except ImportError:
        raise DownloadError("The 'requests' package is not installed. "
                            "Run: pip install -r requirements.txt") from None
    try:
        response = requests.request(
            method, url, auth=_auth_for(url, login), stream=True,
            timeout=timeout, allow_redirects=True,
            # No compression, so Content-Length is the size of the file itself.
            headers={"Accept-Encoding": "identity"},
        )
    except requests.exceptions.Timeout:
        raise ServerUnreachable("The server did not respond in time.") from None
    except requests.exceptions.SSLError:
        raise ServerUnreachable("The server's certificate could not be "
                                "verified.") from None
    except requests.exceptions.ConnectionError:
        raise ServerUnreachable("Could not connect to the server.") from None
    except requests.exceptions.RequestException as exc:
        raise DownloadError(f"The request failed ({type(exc).__name__}).") from None

    status = response.status_code
    if status == 200:
        return response
    response.close()
    if status == 401:
        raise LoginRejected("The username or password is incorrect (401)."
                            if login is not None else
                            "The server requires a username and password (401).")
    if status == 403:
        raise DownloadError("This login has no access to the file (403).")
    if status == 404:
        raise DownloadError("The file was not found on the server (404).")
    raise DownloadError(f"The server returned an error (HTTP {status}).")


def check_login(login: Optional[Login]) -> None:
    """Raise LoginRejected if the server does not accept this login.

    With None this checks whether the server asks for a login at all.
    """
    url = next(iter(part_files().values()))
    _request("HEAD", url, login, CHECK_TIMEOUT).close()


def _content_length(response) -> int:
    try:
        return int(response.headers.get("Content-Length", 0))
    except ValueError:
        return 0


def _last_modified(response) -> Optional[float]:
    try:
        return parsedate_to_datetime(response.headers["Last-Modified"]).timestamp()
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def download_file(
    url: str,
    target: str,
    login: Optional[Login],
    on_progress: Callable[[int, int], None],
    is_cancelled: Callable[[], bool] = lambda: False,
) -> None:
    """Download to `target`.part and swap it in only when it is complete.

    Any failure raises a DownloadError and leaves an existing target alone.
    """
    temp = target + ".part"
    with _request("GET", url, login, DOWNLOAD_TIMEOUT) as response:
        import requests
        total = _content_length(response)
        done = 0
        try:
            os.makedirs(os.path.dirname(temp) or ".", exist_ok=True)
            with open(temp, "wb") as fh:
                for chunk in response.iter_content(chunk_size=256 * 1024):
                    if is_cancelled():
                        raise DownloadCancelled("Cancelled by the user.")
                    fh.write(chunk)
                    done += len(chunk)
                    on_progress(done, total)
            if total and done != total:
                raise ServerUnreachable("The connection was lost during the download.")
            modified = _last_modified(response)
            if modified is not None:
                # Keep the server's date: check_for_updates compares against it.
                try:
                    os.utime(temp, (modified, modified))
                except (OSError, OverflowError):
                    pass
            os.replace(temp, target)
        # RequestException is an OSError too, so it has to come first.
        except requests.exceptions.RequestException:
            raise ServerUnreachable(
                "The connection was lost during the download.") from None
        except OSError as exc:
            raise DownloadError(
                f"The file could not be saved ({exc.strerror}).") from None
        finally:
            try:
                os.remove(temp)  # already gone after a successful swap
            except OSError:
                pass


def check_for_updates(
    download_dir: str, login: Optional[Login]
) -> Tuple[List[str], List[str]]:
    """Compare the server with the local files without downloading anything.

    Returns (names of new files, problems with single files). A file counts as
    new if it is missing locally, has another size or is newer on the server.
    Raises LoginRejected or ServerUnreachable if nothing can be compared.
    """
    new: List[str] = []
    problems: List[str] = []
    for name, url in part_files().items():
        try:
            with _request("HEAD", url, login, CHECK_TIMEOUT) as response:
                size = _content_length(response)
                modified = _last_modified(response)
        except (LoginRejected, ServerUnreachable):
            raise
        except DownloadError as exc:
            problems.append(f"{name}: {exc}")
            continue
        try:
            local = os.stat(os.path.join(download_dir, name))
        except OSError:
            new.append(name)
            continue
        if (size and size != local.st_size) or (
                modified is not None and modified > local.st_mtime + 2):
            new.append(name)
    return new, problems
