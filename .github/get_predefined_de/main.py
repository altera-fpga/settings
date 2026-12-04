#! /usr/bin/env python

import re
import json
import os
import requests
import optparse
import sys
import logging
import base64
from pathlib import Path
from urllib.parse import urlparse, parse_qs, urlunparse, quote


VERSION = "1.0"

DEFAULT_USAGE_TEXT = """
===============================================================================================
Usage: %prog [options] arg
Tool to get predefined design examples
===============================================================================================
"""

LIST_JSON = "list.json"
CONTROLLER_JSON = "controller.json"
PREDEFINED_URL_FILE = "predefined_url.json"


def keep_running(context, exc):
    """Log a failure and swallow it so remaining process flows can continue."""
    if isinstance(exc, (KeyboardInterrupt, GeneratorExit)):
        raise exc
    if isinstance(exc, SystemExit):
        logging.error(
            f"Intercepted process exit (code={exc.code}) {context}."
        )
        return
    logging.error(f"{context}: {exc}")


def is_github(url):
    return "github.com" in url


def metadata_formatize(metadata):
    return {"num": len(metadata), "designs": metadata}


def write_to_file(output_path, content):
    try:
        # Ensure the directory exists
        os.makedirs(os.path.dirname(output_path), exist_ok=True)

        # Write the content to the file
        with open(output_path, "w", encoding="utf-8") as file:
            json.dump(content, file, indent=4, ensure_ascii=False)

        logging.info(f"Successfully wrote content to {output_path}.")
    except Exception as e:
        logging.error(f"Failed to write to file {output_path}: {e}")


def add_controller(options, content):
    """
    This is to control whether the Quartus for a particular version should be always regenerate the list.json
    and shouldn't be using this pre-generated list.json.
    """
    try:
        if os.path.exists(options.controller):
            with open(options.controller, "r", encoding="utf-8") as file:
                controller_content = json.load(file)

            # Combine content and controller into one.
            content = {**content, **controller_content}
        else:
            logging.info("Controller not found.")
    except Exception as e:
        logging.error(f"Failed to apply controller {options.controller}: {e}")
    return content


def replace_if_diff(options, all_list_json):
    logging.info("----------------------------------------")
    logging.info(f"Checking the content of {options.output} for updates...")
    all_list_json = add_controller(options, all_list_json)

    try:
        # Check if the output file exists
        if os.path.exists(options.output):
            with open(options.output, "r", encoding="utf-8") as file:
                existing_content = json.load(file)

            # Compare the existing content with the generated content
            if existing_content == all_list_json:
                logging.info(
                    f"The content of {options.output} is up-to-date. No changes are required. Exiting."
                )
            else:
                logging.info(
                    "Differences detected between the existing file and the generated content."
                )
                write_to_file(options.output, all_list_json)
        else:
            logging.info(
                f"The file {options.output} does not exist. Creating a new file..."
            )
            write_to_file(options.output, all_list_json)
    except Exception as e:
        logging.error(
            f"An error occurred while verifying the file {options.output}: {e}"
        )


def convert_to_raw_github_url(github_url):
    """
    Convert a GitHub file URL to its raw content URL.

    Parameters:
    - github_url (str): The original GitHub URL.

    Returns:
    - str: The raw content URL.
    """
    # Split the URL to remove the protocol and get the path
    parts = github_url.split("github.com/", 1)[-1]
    
    # Remove the authentication token if present
    parts = parts.split("@", 1)[-1]
    
    # Replace 'blob/' with an empty string
    parts = parts.replace("blob/", "")
    
    # Construct the raw content URL
    raw_url = "https://raw.githubusercontent.com/" + parts
    
    return raw_url


def use_raw_image_url(rich_description, repo_url):
    if not rich_description:
        return rich_description

    img_pattern = r'<img [^>]*src="([^"]+)"[^>]*>'

    # Function to replace the URL
    def replace_with_raw(match):
        img_url = match.group(1)

        # Check if the repo_url is part of the image URL
        # Ensure only GitHub URL with the same repo can be raw
        if is_github(img_url) and repo_url in img_url:
            raw_img_url = convert_to_raw_github_url(img_url)
            return match.group(0).replace(img_url, raw_img_url)
        else:
            # If repo_url is not part of the image URL, return the original match
            return match.group(0)

    modified_description = re.sub(img_pattern, replace_with_raw, rich_description)
    return modified_description


