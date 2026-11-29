const byId = (id) => document.getElementById(id);
const attention = new Set(["partial", "failed"]);
const labels = { ready: "Ready", processing: "Processing", queued: "Queued", partial: "Partial", failed: "Failed" };
const queueState = { page: 1, status: "", request: 0, snapshot: "", collections: null };
let selected = [];
let importing = false;
let revision = "";
let retrying = false;
let linking = false;
let inboxBusy = false;
let filterTimer;

function element(tag, text = "", className = "") {
  const node = document.createElement(tag);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}

function action(text, callback) {
  const button = element("button", text);
  button.type = "button";
  button.addEventListener("click", callback);
  return button;
}

function link(text, href) {
  const anchor = element("a", text);
  anchor.href = href;
  return anchor;
}

async function api(path, options) {
  const response = await fetch(path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "Request failed.");
  return data;
}

function post(path, data = {}) {
  return api(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });
}

function notify(message) {
  const notice = byId("workspace-message");
  notice.textContent = message;
  notice.hidden = !message;
}

function setView() {
  const view = location.hash === "#search" ? "search" : "documents";
  document.querySelectorAll("[data-view]").forEach((button) => {
    if (button.dataset.view === view) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  });
  byId("documents-view").hidden = view !== "documents";
  byId("search-view").hidden = view !== "search";
}

document.querySelectorAll("[data-view]").forEach((button) => {
  button.onclick = () => { location.hash = button.dataset.view; };
});
addEventListener("hashchange", setView);
setView();

const importDialog = byId("import-dialog");
byId("open-import").onclick = () => importDialog.showModal();
byId("close-import").onclick = () => importDialog.close();
importDialog.addEventListener("cancel", (event) => { if (importing) event.preventDefault(); });

function choose(files) {
  selected = Array.from(files);
  byId("selected").replaceChildren(...selected.map((file, index) => {
    const row = element("li");
    const remove = action("Remove", () => choose(selected.filter((_, i) => i !== index)));
    remove.setAttribute("aria-label", "Remove " + file.name);
    remove.disabled = importing;
    row.append(element("span", file.name), remove);
    return row;
  }));
  byId("import-button").disabled = !selected.length || importing;
  byId("import-button").textContent = selected.length ? "Import " + selected.length + (selected.length === 1 ? " file" : " files") : "Import files";
}

function addFiles(files) {
  choose([...selected, ...files]);
}

const drop = byId("drop");
byId("files").addEventListener("change", (event) => {
  addFiles(event.target.files);
  event.target.value = "";
});
for (const name of ["dragenter", "dragover", "dragleave", "drop"]) {
  drop.addEventListener(name, (event) => {
    event.preventDefault();
    drop.classList.toggle("active", name === "dragenter" || name === "dragover");
    if (name === "drop" && !importing) addFiles(event.dataTransfer.files);
  });
}

byId("import-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (importing || !selected.length) return;
  importing = true;
  const batch = selected;
  const collection = byId("collection").value;
  const language = byId("language").value;
  const message = byId("import-message");
  byId("files").disabled = byId("close-import").disabled = true;
  choose(batch);
  let added = 0;
  let duplicates = 0;
  const failed = [];
  for (const [index, file] of batch.entries()) {
    message.textContent = "Uploading " + (index + 1) + " of " + batch.length + " · " + file.name;
    const query = new URLSearchParams({ name: file.name, collection, language });
    try {
      const result = await api("/api/import?" + query, { method: "POST", body: file });
      if (result.duplicate) duplicates++;
      else added++;
    } catch (error) {
      failed.push({ file, error: error.message });
    }
  }
  importing = false;
  byId("files").disabled = byId("close-import").disabled = false;
  choose(failed.map(({ file }) => file));
  const report = added + " queued · " + duplicates + " already imported";
  if (failed.length) {
    const issues = element("ul", "", "upload-issues");
    for (const { file, error } of failed) issues.append(element("li", file.name + " — " + error));
    message.replaceChildren(element("span", report), issues);
  } else {
    message.textContent = "";
    importDialog.close();
    notify(report);
  }
  if (added) {
    byId("queue-query").value = byId("queue-collection").value = byId("queue-sort").value = "";
    queueState.status = "";
    queueState.page = 1;
  }
  refresh();
});

