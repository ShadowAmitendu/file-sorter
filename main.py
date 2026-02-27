"""
Advanced File Sorter v2.0 – GUI Edition
Catppuccin-themed CustomTkinter interface with full backend.

Requirements:
    pip install customtkinter pillow tqdm
"""

import hashlib
import mimetypes
import os
import queue
import shutil
import sqlite3
import threading
import tkinter as tk
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Dict, List, Optional, Set, Tuple

import customtkinter as ctk

try:
    from PIL import Image
    from PIL.ExifTags import TAGS

    PILLOW_AVAILABLE = True
except ImportError:
    PILLOW_AVAILABLE = False

# ============================================================================
# ICON LOADER
# ============================================================================

ASSETS_DIR = Path(__file__).parent / "assets"


def _load_icon(name: str, size: Tuple[int, int] = (18, 18)) -> Optional["ctk.CTkImage"]:
    """Load a PNG from assets/ as a CTkImage with light/dark variants."""
    try:
        from PIL import Image as PILImage, ImageOps
        path = ASSETS_DIR / name
        if not path.exists():
            return None
        img = PILImage.open(path).convert("RGBA")
        # Dark mode: keep as-is (assume icons are white/light colored)
        dark_img = img
        # Light mode: invert the RGB channels so white icons become dark
        r, g, b, a = img.split()
        rgb_inv = ImageOps.invert(PILImage.merge("RGB", (r, g, b)))
        light_img = PILImage.merge("RGBA", (*rgb_inv.split(), a))
        return ctk.CTkImage(light_image=light_img, dark_image=dark_img, size=size)
    except Exception:
        pass
    return None


# ── Appearance ────────────────────────────────────────────────────────────────
# Default to dark mode; user can switch via sidebar Theme menu
ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

# Semantic accent colors (used only for meaningful highlights)
PRIMARY = "#3B8ED0"  # CTk default blue — progress, active nav
ACCENT_GREEN = "#2FA572"  # success / start button
ACCENT_RED = "#E74C3C"  # danger / errors
ACCENT_YELLOW = "#E67E22"  # warnings / dry-run
ACCENT_TEAL = "#1ABC9C"  # resume
ACCENT_MAUVE = "#9B59B6"  # compress

UI_FONT = ("Segoe UI", 13)
UI_FONT_BOLD = ("Segoe UI", 13, "bold")
UI_FONT_SM = ("Segoe UI", 11)
CODE_FONT = ("Consolas", 12)
TITLE_FONT = ("Segoe UI", 20, "bold")


# ============================================================================
# BACKEND
# ============================================================================

@dataclass
class Config:
    source: Path
    output: Path
    dry_run: bool = False
    move_mode: bool = False
    use_hardlinks: bool = False
    resume: bool = True
    threads: int = 4
    min_code_files: int = 3
    chunk_size: int = 8192
    large_file_threshold: int = 100 * 1024 * 1024
    compress_projects: bool = False
    detect_mime: bool = True
    ignore_patterns: Set[str] = field(default_factory=lambda: {
        "__pycache__", ".pytest_cache", ".mypy_cache", ".tox",
        "node_modules", ".next", ".nuxt", "dist", "build",
        ".gradle", "target", "bin", "obj",
        "venv", ".venv", "env", ".env", "virtualenv",
        "Thumbs.db", ".DS_Store", "desktop.ini",
    })


# ── File Classifier ──────────────────────────────────────────────────────────

class FileClassifier:
    TYPE_MAP: Dict[str, Set[str]] = {
        "executable": {".exe", ".msi", ".bat", ".sh", ".cmd", ".app", ".dmg", ".deb", ".rpm"},
        "document": {
            ".pdf", ".doc", ".docx", ".odt", ".rtf",
            ".xls", ".xlsx", ".ods", ".csv",
            ".ppt", ".pptx", ".odp",
            ".txt", ".md", ".log",
        },
        "audio": {".mp3", ".wav", ".flac", ".aac", ".ogg", ".wma", ".m4a", ".opus",
                  ".aiff", ".ape", ".alac"},
        "video": {".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v",
                  ".mpg", ".mpeg", ".3gp", ".ogv", ".vob", ".ts"},
        "archive": {".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".tgz",
                    ".tar.gz", ".tar.bz2", ".zipx", ".iso"},
        "code": {
            ".py", ".js", ".java", ".cpp", ".c", ".h", ".hpp",
            ".html", ".css", ".scss", ".sass", ".less",
            ".php", ".rb", ".go", ".rs", ".swift", ".kt", ".ts", ".jsx", ".tsx",
            ".json", ".xml", ".yaml", ".yml", ".sql", ".sh", ".bash", ".r", ".R",
            ".scala", ".clj", ".ex", ".exs", ".erl", ".hs", ".pl", ".pm", ".cs",
            ".vb", ".fs", ".dart", ".lua", ".nim", ".v", ".zig",
        },
        "photo": {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tiff", ".tif",
                  ".webp", ".svg", ".heic", ".raw", ".cr2", ".nef", ".arw"},
        "ebook": {".epub", ".mobi", ".azw", ".azw3", ".fb2", ".djvu", ".cbr", ".cbz"},
        "fonts": {".ttf", ".otf", ".woff", ".woff2", ".eot"},
        "3d": {".obj", ".fbx", ".stl", ".dae", ".blend", ".3ds", ".gltf", ".glb"},
        "cad": {".dwg", ".dxf", ".step", ".stp", ".iges", ".igs"},
        "database": {".db", ".sqlite", ".sqlite3", ".mdb", ".accdb"},
        "design": {".psd", ".ai", ".sketch", ".fig", ".xd", ".indd",
                   ".afdesign", ".afphoto"},
    }
    MIME_MAP = {
        "image": "photo", "video": "video", "audio": "audio", "text": "document",
        "application/pdf": "document", "application/zip": "archive",
        "application/x-tar": "archive", "application/x-executable": "executable",
        "application/vnd.ms": "document", "application/vnd.openxmlformats": "document",
    }

    def __init__(self, use_mime: bool = True):
        self.use_mime = use_mime
        mimetypes.init()

    def classify(self, path: Path) -> Tuple[str, str]:
        mime_type = None
        if self.use_mime:
            mime_type, _ = mimetypes.guess_type(str(path))
            if mime_type:
                for pattern, category in self.MIME_MAP.items():
                    match = mime_type.startswith(pattern) if "/" not in pattern else mime_type == pattern
                    if match:
                        return category, mime_type
        ext = path.suffix.lower()
        for file_type, extensions in self.TYPE_MAP.items():
            if ext in extensions:
                return file_type, mime_type or "unknown"
        return "other", mime_type or "unknown"


# ── Hasher ───────────────────────────────────────────────────────────────────

