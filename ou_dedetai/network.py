import abc
from dataclasses import dataclass, field
import hashlib
import json
import logging
from math import ceil
import os
import re
import time
from typing import Callable, Optional
import requests
import shutil
import subprocess
import sys
from base64 import b64encode
from pathlib import Path
from urllib.parse import urlparse
from xml.etree import ElementTree as ET
from datetime import datetime, timezone

import requests.structures

from ou_dedetai.app import App

from ou_dedetai import constants
from ou_dedetai import utils


def _offline_by_environment() -> bool:
    return os.getenv("OUDEDETAI_OFFLINE") == "1"


_offline = _offline_by_environment()


class OfflineError(requests.exceptions.ConnectionError):
    """Raised instead of connecting while offline mode is on."""

    def __init__(self, url: str = "") -> None:
        super().__init__(f"Offline mode is on: not connecting to {url or 'the internet'}.")


def set_offline(value: bool) -> None:
    """Turn offline mode on or off for every request this process makes."""
    global _offline
    _offline = bool(value) or _offline_by_environment()


def is_offline() -> bool:
    return _offline


def _ensure_online(url: str) -> None:
    """Raise instead of connecting while offline mode is on (header lookups; _net_get
    checks the same flag and returns None instead)."""
    if _offline:
        logging.info(f"Offline mode: skipped {url}")
        raise OfflineError(url)


