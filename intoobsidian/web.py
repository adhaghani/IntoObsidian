import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from pathlib import Path
import re
import shutil
import threading
from urllib.parse import parse_qs, quote, urlsplit

from .models import PROJECT, ModelError, configuration
from .search import index_vectors, link_related, search
from .vault import MAX_UPLOAD, RESEARCH_INBOX, Vault, markdown_escape

STATIC = Path(__file__).resolve().parent / "static"
ASSETS = {
    "/": ("index.html", "text/html"),
    "/style.css": ("style.css", "text/css"),
    "/app.js": ("app.js", "application/javascript"),
}


def import_loop(vault, work):
    while True:
        try:
            if vault.process_next():
                continue
        except Exception:
            logging.exception("Import worker failed")
        work.wait(2)
        work.clear()


def embedding_loop(server):
    vault = server.vault
    signal = threading.Event()

    def progress(done, total):
        server.embedding_status = {"state": "ready" if done == total else "indexing", "done": done, "total": total}

    while True:
        try:
            index_vectors(vault, progress)
        except ModelError as exc:
            server.embedding_status = {**server.embedding_status, "state": "retrying", "message": str(exc)}
        except Exception:
            server.embedding_status = {**server.embedding_status, "state": "retrying", "message": "Check the local app console."}
            logging.exception("Index refresh failed")
        signal.wait(6)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        if args and str(args[1]) not in {"200", "202"}:
            super().log_message(format, *args)

    @property
    def vault(self):
        return self.server.vault

    def respond(self, code, data, content_type="application/json"):
        body = json.dumps(data, ensure_ascii=False).encode() if content_type == "application/json" else data
        self.send_response(code)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def authorize(self, mutation=False):
        port = self.server.server_port
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Host") not in hosts:
            self.respond(403, {"error": "Use the local app address"})
            return False
        if mutation and self.headers.get("Origin") != f"http://{self.headers['Host']}":
            self.respond(403, {"error": "Open IntoObsidian directly before making changes"})
            return False
        return True

    def obsidian_url(self, relative, anchor=None):
        path = self.vault.path(relative)
        if not path.is_file():
            return None
        return "obsidian://open?path=" + quote(str(path) + (f"#{anchor}" if anchor else ""), safe="")

    def search_actions(self, result):
        note, page = result["note"], result.get("page")
        heading = result.get("evidence_heading") or result["heading"]
        evidence = result.get("evidence_note", note)
        anchor = None if heading in {"Beginning", "Full text"} else heading
        citation_path = result["source"] if page else evidence
        citation_anchor = f"page={page}" if page else anchor
        location = f"p. {page}" if page else anchor
        title = result.get("title") or Path(note).stem
        target = quote(citation_path, safe="/")
        if citation_anchor:
            target += "#" + quote(citation_anchor, safe="=")
        return {
            **result, "title": title, "open_note": self.obsidian_url(note),
            "open_evidence": self.obsidian_url(evidence, anchor),
            "open_pdf": f"/api/source/{result['import_id']}#page={page}" if page else None,
            "citation": f"[{markdown_escape(title + (f', {location}' if location else ''))}]({target})",
        }

    def source_pdf(self, key):
        if not re.fullmatch(r"[a-f0-9]{64}", key):
            self.respond(404, {"error": "PDF not found"})
            return
        with self.vault.connection() as db:
            row = db.execute("SELECT source FROM imports WHERE id=?", (key,)).fetchone()
        path = self.vault.path(row[0]) if row else None
        if path is None or path.suffix != ".pdf" or not path.is_file():
            self.respond(404, {"error": "PDF not found"})
            return
        with path.open("rb") as file:
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(path.stat().st_size))
            self.send_header("Content-Disposition", "inline")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            shutil.copyfileobj(file, self.wfile)

    def do_GET(self):
        if not self.authorize():
            return
        endpoint = urlsplit(self.path)
        path = endpoint.path
        if path in ASSETS:
            filename, content_type = ASSETS[path]
            self.respond(200, (STATIC / filename).read_bytes(), content_type)
        elif path == "/api/imports":
            items = self.vault.list()
            for item in items:
                path = self.vault.path(item["note"])
                item["open"] = "obsidian://open?path=" + quote(str(path), safe="") if path.is_file() else None
            self.respond(200, {"items": items, "vault": str(self.vault.root), "vault_name": self.vault.root.name,
                               "folders": self.vault.config.get("index_folders", [])})
        elif path == "/api/queue":
            params = {key: values[0] for key, values in parse_qs(endpoint.query).items()}
            try:
                page = int(params.get("page", "1"))
            except ValueError:
                self.respond(400, {"error": "Invalid page number"})
                return
            data = self.vault.queue(params.get("q", "")[:250], params.get("collection", ""),
                                    params.get("status", ""), params.get("sort", ""), page)
            for item in data["items"]:
                item["open"] = self.obsidian_url(item["note"])
            self.respond(200, {**data, "vault": str(self.vault.root), "vault_name": self.vault.root.name,
                               "inbox": self.obsidian_url(RESEARCH_INBOX),
                               "indexing": getattr(self.server, "embedding_status", None)})
        elif path == "/api/revision-choices":
            key = parse_qs(endpoint.query).get("id", [""])[0]
            self.respond(200, {"items": self.vault.revision_choices(key)})
        elif path.startswith("/api/source/"):
            self.source_pdf(path.removeprefix("/api/source/"))
        else:
            self.respond(404, {"error": "Page not found"})

    def body(self, maximum):
        length = int(self.headers.get("Content-Length", "0"))
        if length < 1 or length > maximum:
            raise ValueError("Missing request data or file exceeds 50 MB")
        return self.rfile.read(length)

    def do_POST(self):
        if not self.authorize(mutation=True):
            return
        endpoint = urlsplit(self.path)
        try:
            if endpoint.path == "/api/import":
                params = parse_qs(endpoint.query)
                result = self.vault.enqueue(
                    params.get("name", [""])[0], self.body(MAX_UPLOAD),
                    params.get("collection", ["Inbox"])[0],
                    params.get("language", ["Source language"])[0],
                )
                self.server.work.set()
                self.respond(202, result)
                return
            if endpoint.path not in {"/api/retry", "/api/retry-all", "/api/revision", "/api/search", "/api/research-inbox", "/api/related"}:
                self.respond(404, {"error": "Action not found"})
                return
            params = json.loads(self.body(8192))
            if endpoint.path == "/api/retry":
                if not self.vault.retry(params["id"]):
                    raise ValueError("This import is not waiting for a retry")
                self.server.work.set()
                self.respond(202, {"queued": True})
            elif endpoint.path == "/api/retry-all":
                count = self.vault.retry_all()
                if count:
                    self.server.work.set()
                self.respond(202, {"queued": count})
            elif endpoint.path == "/api/research-inbox":
                result = self.vault.research_inbox()
                self.respond(200, {**result, "open": self.obsidian_url(RESEARCH_INBOX)})
            elif endpoint.path == "/api/related":
                self.respond(200, link_related(self.vault))
            elif endpoint.path == "/api/revision":
                self.vault.revision(params["id"], params["previous"])
                self.respond(200, {"linked": True})
            elif endpoint.path == "/api/search":
                if not isinstance(params.get("query"), str):
                    raise ValueError("Enter a search query")
                collection = params.get("collection", "")
                if not isinstance(collection, str):
                    raise ValueError("Invalid collection")
                result = search(self.vault, params["query"], limit=12,
                                include_history=params.get("include_history") is True, collection=collection)
                result["results"] = [self.search_actions(item) for item in result["results"]]
                self.respond(200, result)
        except (ValueError, KeyError, TypeError, UnicodeError) as exc:
            self.respond(400, {"error": str(exc)})
        except Exception:
            logging.exception("Web request failed")
            self.respond(500, {"error": "The request could not finish. Check the app console."})


def main():
    parser = argparse.ArgumentParser(description="IntoObsidian local web app")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    config = configuration()
    for name in ("vault", "state"):
        config[name] = str(PROJECT / (config.get(name) or {"vault": "test-vault", "state": ".intoobsidian"}[name]))
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        vault = server.vault = Vault(config)
        vault.recover()
        server.work = threading.Event()
        server.embedding_status = {"state": "checking"} if (config.get("embeddings") or {}).get("model") else None
        threading.Thread(target=import_loop, args=(vault, server.work), daemon=True).start()
        if server.embedding_status is not None:
            threading.Thread(target=embedding_loop, args=(server,), daemon=True).start()
        print(f"IntoObsidian: http://127.0.0.1:{server.server_port}", flush=True)
        print(f"Vault: {vault.root}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()

