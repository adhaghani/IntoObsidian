from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from urllib.parse import quote

from .models import ModelError, ocr, summarize

LANGUAGES = ("Source language", "English", "Bahasa Melayu")
KINDS = {".pdf", ".md", ".txt"}
MAX_UPLOAD = 50 * 1024 * 1024
PENDING = "<!-- intoobsidian:pending -->\nSummary pending.\n<!-- /intoobsidian:pending -->"
CHUNK_WORDS = 145
NOTE_TEXT = "Extracted text"
ATTACHMENTS = "Attachments"
RESEARCH_INBOX = "IntoObsidian/Research Inbox.base"
AGENT_RESEARCH_COLLECTION = "Agent-Research"
AGENT_RESEARCH = f"IntoObsidian/{AGENT_RESEARCH_COLLECTION}"


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        temp_path = Path(temporary.name)
        temporary.write(data)
    try:
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def write_text(path, text):
    atomic_write(path, text.encode("utf-8"))


def slug(value, fallback):
    value = re.sub(r"[^\w -]+", "-", value, flags=re.UNICODE)
    value = re.sub(r"[\s-]+", "-", value).strip("-_")[:65]
    reserved = r"CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³]"
    return value if value and not re.fullmatch(reserved, value, re.IGNORECASE) else fallback


def safe_path(root, relative):
    candidate = root / relative
    if not candidate.resolve().is_relative_to(root):
        raise ValueError("Path must stay within the selected vault")
    return candidate


def link(start, target, anchor=None):
    relative = Path(os.path.relpath(target, start.parent)).as_posix()
    return quote(relative, safe="/") + ("#" + quote(anchor, safe="=") if anchor else "")


def plain(value):
    return re.sub(r"[\r\n]+", " ", value).replace("<", "&lt;").replace(">", "&gt;")


def markdown_escape(value):
    return re.sub(r"([\\\x60*_\[\]#|])", r"\\\1", plain(value))


def read_text(path):
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def sections(text):
    heading = "Beginning"
    lines = []
    fence = None
    frontmatter = text.startswith("---\n")
    for index, line in enumerate(text.splitlines()):
        if frontmatter:
            if index and line in {"---", "..."}:
                frontmatter = False
            continue
        delimiter = re.match(r" {0,3}(\x60{3,}|~{3,})", line)
        if delimiter:
            mark = delimiter[1]
            if fence is None:
                fence = mark
            elif mark.startswith(fence):
                fence = None
        match = re.match(r"^ {0,3}#{1,6} +(.+?) *#* *$", line) if fence is None and not delimiter else None
        if match:
            passage = "\n".join(lines).strip()
            if passage:
                yield heading, passage
            heading = match[1]
            lines = []
        else:
            lines.append(line)
    passage = "\n".join(lines).strip()
    if passage:
        yield heading, passage


def extract_sections(path):
    text = read_text(path).replace("\r\n", "\n").replace("\r", "\n")
    units = list(sections(text)) if path.suffix == ".md" else [("Full text", text.strip())]
    result = []
    for index, (label, text) in enumerate(units, start=1):
        if text:
            result.append({"anchor": f"Section {index}", "label": label, "text": text, "page": None})
    return result


def passages(text):
    words = list(re.finditer(r"\S+", text))
    for start in range(0, len(words), CHUNK_WORDS - 20):
        end = min(len(words), start + CHUNK_WORDS)
        yield text[words[start].start():words[end - 1].end()]
        if end == len(words):
            break


def summary_batches(units):
    batch = []
    size = 0
    for unit in units:
        text = unit["text"]
        for start in range(0, len(text), 3900):
            piece = text[start:start + 3900].strip()
            if not piece:
                continue
            if batch and size + len(piece) > 5500:
                yield batch
                batch, size = [], 0
            batch.append({"id": len(batch) + 1, "anchor": unit["anchor"], "text": piece})
            size += len(piece)
    if batch:
        yield batch