def get_design_examples_list(data):
    # Possibility 1: { "data": { "designs": [] } }
    if "data" in data:
        if "designs" in data["data"]:
            data = data["data"]["designs"]
    # Possibility 2: { "designs": [] }
    elif "designs" in data:
        data = data["designs"]
    else:
        logging.warning(f"The data format is invalid: {data}. Skipping this entry...")
        data = []
    return data


def release_asset_download_url(asset, repo_owner, repo_name, tag_name):
    """
    Public release URL for an asset.

    GitHub's browser_download_url does not count against the REST API rate
    limit. asset["url"] (api.github.com/.../releases/assets/<id>) does, and
    Quartus downloads Q_DOWNLOAD_URL with no GitHub login.
    """
    browser_url = asset.get("browser_download_url")
    if isinstance(browser_url, str) and browser_url.strip():
        return browser_url.strip()

    asset_name = asset.get("name")
    if (
        asset_name
        and repo_owner
        and repo_name
        and tag_name
        and tag_name != "<unknown>"
    ):
        tag = quote(str(tag_name), safe="")
        name = quote(str(asset_name), safe="")
        return (
            f"https://github.com/{repo_owner}/{repo_name}"
            f"/releases/download/{tag}/{name}"
        )
    return ""


def github_token():
    """Token for api.github.com, without logging the secret."""
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        token = os.environ.get(name, "").strip()
        if token:
            return token
    return ""


def github_api_headers(headers=None):
    """
    Headers for api.github.com only.

    Unauthenticated calls share a 60-request hourly limit per IP. GitHub
    Actions runners already exhaust that limit, so the workflow token is
    required there. Release zip downloads stay on github.com and do not use
    this header, which keeps the token off the asset host.
    """
    api_headers = dict(headers or {})
    api_headers.setdefault("Accept", "application/vnd.github+json")
    api_headers.setdefault("X-GitHub-Api-Version", "2022-11-28")
    token = github_token()
    if token and "Authorization" not in api_headers:
        api_headers["Authorization"] = f"Bearer {token}"
    return api_headers


def fetch_github_releases(repo_owner, repo_name, headers):
    """
    Fetches the list of releases from a GitHub repository.

    Also returns the owner and name GitHub actually served. A renamed repository
    redirects this request, and the final URL is the current repository.
    """
    releases_url = f"https://api.github.com/repos/{repo_owner}/{repo_name}/releases"
    try:
        response = requests.get(releases_url, headers=github_api_headers(headers))
        response.raise_for_status()  # Raise an exception for HTTP errors
        resolved_owner, resolved_name = github_repo_from_api_url(response.url)
        releases = response.json()
        if not isinstance(releases, list):
            logging.error(
                f"Unexpected releases payload for repository {repo_owner}/{repo_name}."
            )
            return [], resolved_owner, resolved_name
        return releases, resolved_owner, resolved_name
    except requests.HTTPError as e:
        status = e.response.status_code if e.response is not None else None
        if status == 404:
            logging.warning(
                f"Repository {repo_owner}/{repo_name} was not found. Skipping."
            )
            return [], "", ""
        detail = str(e)
        if not github_token() and "rate limit" in detail.lower():
            detail += (
                ". Unauthenticated GitHub API requests are limited to 60 per hour. "
                "Set GITHUB_TOKEN for this run."
            )
        logging.error(
            f"Failed to fetch releases for repository {repo_owner}/{repo_name}. Error: {detail}"
        )
        return [], "", ""
    except Exception as e:
        detail = str(e)
        if not github_token() and "rate limit" in detail.lower():
            detail += (
                ". Unauthenticated GitHub API requests are limited to 60 per hour. "
                "Set GITHUB_TOKEN for this run."
            )
        logging.error(
            f"Failed to fetch releases for repository {repo_owner}/{repo_name}. Error: {detail}"
        )
        return [], "", ""


_TRAILING_COMMA = re.compile(r",(\s*[}\]])")


def parse_json_document(text):
    """
    Parse a catalog document.

    Some release list.json files have a trailing comma. json.loads rejects
    that, so retry once with those commas removed.
    """
    try:
        return json.loads(text), False
    except json.JSONDecodeError as first_error:
        cleaned = _TRAILING_COMMA.sub(r"\1", text)
        if cleaned == text:
            raise first_error
        try:
            return json.loads(cleaned), True
        except json.JSONDecodeError:
            raise first_error