const revisionDialog = byId("revision");
byId("cancel").onclick = () => revisionDialog.close();

async function openRevision(item) {
  revision = item.id;
  byId("previous").replaceChildren();
  byId("revision-message").textContent = "Loading older imports…";
  byId("link-revision").disabled = true;
  revisionDialog.showModal();
  try {
    const { items } = await api("/api/revision-choices?" + new URLSearchParams({ id: item.id }));
    if (revision !== item.id) return;
    byId("previous").replaceChildren(...items.map((old) => new Option(old.name + " · " + old.created.slice(0, 10), old.id)));
    if (item.supersedes) byId("previous").value = item.supersedes;
    byId("link-revision").disabled = !items.length;
    byId("revision-message").textContent = items.length ? "" : "There are no older imports.";
  } catch (error) {
    byId("revision-message").textContent = error.message;
  }
}

byId("revision-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  byId("link-revision").disabled = true;
  try {
    await post("/api/revision", { id: revision, previous: byId("previous").value });
    revisionDialog.close();
    refresh();
  } catch (error) {
    byId("revision-message").textContent = error.message;
    byId("link-revision").disabled = false;
  }
});

function documentRow(item, openItems) {
  const row = element("tr");
  row.dataset.id = item.id;
  const title = element("td", "", "document-cell");
  title.append(element("strong", item.name));
  const date = item.created.slice(0, 10);
  title.append(element("div", date + (item.older ? " · Older version" : ""), "meta"));
  const status = element("td");
  const badge = element("span", labels[item.status], "badge");
  badge.dataset.state = item.status;
  status.append(badge);
  if (item.progress) status.append(element("div", item.progress, "progress"));
  if (item.errors.length && attention.has(item.status)) {
    const details = element("details", "", "details");
    const issues = element("ul");
    for (const issue of item.errors) issues.append(element("li", issue.stage + " — " + issue.message));
    details.open = openItems.has(item.id);
    details.append(element("summary", item.errors.length + (item.errors.length === 1 ? " issue" : " issues")), issues);
    status.append(details);
  }
  const buttons = element("div", "", "row-actions");
  if (item.open) buttons.append(link("Open in Obsidian", item.open));
  if (attention.has(item.status)) buttons.append(action("Retry", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      await post("/api/retry", { id: item.id });
      notify("Queued for retry.");
      refresh();
    } catch (error) {
      notify(error.message);
      button.disabled = false;
    }
  }));
  if (item.can_link) buttons.append(action(item.supersedes ? "Change revision" : "Link revision", () => openRevision(item)));
  const actions = element("td");
  actions.append(buttons);
  row.append(title, element("td", item.collection, "collection-cell"), status, actions);
  return row;
}

function syncCollections(collections) {
  const snapshot = JSON.stringify(collections);
  if (snapshot === queueState.collections) return;
  queueState.collections = snapshot;
  for (const id of ["queue-collection", "search-collection"]) {
    const select = byId(id);
    const choice = select.value;
    select.replaceChildren(new Option("All collections", ""), ...collections.map((name) => new Option(name, name)));
    if (collections.includes(choice)) select.value = choice;
  }
  byId("collections").replaceChildren(...collections.map((name) => new Option(name)));
}

function updateInbox(href) {
  byId("inbox-create").hidden = Boolean(href);
  byId("inbox-create").disabled = inboxBusy;
  byId("inbox-open").hidden = !href;
  byId("inbox-sync").hidden = !href;
  byId("inbox-sync").disabled = inboxBusy;
  if (href) byId("inbox-open").href = href;
}