def research_properties(row):
    return (
        "---\nintoobsidian: true\nreviewed: false\n"
        f"document: {json.dumps(row['name'], ensure_ascii=False)}\n"
        f"collection: {json.dumps(row['collection'], ensure_ascii=False)}\n"
        f"imported: {row['created'][:10]}\n"
        f"source: {json.dumps('[[' + row['source'] + ']]', ensure_ascii=False)}\n"
        "---\n"
    )


class Vault:
    def __init__(self, config, *, readonly=False):
        root = config.get("vault") or "test-vault"
        self.root = Path(root).expanduser().resolve()
        self.config = config
        self.data = Path(config.get("state") or ".intoobsidian").expanduser().resolve()
        self.db = self.data / (hashlib.sha256(os.fsencode(os.path.normcase(self.root))).hexdigest()[:20] + ".sqlite3")
        self.readonly = readonly
        if readonly:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        self.data.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS imports (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, collection TEXT NOT NULL,
                    language TEXT NOT NULL, note TEXT NOT NULL, source TEXT NOT NULL, extracted TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued', errors TEXT NOT NULL DEFAULT '[]',
                    units TEXT NOT NULL DEFAULT '[]', brief TEXT NOT NULL DEFAULT '{}', created TEXT NOT NULL
                        DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                    supersedes TEXT UNIQUE REFERENCES imports(id)
                );
                CREATE TABLE IF NOT EXISTS vectors (
                    key TEXT PRIMARY KEY, vector TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS embedding_passages (
                    key TEXT PRIMARY KEY, spans TEXT NOT NULL
                );
            """)
            db.execute("BEGIN IMMEDIATE")
            columns = {column["name"] for column in db.execute("PRAGMA table_info(imports)")}
            if "progress" not in columns:
                db.execute("ALTER TABLE imports ADD COLUMN progress TEXT")

    @contextmanager
    def connection(self):
        uri = self.readonly
        path = self.db.as_uri() + "?mode=ro" if uri else self.db
        db = sqlite3.connect(path, uri=uri, timeout=12)
        try:
            with db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                yield db
        finally:
            db.close()

    def path(self, relative):
        return safe_path(self.root, relative)

    def enqueue(self, filename, data, collection, language):
        filename = filename.replace("\\", "/").rsplit("/", 1)[-1]
        suffix = Path(filename).suffix.lower()
        if suffix not in KINDS:
            raise ValueError("Choose a PDF, Markdown or plain-text file")
        if not data or len(data) > MAX_UPLOAD:
            raise ValueError("File must be between 1 byte and 50 MB")
        if language not in LANGUAGES:
            raise ValueError("Unknown note language")
        collection = slug(collection, "Inbox")
        if collection.casefold() in {NOTE_TEXT.replace(" ", "-").casefold(), ATTACHMENTS.casefold()}:
            raise ValueError("Choose a different collection name")
        digest = hashlib.sha256(data).hexdigest()
        stem = f"{slug(Path(filename).stem, 'Document')}--{digest[:16]}"
        note = f"IntoObsidian/{collection}/{stem}.md"
        source = f"IntoObsidian/{ATTACHMENTS}/{stem}{suffix}"
        extracted = f"IntoObsidian/{NOTE_TEXT}/{stem}.md"
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            duplicate = db.execute("SELECT id FROM imports WHERE id=?", (digest,)).fetchone()
            if duplicate:
                return {"id": digest, "duplicate": True}
            source_path = self.path(source)
            if self.path(note).exists() or self.path(extracted).exists():
                raise ValueError("An existing vault file uses this import's name")
            if source_path.exists() and hashlib.sha256(source_path.read_bytes()).hexdigest() != digest:
                raise ValueError("An existing attachment uses this import's name")
            atomic_write(source_path, data)
            db.execute(
                "INSERT INTO imports(id,name,collection,language,note,source,extracted) VALUES (?,?,?,?,?,?,?)",
                (digest, filename, collection, language, note, source, extracted),
            )
        return {"id": digest, "duplicate": False}

    def list(self):
        if not self.db.exists():
            return []
        with self.connection() as db:
            rows = db.execute("""
                SELECT id,name,collection,language,note,source,extracted,status,errors,supersedes,created
                FROM imports ORDER BY rowid DESC
            """).fetchall()
        return [{**row, "errors": json.loads(row["errors"])} for row in rows]

    def import_status(self, key):
        if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key) or not self.db.exists():
            raise ValueError("Unknown import ID")
        with self.connection() as db:
            row = db.execute("SELECT id,name,note,source,status,errors FROM imports WHERE id=?", (key,)).fetchone()
        if row is None:
            raise ValueError("Unknown import ID")
        return {**row, "errors": json.loads(row["errors"])}

    def retry(self, key):
        with self.connection() as db:
            changed = db.execute("UPDATE imports SET status='queued' WHERE id=? AND status IN ('partial','failed')", (key,))
            return changed.rowcount > 0

    def retry_all(self):
        with self.connection() as db:
            return db.execute("UPDATE imports SET status='queued' WHERE status IN ('partial','failed')").rowcount

    def queue(self, query, collection, status, sort, page, limit=20):
        conditions = []
        values = []
        for term in query.split()[:12]:
            conditions.append("(instr(lower(name), lower(?)) OR instr(lower(collection), lower(?)))")
            values.extend((term, term))
        if collection:
            conditions.append("collection=?")
            values.append(collection)
        if status == "attention":
            conditions.append("status IN ('partial','failed')")
        elif status in {"queued", "processing", "ready"}:
            conditions.append("status=?")
            values.append(status)
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        order = {"oldest": "rowid", "name": "name COLLATE NOCASE, rowid DESC"}.get(sort, "rowid DESC")
        with self.connection() as db:
            db.execute("BEGIN")
            counts = dict(db.execute("SELECT status, count(*) FROM imports GROUP BY status").fetchall())
            collections = [row[0] for row in db.execute("SELECT DISTINCT collection FROM imports ORDER BY collection COLLATE NOCASE")]
            total = db.execute("SELECT count(*) FROM imports" + where, values).fetchone()[0]
            pages = max(1, (total + limit - 1) // limit)
            page = min(max(1, page), pages)
            rows = db.execute(
                "SELECT id,name,collection,note,status,errors,progress,supersedes,created,"
                "EXISTS (SELECT 1 FROM imports AS newer WHERE newer.supersedes = imports.id) AS older, "
                "rowid > (SELECT min(rowid) FROM imports) AS can_link FROM imports"
                + where + " ORDER BY " + order + " LIMIT ? OFFSET ?",
                (*values, limit, (page - 1) * limit),
            ).fetchall()
        items = [{**row, "errors": json.loads(row["errors"]),
                  "progress": row["progress"] if row["status"] == "processing" else None} for row in rows]
        return {"items": items, "counts": counts, "collections": collections, "total": total, "page": page, "pages": pages}

    def revision_choices(self, current):
        with self.connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT id,name,created FROM imports WHERE rowid < (SELECT rowid FROM imports WHERE id=?) ORDER BY rowid DESC",
                (current,),
            )]

    def research_inbox(self):
        # Create the Base once so its views can be customized in Obsidian afterwards.
        target = self.path(RESEARCH_INBOX)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with target.open("x", encoding="utf-8", newline="\n") as file:
                file.write(Path(__file__).with_name("research-inbox.base").read_text(encoding="utf-8"))
        except FileExistsError:
            if not target.is_file():
                raise ValueError("The Research Inbox path is already in use")
        updated = skipped = 0
        with self.connection() as db:
            # Serialize with other Inbox requests. Active imports can add properties when they create a note.
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute("SELECT name,collection,source,created,note FROM imports WHERE status IN ('ready','partial')"):
                note = self.path(row["note"])
                if not note.is_file():
                    continue
                current = read_text(note)
                header = re.match(r"\A---\r?\n(.*?)\r?\n(?:---|\.\.\.)(?:\r?\n|$)", current, re.S)
                if current.startswith(("---\n", "---\r\n")):
                    if not header or not re.search(r"^intoobsidian:\s*true\s*$", header[1], re.M):
                        skipped += 1
                    continue
                if "<!-- intoobsidian:" not in current and "## My notes" not in current:
                    skipped += 1
                    continue
                write_text(note, research_properties(row) + current)
                updated += 1
        return {"updated": updated, "skipped": skipped}

    def recover(self):
        with self.connection() as db:
            db.execute("UPDATE imports SET status='queued' WHERE status='processing'")

    def revision(self, current, previous):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            first = db.execute("SELECT rowid FROM imports WHERE id=?", (previous,)).fetchone()
            second = db.execute("SELECT rowid FROM imports WHERE id=?", (current,)).fetchone()
            if not first or not second or first["rowid"] >= second["rowid"]:
                raise ValueError("Select an import older than this revision")
            try:
                db.execute("UPDATE imports SET supersedes=? WHERE id=?", (previous, current))
            except sqlite3.IntegrityError as exc:
                raise ValueError("That import already has a linked revision") from exc

    def process_next(self):
        with self.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM imports WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
            if row is None:
                return False
            db.execute("UPDATE imports SET status='processing', progress='Extracting text' WHERE id=?", (row["id"],))
        errors = []
        try:
            self.process(row, errors)
            state = "partial" if errors else "ready"
        except Exception as exc:
            errors.append({"stage": "Import", "message": str(exc) or type(exc).__name__})
            state = "failed"
        with self.connection() as db:
            db.execute("UPDATE imports SET status=?,errors=? WHERE id=?", (state, json.dumps(errors), row["id"]))
        return True

    def set_progress(self, key, message):
        with self.connection() as db:
            db.execute("UPDATE imports SET progress=? WHERE id=?", (message, key))

    def extract(self, source, old_units, language, errors, key):
        if source.suffix != ".pdf":
            return old_units or extract_sections(source)
        from pypdf import PdfReader
        reader = PdfReader(source)
        if reader.is_encrypted and not reader.decrypt(""):
            raise ValueError("This PDF is password protected")
        saved = {unit["page"]: unit for unit in old_units}
        units = []
        total = len(reader.pages)
        for page_number, page in enumerate(reader.pages, 1):
            anchor = f"Page {page_number}"
            if page_number in saved and not saved[page_number].get("retry"):
                units.append(saved[page_number])
                continue
            self.set_progress(key, f"Extracting page {page_number} of {total}")
            try:
                unit = self.extract_page(page, source, page_number, anchor, language)
            except Exception as exc:
                errors.append({"stage": anchor, "message": f"Extraction or OCR could not finish. {exc}"})
                unit = {"anchor": anchor, "label": anchor, "text": "", "page": page_number, "retry": True}
            units.append(unit)
        return units

    def extract_page(self, page, source, number, anchor, language):
        try:
            text = (page.extract_text() or "").strip()
        except Exception:
            text = ""
        config = self.config.get("ocr") or {}
        visible_images = bool(page.images)
        warning = None
        if len(re.findall(r"\w", text)) < 20 or (visible_images and config.get("mixed_pages", True)):
            try:
                scan = ocr(config, source, number, language)
                if scan and len(scan) > len(text):
                    text = scan
            except ModelError as exc:
                if not text:
                    raise
                return {"anchor": anchor, "label": anchor, "text": text, "page": number,
                        "retry": True, "warning": f"Embedded text saved. OCR could not finish. {exc}"}
        if not text:
            raise ModelError("No readable text was found")
        if visible_images:
            warning = "Contains images. Check the original for diagrams, tables, or image text."
        return {"anchor": anchor, "label": anchor, "text": text, "page": number, "warning": warning}

    def process(self, row, errors):
        source = self.path(row["source"])
        note = self.path(row["note"])
        extracted = self.path(row["extracted"])
        previous_units = json.loads(row["units"])
        units = self.extract(source, previous_units, row["language"], errors, row["id"])
        with self.connection() as db:
            db.execute("UPDATE imports SET units=? WHERE id=?", (json.dumps(units, ensure_ascii=False), row["id"]))
        text_parts = [f"# Extracted text\n\n[Original attachment]({link(extracted, source)})"]
        for unit in units:
            heading = f"## {unit['anchor']}"
            if unit["label"] != unit["anchor"]:
                heading += f"\n\n**{markdown_escape(unit['label'])}**"
            if unit.get("warning"):
                heading += f"\n\n> {unit['warning']}"
            if unit.get("retry") and unit["text"] and unit.get("warning"):
                errors.append({"stage": unit["anchor"], "message": unit["warning"]})
            passage = unit["text"] or "_No readable text yet._"
            # Keep source headings from colliding with the stable page and section anchors.
            passage = re.sub(r"(?m)^ {0,3}(#{1,6})(?=\s)", r"\\\1", passage)
            text_parts.append(f"{heading}\n\n{passage}")
        write_text(extracted, "\n\n".join(text_parts) + "\n")
        if not note.exists():
            title = markdown_escape(Path(row["name"]).stem)
            write_text(note, research_properties(row) + f"# {title}\n\n[Original attachment]({link(note, source)}) · "
                      f"[Extracted text]({link(note, extracted)})\n\n{PENDING}\n\n## My notes\n")
        if not any(unit["text"] for unit in units):
            errors.append({"stage": "Extraction", "message": "No readable text to summarize"})
            return

        current = read_text(note)
        brief = json.loads(row["brief"])
        rendered = brief.get("rendered", PENDING)
        if rendered not in current:
            return  # The user owns any edited generated section.
        groups = list(summary_batches(units))
        entries = {}
        for index, group in enumerate(groups, 1):
            key = hashlib.sha256(json.dumps(group, ensure_ascii=False).encode()).hexdigest()
            entries[key] = brief.get("entries", {}).get(key)
            if entries[key] is None:
                self.set_progress(row["id"], f"Summarizing section {index} of {len(groups)}")
                try:
                    entries[key] = summarize(self.config.get("generation") or {}, row["language"], group)
                except ModelError as exc:
                    errors.append({"stage": "Summary", "message": str(exc)})
                    break
                with self.connection() as db:
                    checkpoint = {"rendered": rendered, "entries": {**brief.get("entries", {}), **entries}}
                    db.execute("UPDATE imports SET brief=? WHERE id=?", (json.dumps(checkpoint), row["id"]))
        if len(entries) != len(groups) or any(entry is None for entry in entries.values()):
            return
        summaries = ["## Summary", *(markdown_escape(entry["summary"]) for entry in entries.values()), "## Key ideas"]
        for entry in entries.values():
            for idea in entry["ideas"]:
                anchor = idea["anchor"]
                target = source if anchor.startswith("Page ") else extracted
                fragment = f"page={anchor.split()[-1]}" if target == source else anchor
                summaries.append(f"- {markdown_escape(idea['text'])} ([{anchor}]({link(note, target, fragment)}))")
        replacement = "<!-- intoobsidian:generated -->\n" + "\n\n".join(summaries) + "\n<!-- /intoobsidian:generated -->"
        latest = read_text(note)
        if rendered in latest and rendered != replacement:
            write_text(note, latest.replace(rendered, replacement, 1))
        with self.connection() as db:
            checkpoint = {"rendered": replacement, "entries": entries}
            db.execute("UPDATE imports SET brief=? WHERE id=?", (json.dumps(checkpoint), row["id"]))