def process_github_url(url_detail, scanned_repos=None):
    """
    Processes each release's assets to find and extend list.json content.
    """
    list_json = []

    releases, resolved_owner, resolved_name = fetch_github_releases(
        url_detail["repo_owner"], url_detail["repo_name"], url_detail["headers"]
    )
    # The releases request often stays on the old repository name. Asset
    # browser_download_url uses the name GitHub currently serves, which is
    # what a later predefined URL must match to be skipped.
    asset_owner, asset_name = canonical_repo_from_releases(releases)
    if asset_owner and asset_name:
        resolved_owner, resolved_name = asset_owner, asset_name
    elif not resolved_owner or not resolved_name:
        resolved_owner = url_detail["repo_owner"]
        resolved_name = url_detail["repo_name"]
    url_detail["resolved_owner"] = resolved_owner
    url_detail["resolved_name"] = resolved_name
    requested = f"{url_detail['repo_owner']}/{url_detail['repo_name']}"
    resolved = f"{resolved_owner}/{resolved_name}"
    if resolved_owner and resolved_name and requested.casefold() != resolved.casefold():
        logging.info(
            f"{url_detail['url']} redirects to {resolved}. Scanning that repository."
        )
    if scanned_repos is not None and repo_was_scanned(
        scanned_repos, resolved_owner, resolved_name
    ):
        logging.info(
            f"Skipping {url_detail['url']}: {resolved} was already scanned."
        )
        return []

    for release in releases:
        tag_name = release.get("tag_name", "<unknown>")
        try:
            design_package_maps = {}
            list_json_by_release = []

            # Flow to get list.json from a release
            for asset in release.get("assets", []):
                if "name" in asset:
                    # Example: s10_pcie_devkit_blinking_led_stp.zip =>
                    # https://github.com/altera-fpga/<repo>/releases/download/<tag>/s10_pcie_devkit_blinking_led_stp.zip
                    download_url = release_asset_download_url(
                        asset,
                        url_detail["repo_owner"],
                        url_detail["repo_name"],
                        tag_name,
                    )
                    if download_url:
                        design_package_maps[asset["name"]] = download_url
                    elif asset.get("url"):
                        design_package_maps[asset["name"]] = asset["url"]

                    if asset["name"] == LIST_JSON:
                        list_json_url = design_package_maps.get(asset["name"], "")
                        # Copy headers. The API asset URL is the only one that
                        # requires Accept: application/octet-stream, and writing
                        # that onto the shared headers would affect later calls.
                        headers = dict(url_detail["headers"])
                        if "api.github.com" in list_json_url:
                            headers["Accept"] = "application/octet-stream"

                        try:
                            if not list_json_url:
                                raise ValueError(
                                    f"No download URL for {LIST_JSON}"
                                )
                            list_json_response = requests.get(
                                list_json_url, headers=headers
                            )
                            list_json_response.raise_for_status()  # Raise an exception for HTTP errors
                            data, repaired = parse_json_document(
                                list_json_response.text
                            )
                            if repaired:
                                logging.warning(
                                    f"Removed a trailing comma while reading {LIST_JSON} "
                                    f"from release '{tag_name}'."
                                )
                            list_json_by_release = get_design_examples_list(data)
                        except Exception as e:
                            logging.warning(
                                f"Unable to fetch {LIST_JSON} from release '{tag_name}': {e}"
                            )
                else:
                    logging.warning(f"Missing 'name' field in asset: {asset}")

            # If list.json is found...
            if list_json_by_release:
                logging.info(
                    f"Found {len(list_json_by_release)} design examples in release '{tag_name}'"
                )

                for item in list_json_by_release:
                    download_url = item.get("downloadUrl", "")
                    if download_url in design_package_maps:
                        item["Q_DOWNLOAD_URL"] = design_package_maps[download_url]
                    else:
                        logging.warning(
                            f"Missing asset {download_url} in release {tag_name}"
                        )
                        item["Q_DOWNLOAD_URL"] = ""

                    item["Q_GITHUB_RELEASE"] = tag_name

                    # Modify the Rich Description Image URL by using raw GitHub URL
                    item["rich_description"] = use_raw_image_url(
                        item.get("rich_description"),
                        f"{url_detail['repo_owner']}/{url_detail['repo_name']}",
                    )

                list_json.extend(list_json_by_release)
            else:
                logging.warning(
                    f"Unable to read {LIST_JSON} in release '{tag_name}'. Skipping..."
                )
        except BaseException as e:
            keep_running(
                f"while processing release '{tag_name}' from {url_detail['url']}",
                e,
            )

    if not list_json:
        logging.warning(
            f"No {LIST_JSON} with design examples in {url_detail['url']}. Skipping."
        )

    return list_json