def _request_headers(url: str) -> dict[str, str]:
    headers = {"Accept-Encoding": "identity"}
    if urlparse(url).netloc.lower() == "api.github.com":
        token = os.environ.get("GITHUB_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
    return headers


class Props(abc.ABC):
    def __init__(self) -> None:
        self._md5: Optional[str] = None
        self._size: Optional[int] = None

    @property
    def size(self) -> Optional[int]:
        if self._size is None:
            self._size = self._get_size()
        return self._size

    @property
    def md5(self) -> Optional[str]:
        if self._md5 is None:
            self._md5 = self._get_md5()
        return self._md5

    @abc.abstractmethod
    def _get_size(self) -> Optional[int]:
        """Get the size"""
    
    @abc.abstractmethod
    def _get_md5(self) -> Optional[str]:
        """Calculate the md5 sum"""

class FileProps(Props):
    def __init__(self, path: str | Path | None):
        super(FileProps, self).__init__()
        self.path = None
        if path is not None:
            self.path = Path(path)

    def _get_size(self):
        if self.path is None:
            return
        if Path(self.path).is_file():
            return self.path.stat().st_size

    def _get_md5(self) -> Optional[str]:
        if self.path is None:
            return None
        md5 = hashlib.md5()
        with self.path.open('rb') as f:
            for chunk in iter(lambda: f.read(524288), b''):
                md5.update(chunk)
        return b64encode(md5.digest()).decode('utf-8')

@dataclass
class SoftwareReleaseInfo:
    version: str
    download_url: str


@dataclass
class GithubSoftwareReleasesInfo:
    latest: Optional[SoftwareReleaseInfo]
    pre_release: Optional[SoftwareReleaseInfo]


class UrlProps(Props):
    def __init__(self, url: str):
        super(UrlProps, self).__init__()
        self.path = url
        self._headers: Optional[requests.structures.CaseInsensitiveDict] = None

    @property
    def headers(self) -> requests.structures.CaseInsensitiveDict:
        if self._headers is None:
            self._headers = self._get_headers()
        return self._headers

    def _get_headers(self) -> requests.structures.CaseInsensitiveDict:
        logging.debug(f"Getting headers from {self.path}.")
        try:
            _ensure_online(self.path)
            headers = _request_headers(self.path)
            r = requests.head(self.path, allow_redirects=True, headers=headers)
        except OfflineError:
            return requests.structures.CaseInsensitiveDict()
        except requests.exceptions.ConnectionError:
            logging.critical("Failed to connect to the server.")
            return requests.structures.CaseInsensitiveDict()
        except Exception as e:
            logging.error(e)
            raise
        return r.headers

    def _get_size(self):
        content_length = self.headers.get('Content-Length')
        content_encoding = self.headers.get('Content-Encoding')
        if content_encoding is not None:
            logging.critical(f"The server requires receiving the file compressed as '{content_encoding}'.")
        logging.debug(f"{content_length=}")
        if content_length is not None:
            self._size = int(content_length)
        return self._size

    def _get_md5(self):
        if self.headers.get('server') == 'AmazonS3':
            content_md5 = self.headers.get('etag')
            if content_md5 is not None:
                # Convert from hex to base64
                content_md5_hex = content_md5.strip('"').strip("'")
                content_md5 = b64encode(bytes.fromhex(content_md5_hex)).decode()
        else:
            content_md5 = self.headers.get('Content-MD5')
        if content_md5 is not None:
            content_md5 = content_md5.strip('"').strip("'")
        logging.debug(f"{content_md5=}")
        if content_md5 is not None:
            self._md5 = content_md5
        return self._md5


@dataclass
class CachedRequests:
    """This struct all network requests and saves to a cache"""
    # Some of these values are cached to avoid github api rate-limits
    faithlife_product_releases: dict[str, dict[str, dict[str, list[str]]]] = field(default_factory=dict)
    """Cache of faithlife releases.
    
    Since this depends on the user's selection we need to scope the cache based on that
    The cache key is the product, version, and release channel
    """
    repository_latest_version: dict[str, str | None] = field(default_factory=dict)
    """Cache of release versions keyed by repository, tag, and asset suffix."""
    repository_latest_url: dict[str, str | None] = field(default_factory=dict)
    """Cache of release download URLs keyed by repository, tag, and asset suffix."""

    url_size_and_hash: dict[str, tuple[Optional[int], Optional[str]]] = field(default_factory=dict)

    last_updated: Optional[float] = None

    _update_hook: Optional[Callable[[], None]] = None


    @classmethod
    def load(cls) -> "CachedRequests":
        """Load the cache from file if exists"""
        path = Path(constants.NETWORK_CACHE_PATH)
        if path.exists():
            with open(path, "r") as f:
                try:
                    output: dict = json.load(f)
                    # Drop any unknown keys
                    known_keys = CachedRequests().__dict__.keys()
                    cache_keys = list(output.keys())
                    for k in cache_keys:
                        if k not in known_keys:
                            del output[k]
                    return CachedRequests(**output)
                except json.JSONDecodeError:
                    logging.warning("Failed to read cache JSON. Clearing…")
        return CachedRequests(
            last_updated=time.time()
        )
    
    def _as_dict(self) -> dict[str, str]:
        output = self.__dict__.copy()
        for output_key in self.__dict__.keys():
            if output_key.startswith("_"):
                del output[output_key]
        return output

    def _write(self) -> None:
        """Writes the cache to disk. Done internally when there are changes"""
        path = Path(constants.NETWORK_CACHE_PATH)
        path.parent.mkdir(exist_ok=True, parents=True)
        with open(path, "w") as f:
            json.dump(self._as_dict(), f, indent=4, sort_keys=True, default=vars)
            f.write("\n")
        if self._update_hook:
            self._update_hook()


    def _is_fresh(self) -> bool:
        """Returns whether or not this cache is valid"""
        if self.last_updated is None:
            return False
        valid_until = self.last_updated + constants.CACHE_LIFETIME_HOURS * 60 * 60
        if valid_until <= time.time():
            return False
        return True

    def ensure_fresh(self, force: bool = False) -> "CachedRequests":
        """Returns a CachedRequests that is fresh 
        
        - Either an empty new one
        - Or the existing one
        """
        if _offline and not force:
            logging.debug("Offline mode: keeping the last-known cache.")
        elif force or not self._is_fresh():
            logging.debug("Cleaning out cache…")
            self = CachedRequests(last_updated=time.time())
            self._write()
        else:
            logging.debug("Cache is valid")
        return self


class NetworkRequests:
    """Uses the cache if found, otherwise retrieves the value from the network."""

    # This struct uses functions to call due to some of the values requiring parameters

    def __init__(
        self,
        force_clean: Optional[bool] = None,
        hook: Callable[[], None] | None = None
    ) -> None:
        self._cache = CachedRequests.load().ensure_fresh(force=force_clean or False)
        self._cache._update_hook = hook

    def clear_cache(self) -> None:
        """Forget every cached lookup, so the next ones ask the servers ("Check for updates now")."""
        hook = self._cache._update_hook
        self._cache = self._cache.ensure_fresh(force=True)
        self._cache._update_hook = hook

    def _faithlife_product_releases(
        self,
        product: Optional[str],
        version: Optional[str],
        channel: Optional[str]
    ) -> Optional[list[str]]:
        if product is None or version is None or channel is None:
            return None
        releases = self._cache.faithlife_product_releases
        if product not in releases:
            releases[product] = {}
        if version not in releases[product]:
            releases[product][version] = {}
        if (
            channel 
            not in releases[product][version]
        ):
            return None
        return releases[product][version][channel]

    def faithlife_product_releases(
        self,
        product: str,
        version: str,
        channel: str
    ) -> list[str]:
        output = self._faithlife_product_releases(product, version, channel)
        if output is not None and len(output) > 0:
            return output
        output = _get_faithlife_product_releases(
            faithlife_product=product,
            faithlife_product_version=version,
            faithlife_product_release_channel=channel
        )
        self._cache.faithlife_product_releases[product][version][channel] = output
        self._cache._write()
        return output

    def wine_appimage_versions(self) -> GithubSoftwareReleasesInfo:
        latest = self._repo_version(
            "FaithLife-Community/wine-appimages",
            tag="latest"
        )
        try:
            pre_release = self._repo_version(
                "FaithLife-Community/wine-appimages",
                tag="prerelease"
            )
        except LookupError:
            pre_release = None

        return GithubSoftwareReleasesInfo(
            latest=latest,
            pre_release=pre_release,
        )

    def wine_appimage_upstream_url(self, version: str) -> str:
        repo = "mmtrt/WINE_AppImage"
        return self._repo_version(repo, version).download_url

    def wine_tarball_release(self, channel: str) -> SoftwareReleaseInfo:
        """Returns the Wine release selected by the Wine release channel."""
        if channel not in ("stable", "dev"):
            raise ValueError(f"Unknown Wine release channel: {channel}")

        repo = "FaithLife-Community/wine-appimages"
        try:
            release = self._repo_version(
                repo,
                tag="latest" if channel == "stable" else "prerelease",
                asset_name=r".*\.tar\.xz",
            )
        except (LookupError, ValueError):
            logging.info(
                "No stable Wine tarball found; falling back to the recommended AppImage."
            )
            return self.wine_appimage_recommended_release()
        return release

    def wine_appimage_recommended_release(self) -> SoftwareReleaseInfo:
        """Returns the latest stable recommended Wine AppImage release."""
        repo = "FaithLife-Community/wine-appimages"
        return self._repo_version(repo, asset_name=r".*\.AppImage")

    def wine_appimage_recommended_url(self) -> str:
        return self.wine_appimage_recommended_release().download_url

    def _url_size_and_hash(self, url: str) -> tuple[Optional[int], Optional[str]]:
        """Attempts to get the size and hash from a URL.
        Uses cache if it exists
        
        Returns:
            bytes - from the Content-Length leader
            md5_hash - from the Content-MD5 header or S3's etag
        """
        if url not in self._cache.url_size_and_hash:
            props = UrlProps(url)
            self._cache.url_size_and_hash[url] = props.size, props.md5
            self._cache._write()
        return self._cache.url_size_and_hash[url]

    def url_size(self, url: str) -> Optional[int]:
        return self._url_size_and_hash(url)[0]
    
    def url_md5(self, url: str) -> Optional[str]:
        return self._url_size_and_hash(url)[1]

    def _repo_version(
        self,
        repository: str,
        tag: str = "latest",
        asset_name: str | None = None,
    ) -> SoftwareReleaseInfo:
        cache_key = f"{repository}|{tag}|{asset_name or ''}"

        if (
                cache_key not in self._cache.repository_latest_version
                or cache_key not in self._cache.repository_latest_url
        ):
            try:
                release = _get_release_data(
                    repository,
                    tag=tag,
                    asset_name=asset_name,
                )
            except LookupError:
                self._cache.repository_latest_version[cache_key] = None
                self._cache.repository_latest_url[cache_key] = None
                self._cache._write()
                raise

            self._cache.repository_latest_version[cache_key] = release.version
            self._cache.repository_latest_url[cache_key] = release.download_url
            self._cache._write()

        version = self._cache.repository_latest_version[cache_key]
        url = self._cache.repository_latest_url[cache_key]
        if version is None or url is None:
            raise LookupError(f"No suitable release found for {repository}")

        return SoftwareReleaseInfo(version=version, download_url=url)

    def app_latest_version(self, channel: str) -> SoftwareReleaseInfo:
        from ou_dedetai import system

        architecture, _ = system.get_architecture()
        asset_names = {
            "x86_64": "oudedetai-x86_64",
            "ARM64": "oudedetai-arm",
        }

        if architecture not in asset_names:
            raise RuntimeError(f"Unsupported architecture: {architecture}")

        repositories = {
            "stable": ("FaithLife-Community/OuDedetai", "latest"),
            # Published test builds of the next version (v4.0.0-beta.17.devN). Releases from
            # main follow Latest, which a prerelease never is, so they don't see these.
            "dev": ("FaithLife-Community/OuDedetai", "prerelease"),
        }

        try:
            repository, tag = repositories[channel]
        except KeyError:
            raise ValueError(f"Invalid app release channel: {channel}") from None

        return self._repo_version(
            repository,
            tag=tag,
            asset_name=asset_names[architecture],
        )

    def icu_latest_version(self) -> SoftwareReleaseInfo:
        return self._repo_version("FaithLife-Community/icu")


def logos_reuse_download(
    sourceurl: str,
    file: str,
    targetdir: str,
    app: App,
    status_messages: bool = True
):
    dirs = [
        app.conf.user_download_dir,
        app.conf.download_dir,
    ]
    found = 1
    for i in dirs:
        if i is not None:
            logging.debug(f"Checking {i} for {file}.")
            file_path = Path(i) / file
            if os.path.isfile(file_path):
                logging.info(f"{file} exists in {i}. Verifying properties.")
                if _verify_downloaded_file(
                    sourceurl,
                    file_path,
                    app=app,
                    status_messages=status_messages
                ):
                    logging.info(f"{file} properties match. Using it…")
                    logging.debug(f"Copying {file} into {targetdir}")
                    try:
                        shutil.copy(os.path.join(i, file), targetdir)
                    except shutil.SameFileError:
                        pass
                    found = 0
                    break
                else:
                    logging.info(f"Incomplete file: {file_path}.")
    if found == 1:
        file_path = Path(os.path.join(app.conf.download_dir, file))
        # Start download.
        _net_get(
            sourceurl,
            target=file_path,
            app=app,
        )
        if _verify_downloaded_file(
            sourceurl,
            file_path,
            app=app,
            status_messages=status_messages
        ):
            logging.debug(f"Copying: {file} into: {targetdir}")
            try:
                shutil.copy(os.path.join(app.conf.download_dir, file), targetdir)
            except shutil.SameFileError:
                pass
        else:
            # In case we ever get here, give us an opportunity to recover by trying the download again from the start
            os.remove(file_path)
            app.exit(f"Bad file size or checksum: {file_path}")


# FIXME: refactor to raise rather than return None
def _net_get(url: str, target: Optional[Path]=None, app: Optional[App] = None):
    # TODO:
    # - Check available disk space before starting download
    logging.debug(f"Download source: {url}")
    logging.debug(f"Download destination: {target}")
    if _offline:
        logging.info(f"Offline mode: not downloading {url}.")
        if app:
            app.status("Offline mode is on, so nothing was downloaded.")
        return None
    target_props = FileProps(target)  # sets path and size attribs
    if app and target_props.path:
        app.status(f"Downloading {target_props.path.name}…", 0)
    parsed_url = urlparse(url)
    domain = parsed_url.netloc  # Gets the requested domain
    url_props = UrlProps(url)  # uses requests to set headers, size, md5 attribs

    # Initialize variables.
    local_size = 0
    total_size = url_props.size  # None or int
    logging.debug(f"File size on server: {total_size}")
    percent = None
    chunk_size = 100 * 1024  # 100 KB default
    if type(total_size) is int:
        # Use smaller of 2% of filesize or 2 MB for chunk_size.
        chunk_size = min([int(total_size / 50), 2 * 1024 * 1024])

    if target_props.size:
        logging.debug(f"File exists: {str(target_props.path)}")

    try_again = True
    last_size = None

    while try_again:
        try_again = False
        # Force non-compressed file transfer for accurate progress tracking.
        headers = _request_headers(url)
        file_mode = 'wb'

        target_props = FileProps(target)  # sets path and size attribs
        # If file exists and URL is resumable, set download Range.
        if target_props.size:
            local_size = target_props.size
            logging.info(f"Current downloaded size in bytes: {local_size}")
            if url_props.headers.get('Accept-Ranges') == 'bytes':
                file_mode = 'ab'
                if type(url_props.size) is int:
                    headers['Range'] = f'bytes={local_size}-{total_size}'
                else:
                    headers['Range'] = f'bytes={local_size}-'

        logging.debug(f"{chunk_size=}; {file_mode=}; headers={ {k: v for k, v in headers.items() if k != 'Authorization'} }")

        # Log download type.
        if 'Range' in headers.keys():
            message = f"Continuing download for {url_props.path}."
        else:
            message = f"Starting new download for {url_props.path}."
        logging.info(message)

        # Initiate download request.
        try:
            # FIXME: consider splitting this into two functions with a common base.
            # One that writes into a file, and one that returns a str, 
            # that share most of the internal logic
            if target_props.path is None:  # return url content as text
                with requests.get(url_props.path, headers=headers) as r:
                    if callable(r):
                        logging.error("Failed to retrieve data from the URL.")
                        return None

                    try:
                        r.raise_for_status()
                    except requests.exceptions.HTTPError as e:
                        if domain in ["github.com", "api.github.com"]:
                            if (
                                e.response.status_code == 403
                                or e.response.status_code == 429
                            ):
                                message = "GitHub API rate limit exceeded. Please wait "
                                if "x-ratelimit-reset" in r.headers:
                                    epoch_to_reset: str = r.headers["x-ratelimit-reset"]
                                    seconds_until_reset = ceil(int(epoch_to_reset) - time.time()) 
                                    if seconds_until_reset < 120:
                                        message += f"{seconds_until_reset} seconds "
                                    else:
                                        # More human readable to display in minutes
                                        message += f"{ceil(seconds_until_reset / 60)} minutes " 
                                message += "before trying again."
                                logging.error(message)
                        else:
                            logging.error(f"HTTP error occurred: {e.response.status_code}")
                        return None

                    return r._content  # raw bytes
            else:  # download url to target.path
                with requests.get(url_props.path, stream=True, headers=headers) as r:
                    with target_props.path.open(mode=file_mode) as f:
                        if file_mode == 'wb':
                            mode_text = 'Writing'
                        else:
                            mode_text = 'Appending'
                        logging.debug(f"{mode_text} data to file {target_props.path}.")
                        for chunk in r.iter_content(chunk_size=chunk_size):
                            f.write(chunk)
                            local_size = os.fstat(f.fileno()).st_size
                            if type(total_size) is int:
                                percent = local_size / total_size
                                # if None not in [app, evt]:
                                if app:
                                    # This assumes that there is a 1:1 relationship between
                                    # steps and download jobs, which is presently true
                                    # If at some point in the future it is no longer true
                                    # the worst that'll happen is the progress bar will
                                    # appear to go backwards.
                                    app.status(
                                        f"Downloading {target_props.path.name}…",
                                        percent
                                    )
        except requests.exceptions.RequestException as e:
            # If this was an incomplete read try again
            new_size = FileProps(target).size
            if (
                total_size is not None
                and new_size is not None
                and new_size < total_size 
                and (
                    last_size is None 
                    or new_size > last_size
                )
            ):
                logging.warning(f"Only downloaded a portion of the file on this attempt, retrying: {e}")
                try_again = True
                last_size = new_size
                continue

            logging.error(f"Error occurred during HTTP request: {e}")
            return None  # Return None values to indicate an error condition


def _verify_downloaded_file(url: str, file_path: Path | str, app: App, status_messages: bool = True): 
    if status_messages:
        app.status(f"Verifying {file_path}…", 0)
    file_props = FileProps(file_path)
    url_size = app.conf._network.url_size(url)
    if url_size is not None and file_props.size != url_size:
        logging.warning(f"{file_path} is the wrong size.")
        return False
    url_md5 = app.conf._network.url_md5(url)
    if url_md5 is not None and file_props.md5 != url_md5:
        logging.warning(f"{file_path} has the wrong MD5 sum.")
        return False
    logging.debug(f"{file_path} is verified.")
    return True


def _get_asset_url(release: dict, asset_name: Optional[str] = None) -> str:
    """asset_name is a regex that must match the full asset name."""
    assets = release.get("assets") or []
    if asset_name is not None:
        matching_assets = [asset for asset in assets if re.fullmatch(asset_name, asset.get("name") or "")]
        if not matching_assets and asset_name in ("oudedetai-x86_64", "oudedetai-arm"):
            logging.debug(f"Asset {asset_name} not found; trying legacy asset 'oudedetai'.")
            matching_assets = [
                asset for asset in assets if asset.get("name") == "oudedetai"
            ]
        assets = matching_assets
    if not assets and asset_name is None and release.get("tarball_url"):
        # A release with no attached files (e.g. logos-desktop-integrations): its source archive.
        return str(release["tarball_url"])
    if not assets:
        raise ValueError(f"Could not find asset {asset_name!r} in release {release.get('tag_name')}")
    download_url = assets[0].get("browser_download_url")
    if download_url is None:
        raise ValueError(f"Missing download URL for asset in release {release.get('tag_name')}")
    return download_url


def _get_version_name(json_data: dict) -> str:
    """Gets tag name from json data, strips leading v if exists"""
    tag_name: Optional[str] = json_data.get('tag_name')
    if tag_name is None:
        raise Exception("Failed to find the tag_name in the repository data: "
                        f"{json_data}")
    # Trim a leading v to normalize the version
    tag_name = tag_name.lstrip("v")
    return tag_name


def _published_at(release: dict) -> datetime:
    published_at = release.get("published_at")
    if not published_at:
        return datetime.min.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(published_at.replace("Z", "+00:00"))


def _get_release_data(
    repository: str,
    tag: str = "latest",
    asset_name: str | None = None,
) -> SoftwareReleaseInfo:
    release_url = f"https://api.github.com/repos/{repository}/releases"
    if tag == "latest":
        release_url += "/latest"
    elif tag != "prerelease":
        release_url += f"/tags/{tag}"

    data = _net_get(release_url)
    if data is None:
        raise RuntimeError(f"Could not retrieve releases from GitHub: {repository}")

    try:
        json_data = json.loads(data.decode())
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        logging.error(f"Error decoding GitHub's JSON response: {e}")
        raise

    if tag == "prerelease":
        # The Prereleases channel: the newest published release, prerelease or full, so
        # testers are offered a release once it's newer than their test build.
        if not isinstance(json_data, list):
            raise ValueError(f"Unexpected GitHub response for releases in {repository}")
        releases = sorted(
            (release for release in json_data if not release.get("draft", False)),
            key=_published_at,
            reverse=True,
        )
        for release in releases:
            try:
                return SoftwareReleaseInfo(
                    version=_get_version_name(release),
                    download_url=_get_asset_url(release, asset_name),
                )
            except ValueError as e:
                logging.warning(f"Skipping release {release.get('tag_name')}: {e}")
        raise LookupError(f"No suitable prerelease found for {repository}")

    if not isinstance(json_data, dict):
        raise ValueError(f"Unexpected GitHub response for release {tag}")
    return SoftwareReleaseInfo(
        version=_get_version_name(json_data),
        download_url=_get_asset_url(json_data, asset_name)
    )

# FIXME: clean this up, this should ba handled by the install step
def download_recommended_appimage(app: App):
    wine64_appimage_full_filename = Path(app.conf.wine_download_file_name)  # noqa: E501
    dest_path = Path(app.conf.installer_binary_dir) / wine64_appimage_full_filename
    if dest_path.is_file():
        return
    else:
        logos_reuse_download(
            app.conf.wine_download_url,
            app.conf.wine_download_file_name,
            app.conf.installer_binary_dir,
            app=app
        )

def _get_faithlife_product_releases(
    faithlife_product: str,
    faithlife_product_version: str,
    faithlife_product_release_channel: str
) -> list[str]:
    logging.debug(f"Downloading release list for {faithlife_product} {faithlife_product_version}…")
    # NOTE: This assumes that Verbum release numbers continue to mirror Logos.
    if faithlife_product_release_channel == "beta":
        url = "https://clientservices.logos.com/update/v1/feed/logos10/beta.xml"
    else:
        url = f"https://clientservices.logos.com/update/v1/feed/logos{faithlife_product_version}/stable.xml"
    
    response_xml_bytes = _net_get(url)
    if response_xml_bytes is None:
        logging.warning("Failed to get logos releases")
        return []

    # Parse XML
    root = ET.fromstring(response_xml_bytes.decode('utf-8-sig'))

    # Define namespaces
    namespaces = {
        'ns0': 'http://www.w3.org/2005/Atom',
        'ns1': 'http://services.logos.com/update/v1/'
    }

    # Extract versions
    releases = []
    # Obtain all listed releases.
    for entry in root.findall('.//ns1:version', namespaces):
        if entry.text:
            releases.append(entry.text)
        # if len(releases) == 5:
        #    break

    #Filtering not needed at the moment but left here in case we want it later.
    #Double check this works before releasing.
    #from packaging.versions import Version
    #filtered_releases = [version for version in releases if Version("40.0.0.0") > Version(version)]
    #logging.debug(f"Available releases: {', '.join(releases)}")
    #logging.debug(f"Filtered releases: {', '.join(filtered_releases)}")

    return releases


def update_lli_binary(app: App):
    lli_file_path = os.path.realpath(sys.argv[0])
    lli_download_path = Path(app.conf.download_dir) / constants.BINARY_NAME
    temp_path = Path(app.conf.download_dir) / f"{constants.BINARY_NAME}.tmp"
    logging.debug(
        f"Updating {constants.APP_NAME} to latest version by overwriting: {lli_file_path}")

    # Remove existing downloaded file if different version.
    if lli_download_path.is_file():
        logging.info("Checking if existing LLI binary is latest version.")
        try:
            lli_download_ver = utils.get_lli_release_version(lli_download_path)
        except (OSError, subprocess.CalledProcessError) as e:
            # e.g. a binary for another architecture
            logging.warning(f"Failed to run \"{lli_download_path}\": {e}")
            lli_download_ver = None
        if not lli_download_ver or lli_download_ver != app.conf.app_latest_version:
            logging.info(f"Removing \"{lli_download_path}\", version: {lli_download_ver}")
            # Remove incompatible file.
            lli_download_path.unlink()

    logos_reuse_download(
        app.conf.app_latest_version_url,
        constants.BINARY_NAME,
        app.conf.download_dir,
        app=app,
    )
    shutil.copy(lli_download_path, temp_path)
    try:
        shutil.move(temp_path, lli_file_path)
    except Exception as e:
        logging.error(f"Failed to replace the binary: {e}")
        return

    os.chmod(sys.argv[0], os.stat(sys.argv[0]).st_mode | 0o111)
    logging.debug(f"Successfully updated {constants.APP_NAME}.")
    utils.restart_lli()
