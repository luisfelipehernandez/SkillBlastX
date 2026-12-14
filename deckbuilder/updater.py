"""
Skill Blast X - Auto-Updater (v2: releases verificados)

Que cambio respecto a la version anterior:
  - Ya NO descarga la rama `main`. Solo actualiza cuando hay un Release PUBLICADO
    en GitHub (un commit a medio probar no le llega a nadie).
  - Verifica el SHA256 del zip antes de tocar un solo archivo del juego.
  - Rechaza zips con rutas peligrosas y solo copia las carpetas/archivos permitidos.
  - Si algo falla (sin internet, hash distinto, zip raro) NO cambia nada y el juego
    abre normal con la version que ya tiene.

Como se publica una version: ver tools/make_release.py
"""

import hashlib
import json
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.request
import zipfile

REPO = "luisfelipehernandez/SkillBlastX"
API_LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
# Solo se aceptan descargas que salgan de los Releases de ESTE repositorio.
DOWNLOAD_PREFIX = f"https://github.com/{REPO}/releases/download/"
USER_AGENT = "SkillBlastX-AutoUpdater/2.0"
MAX_ZIP_BYTES = 400 * 1024 * 1024  # tope de seguridad para la descarga

# Lo que una actualizacion puede sobrescribir.
UPDATE_TARGETS = (
    "cartas.json",
    "version.json",
    "LEEME_INSTRUCCIONES.txt",
    "deckbuilder",
    "imagenes",
    "mazos_ia",
)
# Mazos del jugador: solo se agregan los que no existan, nunca se pisan los suyos.
USER_DECKS_DIR = "mazos"
ALLOWED_TOP_LEVEL = set(UPDATE_TARGETS) | {USER_DECKS_DIR}
# Sin estos archivos el zip se considera roto y no se aplica.
REQUIRED_FILES = ("version.json", "cartas.json", os.path.join("deckbuilder", "index.html"))
SKIP_SUFFIXES = (".spec", ".log", ".tmp")

# Se puede reemplazar en los tests para no usar internet.
_urlopen = urllib.request.urlopen


class UpdateError(Exception):
    """La actualizacion no se pudo verificar o aplicar (el juego sigue como estaba)."""


# ----------------------------------------------------------------------------
# Versiones
# ----------------------------------------------------------------------------

def parse_version(text):
    """'v1.2.5' o '1.2.5' -> (1, 2, 5). Devuelve None si no tiene ese formato."""
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)$", str(text).strip())
    return tuple(int(x) for x in m.groups()) if m else None


def get_local_version(external_dir):
    version_path = os.path.join(external_dir, "version.json")
    if os.path.exists(version_path):
        try:
            with open(version_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"version": "1.0.0", "version_code": 1}


# ----------------------------------------------------------------------------
# Consulta del ultimo Release
# ----------------------------------------------------------------------------

def _request(url, accept=None):
    headers = {"User-Agent": USER_AGENT}
    if accept:
        headers["Accept"] = accept
    return urllib.request.Request(url, headers=headers)


def check_for_updates(external_dir, timeout=2.5):
    """
    Retorna (has_update, remote_info, local_info).
    remote_info = {"version", "tag", "zip_url", "sha_url", "description"}.
    Ante cualquier problema (sin internet, sin releases, assets raros) retorna
    (False, None, local_info) sin bloquear el inicio del juego.
    """
    local_info = get_local_version(external_dir)
    try:
        req = _request(API_LATEST_URL, accept="application/vnd.github+json")
        with _urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return False, None, local_info
            data = json.loads(resp.read().decode("utf-8"))

        if data.get("draft") or data.get("prerelease"):
            return False, None, local_info

        tag = data.get("tag_name", "")
        remote_v = parse_version(tag)
        local_v = parse_version(local_info.get("version", "")) or (0, 0, 0)
        if remote_v is None or remote_v <= local_v:
            return False, None, local_info

        # Buscar SkillBlastX-<version>.zip y su .sha256, ambos del Release.
        assets = {a.get("name", ""): a.get("browser_download_url", "")
                  for a in data.get("assets", [])}
        zip_name = next((n for n in assets
                         if n.startswith("SkillBlastX-") and n.endswith(".zip")), None)
        if not zip_name or (zip_name + ".sha256") not in assets:
            return False, None, local_info
        zip_url = assets[zip_name]
        sha_url = assets[zip_name + ".sha256"]
        if not (zip_url.startswith(DOWNLOAD_PREFIX) and sha_url.startswith(DOWNLOAD_PREFIX)):
            return False, None, local_info

        remote_info = {
            "version": ".".join(str(x) for x in remote_v),
            "tag": tag,
            "zip_url": zip_url,
            "sha_url": sha_url,
            "description": data.get("name") or "",
        }
        return True, remote_info, local_info
    except Exception:
        # Modo offline / GitHub inaccesible / respuesta rara: continuar normalmente.
        return False, None, local_info