class FileHasher:
    def __init__(self, config: Config):
        self.config = config

    def quick_hash(self, path: Path, size: int = 8192) -> Optional[str]:
        try:
            with open(path, "rb") as f:
                return hashlib.sha256(f.read(size)).hexdigest()
        except Exception:
            return None

    def full_hash(self, path: Path) -> Optional[str]:
        try:
            file_size = path.stat().st_size
            if file_size > self.config.large_file_threshold:
                return self._mmap_hash(path)
            return self._stream_hash(path)
        except Exception:
            return None

    def _stream_hash(self, path: Path) -> str:
        hasher = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(self.config.chunk_size), b""):
                hasher.update(chunk)
        return hasher.hexdigest()

    def _mmap_hash(self, path: Path) -> str:
        import mmap
        hasher = hashlib.sha256()
        with open(path, "rb") as f:
            with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                hasher.update(mm)
        return hasher.hexdigest()

    def multi_stage_duplicate_check(self, files: List[Path]) -> Dict[str, List[Path]]:
        # Stage 1 – group by size
        size_groups: Dict[int, List[Path]] = defaultdict(list)
        for f in files:
            try:
                size_groups[f.stat().st_size].append(f)
            except Exception:
                pass

        # Stage 2 – quick hash on same-size candidates
        quick_groups: Dict[str, List[Path]] = defaultdict(list)
        for size, group in size_groups.items():
            if len(group) > 1:
                for f in group:
                    qh = self.quick_hash(f)
                    if qh:
                        quick_groups[qh].append(f)

        # Stage 3 – full hash to confirm
        duplicates: Dict[str, List[Path]] = defaultdict(list)
        for _, group in quick_groups.items():
            if len(group) > 1:
                for f in group:
                    fh = self.full_hash(f)
                    if fh:
                        duplicates[fh].append(f)

        return {h: fs for h, fs in duplicates.items() if len(fs) > 1}


# ── Project Detector ─────────────────────────────────────────────────────────

class ProjectDetector:
    PROJECT_MARKERS = {
        "requirements.txt", "pyproject.toml", "setup.py", "setup.cfg", "Pipfile",
        "poetry.lock", "conda.yaml", "environment.yml",
        "package.json", "yarn.lock", "pnpm-lock.yaml",
        "tsconfig.json", "webpack.config.js", "vite.config.js",
        "pom.xml", "build.gradle", "gradlew",
        "Gemfile", "Rakefile",
        "composer.json",
        "go.mod",
        "Cargo.toml",
        "Makefile", "CMakeLists.txt", "Dockerfile", "docker-compose.yml",
        ".gitlab-ci.yml", ".travis.yml", "Jenkinsfile",
        "README.md", "LICENSE",
    }
    PROJECT_DIRS = {".git", ".svn", ".hg", "node_modules", "vendor",
                    "src", "lib", "tests", ".github", ".gitlab"}
    VENV_INDICATORS = {"pyvenv.cfg", "bin/activate", "Scripts/activate.bat"}

    def __init__(self, config: Config):
        self.config = config

    def is_project_root(self, path: Path) -> Tuple[bool, Optional[str]]:
        try:
            items = list(path.iterdir())
        except (PermissionError, OSError):
            return False, None

        if (path / ".git").is_dir():
            return True, "git"

        if self._is_venv(path):
            return True, "venv"

        for item in items:
            if item.name in self.PROJECT_MARKERS:
                return True, self._detect_type(item.name)
            if item.is_dir() and item.name in self.PROJECT_DIRS:
                return True, item.name

        code_files = sum(1 for i in items if i.suffix in FileClassifier.TYPE_MAP.get("code", set()))
        config_files = sum(1 for i in items if i.suffix in {".json", ".yaml", ".yml", ".toml", ".ini"})
        if code_files >= self.config.min_code_files and config_files >= 1:
            return True, "code-project"

        return False, None

    def _is_venv(self, path: Path) -> bool:
        return any((path / ind).exists() for ind in self.VENV_INDICATORS)

    def _detect_type(self, marker: str) -> str:
        return {
            "package.json": "nodejs", "pyproject.toml": "python",
            "requirements.txt": "python", "Cargo.toml": "rust",
            "go.mod": "go", "pom.xml": "java", "build.gradle": "java",
            "Gemfile": "ruby", "composer.json": "php", "Dockerfile": "docker",
        }.get(marker, "unknown")

    def get_project_size(self, path: Path) -> int:
        total = 0
        for item in path.rglob("*"):
            if item.is_file():
                try:
                    total += item.stat().st_size
                except Exception:
                    pass
        return total


# ── Photo Processor ──────────────────────────────────────────────────────────

class PhotoProcessor:
    def __init__(self):
        self.has_pillow = PILLOW_AVAILABLE

    def get_photo_date(self, path: Path) -> datetime:
        if not self.has_pillow:
            return datetime.fromtimestamp(path.stat().st_mtime)
        try:
            img = Image.open(path)
            exif = img._getexif()
            if exif:
                for field_name in ["DateTimeOriginal", "DateTimeDigitized", "DateTime"]:
                    for tag_id, value in exif.items():
                        if TAGS.get(tag_id) == field_name:
                            try:
                                return datetime.strptime(value, "%Y:%m:%d %H:%M:%S")
                            except Exception:
                                pass
        except Exception:
            pass
        return datetime.fromtimestamp(path.stat().st_mtime)

    def get_camera_model(self, path: Path) -> Optional[str]:
        if not self.has_pillow:
            return None
        try:
            img = Image.open(path)
            exif = img._getexif()
            if exif:
                for tag_id, value in exif.items():
                    if TAGS.get(tag_id) == "Model":
                        return value.strip()
        except Exception:
            pass
        return None


# ── SQLite Database ──────────────────────────────────────────────────────────

