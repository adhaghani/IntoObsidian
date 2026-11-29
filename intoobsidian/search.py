import hashlib
from heapq import nlargest
import json
import math
import re
import sqlite3

from .models import ModelError, TokenizerUnavailable, embedding_token_count, embeddings, passage_midpoint
from .vault import AGENT_RESEARCH, AGENT_RESEARCH_COLLECTION, passages, read_text, sections, write_text

RELATED_START = "<!-- intoobsidian:related -->"
RELATED_END = "<!-- /intoobsidian:related -->"
EMBEDDING_TOKEN_BUDGET = 480


def reference(text, **metadata):
    for excerpt in passages(text):
        yield {"excerpt": excerpt, **metadata}


def documents(vault, include_history, collection="", *, source_only=False):
    rows = vault.list()
    older = {
        row["supersedes"] for row in rows
        if row["supersedes"] and row["status"] in {"ready", "partial"}
        and vault.path(row["note"]).is_file() and vault.path(row["extracted"]).is_file()
    }
    managed = {field for row in rows for field in (row["note"], row["extracted"])}
    if rows:
        with vault.connection() as db:
            query = "SELECT id,name,collection,note,source,extracted,units,status FROM imports"
            candidates = db.execute(query + " WHERE collection=?", (collection,)) if collection else db.execute(query)
            for row in candidates:
                if row["id"] in older and not include_history:
                    continue
                if source_only and row["status"] not in {"ready", "partial"}:
                    continue
                note = vault.path(row["note"])
                if not note.is_file():
                    continue
                if vault.path(row["extracted"]).is_file():
                    for unit in json.loads(row["units"]):
                        for item in reference(
                            unit["text"], kind="source", note=row["note"], source=row["source"],
                            import_id=row["id"], title=row["name"], collection=row["collection"],
                            page=unit["page"], heading=unit["label"],
                            evidence_note=row["extracted"], evidence_heading=unit["anchor"],
                        ):
                            yield item
                if source_only:
                    continue
                text = read_text(note)
                text = re.sub(r"<!-- intoobsidian:(generated|pending|related) -->.*?<!-- /intoobsidian:\1 -->", "", text, flags=re.S)
                # The generated opening links are navigation; personal additions follow them.
                text = re.sub(r"(?m)^\[Original attachment\]\(.+\) · \[Extracted text\]\(.+\)$", "", text)
                for heading, passage in sections(text):
                    yield from reference(passage, kind="note", note=row["note"], heading=heading,
                                         title=row["name"], collection=row["collection"])

    if source_only or (collection and collection != AGENT_RESEARCH_COLLECTION):
        return
    scanned = set()
    folders = (AGENT_RESEARCH,) if collection else (AGENT_RESEARCH, *vault.config.get("index_folders", []))
    for relative in folders:
        folder = vault.path(relative)
        for note in sorted(folder.rglob("*.md")):
            path = note.relative_to(vault.root).as_posix()
            if path in managed or path in scanned or not note.resolve().is_relative_to(vault.root):
                continue
            scanned.add(path)
            text = read_text(note)
            for heading, passage in sections(text):
                yield from reference(passage, kind="note", note=path, heading=heading,
                                     collection=AGENT_RESEARCH_COLLECTION if relative == AGENT_RESEARCH else None)