# ----------------------------------------------------------------------------
# Descarga verificada
# ----------------------------------------------------------------------------

def _fetch_expected_sha256(sha_url, timeout=15):
    with _urlopen(_request(sha_url), timeout=timeout) as resp:
        text = resp.read(4096).decode("utf-8", errors="replace")
    m = re.search(r"\b([0-9a-fA-F]{64})\b", text)
    if not m:
        raise UpdateError("El archivo .sha256 del Release no es valido.")
    return m.group(1).lower()


def download_verified(zip_url, sha_url, dest_path, progress_cb=None, timeout=30):
    """Descarga el zip a dest_path y comprueba su SHA256. Lanza UpdateError si no coincide."""
    if not (zip_url.startswith(DOWNLOAD_PREFIX) and sha_url.startswith(DOWNLOAD_PREFIX)):
        raise UpdateError("La descarga no viene de los Releases del repositorio oficial.")

    expected = _fetch_expected_sha256(sha_url)
    digest = hashlib.sha256()
    downloaded = 0
    with _urlopen(_request(zip_url), timeout=timeout) as resp, open(dest_path, "wb") as out:
        total = resp.headers.get("content-length") if getattr(resp, "headers", None) else None
        total = int(total) if total and str(total).isdigit() else None
        if total and total > MAX_ZIP_BYTES:
            raise UpdateError("El paquete de actualizacion es demasiado grande.")
        while True:
            chunk = resp.read(64 * 1024)
            if not chunk:
                break
            downloaded += len(chunk)
            if downloaded > MAX_ZIP_BYTES:
                raise UpdateError("El paquete de actualizacion es demasiado grande.")
            digest.update(chunk)
            out.write(chunk)
            if progress_cb:
                mb = downloaded / (1024 * 1024)
                pct = 10 + int((downloaded / total) * 45) if total else 35
                progress_cb(min(pct, 55), f"Descargando: {mb:.1f} MB...")

    if digest.hexdigest() != expected:
        raise UpdateError("La descarga no coincide con su SHA256: no se aplico ningun cambio.")


# ----------------------------------------------------------------------------
# Aplicar la actualizacion
# ----------------------------------------------------------------------------

def _is_unsafe_member(name):
    name = name.replace("\\", "/")
    return (name.startswith("/")
            or re.match(r"^[A-Za-z]:", name) is not None
            or ".." in name.split("/"))


def apply_update_files(temp_zip_path, external_dir, progress_cb=None):
    """
    Descomprime el zip (ya verificado) y actualiza los archivos del juego en
    external_dir, protegiendo siempre los mazos guardados por el usuario.
    Si el zip es sospechoso o esta incompleto, no se toca nada.
    """
    extract_tmp = tempfile.mkdtemp(prefix="sbx_update_")
    try:
        if progress_cb:
            progress_cb(60, "Revisando el paquete de actualizacion...")
        with zipfile.ZipFile(temp_zip_path, "r") as z:
            if z.testzip() is not None:
                raise UpdateError("El paquete de actualizacion esta danado.")
            members = []
            for info in z.infolist():
                if _is_unsafe_member(info.filename):
                    raise UpdateError(f"Ruta no permitida en el paquete: {info.filename}")
                top = info.filename.replace("\\", "/").split("/")[0]
                if top in ALLOWED_TOP_LEVEL:
                    members.append(info)  # lo demas se ignora
            for info in members:
                z.extract(info, extract_tmp)

        for rel in REQUIRED_FILES:
            if not os.path.isfile(os.path.join(extract_tmp, rel)):
                raise UpdateError(f"El paquete no trae {rel}: actualizacion cancelada.")

        if progress_cb:
            progress_cb(80, "Instalando nuevas cartas y mejoras...")

        for target in UPDATE_TARGETS:
            src_path = os.path.join(extract_tmp, target)
            dst_path = os.path.join(external_dir, target)
            if not os.path.exists(src_path):
                continue
            if os.path.isfile(src_path):
                shutil.copy2(src_path, dst_path)
            elif os.path.isdir(src_path):
                for r, _dirs, files in os.walk(src_path):
                    rel = os.path.relpath(r, src_path)
                    dest_sub = os.path.join(dst_path, rel) if rel != "." else dst_path
                    os.makedirs(dest_sub, exist_ok=True)
                    for f in files:
                        if f.endswith(SKIP_SUFFIXES):
                            continue
                        shutil.copy2(os.path.join(r, f), os.path.join(dest_sub, f))

        # Mazos del jugador: SOLO agregar los que no existan, nunca sobrescribir los suyos.
        src_mazos = os.path.join(extract_tmp, USER_DECKS_DIR)
        dst_mazos = os.path.join(external_dir, USER_DECKS_DIR)
        if os.path.isdir(src_mazos):
            os.makedirs(dst_mazos, exist_ok=True)
            for f in os.listdir(src_mazos):
                s_mazo = os.path.join(src_mazos, f)
                d_mazo = os.path.join(dst_mazos, f)
                if os.path.isfile(s_mazo) and not os.path.exists(d_mazo):
                    shutil.copy2(s_mazo, d_mazo)

        if progress_cb:
            progress_cb(100, "¡Actualizacion completada!")
    finally:
        shutil.rmtree(extract_tmp, ignore_errors=True)