def process_non_github_url(url_detail):
    """
    Legacy function to cater for Intel Design Store.
    Will be removed when Intel Design Store is phased out by end of year 2025.
    Processes non-GitHub URLs to fetch and extend list.json content.
    """
    list_json = []
    try:
        response = requests.get(url_detail["url"], headers=url_detail["headers"])
        response.raise_for_status()
        data = json.loads(response.text, strict=False)
        list_json_by_url = get_design_examples_list(data)

        if list_json_by_url:
            logging.info(
                f"Found {len(list_json_by_url)} design examples in this non GitHub URL"
            )
            for item in list_json_by_url:
                item["Q_DOWNLOAD_URL"] = item.get("downloadUrl", "")
            list_json.extend(list_json_by_url)
        else:
            logging.error(
                f"Unable to find any design examples in URL {url_detail['url']}"
            )
    except Exception as e:
        logging.error(f"Failed to fetch URL {url_detail['url']}: {e}")
    return list_json


def github_repo_from_url(url):
    """Return (owner, name) from a github.com repository URL, or ("", "")."""
    path_parts = [part for part in urlparse(url).path.split("/") if part]
    if len(path_parts) >= 2:
        return path_parts[0], path_parts[1]
    return "", ""


def github_repo_from_api_url(url):
    """Return (owner, name) from an api.github.com repository URL, or ("", "")."""
    path_parts = [part for part in urlparse(url).path.split("/") if part]
    # /repos/{owner}/{repo}/releases
    if len(path_parts) >= 3 and path_parts[0] == "repos":
        return path_parts[1], path_parts[2]
    return "", ""


def github_repo_from_release(release):
    """Return the repository named by a release asset, or ("", "")."""
    for asset in release.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        owner, name = github_repo_from_url(asset.get("browser_download_url") or "")
        if owner and name:
            return owner, name
    return github_repo_from_url(release.get("html_url") or "")


def canonical_repo_from_releases(releases):
    """Return the repository GitHub serves for these releases, or ("", "")."""
    for release in releases:
        if not isinstance(release, dict):
            continue
        owner, name = github_repo_from_release(release)
        if owner and name:
            return owner, name
    return "", ""


def extract_url_details(urls):
    urls_details = []
    for url in urls:
        repo_owner, repo_name = github_repo_from_url(url)
        urls_details.append(
            {
                "url": url,
                "headers": {},
                "repo_owner": repo_owner,
                "repo_name": repo_name,
            }
        )
    return urls_details


def get_predefined_url():
    predefined_urls = []
    try:
        with open(PREDEFINED_URL_FILE, "r", encoding="utf-8") as file:
            data = json.load(file)
            for item in data:
                if "url" in item:
                    predefined_urls.append(item["url"])
    except FileNotFoundError:
        logging.error(f"File not found: {PREDEFINED_URL_FILE}")
    except json.JSONDecodeError as e:
        logging.error(f"Failed to decode JSON from file {PREDEFINED_URL_FILE}: {e}")
    except Exception as e:
        logging.error(
            f"An unexpected error occurred while reading the file {PREDEFINED_URL_FILE}: {e}"
        )
    return predefined_urls


def get_unique_urls(url_details):
    unique_list = []
    temp_list = []
    for item in url_details:
        if item["url"] not in temp_list:
            temp_list.append(item["url"])
            unique_list.append(item)
    return unique_list


def repo_identity(repo_owner, repo_name):
    """Case-insensitive owner/name key, or "" when either part is missing."""
    if not repo_owner or not repo_name:
        return ""
    return f"{repo_owner}/{repo_name}".casefold()


def remember_scanned_repo(scanned_repos, repo_owner, repo_name):
    identity = repo_identity(repo_owner, repo_name)
    if identity:
        scanned_repos.add(identity)


def repo_was_scanned(scanned_repos, repo_owner, repo_name):
    identity = repo_identity(repo_owner, repo_name)
    return bool(identity) and identity in scanned_repos


