import base64
import io
import json
import os
import random
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import requests
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload

# --- Configuration ---
TARGET_OWNER = os.getenv("TARGET_OWNER", "Automation8248").strip()
TARGET_REPO = os.getenv("TARGET_REPO", "Recreate-video-").strip()
TARGET_BRANCH = os.getenv("TARGET_BRANCH", "main").strip()
TARGET_BASE_PATH = os.getenv("TARGET_BASE_PATH", "True Crime/script").strip("/")
DELETE_AFTER_DAYS = 31
MAX_GITHUB_FILE_BYTES = 100 * 1024 * 1024  # 100 MB GitHub blob limit

SCOPES = ["https://www.googleapis.com/auth/drive"]
FOLDER_MIME = "application/vnd.google-apps.folder"
GOOGLE_EXPORT_MAP = {
    "application/vnd.google-apps.document": ("text/plain", ".txt"),
    "application/vnd.google-apps.spreadsheet": ("text/csv", ".csv"),
    "application/vnd.google-apps.presentation": ("application/pdf", ".pdf"),
}

SCRIPT_DIR = Path(__file__).resolve().parent
HISTORY_FILE = SCRIPT_DIR / "history.json"


# --- Helpers ---
def get_required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable / secret: {name}")
    return value


def load_history() -> dict:
    if not HISTORY_FILE.exists():
        return {"next_case_number": 1, "folders": []}
    try:
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("history.json root must be a JSON object")
        data.setdefault("next_case_number", 1)
        data.setdefault("folders", [])
        return data
    except (json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError(f"Invalid history.json format: {exc}") from exc


def save_history(history: dict) -> None:
    HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    HISTORY_FILE.write_text(
        json.dumps(history, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def sanitize_name(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", name).strip().strip(".")
    return cleaned or "unnamed"


def unique_filename(desired: str, used_lower: set[str]) -> str:
    candidate = desired
    if candidate.lower() in used_lower:
        path_obj = Path(desired)
        stem, suffix = path_obj.stem, path_obj.suffix
        idx = 1
        while f"{stem}_{idx}{suffix}".lower() in used_lower:
            idx += 1
        candidate = f"{stem}_{idx}{suffix}"
    used_lower.add(candidate.lower())
    return candidate


def gh_headers(gh_token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {gh_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def extract_case_number(folder_name: str) -> int | None:
    match = re.fullmatch(r"case_(\d+)", folder_name.strip(), flags=re.IGNORECASE)
    return int(match.group(1)) if match else None


# --- Google Drive ---
def build_drive_service(creds_raw: str):
    try:
        creds_info = json.loads(creds_raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"GDRIVE_CREDENTIALS is not valid JSON: {exc}") from exc

    credentials = service_account.Credentials.from_service_account_info(
        creds_info, scopes=SCOPES
    )
    return build("drive", "v3", credentials=credentials, cache_discovery=False)


def list_children(service, parent_id: str, folders_only: bool = False) -> list[dict]:
    items = []
    page_token = None
    safe_parent = parent_id.replace("'", "\\'")
    query = f"'{safe_parent}' in parents and trashed = false"
    if folders_only:
        query += f" and mimeType = '{FOLDER_MIME}'"

    while True:
        response = (
            service.files()
            .list(
                q=query,
                fields="nextPageToken, files(id, name, mimeType, size)",
                pageSize=100,
                pageToken=page_token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        items.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return items


def download_folder_recursive(service, folder_id: str, dest_dir: Path) -> int:
    dest_dir.mkdir(parents=True, exist_ok=True)
    children = list_children(service, folder_id, folders_only=False)
    used_names: set[str] = set()
    file_count = 0

    for item in children:
        item_id = item["id"]
        item_name = sanitize_name(item["name"])
        mime_type = item.get("mimeType", "")

        if mime_type == FOLDER_MIME:
            subdir_name = unique_filename(item_name, used_names)
            file_count += download_folder_recursive(
                service, item_id, dest_dir / subdir_name
            )
            continue

        if mime_type in GOOGLE_EXPORT_MAP:
            export_mime, ext = GOOGLE_EXPORT_MAP[mime_type]
            if not item_name.lower().endswith(ext):
                item_name += ext
            filename = unique_filename(item_name, used_names)
            local_path = dest_dir / filename
            request = service.files().export_media(
                fileId=item_id, mimeType=export_mime
            )
            download_to_file(request, local_path)
            file_count += 1
            print(f"Exported: {local_path.name}")
            continue

        if mime_type.startswith("application/vnd.google-apps."):
            print(f"Skipping unsupported Google item: {item['name']} ({mime_type})")
            continue

        filename = unique_filename(item_name, used_names)
        local_path = dest_dir / filename

        if item.get("size") == "0":
            local_path.write_bytes(b"")
            file_count += 1
            print(f"Created empty file: {local_path.name}")
            continue

        request = service.files().get_media(fileId=item_id, supportsAllDrives=True)
        download_to_file(request, local_path)
        file_count += 1
        print(f"Downloaded: {local_path.name}")

    return file_count


def download_to_file(request, local_path: Path) -> None:
    with io.FileIO(str(local_path), "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()


# --- GitHub API ---
def get_next_case_name(history: dict, gh_token: str) -> tuple[str, int]:
    candidates = [int(history.get("next_case_number", 1))]

    for entry in history.get("folders", []):
        num = extract_case_number(str(entry.get("renamed_to", "")))
        if num is not None:
            candidates.append(num + 1)

    encoded_path = quote(TARGET_BASE_PATH, safe="/")
    url = (
        f"https://api.github.com/repos/{TARGET_OWNER}/{TARGET_REPO}"
        f"/contents/{encoded_path}?ref={quote(TARGET_BRANCH, safe='')}"
    )
    resp = requests.get(url, headers=gh_headers(gh_token), timeout=30)

    if resp.status_code == 200:
        for item in resp.json():
            if item.get("type") == "dir":
                num = extract_case_number(item.get("name", ""))
                if num is not None:
                    candidates.append(num + 1)
    elif resp.status_code != 404:
        raise RuntimeError(
            f"GitHub folder check failed ({resp.status_code}): {resp.text}"
        )

    next_num = max(candidates)
    return f"case_{next_num}", next_num


def upload_folder_to_github(
    local_dir: Path, case_name: str, gh_token: str, original_name: str
) -> str:
    headers = gh_headers(gh_token)
    api_base = f"https://api.github.com/repos/{TARGET_OWNER}/{TARGET_REPO}"

    files = sorted(p for p in local_dir.rglob("*") if p.is_file())
    if not files:
        raise RuntimeError("No files found to upload.")

    # Upload blobs once
    tree_items = []
    for local_file in files:
        raw_bytes = local_file.read_bytes()
        if len(raw_bytes) > MAX_GITHUB_FILE_BYTES:
            raise RuntimeError(
                f"File '{local_file.name}' exceeds 100 MB GitHub API limit."
            )

        blob_resp = requests.post(
            f"{api_base}/git/blobs",
            headers=headers,
            json={
                "content": base64.b64encode(raw_bytes).decode("ascii"),
                "encoding": "base64",
            },
            timeout=120,
        )
        if blob_resp.status_code not in (200, 201):
            raise RuntimeError(
                f"Blob upload failed for '{local_file.name}' "
                f"({blob_resp.status_code}): {blob_resp.text}"
            )

        rel_posix = local_file.relative_to(local_dir).as_posix()
        repo_path = f"{TARGET_BASE_PATH}/{case_name}/{rel_posix}"
        tree_items.append(
            {
                "path": repo_path,
                "mode": "100644",
                "type": "blob",
                "sha": blob_resp.json()["sha"],
            }
        )

    # Create tree + commit + update branch (retry once on fast-forward conflict)
    ref_url = f"{api_base}/git/ref/heads/{quote(TARGET_BRANCH, safe='')}"
    for attempt in range(2):
        ref_resp = requests.get(ref_url, headers=headers, timeout=30)
        if ref_resp.status_code != 200:
            raise RuntimeError(
                f"Cannot read branch ref '{TARGET_BRANCH}' "
                f"({ref_resp.status_code}): {ref_resp.text}"
            )
        head_sha = ref_resp.json()["object"]["sha"]

        commit_get = requests.get(
            f"{api_base}/git/commits/{head_sha}", headers=headers, timeout=30
        )
        if commit_get.status_code != 200:
            raise RuntimeError(
                f"Cannot read head commit ({commit_get.status_code}): {commit_get.text}"
            )
        base_tree_sha = commit_get.json()["tree"]["sha"]

        tree_resp = requests.post(
            f"{api_base}/git/trees",
            headers=headers,
            json={"base_tree": base_tree_sha, "tree": tree_items},
            timeout=60,
        )
        if tree_resp.status_code not in (200, 201):
            raise RuntimeError(
                f"Tree creation failed ({tree_resp.status_code}): {tree_resp.text}"
            )
        new_tree_sha = tree_resp.json()["sha"]

        commit_msg = (
            f"Add {TARGET_BASE_PATH}/{case_name} "
            f"(from Drive: {original_name}, {len(tree_items)} files)"
        )
        new_commit_resp = requests.post(
            f"{api_base}/git/commits",
            headers=headers,
            json={
                "message": commit_msg,
                "tree": new_tree_sha,
                "parents": [head_sha],
            },
            timeout=60,
        )
        if new_commit_resp.status_code not in (200, 201):
            raise RuntimeError(
                f"Commit creation failed ({new_commit_resp.status_code}): "
                f"{new_commit_resp.text}"
            )
        new_commit_sha = new_commit_resp.json()["sha"]

        patch_resp = requests.patch(
            f"{api_base}/git/refs/heads/{quote(TARGET_BRANCH, safe='')}",
            headers=headers,
            json={"sha": new_commit_sha},
            timeout=30,
        )
        if patch_resp.status_code == 200:
            return new_commit_sha
        if patch_resp.status_code == 422 and attempt == 0:
            print("Branch moved during upload; retrying commit once...")
            continue
        raise RuntimeError(
            f"Branch update failed ({patch_resp.status_code}): {patch_resp.text}"
        )

    raise RuntimeError("Failed to update target branch after retry.")


# --- 31-Day Drive Cleanup ---
def cleanup_old_drive_folders(service, history: dict) -> bool:
    now = datetime.now(timezone.utc)
    cutoff = timedelta(days=DELETE_AFTER_DAYS)
    changed = False

    for entry in history.get("folders", []):
        if entry.get("deleted_from_drive", False):
            continue

        downloaded_at_str = entry.get("downloaded_at")
        if not downloaded_at_str:
            continue

        try:
            downloaded_at = datetime.fromisoformat(downloaded_at_str)
            if downloaded_at.tzinfo is None:
                downloaded_at = downloaded_at.replace(tzinfo=timezone.utc)
        except ValueError:
            print(
                f"Warning: invalid date for {entry.get('folder_id')}: {downloaded_at_str}"
            )
            continue

        age = now - downloaded_at
        if age < cutoff:
            days_left = max(0, (cutoff - age).days)
            print(
                f"Retention check: '{entry.get('original_name')}' "
                f"({entry.get('renamed_to')}) is {age.days} days old "
                f"(~{days_left} days left before deletion)."
            )
            continue

        folder_id = entry["folder_id"]
        print(
            f"Deleting from Drive (>= {DELETE_AFTER_DAYS} days old): "
            f"'{entry.get('original_name')}' ({folder_id})..."
        )
        try:
            service.files().delete(fileId=folder_id, supportsAllDrives=True).execute()
            entry["deleted_from_drive"] = True
            entry["deleted_at"] = now.isoformat()
            entry["deletion_mode"] = "deleted"
            changed = True
            print(f"Deleted permanently from Drive: {folder_id}")
        except HttpError as exc:
            status = getattr(exc.resp, "status", None)
            if status == 404:
                entry["deleted_from_drive"] = True
                entry["deleted_at"] = now.isoformat()
                entry["deletion_mode"] = "already_missing"
                changed = True
                print(f"Folder already missing on Drive; marked deleted: {folder_id}")
            elif status == 403:
                try:
                    service.files().update(
                        fileId=folder_id,
                        body={"trashed": True},
                        supportsAllDrives=True,
                    ).execute()
                    entry["deleted_from_drive"] = True
                    entry["deleted_at"] = now.isoformat()
                    entry["deletion_mode"] = "trashed"
                    changed = True
                    print(
                        f"Moved folder to Drive Trash (permanent delete not allowed): {folder_id}"
                    )
                except HttpError as trash_exc:
                    print(
                        f"ERROR: Cannot delete or trash {folder_id}. "
                        f"Check Service Account permissions: {trash_exc}"
                    )
            else:
                print(f"ERROR deleting {folder_id} from Drive: {exc}")

    return changed


# --- Main ---
def main() -> None:
    gdrive_creds = get_required_env("GDRIVE_CREDENTIALS")
    gdrive_folder_id = get_required_env("GDRIVE_FOLDER_ID")
    gh_token = get_required_env("GH_TOKEN")

    history = load_history()
    drive_service = build_drive_service(gdrive_creds)

    downloaded_ids = {entry["folder_id"] for entry in history.get("folders", [])}
    all_subfolders = list_children(drive_service, gdrive_folder_id, folders_only=True)
    new_folders = [f for f in all_subfolders if f["id"] not in downloaded_ids]

    print(
        f"Drive scan complete: {len(all_subfolders)} total folders, "
        f"{len(new_folders)} new (unprocessed) folders."
    )

    if not new_folders:
        print("No new folder found. Skipping download and upload.")
    else:
        random.shuffle(new_folders)
        uploaded = False

        for candidate in new_folders:
            folder_id = candidate["id"]
            original_name = candidate["name"]
            print(f"Selected random folder: '{original_name}' ({folder_id})")

            with tempfile.TemporaryDirectory() as tmp:
                local_dir = Path(tmp) / "download"
                count = download_folder_recursive(drive_service, folder_id, local_dir)

                if count == 0:
                    print(
                        f"Folder '{original_name}' has no downloadable files. "
                        "Trying another folder..."
                    )
                    continue

                case_name, case_num = get_next_case_name(history, gh_token)
                print(
                    f"Uploading {count} files as '{TARGET_BASE_PATH}/{case_name}' "
                    f"to {TARGET_OWNER}/{TARGET_REPO} ({TARGET_BRANCH})..."
                )
                commit_sha = upload_folder_to_github(
                    local_dir, case_name, gh_token, original_name
                )

                history["folders"].append(
                    {
                        "folder_id": folder_id,
                        "original_name": original_name,
                        "renamed_to": case_name,
                        "file_count": count,
                        "downloaded_at": datetime.now(timezone.utc).isoformat(),
                        "commit_sha": commit_sha,
                        "deleted_from_drive": False,
                    }
                )
                history["next_case_number"] = case_num + 1
                save_history(history)
                uploaded = True
                print(f"Upload complete: {case_name} (commit: {commit_sha[:7]})")
                break

        if not uploaded:
            print("All new folders were empty. Skipping upload.")

    # Always run 31-day Drive cleanup even when no new folder was downloaded
    try:
        cleanup_changed = cleanup_old_drive_folders(drive_service, history)
        if cleanup_changed:
            save_history(history)
    except Exception as exc:
        print(f"Warning during Drive cleanup step: {exc}")


if __name__ == "__main__":
    main()