function renderQueue(data) {
  queueState.page = data.page;
  const indexing = data.indexing;
  byId("index-status").hidden = !indexing;
  if (indexing) {
    const progress = byId("index-progress");
    progress.hidden = !indexing.total || indexing.state === "ready";
    if (indexing.total) {
      progress.max = indexing.total;
      progress.value = indexing.done;
    }
    const count = indexing.total ? " · " + indexing.done.toLocaleString() + " of " + indexing.total.toLocaleString() + " passages" : "";
    byId("index-label").textContent = {
      checking: "Checking semantic index", indexing: "Building semantic index", ready: indexing.total ? "Semantic index up to date" : "No passages to index yet",
      retrying: "Semantic indexing will retry",
    }[indexing.state] + count + (indexing.message ? " — " + indexing.message : "");
  }
  const counts = data.counts;
  const total = Object.values(counts).reduce((sum, count) => sum + count, 0);
  const needsAttention = (counts.partial || 0) + (counts.failed || 0);
  for (const [name, count] of Object.entries({ all: total, ready: counts.ready || 0, processing: counts.processing || 0, queued: counts.queued || 0, attention: needsAttention })) {
    byId("metric-" + name).textContent = count.toLocaleString();
  }
  document.querySelectorAll("[data-status]").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.status === queueState.status));
  });
  byId("retry-all").disabled = retrying || !needsAttention;
  byId("retry-all").textContent = needsAttention ? "Retry failed (" + needsAttention + ")" : "Retry failed";
  byId("link-related").disabled = linking || (counts.ready || 0) + (counts.partial || 0) < 2;
  byId("count").textContent = data.total.toLocaleString() + (data.total === 1 ? " document" : " documents") + (data.total < total ? " of " + total.toLocaleString() : "");
  byId("page-label").textContent = "Page " + data.page + " of " + data.pages;
  byId("previous-page").disabled = data.page <= 1;
  byId("next-page").disabled = data.page >= data.pages;
  syncCollections(data.collections);
  updateInbox(data.inbox);

  const snapshot = JSON.stringify(data.items);
  if (snapshot === queueState.snapshot) return;
  queueState.snapshot = snapshot;
  const queue = byId("queue");
  const activeRow = document.activeElement?.closest("#queue tr[data-id]");
  const activeText = activeRow ? document.activeElement.textContent : "";
  if (!data.items.length) {
    const empty = element("td", total ? "No documents match these filters." : "Import your first document to get started.", "empty");
    empty.colSpan = 4;
    const row = element("tr");
    row.append(empty);
    queue.replaceChildren(row);
    return;
  }
  const openItems = new Set(Array.from(queue.querySelectorAll("details[open]"), (item) => item.closest("tr").dataset.id));
  const rows = data.items.map((item) => documentRow(item, openItems));
  queue.replaceChildren(...rows);
  const restored = rows.find((row) => row.dataset.id === activeRow?.dataset.id);
  Array.from(restored?.querySelectorAll("a, button, summary") || []).find((item) => item.textContent === activeText)?.focus();
}

async function refresh() {
  const request = ++queueState.request;
  const params = new URLSearchParams({
    q: byId("queue-query").value, collection: byId("queue-collection").value,
    sort: byId("queue-sort").value, status: queueState.status, page: queueState.page,
  });
  try {
    const data = await api("/api/queue?" + params);
    if (request !== queueState.request) return;
    byId("vault").textContent = data.vault_name;
    byId("vault").title = data.vault;
    renderQueue(data);
  } catch {
    if (request === queueState.request) byId("vault").textContent = "Local app disconnected";
  }
}

