import ast
import os
import re
import threading
import zipfile
import zlib
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

APP = "The Plains Patcher"
MAX_FILE = 64 * 1024 * 1024
MAX_TOTAL = 512 * 1024 * 1024

class PatchError(Exception):
    pass

def clean_path(value):
    value = value.replace("\\", "/").strip()
    if value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        raise PatchError(f"Chemin absolu refusé : {value}")
    parts = []
    for part in value.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise PatchError(f"Chemin hors du projet refusé : {value}")
        parts.append(part)
    if not parts:
        raise PatchError("Chemin de fichier vide.")
    return "/".join(parts)

def unquote_git_path(value):
    value = value.strip()
    if value.startswith('"'):
        try:
            value = ast.literal_eval(value)
        except Exception as exc:
            raise PatchError(f"Chemin Git illisible : {value}") from exc
    return value

def diff_path(value):
    value = value.rstrip("\r\n").split("\t", 1)[0].strip()
    if value == "/dev/null":
        return None
    value = unquote_git_path(value)
    if value.startswith(("a/", "b/")):
        value = value[2:]
    return clean_path(value)

def git_header_paths(line):
    # Handles normal Git paths and the common quoted-path representation.
    value = line[len("diff --git "):].strip()
    if value.startswith('"'):
        # Parse two quoted C-style strings without splitting spaces in paths.
        parts = []
        i = 0
        while i < len(value) and len(parts) < 2:
            if value[i].isspace():
                i += 1
                continue
            if value[i] != '"':
                j = value.find(" ", i)
                if j < 0:
                    j = len(value)
                parts.append(value[i:j])
                i = j
            else:
                j = i + 1
                escaped = False
                while j < len(value):
                    if value[j] == '"' and not escaped:
                        break
                    if value[j] == "\\" and not escaped:
                        escaped = True
                    else:
                        escaped = False
                    j += 1
                if j >= len(value):
                    raise PatchError("En-tête de chemin Git invalide.")
                parts.append(unquote_git_path(value[i:j+1]))
                i = j + 1
        if len(parts) != 2:
            raise PatchError("En-tête diff --git invalide.")
        old, new = parts
    else:
        parts = value.split(" ", 1)
        if len(parts) != 2:
            raise PatchError("En-tête diff --git invalide.")
        old, new = parts
    return diff_path(old), diff_path(new)

def apply_hunks(original, lines, filename):
    source = original.splitlines(keepends=True)
    output, cursor, i = [], 0, 0
    header = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
    while i < len(lines):
        match = header.match(lines[i])
        if not match:
            i += 1
            continue
        expected = max(0, int(match.group(1)) - 1)
        i += 1
        old, new = [], []
        while i < len(lines) and not lines[i].startswith(("@@ ", "diff --git ", "--- ")):
            line = lines[i]
            if line.startswith("\\ No newline at end of file"):
                i += 1
                continue
            if not line:
                raise PatchError(f"Ligne de bloc invalide dans {filename}.")
            prefix, content = line[0], line[1:]
            if prefix == " ":
                old.append(content); new.append(content)
            elif prefix == "-":
                old.append(content)
            elif prefix == "+":
                new.append(content)
            else:
                break
            i += 1
        def matches(pos):
            return source[pos:pos + len(old)] == old
        candidates = [expected]
        for distance in range(1, 21):
            candidates.extend([expected-distance, expected+distance])
        found = next((pos for pos in candidates if pos >= cursor and 0 <= pos <= len(source) and matches(pos)), None)
        if found is None:
            raise PatchError(f"Contexte introuvable dans {filename}, vers la ligne {expected+1}. Le patch ne correspond peut-être pas à cette version du jeu.")
        output.extend(source[cursor:found])
        output.extend(new)
        cursor = found + len(old)
    output.extend(source[cursor:])
    return "".join(output)

GIT85 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz!#$%&()*+-;<=>?@^_`{|}~"

