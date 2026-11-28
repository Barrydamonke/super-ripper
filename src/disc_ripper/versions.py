"""Second versions of a film: how Jellyfin wants version files named, and which one it plays first."""

from __future__ import annotations

import re

VIDEO_EXTENSIONS = (".mkv", ".mp4", ".m4v", ".avi")
MAX_LABEL = 60
_BACKSLASH = chr(92)
_BAD = set("/:*?\"<>|" + _BACKSLASH)
_RESOLUTION = re.compile(r"(\d+)[pi]$", re.IGNORECASE)


def suggest_label(disc_type: str, height: int | None) -> str:
    kind = "DVD" if (disc_type or "").lower() == "dvd" else "Blu-ray"
    return f"{kind} {height}p" if height and height > 0 else kind


def check_label(label: str) -> str | None:
    """Why this can't be a version label, or None."""
    if not label.strip():
        return "Type a label for this version."
    if len(label) > MAX_LABEL:
        return f"Keep the label to {MAX_LABEL} characters or fewer."
    if any(c in _BAD or ord(c) < 32 or ord(c) == 127 for c in label):
        return f"The label can't contain / {_BACKSLASH} : * ? \" < > | or control characters."
    if label != label.strip(" ") or label.startswith(".") or label.endswith("."):
        return "The label can't start or end with a space or a dot."
    return None


def version_name(folder_name: str, label: str, ext: str) -> str:
    return f"{folder_name} - {label}{ext}"


def is_eligible(folder_name: str, file_name: str) -> bool:
    """Jellyfin groups a file as a version when its name starts with the folder's name, then a separator."""
    return file_name.startswith(folder_name + " - ")


def labels_in(folder_name: str, file_names: list[str]) -> list[str]:
    prefix = folder_name + " - "
    out = []
    for name in file_names:
        dot = name.rfind(".")
        if name.startswith(prefix) and dot >= len(prefix) and name[dot:].lower() in VIDEO_EXTENSIONS:
            out.append(name[len(prefix):dot])
    return out


def default_version(labels: list[str]) -> str:
    """The label Jellyfin plays first. Assumption: labels that end in a resolution ("1080p", "Bluray-1080p",
    "720i") come first, highest number first; every other label follows alphabetically, ignoring case.
    (Jellyfin's docs describe this for lists of one kind; for a mixed list we apply both rules in that order.)"""
    def number(label: str) -> int | None:
        found = _RESOLUTION.search(label)
        return int(found.group(1)) if found else None

    resolution = sorted((x for x in labels if number(x) is not None), key=lambda x: (-number(x), x.lower()))
    rest = sorted((x for x in labels if number(x) is None), key=str.lower)
    return (resolution + rest)[0]