def _download_and_apply(remote_info, external_dir, progress_cb=None):
    fd, tmp_zip = tempfile.mkstemp(suffix="_sbx_update.zip")
    os.close(fd)
    try:
        if progress_cb:
            progress_cb(10, "Iniciando descarga...")
        download_verified(remote_info["zip_url"], remote_info["sha_url"], tmp_zip, progress_cb)
        apply_update_files(tmp_zip, external_dir, progress_cb)
    finally:
        try:
            os.remove(tmp_zip)
        except OSError:
            pass


# ----------------------------------------------------------------------------
# Interfaz
# ----------------------------------------------------------------------------

def run_update_with_gui(remote_info, external_dir):
    """Ventana oscura con barra de progreso mientras se descarga y aplica la actualizacion."""
    try:
        import tkinter as tk
        from tkinter import ttk
        root = tk.Tk()
    except Exception as e:
        # Sin interfaz grafica: actualizar en silencio.
        print(f"Actualizando en consola: {e}")
        try:
            _download_and_apply(remote_info, external_dir)
        except Exception as err:
            print(f"No se pudo actualizar: {err}")
        return

    remote_version = remote_info.get("version", "nueva")
    root.title("Skill Blast X - Actualizador")
    root.geometry("450x200")
    root.resizable(False, False)
    root.configure(bg="#0b0f19")

    root.update_idletasks()
    w, h = 450, 200
    x = (root.winfo_screenwidth() // 2) - (w // 2)
    y = (root.winfo_screenheight() // 2) - (h // 2)
    root.geometry(f"{w}x{h}+{x}+{y}")

    tk.Label(root, text="SKILL BLAST X", font=("Segoe UI", 14, "bold"),
             fg="#00f2fe", bg="#0b0f19").pack(pady=(18, 4))
    tk.Label(root, text=f"Descargando actualizacion v{remote_version} desde GitHub...",
             font=("Segoe UI", 10), fg="#e0e6ed", bg="#0b0f19").pack(pady=(0, 15))

    style = ttk.Style()
    style.theme_use("clam")
    style.configure("Cyan.Horizontal.TProgressbar", troughcolor="#162032",
                    background="#00f2fe", darkcolor="#00c0ce",
                    lightcolor="#00f2fe", bordercolor="#162032")
    progress = ttk.Progressbar(root, style="Cyan.Horizontal.TProgressbar",
                               orient="horizontal", length=380, mode="determinate")
    progress.pack(pady=5)
    progress["value"] = 5

    status_lbl = tk.Label(root, text="Conectando con GitHub...",
                          font=("Segoe UI", 9), fg="#718096", bg="#0b0f19")
    status_lbl.pack(pady=(8, 0))

    def update_gui(percent, text):
        progress["value"] = percent
        status_lbl.config(text=text)
        root.update()

    def work():
        try:
            _download_and_apply(remote_info, external_dir, update_gui)
            root.after(600, root.destroy)
        except Exception as err:
            status_lbl.config(text=f"No se pudo actualizar: {err}")
            root.after(2500, root.destroy)

    root.after(100, work)
    root.mainloop()


def auto_update_if_needed(external_dir):
    """Punto de entrada para run.py: comprueba y aplica la actualizacion de forma transparente."""
    has_update, remote_info, _local = check_for_updates(external_dir)
    if has_update and remote_info:
        run_update_with_gui(remote_info, external_dir)