def decode_git_base85(lines):
    encoded = bytearray()
    for line in lines:
        line = line.rstrip("\r\n")
        if not line:
            continue
        marker = line[0]
        if "A" <= marker <= "Z":
            count = ord(marker) - ord("A") + 1
        elif "a" <= marker <= "z":
            count = ord(marker) - ord("a") + 27
        else:
            raise PatchError("Ligne Base85 invalide dans le patch binaire.")
        payload = line[1:]
        expected_chars = ((count + 3) // 4) * 5
        if len(payload) != expected_chars:
            raise PatchError("Longueur Base85 invalide dans le patch binaire.")
        out = bytearray()
        for pos in range(0, len(payload), 5):
            value = 0
            for char in payload[pos:pos+5]:
                try:
                    digit = GIT85.index(char)
                except ValueError as exc:
                    raise PatchError("Caractère Base85 invalide dans le patch binaire.") from exc
                value = value * 85 + digit
            if value > 0xFFFFFFFF:
                raise PatchError("Bloc Base85 hors limites.")
            out.extend(value.to_bytes(4, "big"))
        encoded.extend(out[:count])
    try:
        return zlib.decompress(bytes(encoded))
    except zlib.error as exc:
        raise PatchError("Données compressées invalides dans le patch binaire.") from exc

def read_binary_block(lines, start):
    if start >= len(lines) or not re.match(r"^(literal|delta) \d+\s*$", lines[start]):
        raise PatchError("Bloc Git Binary Patch manquant ou invalide.")
    kind, size_text = lines[start].strip().split()
    declared_size = int(size_text)
    payload_lines = []
    i = start + 1
    while i < len(lines):
        line = lines[i].rstrip("\r\n")
        if line == "":
            i += 1
            break
        if line.startswith(("literal ", "delta ", "diff --git ")):
            break
        payload_lines.append(lines[i])
        i += 1
    raw = decode_git_base85(payload_lines)
    if kind == "literal" and len(raw) != declared_size:
        raise PatchError("La taille du fichier binaire ne correspond pas à celle annoncée.")
    if len(raw) > MAX_FILE:
        raise PatchError("Un asset du patch dépasse la limite de 64 Mo.")
    return kind, raw, i

def read_varint(data, offset):
    value = shift = 0
    while True:
        if offset >= len(data):
            raise PatchError("Delta binaire tronqué.")
        byte = data[offset]; offset += 1
        value |= (byte & 0x7f) << shift
        if not byte & 0x80:
            return value, offset
        shift += 7
        if shift > 63:
            raise PatchError("Entier delta invalide.")

def apply_git_delta(source, delta):
    source_size, pos = read_varint(delta, 0)
    target_size, pos = read_varint(delta, pos)
    if source_size != len(source):
        raise PatchError("Le fichier source ne correspond pas au patch binaire.")
    if target_size > MAX_FILE:
        raise PatchError("Le fichier binaire généré dépasse la limite de 64 Mo.")
    out = bytearray()
    while pos < len(delta):
        command = delta[pos]; pos += 1
        if command & 0x80:
            offset = size = 0
            for bit in (1, 2, 4, 8):
                if command & bit:
                    if pos >= len(delta): raise PatchError("Delta binaire tronqué.")
                    offset |= delta[pos] << ({1:0, 2:8, 4:16, 8:24}[bit]); pos += 1
            for bit in (16, 32, 64):
                if command & bit:
                    if pos >= len(delta): raise PatchError("Delta binaire tronqué.")
                    size |= delta[pos] << ({16:0, 32:8, 64:16}[bit]); pos += 1
            if size == 0:
                size = 0x10000
            if offset + size > len(source):
                raise PatchError("Copie hors limites dans le delta binaire.")
            out.extend(source[offset:offset+size])
        elif command:
            if pos + command > len(delta):
                raise PatchError("Insertion tronquée dans le delta binaire.")
            out.extend(delta[pos:pos+command]); pos += command
        else:
            raise PatchError("Instruction delta binaire invalide.")
        if len(out) > target_size:
            raise PatchError("Le delta binaire produit trop de données.")
    if len(out) != target_size:
        raise PatchError("La taille du résultat binaire est incorrecte.")
    return bytes(out)

def parse_git_section(section, result):
    lines = section.splitlines(keepends=True)
    old_path, new_path = git_header_paths(lines[0])
    deleted = any(x.startswith("deleted file mode ") for x in lines)
    added = any(x.startswith("new file mode ") for x in lines)
    binary_at = next((i for i, x in enumerate(lines) if x.startswith("GIT binary patch")), None)
    if binary_at is not None:
        if binary_at + 1 >= len(lines):
            raise PatchError("Patch binaire incomplet.")
        kind, payload, _ = read_binary_block(lines, binary_at + 1)
        source = b"" if added else result.get(old_path)
        if source is None:
            raise PatchError(f"Fichier absent du ZIP : {old_path}")
        if kind == "literal":
            updated = payload
        else:
            updated = apply_git_delta(source, payload)
        target = new_path or old_path
        if deleted:
            result.pop(old_path, None)
            return [f"Asset supprimé : {old_path}"]
        if old_path and old_path != target:
            result.pop(old_path, None)
        result[target] = updated
        return [("Asset ajouté : " if added else "Asset modifié : ") + target]

    old_header = next((i for i, x in enumerate(lines) if x.startswith("--- ")), None)
    new_header = next((i for i, x in enumerate(lines) if x.startswith("+++ ")), None)
    if old_header is None or new_header is None:
        # Pure rename/mode-only change: no file bytes need changing.
        if old_path != new_path and old_path in result:
            result[new_path] = result.pop(old_path)
            return [f"Fichier renommé : {old_path} → {new_path}"]
        return []
    old_file = diff_path(lines[old_header][4:])
    new_file = diff_path(lines[new_header][4:])
    target = new_file or old_file
    if target is None:
        raise PatchError("Chemin cible absent du patch.")
    source = "" if old_file is None else None
    if old_file is not None:
        if old_file not in result:
            raise PatchError(f"Fichier absent du ZIP : {old_file}")
        try:
            source = result[old_file].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PatchError(f"{old_file} est binaire : un Git Binary Patch est requis pour le modifier.") from exc
    hunks = lines[new_header+1:]
    updated = apply_hunks(source, hunks, target)
    if old_file and (new_file is None or old_file != new_file):
        result.pop(old_file, None)
    if new_file is not None:
        result[new_file] = updated.encode("utf-8")
    return [("Fichier supprimé : " if new_file is None else "Fichier texte modifié/ajouté : ") + target]

def apply_patch(archive_files, patch_data):
    try:
        text = patch_data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise PatchError("Le fichier .patch doit être un patch Git/Unified Diff texte UTF-8.") from exc
    result = dict(archive_files)
    changed = []
    if "GIT binary patch" in text or "diff --git " in text:
        sections = re.split(r"(?m)(?=^diff --git )", text)
        for section in sections:
            if not section.strip():
                continue
            if not section.startswith("diff --git "):
                # Ignore preamble such as diffstat.
                continue
            changed.extend(parse_git_section(section, result))
    else:
        # Conventional unified diff (text only).
        lines = text.splitlines(keepends=True)
        i = 0
        while i < len(lines):
            if not lines[i].startswith("--- "):
                i += 1; continue
            old_path = diff_path(lines[i][4:]); i += 1
            if i >= len(lines) or not lines[i].startswith("+++ "):
                raise PatchError("En-tête incomplet : ligne +++ manquante.")
            new_path = diff_path(lines[i][4:]); i += 1
            target = new_path or old_path
            if target is None:
                raise PatchError("Chemin cible absent du patch.")
            hunk_lines = []
            while i < len(lines) and not lines[i].startswith("--- "):
                if lines[i].startswith("@@ ") or hunk_lines:
                    hunk_lines.append(lines[i])
                i += 1
            original = ""
            if old_path is not None:
                if old_path not in result:
                    raise PatchError(f"Fichier absent du ZIP : {old_path}")
                try:
                    original = result[old_path].decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise PatchError(f"{old_path} est binaire : un Git Binary Patch est requis.") from exc
            if not hunk_lines:
                raise PatchError(f"Aucun bloc de modification pour {target}.")
            updated = apply_hunks(original, hunk_lines, target)
            if old_path and (new_path is None or old_path != new_path):
                result.pop(old_path, None)
            if new_path is not None:
                result[new_path] = updated.encode("utf-8")
            changed.append(("Fichier supprimé : " if new_path is None else "Fichier texte modifié/ajouté : ") + target)
    if not changed:
        raise PatchError("Aucun changement reconnu dans ce .patch.")
    total = sum(len(v) for v in result.values())
    if total > MAX_TOTAL:
        raise PatchError("Le ZIP final dépasserait la limite de 512 Mo décompressés.")
    return result, changed

def load_zip(path):
    files, infos, total = {}, [], 0
    with zipfile.ZipFile(path) as archive:
        bad = archive.testzip()
        if bad:
            raise PatchError(f"Archive ZIP endommagée : {bad}")
        for info in archive.infolist():
            infos.append(info)
            if info.is_dir():
                continue
            name = clean_path(info.filename)
            total += info.file_size
            if info.file_size > MAX_FILE or total > MAX_TOTAL:
                raise PatchError("Archive trop volumineuse (limite 512 Mo décompressés).")
            if name in files:
                raise PatchError(f"Entrée ZIP en double : {name}")
            files[name] = archive.read(info)
    return files, infos

def save_zip(path, files, infos):
    previous = {clean_path(x.filename): x for x in infos if not x.is_dir()}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for info in infos:
            if info.is_dir():
                archive.writestr(info, b"")
        for name, data in files.items():
            old = previous.get(name)
            if old:
                info = zipfile.ZipInfo(name, old.date_time)
                info.external_attr = old.external_attr
            else:
                info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)

