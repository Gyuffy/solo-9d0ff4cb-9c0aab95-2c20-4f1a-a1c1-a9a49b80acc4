"""On-disk session storage for uploaded collections and generated results."""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid

from . import sfnt

MAX_SESSIONS = 20


class Store:
    def __init__(self, root: str):
        self.root = root
        self.sessions_dir = os.path.join(root, "sessions")
        self.tmp_dir = os.path.join(root, "tmp")
        os.makedirs(self.sessions_dir, exist_ok=True)
        os.makedirs(self.tmp_dir, exist_ok=True)
        self._lock = threading.Lock()

    def new_session_id(self) -> str:
        return uuid.uuid4().hex

    def session_dir(self, session_id: str) -> str:
        if not _is_safe_id(session_id):
            raise KeyError(session_id)
        path = os.path.join(self.sessions_dir, session_id)
        if not os.path.isdir(path):
            raise KeyError(session_id)
        return path

    def create_session(self) -> tuple[str, str]:
        with self._lock:
            self._enforce_lru()
            sid = self.new_session_id()
            path = os.path.join(self.sessions_dir, sid)
            os.makedirs(path, exist_ok=False)
            return sid, path

    def write_generation(self, session_id: str, gen: int,
                         ttc_path: str, parsed: sfnt.ParsedTTC,
                         label: str) -> dict:
        sdir = self.session_dir(session_id)
        target = os.path.join(sdir, f"gen-{gen}.ttc")
        os.replace(ttc_path, target)
        meta = self._meta(parsed, gen, label, target)
        with open(os.path.join(sdir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        self._set_current(session_id, gen)
        return meta

    def current_gen(self, session_id: str) -> int:
        sdir = self.session_dir(session_id)
        with open(os.path.join(sdir, "current"), encoding="utf-8") as f:
            return int(f.read().strip())

    def _set_current(self, session_id: str, gen: int) -> None:
        with open(os.path.join(self.session_dir(session_id), "current"),
                  "w", encoding="utf-8") as f:
            f.write(str(gen))

    def get_meta(self, session_id: str) -> dict:
        sdir = self.session_dir(session_id)
        with open(os.path.join(sdir, "meta.json"), encoding="utf-8") as f:
            return json.load(f)

    def current_ttc(self, session_id: str) -> tuple[str, int]:
        gen = self.current_gen(session_id)
        path = os.path.join(self.session_dir(session_id), f"gen-{gen}.ttc")
        return path, gen

    def cleanup_session(self, session_id: str) -> None:
        with self._lock:
            try:
                shutil.rmtree(self.session_dir(session_id))
            except KeyError:
                pass

    def _enforce_lru(self) -> None:
        entries = []
        for name in os.listdir(self.sessions_dir):
            path = os.path.join(self.sessions_dir, name)
            if os.path.isdir(path):
                entries.append((os.path.getmtime(path), name))
        entries.sort()
        for _, name in entries[:-MAX_SESSIONS] if len(entries) > MAX_SESSIONS \
                else []:
            shutil.rmtree(os.path.join(self.sessions_dir, name),
                          ignore_errors=True)

    @staticmethod
    def _meta(parsed: sfnt.ParsedTTC, gen: int, label: str,
              target: str) -> dict:
        return {
            "generation": gen,
            "label": label,
            "file_size": os.path.getsize(target),
            "num_fonts": parsed.num_fonts,
            "shared_groups": parsed.table_groups_summary(),
            "fonts": [
                {
                    "index": font.index,
                    "family": font.family,
                    "subfamily": font.subfamily,
                    "full_name": font.full_name,
                    "postscript_name": font.postscript_name,
                    "sfnt_version": f"0x{font.sfnt_version:08X}",
                    "num_tables": len(font.tables),
                    "tables": [
                        {"tag": t.tag, "offset": t.offset, "length": t.length,
                         "checksum": f"0x{t.checksum:08X}"}
                        for t in font.tables
                    ],
                }
                for font in parsed.fonts
            ],
        }


def _is_safe_id(session_id: str) -> bool:
    return bool(session_id) and len(session_id) <= 64 and all(
        ch in "0123456789abcdef" for ch in session_id)