function filterQueue() {
  queueState.page = 1;
  refresh();
}
byId("queue-query").addEventListener("input", () => {
  clearTimeout(filterTimer);
  filterTimer = setTimeout(filterQueue, 180);
});
byId("queue-collection").onchange = byId("queue-sort").onchange = filterQueue;
document.querySelectorAll("[data-status]").forEach((button) => {
  button.onclick = () => {
    queueState.status = button.dataset.status;
    filterQueue();
  };
});
byId("previous-page").onclick = () => { queueState.page--; refresh(); };
byId("next-page").onclick = () => { queueState.page++; refresh(); };

byId("retry-all").onclick = async () => {
  retrying = true;
  byId("retry-all").disabled = true;
  try {
    const { queued } = await post("/api/retry-all");
    notify(queued ? "Queued " + queued + (queued === 1 ? " document" : " documents") + " for retry." : "No failed imports are waiting for a retry.");
  } catch (error) {
    notify(error.message);
  } finally {
    retrying = false;
    refresh();
  }
};

async function setupInbox() {
  inboxBusy = true;
  byId("inbox-create").disabled = byId("inbox-sync").disabled = true;
  try {
    const { updated, skipped, open } = await post("/api/research-inbox");
    notify("Research Inbox is ready. " + updated + " existing notes added." + (skipped ? " " + skipped + " customized notes left as-is." : ""));
    updateInbox(open);
  } catch (error) {
    notify(error.message);
  } finally {
    inboxBusy = false;
    refresh();
  }
}
byId("inbox-create").onclick = byId("inbox-sync").onclick = setupInbox;

byId("link-related").onclick = async () => {
  linking = true;
  byId("link-related").disabled = true;
  notify("Finding related notes in the local search index…");
  try {
    const data = await post("/api/related");
    const missing = data.total - data.indexed;
    notify((data.pairs ? "Linked " + data.pairs + (data.pairs === 1 ? " pair" : " pairs") + " of related notes in Obsidian." : "No related note pairs found.") +
      (missing ? " " + missing + " documents are waiting for searchable embeddings." : ""));
  } catch (error) {
    notify(error.message);
  } finally {
    linking = false;
    refresh();
  }
};

function searchResult(item) {
  const row = element("article", "", "result");
  const location = item.page ? "Page " + item.page : item.heading;
  row.append(element("h3", item.title), element("div", [item.collection, location].filter(Boolean).join(" · "), "meta"), element("p", item.excerpt, "excerpt"));
  const actions = element("div", "", "row-actions");
  if (item.open_note) actions.append(link("Open note", item.open_note));
  if (item.open_pdf) {
    const source = link("Open PDF page", item.open_pdf);
    source.target = "_blank";
    source.rel = "noopener";
    actions.append(source);
  }
  if (item.open_evidence && item.open_evidence !== item.open_note) actions.append(link(item.kind === "source" ? "Open extracted text" : "Open heading", item.open_evidence));
  actions.append(action("Copy citation", async (event) => {
    const button = event.currentTarget;
    try {
      await navigator.clipboard.writeText(item.citation);
      button.textContent = "Copied";
    } catch {
      notify("Clipboard access failed. Open the source or copy this citation: " + item.citation);
    }
  }));
  row.append(actions);
  return row;
}

byId("search-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const results = byId("results");
  const button = event.currentTarget.querySelector("button");
  button.disabled = true;
  results.replaceChildren(element("p", "Searching…", "empty"));
  try {
    const response = await post("/api/search", {
      query: byId("query").value,
      collection: byId("search-collection").value,
      include_history: byId("history").checked,
    });
    const entries = response.results.map(searchResult);
    const status = entries.length ? entries.length + " results · " + (response.mode === "hybrid" ? "Keyword and semantic search" : "Keyword search") : "No matching passages.";
    results.replaceChildren(element("p", status, "empty"), ...entries);
  } catch (error) {
    results.replaceChildren(element("p", error.message, "empty"));
  } finally {
    button.disabled = false;
  }
});

refresh();
setInterval(() => { if (!document.hidden) refresh(); }, 2500);