class App:
    def __init__(self, root):
        self.root = root
        root.title(APP)
        root.geometry("650x455")
        root.minsize(570, 420)
        self.game, self.patch, self.output = tk.StringVar(), tk.StringVar(), tk.StringVar()
        self.status = tk.StringVar(value="Choisis le ZIP du jeu et le fichier .patch.")
        frame = ttk.Frame(root, padding=22)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=APP, font=("Segoe UI", 21, "bold")).pack(anchor="w")
        ttk.Label(frame, text="Appliquer un patch Git/Unified Diff à une archive ZIP.", foreground="#666").pack(anchor="w", pady=(2, 18))
        self.row(frame, "1. ZIP du jeu", self.game, self.pick_game)
        self.row(frame, "2. Fichier .patch", self.patch, self.pick_patch)
        self.row(frame, "3. ZIP de sortie", self.output, self.pick_output)
        ttk.Separator(frame).pack(fill="x", pady=16)
        self.button = ttk.Button(frame, text="Appliquer le patch", command=self.run)
        self.button.pack(fill="x", ipady=8)
        ttk.Label(frame, textvariable=self.status, wraplength=590).pack(anchor="w", pady=13)
        ttk.Label(frame, text="Prend en charge les patchs Git binaires (assets) et les modifications texte. Git n'est pas requis pour appliquer un patch.", foreground="#666", wraplength=590).pack(anchor="w")

    def row(self, parent, label, var, cmd):
        frame = ttk.Frame(parent)
        frame.pack(fill="x", pady=7)
        ttk.Label(frame, text=label, width=17).pack(side="left")
        ttk.Entry(frame, textvariable=var).pack(side="left", fill="x", expand=True, padx=8)
        ttk.Button(frame, text="Parcourir…", command=cmd).pack(side="right")

    def pick_game(self):
        path = filedialog.askopenfilename(filetypes=[("Archives ZIP", "*.zip"), ("Tous les fichiers", "*.*")])
        if path:
            self.game.set(path)
            if not self.output.get():
                item = Path(path)
                self.output.set(str(item.with_name(item.stem + "-patched.zip")))

    def pick_patch(self):
        path = filedialog.askopenfilename(filetypes=[("Fichiers patch", "*.patch"), ("Tous les fichiers", "*.*")])
        if path:
            self.patch.set(path)

    def pick_output(self):
        path = filedialog.asksaveasfilename(defaultextension=".zip", initialfile="The_Plains-patched.zip", filetypes=[("Archives ZIP", "*.zip")])
        if path:
            self.output.set(path)

    def run(self):
        game, patch, output = self.game.get(), self.patch.get(), self.output.get()
        if not all((game, patch, output)):
            messagebox.showwarning(APP, "Sélectionne les trois fichiers / chemins.")
            return
        if os.path.abspath(game) == os.path.abspath(output):
            messagebox.showerror(APP, "Le ZIP de sortie doit être différent du ZIP original.")
            return
        self.button.config(state="disabled")
        self.status.set("Application du patch…")
        threading.Thread(target=self.worker, args=(game, patch, output), daemon=True).start()

    def worker(self, game, patch, output):
        temp = output + ".tmp"
        try:
            files, infos = load_zip(game)
            with open(patch, "rb") as file:
                patch_data = file.read()
            files, changed = apply_patch(files, patch_data)
            save_zip(temp, files, infos)
            with zipfile.ZipFile(temp) as archive:
                bad = archive.testzip()
                if bad:
                    raise PatchError(f"Le ZIP généré est invalide : {bad}")
            os.replace(temp, output)
            self.root.after(0, lambda: self.success(output, changed))
        except Exception as exc:
            try:
                if os.path.exists(temp):
                    os.remove(temp)
            except OSError:
                pass
            self.root.after(0, lambda error=str(exc): self.failure(error))

    def success(self, output, changed):
        self.button.config(state="normal")
        self.status.set(f"Terminé : {len(changed)} fichier(s) modifié(s).")
        summary = "\n".join(changed[:25])
        if len(changed) > 25:
            summary += f"\n… et {len(changed)-25} autre(s)."
        messagebox.showinfo(APP, f"Patch appliqué !\n\nZIP créé :\n{output}\n\n{summary}")

    def failure(self, error):
        self.button.config(state="normal")
        self.status.set("Échec : aucun ZIP modifié n'a été créé.")
        messagebox.showerror(APP, "Impossible d'appliquer le patch :\n\n" + error)

if __name__ == "__main__":
    root = tk.Tk()
    try:
        if "vista" in ttk.Style().theme_names():
            ttk.Style().theme_use("vista")
    except Exception:
        pass
    App(root)
    root.mainloop()
