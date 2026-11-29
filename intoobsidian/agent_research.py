from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit

from .vault import AGENT_RESEARCH, AGENT_RESEARCH_COLLECTION, KINDS, MAX_UPLOAD, link, markdown_escape, slug, write_text


def research_workspace(vault):
    downloads = vault.data / "agent-downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    if not downloads.resolve().is_relative_to(vault.data):
        raise ValueError("Agent download folder must stay within IntoObsidian's data directory")
    return {"download_folder": str(downloads), "note_folder": AGENT_RESEARCH,
            "supported_extensions": sorted(KINDS), "max_download_bytes": MAX_UPLOAD}


def import_document(vault, filename):
    if (not isinstance(filename, str) or not filename or any(char in filename for char in "/\\:\0")
            or Path(filename).suffix.lower() not in KINDS):
        raise ValueError("Provide a PDF, Markdown, or text filename from the agent download folder")
    folder = Path(research_workspace(vault)["download_folder"]).resolve()
    path = (folder / filename).resolve()
    if path.parent != folder or not path.is_file():
        raise ValueError("The file was not found in the agent download folder")
    with path.open("rb") as file:
        data = file.read(MAX_UPLOAD + 1)
    result = vault.enqueue(filename, data, AGENT_RESEARCH_COLLECTION, "Source language")
    return {**result, **vault.import_status(result["id"])}


def create_research_note(vault, title, markdown, sources):
    if not isinstance(title, str) or not 1 <= len(title.strip()) <= 180 or len(title.splitlines()) != 1:
        raise ValueError("Provide a single-line title of up to 180 characters")
    if not isinstance(markdown, str) or not markdown.strip() or len(markdown.encode("utf-8")) > 128 * 1024:
        raise ValueError("Provide a Markdown body up to 128 KiB")
    if not isinstance(sources, list) or not 1 <= len(sources) <= 30:
        raise ValueError("Provide one to 30 sources")
    title = title.strip()
    markdown = markdown.strip()
    citations = []
    for source in sources:
        if not isinstance(source, dict) or set(source) - {"title", "url", "import_id"}:
            raise ValueError("Each source needs a title and a URL, with an optional import ID")
        label, url = source.get("title"), source.get("url")
        if not isinstance(label, str) or not 1 <= len(label.strip()) <= 250:
            raise ValueError("Each source needs a title of up to 250 characters")
        if (not isinstance(url, str) or len(url) > 2048 or any(c.isspace() or c in "<>\\" or ord(c) < 32 for c in url)):
            raise ValueError("Source URLs must be well-formed HTTP or HTTPS links")
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
            raise ValueError("Source URLs must be HTTP or HTTPS links without credentials")
        imported = vault.import_status(source["import_id"]) if "import_id" in source else None
        citations.append((label.strip(), url, imported["note"] if imported else None))

    identity = json.dumps([title, markdown, citations], ensure_ascii=False).encode()
    name = f"{slug(title, 'Research')}--{hashlib.sha256(identity).hexdigest()[:16]}.md"
    relative = f"{AGENT_RESEARCH}/{name}"
    target = vault.path(relative)
    today = datetime.now(timezone.utc).date().isoformat()
    header = ("---\nintoobsidian: true\nreviewed: false\n"
              f"document: {json.dumps(title, ensure_ascii=False)}\ncollection: {json.dumps(AGENT_RESEARCH_COLLECTION)}\n"
              f"imported: {today}\nsource: {json.dumps(citations[0][1])}\n---\n")
    lines = []
    for number, (label, url, note) in enumerate(citations, 1):
        citation = f"{number}. [{markdown_escape(label)}](<{url}>)"
        if note:
            citation += f" · [Vault import]({link(target, vault.path(note))})"
        lines.append(citation)
    content = f"{header}# {markdown_escape(title)}\n\n{markdown}\n\n## Sources\n\n" + "\n".join(lines) + "\n"
    with vault.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        created = not target.exists()
        if created:
            write_text(target, content)
        elif not target.is_file():
            raise ValueError("The research note path is already in use")
    return {"note": relative, "created": created, "sources": len(citations)}