def canonical_github_repo(url, repo_owner, repo_name):
    """
    Return the owner and name currently served for a github.com repository URL.

    This follows the website redirect and does not call api.github.com, so it
    does not spend the REST API rate limit. A failure keeps the listed name.
    """
    fallback = (repo_owner, repo_name)
    if not url or not is_github(url):
        return fallback
    try:
        response = requests.get(
            url, allow_redirects=True, timeout=30, stream=True
        )
        try:
            if response.status_code >= 400:
                logging.warning(
                    f"Could not resolve GitHub redirect for {url}: "
                    f"HTTP {response.status_code}. Using {repo_owner}/{repo_name}."
                )
                return fallback
            owner, name = github_repo_from_url(response.url)
            final_url = response.url
        finally:
            response.close()
        if owner and name and owner.casefold() not in _NON_REPO_PATHS:
            return owner, name
        logging.warning(
            f"Could not resolve GitHub redirect for {url}: final URL was {final_url}. "
            f"Using {repo_owner}/{repo_name}."
        )
    except Exception as e:
        logging.warning(
            f"Could not resolve GitHub redirect for {url}: {e}. "
            f"Using {repo_owner}/{repo_name}."
        )
    return fallback


# First path segment of a github.com URL that is not a repository owner.
_NON_REPO_PATHS = {
    "about",
    "apps",
    "collections",
    "customer-stories",
    "events",
    "explore",
    "features",
    "login",
    "marketplace",
    "orgs",
    "pricing",
    "readme",
    "session",
    "sessions",
    "settings",
    "signup",
    "sponsors",
    "topics",
}


def redirects_to_scanned_repo(url_detail, scanned_repos):
    """
    Follow a GitHub rename and skip this URL when that repository was already scanned.

    predefined_url.json can list both the old and current names. GitHub serves
    them as one repository, so scanning each name would emit the same designs twice.
    """
    listed_owner = url_detail.get("repo_owner", "")
    listed_name = url_detail.get("repo_name", "")
    owner, name = canonical_github_repo(
        url_detail.get("url", ""), listed_owner, listed_name
    )
    # Decide from names already confirmed by an earlier scan. Remembering this
    # URL before its releases request succeeds would hide the current name when
    # that request is the one that can still return designs.
    scanned_owner = owner if owner else listed_owner
    scanned_name = name if name else listed_name
    if repo_was_scanned(scanned_repos, owner, name) or repo_was_scanned(
        scanned_repos, listed_owner, listed_name
    ):
        listed = url_detail.get("url", "")
        if repo_identity(owner, name) != repo_identity(listed_owner, listed_name):
            logging.info(
                f"Skipping {listed}: GitHub redirects it to "
                f"{scanned_owner}/{scanned_name}, which was already scanned."
            )
        else:
            logging.info(
                f"Skipping {listed}: {scanned_owner}/{scanned_name} was already scanned."
            )
        return True
    return False


def is_empty_field(value):
    """True when a catalog field value has no usable text."""
    return value is None or (isinstance(value, str) and not value.strip())


def require_present(item, field):
    """Reject a design when `field` is not in the record."""
    if field not in item:
        return f"{field} is missing"
    return None


def require_non_empty(item, field):
    """Reject a design when `field` is present but blank."""
    if field not in item or not is_empty_field(item[field]):
        return None
    return f"{field} is empty"


def catalog_field_rejection(item):
    """Return why a design must be left out of list.json, or None to keep it.

    Add another field check by appending a (field, check) pair. A check takes
    (item, field) and returns a rejection reason, or None when the field passes.
    """
    field_checks = [
        ("Q_DOWNLOAD_URL", require_present),
        ("Q_DOWNLOAD_URL", require_non_empty),
    ]
    for field, check in field_checks:
        reason = check(item, field)
        if reason:
            return reason
    return None


