#!/usr/bin/env python3
"""Lance Chrome avec Window Resizer via un canal DevTools privé."""

import base64
from contextlib import suppress
import fcntl
import io
import json
import os
from pathlib import Path
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import zipfile


EXTENSION_ID = "kkelicaakdanhinjdeammmilcgefonfh"
# Clé publique du paquet Chrome Web Store, pour conserver le même identifiant.
EXTENSION_KEY = (
    "MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQKBgQC1j9CcNzaUZzSixqKM8P9eoIg0AE0HOb"
    "sg9E4IsPmOBRKEcplH423/WbJuhYWjskGgPRu5UJiVCBecrr/kzpIqUDC8LPDZTQmz6yL"
    "hL0KTZwLE5BbH4mdAi4WaaWhNW+zgk6B2wBQPObGQH9PqGlVcZrevytoAhea+6DFr+DnXnwIDAQAB"
)


def prepare_preferences(profile, maximized):
    preferences = profile / "Preferences"
    try:
        data = json.loads(preferences.read_text(encoding="utf-8"))
        mode = stat.S_IMODE(preferences.stat().st_mode)
    except FileNotFoundError:
        data = {}
        mode = 0o600

    changed = False
    placement = data.get("browser", {}).get("window_placement")
    if isinstance(placement, dict) and placement.get("maximized") != maximized:
        # Conserver la taille et l’écran mémorisés par Chrome.
        placement["maximized"] = maximized
        changed = True

    chromemcp = data.setdefault("chromemcp", {})
    if not chromemcp.get("window_resizer_pin_initialized"):
        pinned = data.setdefault("extensions", {}).setdefault("pinned_extensions", [])
        if EXTENSION_ID not in pinned:
            pinned.append(EXTENSION_ID)
        # Mémoriser l’initialisation pour conserver un désépinglage ultérieur.
        chromemcp["window_resizer_pin_initialized"] = True
        changed = True

    if changed:
        profile.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=profile)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, separators=(",", ":"))
                stream.write("\n")
            os.chmod(temporary, mode)
            os.replace(temporary, preferences)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary)


def extension_path(browser):
    cache_home = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    cache = (cache_home / "chromemcp").resolve()
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    extension = cache / EXTENSION_ID

    with (cache / "window-resizer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (extension / "manifest.json").is_file():
            return extension

        output = subprocess.check_output([browser, "--version"], text=True, timeout=5)
        version = re.search(r"\d+(?:\.\d+){3}", output)
        if version is None:
            raise ValueError(f"version de Chrome introuvable ({output.strip()})")
        url = (
            "https://clients2.google.com/service/update2/crx"
            f"?response=redirect&prodversion={version[0]}&acceptformat=crx3"
            f"&x=id%3D{EXTENSION_ID}%26uc"
        )
        package = subprocess.check_output([
            "curl", "--fail", "--silent", "--show-error", "--location",
            "--proto", "=https", "--proto-redir", "=https", "--max-time", "25", url,
        ])
        header_end = 12 + int.from_bytes(package[8:12], "little")
        if not package.startswith(b"Cr24\x03\0\0\0") or (
            base64.b64decode(EXTENSION_KEY) not in package[12:header_end]
        ):
            raise ValueError("paquet Window Resizer inattendu")

        with tempfile.TemporaryDirectory(dir=cache) as staging:
            unpacked = Path(staging) / "extension"
            with zipfile.ZipFile(io.BytesIO(package[header_end:])) as archive:
                # Chrome réserve ce répertoire aux extensions installées depuis le Store.
                files = [name for name in archive.namelist() if not name.startswith("_metadata/")]
                archive.extractall(unpacked, files)
            manifest = unpacked / "manifest.json"
            data = json.loads(manifest.read_text(encoding="utf-8"))
            data["key"] = EXTENSION_KEY
            manifest.write_text(json.dumps(data), encoding="utf-8")
            unpacked.rename(extension)
    return extension


def load_extension(connection, extension):
    message = {"id": 1, "method": "Extensions.loadUnpacked", "params": {"path": str(extension)}}
    connection.settimeout(15)
    connection.sendall(json.dumps(message).encode() + b"\0")
    response = bytearray()
    while not response.endswith(b"\0"):
        chunk = connection.recv(4096)
        if not chunk:
            raise ValueError("Chrome a fermé le canal DevTools")
        response.extend(chunk)
    result = json.loads(response.split(b"\0", 1)[0])
    if result.get("result", {}).get("id") != EXTENSION_ID:
        raise ValueError(result.get("error", {}).get("message", "identifiant d’extension inattendu"))


def launch(profile, maximized, argv):
    extension = extension_path(argv[0])
    prepare_preferences(profile, maximized)
    flags = ["--remote-debugging-pipe", "--enable-unsafe-extension-debugging"]
    connection, child = socket.socketpair()
    with connection:
        with child:
            fd = fcntl.fcntl(child.fileno(), fcntl.F_DUPFD_CLOEXEC, 5)
            try:
                # Chrome lit sur le descripteur 3 et répond sur le descripteur 4.
                pid = os.posix_spawnp(
                    argv[0], [argv[0], *flags, *argv[1:]], os.environ,
                    file_actions=[
                        (os.POSIX_SPAWN_DUP2, fd, 3),
                        (os.POSIX_SPAWN_DUP2, fd, 4),
                        (os.POSIX_SPAWN_DUP2, 2, 1),
                    ],
                    setsigdef=(signal.SIGPIPE,),
                )
            finally:
                os.close(fd)

        try:
            load_extension(connection, extension)
            print(pid, flush=True)
        except (OSError, ValueError):
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
            raise

        # Chrome se ferme si le canal privé est coupé. Le garder ouvert
        # pendant que le serveur MCP utilise le port DevTools habituel.
        os.waitpid(pid, 0)


if __name__ == "__main__":
    try:
        launch(Path(sys.argv[1]), sys.argv[2] == "true", sys.argv[3:])
    except (OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as error:
        sys.exit(f"Impossible de charger Window Resizer dans Chrome ({error}).")
