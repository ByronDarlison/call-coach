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

  function reviewRow(action, enabled, approved) {
    const row = el("li", "action-row");
    row.dataset.id = action.id;
    const checked = el("input");
    checked.type = "checkbox";
    checked.checked = approved;
    checked.disabled = !enabled;
    const label = el("label", "", "Include");
    label.prepend(checked);
    const text = field("Action", action.text, "text", "action-text");
    const owner = field("Owner", action.owner);
    const due = field("Due", action.due, "date");
    const status = el("select");
    for (const [key, name] of Object.entries(statusNames)) status.append(new Option(name, key, false, key === action.status));
    status.setAttribute("aria-label", "Action status");
    const bar = el("div", "action-controls");
    bar.append(label, text.wrap, owner.wrap, due.wrap, status);
    for (const value of [text.input, owner.input, due.input, status]) value.disabled = !enabled || !approved;
    checked.onchange = () => {
      for (const value of [text.input, owner.input, due.input, status]) value.disabled = !checked.checked;
    };
    row.append(bar);
    if (action.kind === "update") {
      const previous = review.prior.find((item) => item.id === action.id);
      if (previous) row.append(el("p", "action-note", "Previously: " + actionDescription(previous)));
    }
    return row;
  }

  function displayReview(data) {
    review = data;
    requestVersion += 1;
    clearPlan();
    $("saved-review").hidden = false;
    $("actions-area").hidden = false;
    $("review-form").hidden = false;
    const pending = review.status === "pending" && Boolean(review.client);
    $("review-controls").hidden = !pending;
    $("review-recap").disabled = !pending;
    $("review-recap").value = review.reviewed_recap || review.recap;
    const list = $("review-actions"), existing = $("review-existing");
    list.replaceChildren();
    existing.replaceChildren();
    const submitted = review.reviewed_actions ? new Map(review.reviewed_actions.map((a) => [a.id, a])) : null;
    const candidates = review.candidates.filter((a) => a.decision !== "dismissed");
    const visible = review.status === "filed" ? review.reviewed_actions || [] : candidates;
    for (const action of visible) {
      const selected = submitted ? submitted.has(action.id) : action.decision === "kept";
      list.append(reviewRow({...action, ...(submitted?.get(action.id) || {})}, pending, selected));
    }
    if (!visible.length) list.append(el("li", "action-note", "No proposed actions from this call."));
    const shown = new Set(visible.map((a) => a.id));
    if (pending) {
      for (const action of review.prior.filter((a) => !shown.has(a.id))) {
        existing.append(reviewRow({...action, ...(submitted?.get(action.id) || {}), kind: "update"},
          true, Boolean(submitted?.has(action.id))));
      }
    }
    $("existing-actions").hidden = !existing.children.length;
    const findings = $("improvement-findings");
    findings.replaceChildren();
    for (const finding of review.findings) {
      const row = el("li", "action-row");
      row.append(el("strong", "", finding.kind), el("p", "action-note", finding.evidence),
        el("p", "action-note", "Proposed change: " + finding.change), el("p", "action-note", "Verify: " + finding.check));
      findings.append(row);
    }
    if (!review.findings.length) findings.append(el("li", "action-note", "No material issues found in this call."));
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
  $("review-form").addEventListener("input", clearPlan);
  $("make-preview").onclick = async () => {
    clearPlan();
    const started = planVersion;
    const callId = review.call_id;
    const actions = [...$("review-form").querySelectorAll("li[data-id]")].map((row) => {
      const [include, text, owner, due] = row.querySelectorAll("input");
      return include.checked ? {id: row.dataset.id, text: text.value, owner: owner.value,
        due: due.value, status: row.querySelector("select").value} : null;
    }).filter(Boolean);
    const response = await post("/api/actions/preview", {call_id: callId, recap: $("review-recap").value, actions});
    if (started !== planVersion || review?.call_id !== callId) return;
    if (!response.ok) { setReviewStatus(response.error, true); return; }
    plan = response.result;
    $("file-proposal").hidden = false;
    $("exact-file-changes").open = false;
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
      if (response.error?.includes("changed")) clearPlan();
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