def vector_key(config, text):
    data = json.dumps([config.get("base_url"), config.get("model"), text], ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


def embedding_spans(text, token_count):
    pending = [(0, len(text))]
    while pending:
        start, end = pending.pop()
        part = text[start:end]
        start += len(part) - len(part.lstrip())
        end -= len(part) - len(part.rstrip())
        if start >= end:
            continue
        part = text[start:end]
        if token_count(part) <= EMBEDDING_TOKEN_BUDGET:
            yield start, end
        else:
            if len(part) == 1:
                raise ModelError("A single character exceeds the embedding token budget")
            split = start + passage_midpoint(part)
            pending.extend(((split, end), (start, split)))


def span_key(config, text):
    return f"v1:{EMBEDDING_TOKEN_BUDGET}:{vector_key(config, text)}"


def expand_indexed_passages(vault, docs):
    config = vault.config.get("embeddings") or {}
    spans_by_key = {}
    if config.get("model") and vault.db.exists():
        with vault.connection() as db:
            # Read-only MCP callers may still see a vault created before token-aware indexing.
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='embedding_passages'").fetchone():
                spans_by_key = dict(db.execute("SELECT key, spans FROM embedding_passages"))
    for doc in docs:
        text = doc["excerpt"]
        stored = spans_by_key.get(span_key(config, text)) if spans_by_key else None
        if stored is None:
            yield doc
        else:
            for start, end in json.loads(stored):
                yield {**doc, "excerpt": text[start:end]}


def index_vectors(vault, progress=lambda done, total: None):
    config = vault.config.get("embeddings") or {}
    if not config.get("model"):
        return
    chunks = {span_key(config, doc["excerpt"]): doc["excerpt"] for doc in documents(vault, True)}
    with vault.connection() as db:
        cached = {row["key"] for row in db.execute("SELECT key FROM vectors")}
        indexed = {row["key"] for row in db.execute("SELECT key FROM embedding_passages")}
    missing = [(key, text) for key, text in chunks.items() if key not in indexed]
    done = len(chunks) - len(missing)
    progress(done, len(chunks))
    tokenizer_available = True

    def token_count(text):
        nonlocal tokenizer_available
        if tokenizer_available:
            try:
                return embedding_token_count(config, text)
            except TokenizerUnavailable:
                tokenizer_available = False
        # Other local providers can continue using safe, byte-sized passages and the existing retry.
        return len(text.encode("utf-8")) + 16

    for start in range(0, len(missing), 24):
        batch = missing[start:start + 24]
        fragments = {}
        layouts = []
        for key, text in batch:
            spans = list(embedding_spans(text, token_count))
            layouts.append((key, json.dumps(spans)))
            for left, right in spans:
                part = text[left:right]
                part_key = vector_key(config, part)
                if part_key not in cached:
                    fragments[part_key] = part
        vectors = []
        fragment_items = list(fragments.items())
        for offset in range(0, len(fragment_items), 24):
            group = fragment_items[offset:offset + 24]
            values = embeddings(config, [text for _, text in group])
            vectors.extend((key, json.dumps(vector)) for (key, _), vector in zip(group, values, strict=True))
        with vault.connection() as db:
            db.executemany("INSERT OR IGNORE INTO vectors (key,vector) VALUES (?,?)", vectors)
            db.executemany("INSERT OR IGNORE INTO embedding_passages (key,spans) VALUES (?,?)", layouts)
        cached.update(fragments)
        done += len(batch)
        progress(done, len(chunks))


def link_related(vault):
    config = vault.config.get("embeddings") or {}
    if not config.get("model"):
        raise ValueError("Configure the local embedding model to link related notes")
    lookup = {}
    titles = {}
    for doc in expand_indexed_passages(vault, documents(vault, False, source_only=True)):
        key = vector_key(config, doc["excerpt"])
        lookup.setdefault(key, set()).add(doc["note"])
        titles[doc["note"]] = doc["title"]

    sums = {}
    with vault.connection() as db:
        for key, blob in db.execute("SELECT key,vector FROM vectors"):
            if key not in lookup:
                continue
            vector = json.loads(blob)
            if not vector:
                continue
            for note in lookup[key]:
                sums[note] = [left + right for left, right in zip(sums[note], vector)] if note in sums else vector

    centroids = {}
    for note, vector in sums.items():
        length = math.hypot(*vector)
        if length:
            centroids[note] = [component / length for component in vector]
    ranked = {}
    for note, vector in centroids.items():
        candidates = ((math.sumprod(vector, other_vector), other) for other, other_vector in centroids.items()
                      if other != note and len(vector) == len(other_vector))
        ranked[note] = [other for score, other in nlargest(4, candidates) if score >= 0.62]

    linked = {}
    with vault.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        available = {row[0] for row in db.execute("SELECT note FROM imports WHERE status IN ('ready','partial')")}
        available &= {note for note in ranked if vault.path(note).is_file()}
        # Wait for at least two indexed notes before changing existing links.
        if len(available) < 2:
            return {"pairs": 0, "indexed": len(centroids), "total": len(titles)}
        for note in sorted(available):
            linked[note] = [other for other in ranked[note] if other in available and note in ranked[other]]
            path = vault.path(note)
            current = read_text(path)
            items = []
            for other in linked[note]:
                label = re.sub(r"[\[\]|\r\n]+", " ", titles[other]).strip()
                items.append(f"- [[{other.removesuffix('.md')}|{label}]]")
            block = f"{RELATED_START}\n## Related notes\n\n" + "\n".join(items) + f"\n{RELATED_END}" if items else ""
            pattern = re.escape(RELATED_START) + r".*?" + re.escape(RELATED_END)
            if RELATED_START in current:
                updated = re.sub(pattern, lambda _: block, current, count=1, flags=re.S)
            elif block:
                updated = current.rstrip("\n") + "\n\n" + block + "\n"
            else:
                continue
            if updated != current:
                write_text(path, updated)
    return {"pairs": sum(map(len, linked.values())) // 2, "indexed": len(centroids), "total": len(titles)}


def keyword_order(docs, query, limit):
    tokens = list(dict.fromkeys(re.findall(r"[^\W_]+", query, re.UNICODE)))[:32]
    if not tokens:
        return []
    expression = " OR ".join(f'"{token}"' for token in tokens)
    db = sqlite3.connect(":memory:")
    try:
        db.execute("CREATE VIRTUAL TABLE passages USING fts5(excerpt, heading, filename, tokenize='unicode61')")
        db.executemany(
            "INSERT INTO passages(rowid,excerpt,heading,filename) VALUES (?,?,?,?)",
            [(index, doc["excerpt"], doc["heading"], doc["note"].rsplit("/", 1)[-1])
             for index, doc in enumerate(docs, 1)],
        )
        return [row[0] - 1 for row in db.execute(
            "SELECT rowid FROM passages WHERE passages MATCH ? ORDER BY bm25(passages, 1, 0.55, 0.18) LIMIT ?",
            (expression, limit),
        )]
    finally:
        db.close()


def semantic_order(vault, docs, query, limit):
    config = vault.config.get("embeddings") or {}
    if not config.get("model") or not vault.db.exists():
        return []
    wanted = {vector_key(config, doc["excerpt"]): [] for doc in docs}
    for index, doc in enumerate(docs):
        wanted[vector_key(config, doc["excerpt"])].append(index)
    with vault.connection() as db:
        candidates = [(wanted[row["key"]], json.loads(row["vector"]))
                      for row in db.execute("SELECT key,vector FROM vectors") if row["key"] in wanted]
    if not candidates:
        return []
    vector, = embeddings(config, [query])
    scored = []
    for indexes, candidate in candidates:
        if len(candidate) == len(vector):
            value = math.sumprod(vector, candidate)
            if value > 0.20:
                scored.extend((value, index) for index in indexes)
    scored.sort(reverse=True)
    return [index for _, index in scored[:limit]]


def search(vault, query, limit=6, include_history=False, collection=""):
    query = query.strip()[:1000]
    limit = max(1, min(limit, 20))
    docs = list(expand_indexed_passages(vault, documents(vault, include_history, collection))) if query else []
    if not docs:
        return {"mode": "keyword", "results": []}
    scores = {}
    keywords = keyword_order(docs, query, 4 * limit)
    try:
        semantic = semantic_order(vault, docs, query, 4 * limit)
    except ModelError:
        semantic = []
    for ordering, weight in ((keywords, 1.0), (semantic, 0.85)):
        for rank, index in enumerate(ordering, 1):
            scores[index] = scores.get(index, 0) + weight / (25 + rank)
    ranked = sorted(scores, key=scores.get, reverse=True)
    results = []
    seen = set()
    for index in ranked:
        result = docs[index]
        identity = (result["note"], result.get("evidence_heading", result["heading"]), result["excerpt"])
        if identity not in seen:
            results.append(result)
            seen.add(identity)
        if len(results) == limit:
            break
    return {"mode": "hybrid" if semantic else "keyword", "results": results}

