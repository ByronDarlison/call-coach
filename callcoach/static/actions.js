// The owner page's private call preparation and post-save review.
(() => {
  let clientOptions = [], choicesLoaded = false, questionsFile = undefined;
  let liveKey = "", review = null, loadedCall = null, requestVersion = 0;
  let plan = null, planVersion = 0;
  const statusNames = {
    active: "Active", awaiting_reply: "Awaiting reply", awaiting_review: "Awaiting review",
    parked: "Parked", done: "Done"
  };

  const clientName = (id) => clientOptions.find((client) => client.id === id)?.name || id || "No client";
  const actionDescription = (action) => [action.text, action.owner && action.owner,
    action.due && "Due " + action.due, action.status !== "active" && statusNames[action.status]].filter(Boolean).join(" · ");
  const liveButton = (label, onclick) => {
    const b = el("button", "small", label);
    b.type = "button";
    b.onclick = onclick;
    return b;
  };
  const setReviewStatus = (message, error = false) => {
    $("review-status").classList.toggle("action-error", error);
    $("review-status").textContent = message;
  };

  async function loadClients() {
    if (choicesLoaded) return;
    const response = await fetch("/api/actions/clients", {cache: "no-store"}).catch(() => null);
    if (!response?.ok) return;
    clientOptions = (await response.json()).result || [];
    const select = $("client-choice");
    const old = select.value;
    select.replaceChildren(new Option("Choose a client", "__unset"), new Option("No client", ""));
    for (const client of clientOptions) select.append(new Option(client.name, client.id));
    choicesLoaded = true;
    select.value = old;
    questionsFile = undefined;
    if (state) renderPrep(state);
  }

  function carryTitle(text) {
    const clean = text.replace(/^\s*(?:\d+\.)+\d*\s+/, "").trim();
    const first = clean.split(/\n|\.\s+(?=[A-Z])/)[0].trim();
    if (first.length < 115) return first;
    const boundary = first.lastIndexOf(" ", 111);
    return first.slice(0, boundary > 60 ? boundary : 111).trimEnd() + "…";
  }

  function renderCarry(context, editable) {
    const panel = $("carry"), list = $("carry-actions");
    const rows = !context ? [] : editable ? context.prior : context.prior.filter((a) => context.chosen.includes(a.id));
    panel.hidden = !context?.client || (!editable && rows.length === 0);
    if (panel.hidden) {
      if (list.dataset.key) {
        list.replaceChildren();
        delete list.dataset.key;
        panel.open = false;
      }
      return;
    }
    $("carry-summary-label").textContent = editable ? "From last time" : "Raise on this call";
    $("carry-summary-count").textContent = editable
      ? rows.length + " open · " + context.chosen.length + " selected" : String(rows.length);
    const key = JSON.stringify([editable, context.client, rows]);
    if (list.dataset.key === key) {
      for (const check of list.querySelectorAll("input[data-action]")) check.checked = context.chosen.includes(check.dataset.action);
      return;
    }
    const mode = JSON.stringify([editable, context.client]);
    if (panel.dataset.mode !== mode) panel.open = !editable;
    panel.dataset.mode = mode;
    list.dataset.key = key;
    list.replaceChildren();
    for (const action of rows) {
      const row = el("li", "action-row");
      const title = carryTitle(action.text);
      const label = el(editable ? "label" : "div", "carry-item");
      label.append(el("span", "carry-title", title));
      if (editable) {
        const check = el("input");
        check.type = "checkbox";
        check.checked = context.chosen.includes(action.id);
        check.dataset.action = action.id;
        check.setAttribute("aria-label", "Raise on this call: " + title);
        check.onchange = async () => {
          const ids = [...list.querySelectorAll("input:checked")].map((input) => input.dataset.action);
          const response = await post("/api/actions/raise", {ids});
          if (!response.ok) check.checked = !check.checked;
        };
        label.prepend(check);
      }
      row.append(label);
      const metadata = [action.owner, action.due && "Due " + action.due,
        action.status !== "active" && statusNames[action.status]].filter(Boolean).join(" · ");
      if (metadata) row.append(el("p", "action-note carry-meta", metadata));
      if (title !== action.text) {
        const details = el("details", "carry-details");
        details.append(el("summary", "", "View details"), el("p", "carry-context", action.text));
        row.append(details);
      }
      list.append(row);
    }
    if (!rows.length) list.append(el("li", "action-note", "No open actions."));
  }

  function renderPrep(s) {
    const preparation = s.actions?.prepared;
    const live = s.running || s.state === "stopping";
    const select = $("client-choice");
    $("client-pick").hidden = live || !s.file || s.state === "save_failed";
    $("last-review").hidden = live || s.state === "saved";
    $("client-prep").hidden = $("client-pick").hidden && $("last-review").hidden;
    if (questionsFile !== s.file && choicesLoaded) {
      questionsFile = s.file;
      select.value = s.actions?.hint || "__unset";
    }
    const confirmed = preparation && preparation.client === select.value;
    $("confirm-client").disabled = select.value === "__unset" || Boolean(confirmed);
    $("client-status").textContent = confirmed ? "Confirmed: " + clientName(preparation.client) : "";
    if ($("client-status").dataset.error) $("client-status").textContent = $("client-status").dataset.error;
    renderHeader(s);
    renderCarry(confirmed && !live ? preparation : live ? s.actions.current : null, !live);
  }

  function field(label, value, type = "text", className = "") {
    const wrap = el("label", "", label + " ");
    const input = el("input", "action-field " + className);
    input.type = type;
    input.value = value || "";
    if (type === "text") input.maxLength = className === "action-text" ? 350 : 100;
    wrap.append(input);
    return {wrap, input};
  }

  function editLive(row, action, callId) {
    if ($("action-candidates").querySelector("form")) return;
    const form = el("form", "action-controls");
    const text = field("Action", action?.text, "text", "action-text");
    const owner = field("Owner", action?.owner);
    const due = field("Due", action?.due, "date");
    const save = el("button", "small", "Save");
    save.type = "submit";
    form.append(text.wrap, owner.wrap, due.wrap, save, liveButton("Cancel", () => {
      form.remove();
      liveKey = "";
      window.renderCallActions(state);
    }));
    row.append(form);
    text.input.required = true;
    text.input.focus();
    form.onsubmit = async (event) => {
      event.preventDefault();
      save.disabled = true;
      const response = await post("/api/actions/live", {
        call_id: callId, id: action?.id, new: !action, decision: "kept",
        text: text.input.value, owner: owner.input.value, due: due.input.value
      });
      if (!response.ok) { save.disabled = false; return; }
      form.remove();
      liveKey = "";
      if (state?.call_id === callId) {
        state.actions.current = response.result;
        window.renderCallActions(state);
      }
    };
  }

  function renderLive(s) {
    const live = $("live-actions");
    const context = s.actions?.current;
    live.hidden = !context || !(s.running || s.state === "stopping");
    if (live.hidden) return;
    $("action-client").textContent = clientName(context.client);
    $("add-live-action").disabled = !s.running;
    const actions = context.candidates.filter((a) => a.decision !== "dismissed");
    const key = JSON.stringify([s.call_id, actions]);
    const list = $("action-candidates");
    if (liveKey === key || list.querySelector("form")) return;
    liveKey = key;
    list.replaceChildren();
    const back = $("action-readback");
    back.replaceChildren();
    for (const action of actions) {
      const row = el("li", "action-row");
      const controls = el("div", "action-controls");
      controls.append(el("span", "", actionDescription(action)));
      if (action.decision === "kept") controls.append(el("span", "action-note", "Kept"));
      for (const [label, decision] of [["Keep", "kept"], ["Dismiss", "dismissed"]]) {
        if (label === "Keep" && action.decision === "kept") continue;
        controls.append(liveButton(label, () => post("/api/actions/live", {call_id: s.call_id, id: action.id, decision})));
      }
      controls.append(liveButton("Edit", () => editLive(row, action, s.call_id)));
      row.append(controls);
      list.append(row);
      if (action.decision === "kept") back.append(el("li", "", actionDescription(action)));
    }
    if (!actions.length) list.append(el("li", "action-note", "Agreed actions will appear here during the call."));
    $("readback").hidden = !back.children.length;
  }

  function clearPlan() {
    planVersion += 1;
    plan = null;
    $("file-proposal").hidden = true;
  }

  function sourceLabel(line) {
    return ["Line " + (line.id + 1), line.clock, line.speaker].filter(Boolean).join(" · ");
  }

  async function saveReviewAction(callId, change) {
    clearPlan();
    const version = requestVersion;
    const response = await post("/api/actions/review-edit", {call_id: callId, ...change});
    if (requestVersion !== version || review?.call_id !== callId) return false;
    if (response.ok) displayReview(response.result);
    else setReviewStatus(response.error, true);
    return response.ok;
  }

  function reviewRow(action, editable) {
    const row = el("li", "action-row");
    row.dataset.id = action.id;
    row.append(el("strong", "review-action-title", action.text),
      el("p", "action-note", "Owner: " + (action.owner || "Choose an owner")));
    if (action.source) {
      const source = action.source;
      const citation = el(source.text.length > 220 ? "details" : "div", "review-source");
      citation.append(el(source.text.length > 220 ? "summary" : "div", "", sourceLabel(source)),
        el("blockquote", "", source.text));
      row.append(citation);
    } else {
      row.append(el("p", "action-note", "Transcript line unavailable."));
    }
    if (editable) {
      const callId = review.call_id;
      const controls = el("div", "action-controls");
      controls.append(liveButton("Edit", () => editSavedAction(action)),
        liveButton("Remove", () => saveReviewAction(callId, {id: action.id, remove: true})));
      row.append(controls);
    }
    return row;
  }

  async function editSavedAction(action) {
    const callId = review.call_id;
    const version = ++requestVersion;
    const editor = $("review-editor");
    clearPlan();
    editor.hidden = false;
    $("make-preview").disabled = true;
    $("add-review-action").disabled = true;
    editor.replaceChildren(el("p", "action-note", "Loading transcript lines…"));
    const response = await post("/api/actions/review-lines", {call_id: callId});
    if (requestVersion !== version || review?.call_id !== callId) return;
    if (!response.ok) {
      displayReview(review);
      setReviewStatus(response.error, true);
      return;
    }
    const lines = response.result;
    const form = el("form");
    const fields = el("div", "action-controls");
    const text = field("Action", action?.text, "text", "action-text");
    const owner = field("Owner", action?.owner);
    const due = field("Due", action?.due, "date");
    text.input.required = owner.input.required = true;
    text.input.maxLength = 350;
    owner.input.maxLength = 100;
    const status = el("select");
    status.setAttribute("aria-label", "Action status");
    for (const [key, label] of Object.entries(statusNames)) status.append(new Option(label, key));
    status.value = action?.status || "active";
    const prior = el("select");
    prior.setAttribute("aria-label", "Update an existing action");
    if (!action && review.prior.length) {
      prior.append(new Option("New commitment", ""));
      for (const item of review.prior.filter(a => !review.actions.some(existing => existing.id === a.id))) {
        prior.append(new Option("Update: " + carryTitle(item.text), item.id));
      }
      prior.onchange = () => {
        const existing = review.prior.find(a => a.id === prior.value);
        text.input.value = existing?.text || "";
        owner.input.value = existing?.owner || "";
        due.input.value = existing?.due || "";
        status.value = existing?.status || "active";
      };
      fields.append(prior);
    }
    fields.append(text.wrap, owner.wrap, due.wrap, status);
    const evidence = el("div", "action-controls");
    const filter = field("Find a transcript line", "", "search");
    filter.input.placeholder = "Words, time, or line number";
    const line = el("select");
    line.setAttribute("aria-label", "Transcript line");
    line.required = true;
    const quote = el("p", "action-note");
    const selectedLine = () => lines.find(entry => String(entry.id) === line.value);
    const showQuote = () => { quote.textContent = selectedLine()?.text || ""; };
    function showLines(selected = line.value) {
      const term = filter.input.value.toLowerCase().trim();
      const matches = lines.filter(entry =>
        !term || (sourceLabel(entry) + " " + entry.text).toLowerCase().includes(term));
      const shown = matches.slice(-100).reverse();
      const current = lines.find(entry => String(entry.id) === selected);
      if (current && !shown.includes(current)) shown.unshift(current);
      line.replaceChildren(new Option(shown.length ? "Choose a transcript line" : "No matching lines", ""));
      for (const entry of shown) line.append(new Option(sourceLabel(entry) + " · " + entry.text.slice(0, 105), entry.id));
      line.value = selected;
      if (line.selectedIndex === -1) line.value = "";
      showQuote();
    }
    filter.input.oninput = () => showLines();
    line.onchange = showQuote;
    showLines(action?.line == null ? "" : String(action.line));
    evidence.append(filter.wrap, line);
    const controls = el("div", "action-controls");
    const keep = el("button", "small", "Save commitment");
    keep.type = "submit";
    controls.append(keep, liveButton("Cancel edit", () => displayReview(review)));
    form.append(fields, evidence, quote, controls);
    form.onsubmit = async event => {
      event.preventDefault();
      keep.disabled = true;
      const saved = await saveReviewAction(callId, {
        id: action?.id || prior.value || undefined,
        text: text.input.value, owner: owner.input.value, due: due.input.value,
        status: status.value, line: Number(line.value)
      });
      if (!saved) keep.disabled = false;
    };
    editor.replaceChildren(form);
    text.input.focus();
  }

  function displayReview(data) {
    review = data;
    requestVersion += 1;
    clearPlan();
    $("saved-review").hidden = false;
    $("actions-area").hidden = false;
    $("review-form").hidden = false;
    const pending = review.status === "pending";
    $("review-controls").hidden = !pending || !review.client;
    $("add-review-action").hidden = !pending;
    $("add-review-action").disabled = false;
    $("review-editor").hidden = true;
    $("review-editor").replaceChildren();
    const list = $("review-actions"), incomplete = $("review-incomplete");
    list.replaceChildren();
    incomplete.replaceChildren();
    for (const action of review.actions) {
      const target = pending && action.needs_details ? incomplete : list;
      target.append(reviewRow(action, pending));
    }
    if (!list.children.length) list.append(el("li", "action-note", "No agreed actions recorded."));
    $("incomplete-actions").hidden = !incomplete.children.length;
    $("incomplete-actions").open = Boolean(incomplete.children.length);
    $("make-preview").disabled = Boolean(incomplete.children.length);
    const findings = $("improvement-findings");
    findings.replaceChildren();
    for (const finding of review.findings) {
      const row = el("li", "action-row");
      row.append(el("strong", "", finding.kind), el("p", "action-note", finding.evidence),
        el("p", "action-note", "Proposed change: " + finding.change), el("p", "action-note", "Verify: " + finding.check));
      findings.append(row);
    }
    $("review-improvements").hidden = !findings.children.length;
    if (review.status === "filed") setReviewStatus("Changes filed to " + review.destination + ".");
    else if (review.status === "canceled") setReviewStatus("Filing canceled.");
    else if (!review.client) setReviewStatus("Saved without a client.");
    else setReviewStatus(clientName(review.client) + " · Saved call " + review.call_id);
  }

  async function loadReview(callId) {
    const started = ++requestVersion;
    $("saved-review").hidden = false;
    $("actions-area").hidden = false;
    $("review-form").hidden = true;
    setReviewStatus("Loading saved review…");
    const response = await post("/api/actions/review", callId ? {call_id: callId} : {});
    if (started !== requestVersion) return;
    if (!response.ok) {
      setReviewStatus(response.error || "The saved review could not load. Try again.", true);
      return;
    }
    displayReview(response.result);
  }

  $("client-choice").onchange = () => {
    delete $("client-status").dataset.error;
    if (state) renderPrep(state);
  };
  $("confirm-client").onclick = async () => {
    $("confirm-client").disabled = true;
    delete $("client-status").dataset.error;
    const selection = $("client-choice").value;
    const response = await post("/api/actions/client", {client: selection});
    if (!response.ok) $("client-status").dataset.error = response.error || "Could not load open actions. Try again.";
    if (state) {
      if (response.ok) state.actions.prepared = response.result;
      renderPrep(state);
    }
  };
  $("last-review").onclick = () => loadReview();
  $("add-live-action").onclick = () => {
    if ($("action-candidates").querySelector("form")) return;
    const row = el("li", "action-row");
    $("action-candidates").append(row);
    editLive(row, null, state.call_id);
  };
  $("add-review-action").onclick = () => editSavedAction();
  $("make-preview").onclick = async () => {
    clearPlan();
    const started = planVersion;
    const callId = review.call_id;
    const actions = review.actions.map(action => action.id);
    const response = await post("/api/actions/preview", {call_id: callId, actions});
    if (started !== planVersion || review?.call_id !== callId) return;
    if (!response.ok) { setReviewStatus(response.error, true); return; }
    plan = response.result;
    $("file-proposal").hidden = false;
    $("exact-file-changes").open = true;
    $("review-destination").textContent = "Write to " + plan.destination;
    $("action-diff").textContent = plan.diff;
    $("approve-filing").disabled = false;
    setReviewStatus("Check the exact changes below before filing.");
  };
  $("approve-filing").onclick = async () => {
    if (!plan || !review) return;
    const callId = review.call_id;
    $("approve-filing").disabled = true;
    const response = await post("/api/actions/approve", {call_id: callId, plan: plan.id});
    if (!response.ok) {
      if (response.error?.includes("changed")) {
        clearPlan();
        await loadReview(callId);
      }
      else $("approve-filing").disabled = false;
      setReviewStatus(response.error || "Filing could not finish. Try again.", true);
      return;
    }
    await loadReview(callId);
  };
  $("cancel-filing").onclick = async () => {
    const response = await post("/api/actions/cancel", {call_id: review.call_id});
    if (response.ok) await loadReview(review.call_id);
    else setReviewStatus(response.error, true);
  };
  $("refresh-client-actions").onclick = async () => {
    clearPlan();
    const response = await post("/api/actions/refresh", {call_id: review.call_id});
    if (response.ok) displayReview(response.result);
    else setReviewStatus(response.error, true);
  };

  window.renderCallActions = (s) => {
    if (!s.actions) return;
    renderPrep(s);
    renderLive(s);
    if (s.running || s.state === "stopping") {
      if (!$("saved-review").hidden) requestVersion += 1;
      $("saved-review").hidden = true;
      loadedCall = null;
    } else if (s.state === "save_failed") {
      $("saved-review").hidden = false;
      $("review-form").hidden = true;
      setReviewStatus("Call save failed. Try saving again before filing.", true);
    } else if (s.state === "saved" && s.call_id !== loadedCall) {
      loadedCall = s.call_id;
      loadReview(s.call_id);
    }
    $("actions-area").hidden = $("live-actions").hidden && $("saved-review").hidden;
  };
  if (state) window.renderCallActions(state);
  loadClients();
})();