def design_label(item):
    for key in ("name", "title", "id", "url", "downloadUrl"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "<unnamed>"


def select_designs_for_catalog(designs):
    """Keep only designs that pass every catalog field check."""
    included = []
    for item in designs:
        reason = catalog_field_rejection(item)
        if reason:
            logging.warning(
                f"Excluding '{design_label(item)}' from {LIST_JSON}: {reason}."
            )
            continue
        included.append(item)
    excluded = len(designs) - len(included)
    if excluded:
        logging.info(
            f"Excluded {excluded} design(s) from {LIST_JSON} after field checks."
        )
    return included


def get_design_examples(options):
    all_list_json = []

    if github_token():
        logging.info("Using a GitHub token for api.github.com requests.")
    else:
        logging.warning(
            "No GITHUB_TOKEN or GH_TOKEN is set. "
            "api.github.com requests are limited to 60 per hour for this IP."
        )

    predefined_urls = get_predefined_url()
    url_details = extract_url_details(predefined_urls)
    url_details = get_unique_urls(url_details)
    scanned_repos = set()

    for url_detail in url_details:
        logging.info("----------------------------------------")
        logging.info(f"Processing URL {url_detail['url']}")

        try:
            if is_github(url_detail["url"]):
                if redirects_to_scanned_repo(url_detail, scanned_repos):
                    continue
                list_json = process_github_url(url_detail, scanned_repos)
                remember_scanned_repo(
                    scanned_repos,
                    url_detail.get("repo_owner", ""),
                    url_detail.get("repo_name", ""),
                )
                remember_scanned_repo(
                    scanned_repos,
                    url_detail.get("resolved_owner", ""),
                    url_detail.get("resolved_name", ""),
                )
            else:
                list_json = process_non_github_url(url_detail)

            # Added validation status for predefined URL
            for item in list_json:
                item["Q_VALIDATED"] = True

            all_list_json.extend(list_json)
        except BaseException as e:
            keep_running(f"while processing URL {url_detail['url']}", e)

    logging.info("----------------------------------------")
    try:
        if all_list_json:
            logging.info(f"Consolidating all {LIST_JSON} files into '{options.output}'...")
            logging.info(f"Total consolidated design examples: {len(all_list_json)}")
            designs = select_designs_for_catalog(all_list_json)
            logging.info(f"Design examples included in {LIST_JSON}: {len(designs)}")
            replace_if_diff(options, metadata_formatize(designs))
        else:
            logging.error(f"No {LIST_JSON} files were found.")
    except BaseException as e:
        keep_running("while consolidating design examples", e)


def check_prerequisite(options):
    options.output = os.path.join(os.getcwd(), "catalog", LIST_JSON)
    options.controller = os.path.join(
        os.getcwd(), ".github", "get_predefined_de", CONTROLLER_JSON
    )


def running_in_github_actions():
    return os.environ.get("GITHUB_ACTIONS", "").lower() == "true"


def escape_github_actions_message(message):
    """Escape characters that would break GitHub Actions workflow commands."""
    return str(message).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


class ErrorTrackingHandler(logging.StreamHandler):
    """Log records and remember errors without aborting the process."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.error_messages = []

    def emit(self, record):
        try:
            super().emit(record)
            if record.levelno >= logging.ERROR:
                message = record.getMessage()
                self.error_messages.append(message)
                if running_in_github_actions():
                    # Annotate the GitHub Actions job without stopping remaining process flows.
                    print(
                        f"::error::{escape_github_actions_message(message)}",
                        file=sys.stderr,
                    )
        except Exception:
            self.handleError(record)


_LOG_HANDLER = None


def initialize_logging():
    global _LOG_HANDLER
    _LOG_HANDLER = ErrorTrackingHandler()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[_LOG_HANDLER],
    )


def get_logged_errors():
    if _LOG_HANDLER is None:
        return []
    return list(_LOG_HANDLER.error_messages)


def close_logging():
    for handler in logging.getLogger().handlers[:]:
        handler.close()
        logging.getLogger().removeHandler(handler)


def main(argv):
    option_parser = optparse.OptionParser(usage=DEFAULT_USAGE_TEXT, version=VERSION)
    options, args = option_parser.parse_args(argv)

    initialize_logging()
    check_prerequisite(options)
    try:
        get_design_examples(options)
    except BaseException as e:
        keep_running("while collecting design examples", e)

    errors = get_logged_errors()
    if errors:
        logging.info("----------------------------------------")
        logging.info(
            f"Completed all process flows with {len(errors)} error(s). Issues:"
        )
        for index, message in enumerate(errors, 1):
            logging.info(f"  {index}. {message}")

    close_logging()
    return 1 if errors else 0


if "__main__" == __name__:
    exit_code = 0
    try:
        exit_code = main(sys.argv)
    except KeyboardInterrupt:
        raise
    except Exception as e:
        try:
            logging.error(f"Unexpected error: {e}")
        except Exception:
            print(f"ERROR: Unexpected error: {e}", file=sys.stderr)
        exit_code = 1
    sys.exit(exit_code)