class Database:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._init_schema()

    def _init_schema(self):
        c = self.conn.cursor()
        c.executescript("""
                        CREATE TABLE IF NOT EXISTS files
                        (
                            id
                            INTEGER
                            PRIMARY
                            KEY
                            AUTOINCREMENT,
                            path
                            TEXT
                            UNIQUE
                            NOT
                            NULL,
                            hash
                            TEXT,
                            size
                            INTEGER,
                            mime_type
                            TEXT,
                            file_type
                            TEXT,
                            mtime
                            REAL,
                            indexed_at
                            TIMESTAMP
                            DEFAULT
                            CURRENT_TIMESTAMP,
                            processed
                            BOOLEAN
                            DEFAULT
                            0
                        );
                        CREATE TABLE IF NOT EXISTS duplicates
                        (
                            id
                            INTEGER
                            PRIMARY
                            KEY
                            AUTOINCREMENT,
                            hash
                            TEXT
                            NOT
                            NULL,
                            original_path
                            TEXT
                            NOT
                            NULL,
                            duplicate_path
                            TEXT
                            NOT
                            NULL,
                            size
                            INTEGER,
                            detected_at
                            TIMESTAMP
                            DEFAULT
                            CURRENT_TIMESTAMP
                        );
                        CREATE TABLE IF NOT EXISTS projects
                        (
                            id
                            INTEGER
                            PRIMARY
                            KEY
                            AUTOINCREMENT,
                            path
                            TEXT
                            UNIQUE
                            NOT
                            NULL,
                            name
                            TEXT,
                            type
                            TEXT,
                            size
                            INTEGER,
                            detected_at
                            TIMESTAMP
                            DEFAULT
                            CURRENT_TIMESTAMP,
                            processed
                            BOOLEAN
                            DEFAULT
                            0
                        );
                        CREATE TABLE IF NOT EXISTS run_stats
                        (
                            id
                            INTEGER
                            PRIMARY
                            KEY
                            AUTOINCREMENT,
                            run_id
                            TEXT
                            UNIQUE
                            NOT
                            NULL,
                            start_time
                            TEXT,
                            end_time
                            TEXT,
                            files_processed
                            INTEGER,
                            total_size
                            INTEGER,
                            duplicates_found
                            INTEGER,
                            projects_found
                            INTEGER,
                            errors
                            INTEGER
                        );
                        CREATE INDEX IF NOT EXISTS idx_files_hash ON files(hash);
                        CREATE INDEX IF NOT EXISTS idx_files_proc ON files(processed);
                        CREATE INDEX IF NOT EXISTS idx_dupes_hash ON duplicates(hash);
                        CREATE INDEX IF NOT EXISTS idx_projects_proc ON projects(processed);
                        """)
        self.conn.commit()

    def add_file(self, path, hash_val, size, mime_type, file_type, mtime):
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO files (path,hash,size,mime_type,file_type,mtime) VALUES (?,?,?,?,?,?)",
                (path, hash_val, size, mime_type, file_type, mtime)
            )
            self.conn.commit()

    def get_file(self, path: str):
        return self.conn.execute("SELECT * FROM files WHERE path=?", (path,)).fetchone()

    def add_duplicate(self, hash_val, original, duplicate, size):
        with self._lock:
            self.conn.execute(
                "INSERT INTO duplicates (hash,original_path,duplicate_path,size) VALUES (?,?,?,?)",
                (hash_val, original, duplicate, size)
            )
            self.conn.commit()

    def add_project(self, path, name, proj_type, size):
        with self._lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO projects (path,name,type,size) VALUES (?,?,?,?)",
                (path, name, proj_type, size)
            )
            self.conn.commit()

    def mark_processed(self, path: str, table: str = "files"):
        with self._lock:
            self.conn.execute(f"UPDATE {table} SET processed=1 WHERE path=?", (path,))
            self.conn.commit()

    def save_run(self, run_id, stats):
        with self._lock:
            self.conn.execute(
                """INSERT OR REPLACE INTO run_stats
                   (run_id,start_time,end_time,files_processed,total_size,
                    duplicates_found,projects_found,errors)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (run_id,
                 str(stats.get("start_time")), str(stats.get("end_time")),
                 stats.get("files_processed", 0), stats.get("total_size", 0),
                 stats.get("duplicates_found", 0), stats.get("projects_found", 0),
                 stats.get("errors", 0))
            )
            self.conn.commit()

    def get_all_runs(self):
        return self.conn.execute(
            "SELECT * FROM run_stats ORDER BY start_time DESC"
        ).fetchall()

    def purge(self):
        with self._lock:
            self.conn.executescript(
                "DELETE FROM files; DELETE FROM duplicates; "
                "DELETE FROM projects; DELETE FROM run_stats;"
            )
            self.conn.commit()

    def close(self):
        self.conn.close()


# ── Engine ───────────────────────────────────────────────────────────────────

class FileSorterEngine:
    def __init__(self, config: Config, log_cb, progress_cb, status_cb, done_cb):
        self.config = config
        self.log_cb = log_cb
        self.progress_cb = progress_cb
        self.status_cb = status_cb
        self.done_cb = done_cb
        self._cancel = False
        self.run_id = datetime.now().strftime("%Y%m%d_%H%M%S")

        self.classifier = FileClassifier(use_mime=config.detect_mime)
        self.hasher = FileHasher(config)
        self.project_detector = ProjectDetector(config)
        self.photo_processor = PhotoProcessor()
        self.db = Database(config.output / ".sorter.db")

        self.stats: Dict = {
            "start_time": None, "end_time": None,
            "files_processed": 0, "total_size": 0,
            "projects_found": 0, "duplicates_found": 0,
            "errors": 0, "skipped": 0,
            "by_type": defaultdict(int),
        }
        self.seen_hashes: Dict[str, Path] = {}
        self.project_roots: List[Path] = []

    def cancel(self):
        self._cancel = True

    # ── Helpers ──────────────────────────────────────────────────────────────

    def should_ignore(self, path: Path) -> bool:
        for part in path.parts:
            if part in self.config.ignore_patterns:
                return True
        try:
            if self.config.output in path.parents or path == self.config.output:
                return True
        except Exception:
            pass
        return False

    @staticmethod
    def fmt_size(b: int) -> str:
        for unit in ["B", "KB", "MB", "GB", "TB"]:
            if b < 1024.0:
                return f"{b:.1f} {unit}"
            b /= 1024.0
        return f"{b:.1f} PB"

    # ── Run ──────────────────────────────────────────────────────────────────

    def run(self):
        self.stats["start_time"] = datetime.now()
        self.log_cb("Advanced File Sorter v2.0 starting…", "info")
        self.log_cb(f"Source : {self.config.source}", "info")
        self.log_cb(f"Output : {self.config.output}", "info")
        mode = "DRY RUN ⚠️" if self.config.dry_run else ("MOVE" if self.config.move_mode else "COPY")
        self.log_cb(f"Mode   : {mode}", "warning" if self.config.dry_run else "info")
        self.log_cb("─" * 50, "info")

        try:
            self.status_cb("Scanning for projects…")
            self._find_projects()
            if self._cancel:
                return

            self.status_cb("Processing projects…")
            self._process_projects()
            if self._cancel:
                return

            self.status_cb("Scanning files…")
            files = self._scan_files()
            if self._cancel:
                return

            self.status_cb("Processing files…")
            self._process_files(files)

        except Exception as e:
            self.log_cb(f"Fatal error: {e}", "error")
        finally:
            self.stats["end_time"] = datetime.now()
            self.db.save_run(self.run_id, self.stats)
            self.db.close()
            self.done_cb(self.stats)

    # ── Projects ─────────────────────────────────────────────────────────────

    def _find_projects(self):
        visited: Set[Path] = set()

        def scan(directory: Path):
            if self._cancel or directory in visited or self.should_ignore(directory):
                return
            visited.add(directory)
            try:
                is_proj, proj_type = self.project_detector.is_project_root(directory)
                if is_proj:
                    self.project_roots.append(directory)
                    size = self.project_detector.get_project_size(directory)
                    self.db.add_project(str(directory), directory.name, proj_type, size)
                    self.log_cb(f"📁 [{proj_type}] Project: {directory.name} ({self.fmt_size(size)})", "success")
                    return
                for item in directory.iterdir():
                    if item.is_dir():
                        scan(item)
            except (PermissionError, OSError) as e:
                self.log_cb(f"Cannot access {directory}: {e}", "warning")

        scan(self.config.source)
        self.stats["projects_found"] = len(self.project_roots)
        self.log_cb(f"Found {len(self.project_roots)} project(s).", "info")

    def _process_projects(self):
        for project in self.project_roots:
            if self._cancel:
                return
            dest = self.config.output / "projects" / project.name
            counter = 1
            while dest.exists():
                dest = self.config.output / "projects" / f"{project.name}_{counter}"
                counter += 1

            self.log_cb(f"Copying project: {project.name} → projects/{dest.name}", "info")
            if not self.config.dry_run:
                try:
                    if self.config.compress_projects:
                        import tarfile
                        archive = dest.with_suffix(".tar.gz")
                        archive.parent.mkdir(parents=True, exist_ok=True)
                        with tarfile.open(archive, "w:gz") as tar:
                            tar.add(project, arcname=project.name)
                        self.log_cb(f"  Compressed → {archive.name}", "success")
                    else:
                        shutil.copytree(project, dest, dirs_exist_ok=True)
                        self.log_cb(f"  Copied → {dest}", "success")
                except Exception as e:
                    self.log_cb(f"  Project copy failed: {e}", "error")
                    self.stats["errors"] += 1
            else:
                self.log_cb(f"  [DRY RUN] Would copy → {dest}", "warning")

            self.db.mark_processed(str(project), "projects")

    # ── Files ────────────────────────────────────────────────────────────────

    def _scan_files(self) -> List[Path]:
        files = []
        for path in self.config.source.rglob("*"):
            if self._cancel:
                break
            if path.is_file() and not self.should_ignore(path):
                files.append(path)
        self.log_cb(f"Found {len(files)} files.", "info")
        return files

    def _inside_project(self, path: Path) -> bool:
        return any(proj in path.parents for proj in self.project_roots)

    def _process_files(self, files: List[Path]):
        files = [f for f in files if not self._inside_project(f)]
        total = len(files)
        self.log_cb(f"Processing {total} files (excluding project files)…", "info")

        # Multi-stage duplicate detection
        if total > 1:
            self.log_cb("Running duplicate detection…", "info")
            dupes = self.hasher.multi_stage_duplicate_check(files)
            for h, dup_list in dupes.items():
                self.stats["duplicates_found"] += len(dup_list) - 1
                self.seen_hashes[h] = dup_list[0]
                for d in dup_list[1:]:
                    self.db.add_duplicate(h, str(dup_list[0]), str(d), d.stat().st_size)
            if dupes:
                self.log_cb(f"Detected {self.stats['duplicates_found']} duplicate file(s).", "warning")

        # Process with thread pool
        with ThreadPoolExecutor(max_workers=self.config.threads) as executor:
            futures = {executor.submit(self._process_file, f): f for f in files}
            completed = 0
            for future in as_completed(futures):
                if self._cancel:
                    executor.shutdown(wait=False, cancel_futures=True)
                    break
                completed += 1
                self.progress_cb(completed, total)
                try:
                    future.result()
                except Exception as e:
                    self.log_cb(f"Error: {futures[future].name} — {e}", "error")
                    self.stats["errors"] += 1

    def _process_file(self, path: Path):
        try:
            # Resume support
            if self.config.resume:
                rec = self.db.get_file(str(path))
                if rec and rec["processed"]:
                    self.stats["skipped"] += 1
                    return

            size = path.stat().st_size
            mtime = path.stat().st_mtime
            file_type, mime_type = self.classifier.classify(path)
            self.stats["by_type"][file_type] += 1

            file_hash = self.hasher.full_hash(path)
            if not file_hash:
                self.stats["errors"] += 1
                return

            # Destination
            if file_type == "photo":
                dt = self.photo_processor.get_photo_date(path)
                dest_dir = (self.config.output / "photos"
                            / str(dt.year) / f"{dt.month:02}" / f"{dt.day:02}")
            elif file_type == "code":
                dest_dir = self.config.output / "code"
            else:
                try:
                    rel = path.relative_to(self.config.source)
                except ValueError:
                    rel = Path(path.name)
                dest_dir = self.config.output / file_type / rel.parent

            # Handle duplicates
            if file_hash in self.seen_hashes:
                dest_dir = dest_dir / "duplicates"
            else:
                self.seen_hashes[file_hash] = dest_dir / path.name

            dest_path = dest_dir / path.name
            counter = 1
            while dest_path.exists():
                dest_path = dest_dir / f"{path.stem}_{counter}{path.suffix}"
                counter += 1

            if not self.config.dry_run:
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                if self.config.move_mode:
                    shutil.move(str(path), str(dest_path))
                elif self.config.use_hardlinks:
                    try:
                        os.link(path, dest_path)
                    except (OSError, NotImplementedError):
                        shutil.copy2(str(path), str(dest_path))
                else:
                    shutil.copy2(str(path), str(dest_path))
            else:
                self.log_cb(f"  [DRY] {path.name} → {dest_path.relative_to(self.config.output)}", "warning")

            self.stats["files_processed"] += 1
            self.stats["total_size"] += size

            self.db.add_file(str(path), file_hash, size, mime_type, file_type, mtime)
            self.db.mark_processed(str(path))
            self.log_cb(f"  [{file_type:>10}]  {path.name}", "success")

        except Exception as e:
            self.log_cb(f"Error: {path.name} — {e}", "error")
            self.stats["errors"] += 1


# ============================================================================
# GUI COMPONENTS
# ============================================================================

class StatCard(ctk.CTkFrame):
    def __init__(self, parent, label: str, value_color: str, icon=None, **kwargs):
        super().__init__(parent, **kwargs)
        self.configure(corner_radius=12, border_width=1)

        if icon is not None:
            ctk.CTkLabel(self, text="", image=icon).pack(pady=(14, 0))
        else:
            ctk.CTkFrame(self, height=14, fg_color="transparent").pack(pady=(14, 0))
        self.value_lbl = ctk.CTkLabel(self, text="—",
                                      font=("Segoe UI", 22, "bold"),
                                      text_color=value_color)
        self.value_lbl.pack(pady=(2, 0))
        ctk.CTkLabel(self, text=label.upper(),
                     font=("Segoe UI", 10, "bold")).pack(pady=(2, 14))

    def set(self, value: str):
        self.value_lbl.configure(text=value)


class LogPanel(ctk.CTkFrame):
    COLORS = {
        "info": "#4A9EDB",
        "success": "#2FA572",
        "warning": "#E67E22",
        "error": "#E74C3C",
        "muted": "#888888",
    }

    def __init__(self, parent, **kwargs):
        super().__init__(parent, **kwargs)
        self.configure(corner_radius=8, border_width=1)

        # Toolbar
        toolbar = ctk.CTkFrame(self, corner_radius=0, height=34)
        toolbar.pack(fill="x")
        toolbar.pack_propagate(False)
        ctk.CTkLabel(toolbar, text=" ● ● ●  Terminal",
                     font=("Segoe UI", 11)).pack(side="left", padx=10)
        ctk.CTkButton(toolbar, text="Clear", width=52, height=22,
                      font=("Segoe UI", 11),
                      command=self.clear).pack(side="right", padx=8, pady=6)

        # Detect background from CTk theme at runtime
        self._setup_text_widget()

    def _setup_text_widget(self):
        is_dark = ctk.get_appearance_mode().lower() == "dark"
        bg_col = "#1e1e1e" if is_dark else "#f8f8f8"
        fg_col = "#e0e0e0" if is_dark else "#1a1a1a"
        self.text = tk.Text(
            self, wrap="word", bg=bg_col, fg=fg_col,
            font=CODE_FONT, relief="flat", padx=12, pady=10,
            state="disabled", insertbackground=fg_col,
            highlightthickness=0,
        )
        sb = ctk.CTkScrollbar(self, command=self.text.yview, width=10)
        self.text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y", padx=2, pady=2)
        self.text.pack(side="left", fill="both", expand=True)

        for level, color in self.COLORS.items():
            self.text.tag_config(level, foreground=color)
        self.text.tag_config("ts", foreground="#666666")

    def update_theme(self):
        """Call this when appearance mode changes."""
        is_dark = ctk.get_appearance_mode().lower() == "dark"
        bg_col = "#1e1e1e" if is_dark else "#f8f8f8"
        fg_col = "#e0e0e0" if is_dark else "#1a1a1a"
        self.text.configure(bg=bg_col, fg=fg_col, insertbackground=fg_col)

    def log(self, message: str, level: str = "info"):
        self.text.configure(state="normal")
        ts = datetime.now().strftime("%H:%M:%S")
        self.text.insert("end", f"[{ts}] ", "ts")
        self.text.insert("end", f"{message}\n", level)
        self.text.see("end")
        self.text.configure(state="disabled")

    def clear(self):
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")


class TypesPanel(ctk.CTkScrollableFrame):
    TYPE_ICONS = {
        "photo": "🖼", "video": "🎬", "audio": "🎵", "document": "📄",
        "code": "💻", "archive": "📦", "executable": "⚙", "ebook": "📚",
        "fonts": "🔤", "3d": "🧊", "cad": "📐", "database": "🗄",
        "design": "🎨", "other": "📁",
    }
    TYPE_COLORS = {
        "photo": "#3B8ED0",
        "video": "#E74C3C",
        "audio": "#E91E8C",
        "document": "#2FA572",
        "code": "#9B59B6",
        "archive": "#E67E22",
        "executable": "#F39C12",
        "ebook": "#1ABC9C",
        "fonts": "#8E44AD",
        "3d": "#2980B9",
        "cad": "#16A085",
        "database": "#27AE60",
        "design": "#E91E8C",
        "other": "#7F8C8D",
    }

    def __init__(self, parent, **kwargs):
        super().__init__(parent, **kwargs)
        self.configure(fg_color="transparent")
        self._show_placeholder()

    def _show_placeholder(self):
        for w in self.winfo_children():
            w.destroy()
        ctk.CTkLabel(self, text="Run the sorter to see\nfile type breakdown",
                     font=UI_FONT, ).pack(pady=30)

    def render(self, by_type: dict):
        for w in self.winfo_children():
            w.destroy()
        if not by_type:
            self._show_placeholder()
            return

        total = sum(by_type.values())
        for ftype, count in sorted(by_type.items(), key=lambda x: x[1], reverse=True):
            pct = count / total
            icon = self.TYPE_ICONS.get(ftype, "📁")
            color = self.TYPE_COLORS.get(ftype, "#7F8C8D")

            row = ctk.CTkFrame(self, fg_color="transparent")
            row.pack(fill="x", pady=3)

            ctk.CTkLabel(row, text=f"{icon} {ftype}", width=115, anchor="w",
                         font=UI_FONT_SM).pack(side="left")

            bg = ctk.CTkFrame(row, height=14, corner_radius=5)
            bg.pack(side="left", fill="x", expand=True, padx=6)
            bg.pack_propagate(False)
            ctk.CTkFrame(bg, fg_color=color, height=14,
                         corner_radius=5).place(relx=0, rely=0, relwidth=max(pct, 0.004), relheight=1)

            ctk.CTkLabel(row, text=f"{count:,}", width=52, anchor="e",
                         font=("Inter", 11, "bold"), text_color=color).pack(side="left")
            ctk.CTkLabel(row, text=f"{pct * 100:.1f}%", width=44, anchor="e",
                         font=UI_FONT_SM).pack(side="left")


class HistoryPanel(ctk.CTkScrollableFrame):
    def __init__(self, parent, **kwargs):
        super().__init__(parent, **kwargs)
        self.configure(fg_color="transparent")
        self._placeholder()

    def _placeholder(self):
        for w in self.winfo_children():
            w.destroy()
        ctk.CTkLabel(self, text="No history yet.\nComplete a sort to see past runs.",
                     font=UI_FONT, ).pack(pady=30)

    def render(self, rows):
        for w in self.winfo_children():
            w.destroy()
        if not rows:
            self._placeholder()
            return

        for row in rows:
            card = ctk.CTkFrame(self, corner_radius=8, border_width=1)
            card.pack(fill="x", pady=4, padx=2)

            top = ctk.CTkFrame(card, fg_color="transparent")
            top.pack(fill="x", padx=12, pady=(8, 2))
            ctk.CTkLabel(top, text=f" {row['run_id']}",
                         font=UI_FONT_BOLD).pack(side="left")
            ctk.CTkLabel(top, text=f"{row['files_processed']:,} files",
                         font=UI_FONT_SM).pack(side="right")

            bot = ctk.CTkFrame(card, fg_color="transparent")
            bot.pack(fill="x", padx=12, pady=(0, 8))
            size_mb = (row["total_size"] or 0) / (1024 * 1024)
            ctk.CTkLabel(bot, text=f"Size: {size_mb:.1f} MB  |  "
                                   f"Dupes: {row['duplicates_found']}  |  "
                                   f"Errors: {row['errors']}",
                         font=UI_FONT_SM).pack(side="left")


# ============================================================================
# MAIN APPLICATION
# ============================================================================

NAV_ITEMS = ["Dashboard", "Settings", "History"]


class FileSorterApp(ctk.CTk):

    def __init__(self):
        super().__init__()
        self.title("Advanced File Sorter  v2.0")
        self.geometry("1250x820")
        self.minsize(960, 660)
        # fg_color left to CTk theme default

        # State
        self._engine: Optional[FileSorterEngine] = None
        self._running: bool = False
        self._msg_queue: queue.Queue = queue.Queue()
        self._active_page: str = "Dashboard"
        self._pages: Dict[str, ctk.CTkFrame] = {}

        # Vars
        self.source_var = tk.StringVar()
        self.output_var = tk.StringVar()
        self.dry_run_var = tk.BooleanVar(value=False)
        self.move_mode_var = tk.BooleanVar(value=False)
        self.hardlinks_var = tk.BooleanVar(value=False)
        self.compress_var = tk.BooleanVar(value=False)
        self.mime_var = tk.BooleanVar(value=True)
        self.resume_var = tk.BooleanVar(value=True)
        self.threads_var = tk.StringVar(value="4")
        self.min_code_var = tk.StringVar(value="3")
        self.theme_var = tk.StringVar(value="Dark")

        self._load_icons()
        self._build_layout()
        self._poll_queue()

    # ── Icon loader ───────────────────────────────────────────────────────────

    def _load_icons(self):
        """Pre-load all PNG icons from assets/ directory."""
        self.ico = {
            # Sidebar / nav
            "dashboard": _load_icon("layout-dashboard.png", (16, 16)),
            "settings": _load_icon("settings.png", (16, 16)),
            "history": _load_icon("database.png", (16, 16)),
            # Path row
            "folder_in": _load_icon("folder-input.png", (16, 16)),
            "folder_out": _load_icon("folder-output.png", (16, 16)),
            # Buttons
            "play": _load_icon("play.png", (16, 16)),
            "cancel": _load_icon("loader-circle.png", (16, 16)),
            # Stat cards
            "file": _load_icon("file-text.png", (22, 22)),
            "copy": _load_icon("copy.png", (22, 22)),
            # Cards
            "card_source": _load_icon("folder-input.png", (15, 15)),
            "card_db": _load_icon("database.png", (15, 15)),
            "card_play": _load_icon("play.png", (15, 15)),
            "card_set": _load_icon("settings.png", (15, 15)),
        }

    def _on_theme_change(self, mode: str):
        ctk.set_appearance_mode(mode)
        # Update log panel text widget colors
        if hasattr(self, "log_panel"):
            self.log_panel.update_theme()

    # ── Layout skeleton ───────────────────────────────────────────────────────

    def _build_layout(self):
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._build_sidebar()

        # Content area
        self.content = ctk.CTkFrame(self, corner_radius=0)
        self.content.grid(row=0, column=1, sticky="nsew")
        self.content.grid_columnconfigure(0, weight=1)
        self.content.grid_rowconfigure(0, weight=1)

        for name, builder in [
            ("Dashboard", self._build_dashboard),
            ("Settings", self._build_settings),
            ("History", self._build_history),
        ]:
            page = ctk.CTkFrame(self.content, fg_color="transparent")
            page.grid(row=0, column=0, sticky="nsew")
            builder(page)
            self._pages[name] = page

        self._show_page("Dashboard")

    # ── Sidebar ───────────────────────────────────────────────────────────────

    def _build_sidebar(self):
        sb = ctk.CTkFrame(self, width=230, corner_radius=0, border_width=0)
        sb.grid(row=0, column=0, sticky="nsew")
        sb.grid_propagate(False)
        sb.grid_rowconfigure(20, weight=1)

        # Brand
        brand = ctk.CTkFrame(sb, fg_color="transparent", height=70)
        brand.pack(fill="x")
        brand.pack_propagate(False)
        brand_ico = _load_icon("layout-dashboard.png", (22, 22))
        ctk.CTkLabel(brand, text=" FileSorter",
                     image=brand_ico, compound="left",
                     font=TITLE_FONT, text_color=PRIMARY).pack(padx=20, pady=22, anchor="w")

        ctk.CTkFrame(sb, height=1).pack(fill="x", padx=14)

        # Nav buttons
        self._nav_btns: Dict[str, ctk.CTkButton] = {}
        nav_icon_keys = {"Dashboard": "dashboard", "Settings": "settings", "History": "history"}
        for name in NAV_ITEMS:
            ico = self.ico.get(nav_icon_keys[name])
            btn = ctk.CTkButton(
                sb,
                text=f"  {name}",
                image=ico,
                compound="left",
                font=UI_FONT, anchor="w", height=42,
                fg_color="transparent",
                corner_radius=8,
                command=lambda n=name: self._show_page(n),
            )
            btn.pack(fill="x", padx=10, pady=3)
            self._nav_btns[name] = btn

        # Bottom: theme
        ctk.CTkFrame(sb, height=1).pack(fill="x", padx=14, side="bottom", pady=8)
        theme_row = ctk.CTkFrame(sb, fg_color="transparent")
        theme_row.pack(fill="x", padx=14, side="bottom", pady=4)
        ctk.CTkLabel(theme_row, text="Theme", font=UI_FONT_SM,
                     ).pack(side="left")
        ctk.CTkOptionMenu(
            theme_row, values=["Dark", "Light", "System"],
            variable=self.theme_var, width=90,

            font=UI_FONT_SM,
            command=self._on_theme_change,
        ).pack(side="right")

    def _show_page(self, name: str):
        self._active_page = name
        for n, page in self._pages.items():
            page.grid() if n == name else page.grid_remove()
        for n, btn in self._nav_btns.items():
            if n == name:
                btn.configure(fg_color=PRIMARY, text_color="white")
            else:
                btn.configure(fg_color="transparent", text_color="gray")

    # ── Dashboard page ────────────────────────────────────────────────────────

    def _build_dashboard(self, parent: ctk.CTkFrame):
        parent.grid_columnconfigure(0, weight=3)
        parent.grid_columnconfigure(1, weight=2)
        parent.grid_rowconfigure(2, weight=1)

        # ─ Path row ─────────────────────────────────────────────────────────
        path_card = self._card(parent, "  Source & Destination", icon=self.ico.get("card_source"))
        path_card.grid(row=0, column=0, columnspan=2, sticky="ew",
                       padx=20, pady=(20, 0))
        self._path_row(path_card, "Source folder", self.source_var,
                       lambda: self._browse(self.source_var), icon=self.ico.get("folder_in"))
        self._path_row(path_card, "Output folder", self.output_var,
                       lambda: self._browse(self.output_var), icon=self.ico.get("folder_out"))

        # ─ Stat cards ────────────────────────────────────────────────────────
        stats_row = ctk.CTkFrame(parent, fg_color="transparent")  # keep transparent
        stats_row.grid(row=1, column=0, columnspan=2, sticky="ew",
                       padx=20, pady=12)
        for i in range(4):
            stats_row.columnconfigure(i, weight=1)

        self.stat_files = StatCard(stats_row, "Processed", PRIMARY, icon=self.ico.get("file"))
        self.stat_size = StatCard(stats_row, "Data Size", ACCENT_GREEN, icon=self.ico.get("copy"))
        self.stat_dupes = StatCard(stats_row, "Duplicates", ACCENT_YELLOW, icon=self.ico.get("copy"))
        self.stat_errs = StatCard(stats_row, "Errors", ACCENT_RED, icon=self.ico.get("file"))
        for i, card in enumerate([self.stat_files, self.stat_size,
                                  self.stat_dupes, self.stat_errs]):
            card.grid(row=0, column=i, sticky="nsew", padx=5)

        # ─ Left column: progress + log ───────────────────────────────────────
        left = ctk.CTkFrame(parent, fg_color="transparent")
        left.grid(row=2, column=0, sticky="nsew", padx=(20, 6), pady=(0, 20))
        left.grid_rowconfigure(1, weight=1)
        left.grid_columnconfigure(0, weight=1)

        prog_card = self._card(left, "  Progress", icon=self.ico.get("card_play"))
        prog_card.grid(row=0, column=0, sticky="ew", pady=(0, 10))

        self.status_lbl = ctk.CTkLabel(prog_card, text="Ready",
                                       font=UI_FONT, anchor="w")
        self.status_lbl.pack(fill="x", padx=14, pady=(6, 2))

        self.progress_bar = ctk.CTkProgressBar(prog_card, height=12, corner_radius=6,
                                               progress_color=PRIMARY)
        self.progress_bar.pack(fill="x", padx=14, pady=(0, 4))
        self.progress_bar.set(0)

        self.pct_lbl = ctk.CTkLabel(prog_card, text="0%", font=UI_FONT_SM)
        self.pct_lbl.pack(anchor="e", padx=14, pady=(0, 6))

        # Buttons
        btn_row = ctk.CTkFrame(prog_card, fg_color="transparent")
        btn_row.pack(fill="x", padx=14, pady=(0, 14))
        btn_row.columnconfigure(0, weight=1)
        btn_row.columnconfigure(1, weight=1)

        self.btn_start = ctk.CTkButton(
            btn_row, text="  Start Sorting",
            image=self.ico.get("play"), compound="left",
            font=UI_FONT_BOLD, height=42, corner_radius=8,
            fg_color=ACCENT_GREEN, hover_color="#7DC98A",
            text_color="white", command=self._start,
        )
        self.btn_start.grid(row=0, column=0, sticky="ew", padx=(0, 5))

        self.btn_cancel = ctk.CTkButton(
            btn_row, text="  Cancel",
            image=self.ico.get("cancel"), compound="left",
            font=UI_FONT_BOLD, height=42, corner_radius=8,
            state="disabled",
            command=self._cancel,
        )
        self.btn_cancel.grid(row=0, column=1, sticky="ew", padx=(5, 0))

        # Log
        self.log_panel = LogPanel(left)
        self.log_panel.grid(row=1, column=0, sticky="nsew")

        # ─ Right column: type chart ───────────────────────────────────────────
        right = ctk.CTkFrame(parent, fg_color="transparent")
        right.grid(row=2, column=1, sticky="nsew", padx=(6, 20), pady=(0, 20))

        types_card = self._card(right, "  Files by Type", icon=self.ico.get("file"))
        types_card.pack(fill="both", expand=True)

        self.types_panel = TypesPanel(types_card, fg_color="transparent")
        self.types_panel.pack(fill="both", expand=True, padx=10, pady=(0, 10))

    # ── Settings page ─────────────────────────────────────────────────────────

    def _build_settings(self, parent: ctk.CTkFrame):
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(0, weight=1)  # FIX: allow vertical expand
        sv = ctk.CTkScrollableFrame(parent, fg_color="transparent")
        sv.grid(row=0, column=0, sticky="nsew", padx=20, pady=20)
        sv.grid_columnconfigure(0, weight=1)

        # Operation mode
        op_card = self._card(sv, "  Operation Mode", icon=self.ico.get("card_set"))
        op_card.grid(row=0, column=0, sticky="ew", pady=(0, 12))

        checks = [
            ("Dry run (preview only, no files touched)", self.dry_run_var, ACCENT_YELLOW),
            ("Move files (delete originals after copy)", self.move_mode_var, ACCENT_RED),
            ("Use hardlinks (same filesystem only)", self.hardlinks_var, PRIMARY),
            ("Compress projects as .tar.gz archives", self.compress_var, "#9B59B6"),
            ("MIME-type detection (more accurate classification)", self.mime_var, ACCENT_GREEN),
            ("Resume interrupted runs (skip already-processed)", self.resume_var, "#1ABC9C"),
        ]
        chk_grid = ctk.CTkFrame(op_card, fg_color="transparent")
        chk_grid.pack(fill="x", padx=8, pady=(4, 10))
        chk_grid.columnconfigure(0, weight=1)
        chk_grid.columnconfigure(1, weight=1)
        for i, (text, var, color) in enumerate(checks):
            r, col = divmod(i, 2)
            cb = ctk.CTkCheckBox(chk_grid, text=text, variable=var,
                                 font=UI_FONT,
                                 fg_color=color, hover_color=color,
                                 corner_radius=4)
            cb.grid(row=r, column=col, sticky="w", padx=16, pady=6)

        # Performance
        perf_card = self._card(sv, "  Performance", icon=self.ico.get("card_play"))
        perf_card.grid(row=1, column=0, sticky="ew", pady=(0, 12))

        perf_inner = ctk.CTkFrame(perf_card, fg_color="transparent")
        perf_inner.pack(fill="x", padx=16, pady=10)

        for label, var, tip in [
            ("Worker Threads", self.threads_var, "Number of parallel file-processing threads"),
            ("Min Code Files", self.min_code_var, "Min source files needed to detect a project"),
        ]:
            row_f = ctk.CTkFrame(perf_inner, fg_color="transparent")
            row_f.pack(fill="x", pady=4)
            ctk.CTkLabel(row_f, text=label, width=160, anchor="w",
                         font=UI_FONT).pack(side="left")
            ctk.CTkEntry(row_f, textvariable=var, width=70, height=32,
                         font=CODE_FONT).pack(side="left", padx=8)
            ctk.CTkLabel(row_f, text=tip, font=UI_FONT_SM).pack(side="left", padx=4)

        # Ignore patterns info
        info_card = self._card(sv, "  Default Ignore Patterns", icon=self.ico.get("card_db"))
        info_card.grid(row=2, column=0, sticky="ew", pady=(0, 12))
        patterns = ", ".join(sorted([
            "__pycache__", ".pytest_cache", "node_modules", ".next", "dist", "build",
            ".gradle", "venv", ".venv", ".DS_Store", "desktop.ini",
        ]))
        ctk.CTkLabel(info_card, text=patterns, font=UI_FONT_SM,
                     wraplength=700, justify="left",
                     anchor="w").pack(fill="x", padx=16, pady=10)

    # ── History page ──────────────────────────────────────────────────────────

    def _build_history(self, parent: ctk.CTkFrame):
        parent.grid_columnconfigure(0, weight=1)
        parent.grid_rowconfigure(1, weight=1)

        # Header row with refresh + purge
        hdr = ctk.CTkFrame(parent, fg_color="transparent")
        hdr.grid(row=0, column=0, sticky="ew", padx=20, pady=(20, 8))
        hist_ico = _load_icon("database.png", (16, 16))
        ctk.CTkLabel(hdr, text=" Run History", image=hist_ico, compound="left",
                     font=("Inter", 16, "bold")).pack(side="left")
        purge_ico = _load_icon("loader-circle.png", (14, 14))
        ctk.CTkButton(hdr, text=" Purge DB", image=purge_ico, compound="left", width=100, height=32,
                      font=UI_FONT_SM,
                      command=self._purge_db).pack(side="right")
        ref_ico = _load_icon("loader-circle.png", (14, 14))
        ctk.CTkButton(hdr, text=" Refresh", image=ref_ico, compound="left", width=90, height=32,
                      font=UI_FONT_SM,
                      command=self._refresh_history).pack(side="right", padx=8)

        self.history_panel = HistoryPanel(parent, fg_color="transparent")
        self.history_panel.grid(row=1, column=0, sticky="nsew", padx=20, pady=(0, 20))

    # ── Shared helpers ────────────────────────────────────────────────────────

    def _card(self, parent, title: str, icon=None) -> ctk.CTkFrame:
        frame = ctk.CTkFrame(parent, corner_radius=12, border_width=1)
        ctk.CTkLabel(frame, text=title, image=icon,
                     compound="left" if icon else "none",
                     font=UI_FONT_BOLD, anchor="w"
                     ).pack(fill="x", padx=14, pady=(12, 6))
        ctk.CTkFrame(frame, height=1).pack(fill="x", padx=10)
        return frame

    def _path_row(self, parent, label: str, var: tk.StringVar, cmd, icon=None):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=14, pady=8)
        ctk.CTkLabel(row, text=label, image=icon, compound="left" if icon else "none",
                     width=130, anchor="w",
                     font=UI_FONT, ).pack(side="left")
        ctk.CTkEntry(row, textvariable=var, height=34, font=CODE_FONT,
                     placeholder_text="Click Browse…"
                     ).pack(side="left", fill="x", expand=True, padx=(0, 8))
        ctk.CTkButton(row, text="Browse", width=80, height=34,
                      font=UI_FONT,
                      command=cmd).pack(side="left")

    def _browse(self, var: tk.StringVar):
        path = filedialog.askdirectory(title="Select folder")
        if path:
            var.set(path)

    # ── Queue polling ─────────────────────────────────────────────────────────

    def _poll_queue(self):
        try:
            while True:
                msg = self._msg_queue.get_nowait()
                kind = msg["kind"]
                if kind == "log":
                    self.log_panel.log(msg["text"], msg["level"])
                elif kind == "progress":
                    c, t = msg["current"], msg["total"]
                    pct = c / t if t else 0
                    self.progress_bar.set(pct)
                    self.pct_lbl.configure(text=f"{int(pct * 100)}%  ({c:,} / {t:,})")
                elif kind == "status":
                    self.status_lbl.configure(text=msg["text"])
                elif kind == "done":
                    self._on_done(msg["stats"])
        except queue.Empty:
            pass
        self.after(80, self._poll_queue)

    def _cb_log(self, text, level="info"):
        self._msg_queue.put({"kind": "log", "text": text, "level": level})

    def _cb_progress(self, current, total):
        self._msg_queue.put({"kind": "progress", "current": current, "total": total})

    def _cb_status(self, text):
        self._msg_queue.put({"kind": "status", "text": text})

    def _cb_done(self, stats):
        self._msg_queue.put({"kind": "done", "stats": stats})

    # ── Run control ───────────────────────────────────────────────────────────

    def _start(self):
        src = self.source_var.get().strip()
        out = self.output_var.get().strip()

        if not src or not out:
            messagebox.showerror("Missing paths", "Please set both source and output folders.")
            return
        if not Path(src).is_dir():
            messagebox.showerror("Invalid source", f"Source does not exist:\n{src}")
            return
        try:
            threads = int(self.threads_var.get())
            min_code = int(self.min_code_var.get())
        except ValueError:
            messagebox.showerror("Invalid settings", "Threads and min code files must be integers.")
            return

        Path(out).mkdir(parents=True, exist_ok=True)

        config = Config(
            source=Path(src), output=Path(out),
            dry_run=self.dry_run_var.get(),
            move_mode=self.move_mode_var.get(),
            use_hardlinks=self.hardlinks_var.get(),
            compress_projects=self.compress_var.get(),
            detect_mime=self.mime_var.get(),
            resume=self.resume_var.get(),
            threads=threads,
            min_code_files=min_code,
        )

        # Reset UI
        self.log_panel.clear()
        self.progress_bar.set(0)
        self.progress_bar.configure(progress_color=PRIMARY)  # accent only
        self.pct_lbl.configure(text="0%")
        self.status_lbl.configure(text="Starting…")
        for card in [self.stat_files, self.stat_size, self.stat_dupes, self.stat_errs]:
            card.set("—")
        self.types_panel._show_placeholder()
        self._running = True
        self.btn_start.configure(state="disabled")
        self.btn_cancel.configure(state="normal")

        self._engine = FileSorterEngine(
            config,
            log_cb=self._cb_log,
            progress_cb=self._cb_progress,
            status_cb=self._cb_status,
            done_cb=self._cb_done,
        )
        threading.Thread(target=self._engine.run, daemon=True).start()
        self._show_page("Dashboard")

    def _cancel(self):
        if self._engine:
            self._engine.cancel()
        self.btn_cancel.configure(state="disabled")
        self.status_lbl.configure(text="Cancelling…")

    def _on_done(self, stats: dict):
        self._running = False
        self.btn_start.configure(state="normal")
        self.btn_cancel.configure(state="disabled")

        self.progress_bar.set(1)
        self.progress_bar.configure(progress_color=ACCENT_GREEN)
        self.pct_lbl.configure(text="100%")

        dur = (stats["end_time"] - stats["start_time"]).total_seconds()
        self.status_lbl.configure(
            text=f"Done in {dur:.1f}s  ·  {stats['files_processed']:,} files"
        )

        self.stat_files.set(f"{stats['files_processed']:,}")
        self.stat_size.set(self._fmt(stats["total_size"]))
        self.stat_dupes.set(str(stats["duplicates_found"]))
        self.stat_errs.set(str(stats["errors"]))

        self.log_panel.log(
            f"✓ Finished in {dur:.1f}s — "
            f"{stats['files_processed']:,} files, "
            f"{stats['projects_found']} projects, "
            f"{stats['duplicates_found']} dupes, "
            f"{stats['errors']} errors",
            "success",
        )
        self.types_panel.render(dict(stats["by_type"]))
        self._refresh_history()

    # ── History helpers ───────────────────────────────────────────────────────

    def _refresh_history(self):
        out = self.output_var.get().strip()
        if not out:
            return
        db_path = Path(out) / ".sorter.db"
        if not db_path.exists():
            return
        try:
            db = Database(db_path)
            rows = db.get_all_runs()
            db.close()
            self.history_panel.render(rows)
        except Exception as e:
            self.log_panel.log(f"History load failed: {e}", "error")

    def _purge_db(self):
        out = self.output_var.get().strip()
        if not out:
            messagebox.showwarning("No output", "Set an output folder first.")
            return
        db_path = Path(out) / ".sorter.db"
        if not db_path.exists():
            messagebox.showinfo("Not found", "No database found in the output folder.")
            return
        if messagebox.askyesno("Purge database",
                               f"Delete all tracking data at:\n{db_path}\n\nThis cannot be undone."):
            try:
                db = Database(db_path)
                db.purge()
                db.close()
                self.history_panel._placeholder()
                messagebox.showinfo("Done", "Database purged successfully.")
            except Exception as e:
                messagebox.showerror("Error", str(e))

    @staticmethod
    def _fmt(b: int) -> str:
        for unit in ["B", "KB", "MB", "GB", "TB"]:
            if b < 1024.0:
                return f"{b:.1f} {unit}"
            b /= 1024.0
        return f"{b:.1f} PB"


# ============================================================================
# ENTRY POINT
# ============================================================================

if __name__ == "__main__":
    app = FileSorterApp()
    app.mainloop()
