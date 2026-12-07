const clock = document.querySelector("[data-clock-time]");
if (clock) {
  const clockDate = document.querySelector("[data-clock-date]");
  const timeFormat = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Europe/London", hour: "2-digit", minute: "2-digit", hourCycle: "h23"
  });
  const dateFormat = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Europe/London", day: "2-digit", month: "long", year: "numeric"
  });
  function updateClock() {
    const now = new Date();
    clock.textContent = timeFormat.format(now);
    clockDate.textContent = dateFormat.format(now);
    clock.closest("time").dateTime = now.toISOString();
  }
  updateClock();
  window.setInterval(updateClock, 1000);
}

for (const select of document.querySelectorAll("select[data-submit-on-change]")) {
  select.addEventListener("change", () => select.form.requestSubmit());
}

for (const execFunction of document.querySelectorAll("[data-exec-function]")) {
  const input = execFunction.querySelector("input");
  const fundFunction = input.form.elements.fund_function;
  function syncExecFunction() {
    const executive = fundFunction.value === "e";
    execFunction.hidden = !executive;
    input.disabled = !executive;
  }
  fundFunction.addEventListener("change", syncExecFunction);
  syncExecFunction();
}

const pitchRefresh = document.querySelector("[data-pitch-refresh]");
if (pitchRefresh) {
  const delay = Math.min(Number(pitchRefresh.dataset.pitchRefresh), 2_147_483_647);
  window.setTimeout(function refreshPitches() {
    if (document.activeElement?.closest(".pitch-filters")) {
      window.setTimeout(refreshPitches, 5000);
      return;
    }
    window.location.reload();
  }, delay);
}

const memberRoster = document.querySelector("[data-member-roster]");
if (memberRoster) {
  const form = memberRoster.form;
  const year = form.elements[memberRoster.dataset.yearField];
  const date = form.elements[memberRoster.dataset.dateField];
  const submit = form.querySelector('button[type="submit"]');
  const members = memberRoster.querySelector("[data-roster-members]");
  const errors = memberRoster.querySelector("[data-roster-errors]");
  const failure = memberRoster.querySelector("[data-roster-failure]");
  let rosterRequest;

  async function loadEligibleMembers(event) {
    const excluded = event?.currentTarget === date && date ? new Set(
      Array.from(members.querySelectorAll('input[type="checkbox"]:not(:checked)'), input => input.value)
    ) : new Set();
    rosterRequest?.abort();
    const controller = new AbortController();
    rosterRequest = controller;
    submit.disabled = true;
    failure.hidden = true;
    members.setAttribute("aria-busy", "true");
    members.textContent = "Loading eligible members…";
    errors.textContent = "";
    const url = new URL(memberRoster.dataset.memberRoster, window.location.origin);
    url.searchParams.set("year", year.value);
    if (date?.value) url.searchParams.set("date", date.value.slice(0, 10));
    try {
      const response = await fetch(url, { signal: controller.signal });
      if (!response.ok || response.redirected) throw new Error("Could not load members");
      const roster = await response.text();
      if (controller.signal.aborted) return;
      members.innerHTML = roster;
      for (const input of members.querySelectorAll('input[type="checkbox"]')) {
        if (excluded.has(input.value)) input.checked = false;
      }
      submit.disabled = false;
    } catch {
      if (controller.signal.aborted) return;
      members.textContent = "";
      failure.hidden = false;
    } finally {
      if (!controller.signal.aborted) members.removeAttribute("aria-busy");
    }
  }

  year.addEventListener("change", loadEligibleMembers);
  date?.addEventListener("change", loadEligibleMembers);
  memberRoster.querySelector("[data-roster-retry]").addEventListener("click", loadEligibleMembers);
}

const meetingCounts = document.querySelector("[data-meeting-counts]");
if (meetingCounts) {
  const meetingType = meetingCounts.form.elements.meeting_type;
  meetingType.addEventListener("change", () => { meetingCounts.checked = meetingType.value !== "social"; });
}

const assetConfirmation = document.querySelector("[data-asset-confirmation]");
if (assetConfirmation) {
  function updateAssetConfirmation() {
    assetConfirmation.setCustomValidity(assetConfirmation.checked ? "" : assetConfirmation.dataset.assetConfirmation);
  }
  assetConfirmation.addEventListener("invalid", updateAssetConfirmation);
  assetConfirmation.addEventListener("change", updateAssetConfirmation);
  assetConfirmation.form.elements.asset_id.addEventListener("change", () => {
    assetConfirmation.checked = false;
    updateAssetConfirmation();
  });
}

for (const confirmation of document.querySelectorAll("[data-confirm-ticker]")) {
  const ticker = confirmation.form.elements[confirmation.dataset.confirmTicker];
  ticker.addEventListener("input", () => { confirmation.checked = false; });
}

for (const row of document.querySelectorAll("[data-attendance-row]")) {
  const status = row.querySelector("[data-attended-statuses]");
  const attendedStatuses = status.dataset.attendedStatuses.split(" ");
  const absenceReason = row.querySelector("[data-absence-field]");
  function updateAbsenceFields() {
    absenceReason.disabled = attendedStatuses.includes(status.value);
  }
  status.addEventListener("change", updateAbsenceFields);
  updateAbsenceFields();
}

const pitchingMembers = document.querySelector("[data-pitching-members]");
if (pitchingMembers) {
  const search = pitchingMembers.querySelector('input[type="search"]');
  const selected = pitchingMembers.querySelector("[data-pitching-selected]");
  const results = pitchingMembers.querySelector("[data-pitching-results]");
  const status = pitchingMembers.querySelector("[role=status]");
  const errors = pitchingMembers.querySelector("#pitching-member-errors");
  const yearField = pitchingMembers.form.elements[pitchingMembers.dataset.pitchingYearField];
  let timer;
  let searchRequest;

  function pitchingYear() {
    return yearField ? yearField.value : pitchingMembers.dataset.pitchingYear;
  }

  function updatePitchingValidity() {
    search.setCustomValidity(selected.childElementCount ? "" : "Add at least one pitching member.");
  }

  function clearPitchingSearch(message = "") {
    window.clearTimeout(timer);
    searchRequest?.abort();
    results.replaceChildren();
    status.textContent = message;
  }

  async function findPitchingMembers(query) {
    const controller = new AbortController();
    searchRequest = controller;
    status.textContent = "Searching enrolled members…";
    const url = new URL(pitchingMembers.dataset.pitchingMembers, window.location.origin);
    url.searchParams.set("q", query);
    url.searchParams.set("year", pitchingYear());
    try {
      const response = await fetch(url, { signal: controller.signal });
      if (!response.ok || response.redirected) throw new Error("Could not search members");
      const matches = await response.text();
      if (controller.signal.aborted) return;
      results.innerHTML = matches;
      const selectedIds = new Set(Array.from(selected.children, row => row.dataset.pitchMember));
      for (const row of results.children) {
        if (selectedIds.has(row.dataset.pitchMember)) {
          const add = row.querySelector("button");
          add.disabled = true;
          add.textContent = "Selected";
          add.removeAttribute("aria-label");
        }
      }
      status.textContent = results.childElementCount ? "" : "No matching enrolled members.";
    } catch {
      if (!controller.signal.aborted) status.textContent = "The member search failed. Try typing again.";
    }
  }

  search.addEventListener("input", () => {
    clearPitchingSearch();
    const query = search.value.trim();
    if (query) timer = window.setTimeout(() => findPitchingMembers(query), 200);
  });
  search.addEventListener("keydown", event => {
    if (event.key === "Enter" || event.key === "ArrowDown") {
      event.preventDefault();
      results.querySelector("button:not(:disabled)")?.focus();
    } else if (event.key === "Escape") {
      clearPitchingSearch();
    }
  });

  pitchingMembers.addEventListener("click", event => {
    const button = event.target.closest("[data-pitch-member-action]");
    if (!button) return;
    const row = button.closest("[data-pitch-member]");
    const name = row.querySelector("[data-pitch-member-name]").textContent;
    const removing = row.parentElement === selected;
    if (removing) {
      row.remove();
    } else {
      const input = document.createElement("input");
      input.type = "hidden";
      input.name = "pitching_member_ids";
      input.value = row.dataset.pitchMember;
      row.append(input);
      button.textContent = "Remove";
      button.setAttribute("aria-label", `Remove ${name}`);
      selected.append(row);
    }
    search.value = "";
    clearPitchingSearch(`${name} ${removing ? "removed" : "added"}.`);
    errors.textContent = "";
    updatePitchingValidity();
    search.focus();
  });

  yearField?.addEventListener("change", () => {
    const hadSelections = selected.childElementCount > 0;
    selected.replaceChildren();
    search.value = "";
    search.disabled = !pitchingYear();
    clearPitchingSearch();
    errors.textContent = "";
    if (hadSelections) status.textContent = "Academic year changed. Select pitching members for this year.";
    updatePitchingValidity();
  });
  updatePitchingValidity();
}


const passwordSetup = document.querySelector("[data-password-setup]");
if (passwordSetup) {
  if (location.hash) {
    passwordSetup.elements.token.value = location.hash.slice(1);
    history.replaceState(null, "", location.pathname + location.search);
  }
  if (!passwordSetup.elements.token.value) {
    passwordSetup.hidden = true;
    document.querySelector("[data-password-link-missing]").hidden = false;
  }
}

const privateLink = document.querySelector("[data-private-link]");
if (privateLink) {
  privateLink.addEventListener("focus", () => privateLink.select());
}

for (const button of document.querySelectorAll("[data-row-details]")) {
  const row = document.getElementById(button.getAttribute("aria-controls"));
  button.addEventListener("click", () => {
    row.hidden = !row.hidden;
    button.setAttribute("aria-expanded", String(!row.hidden));
  });
}

for (const scale of document.querySelectorAll("[data-sentiment-scale]")) {
  const gauge = scale.querySelector("[data-sentiment-gauge]");
  const dial = scale.querySelector("[data-sentiment-dial]");
  const score = scale.querySelector("[data-sentiment-input]");
  const control = scale.querySelector("[data-sentiment-control]");
  const unknown = scale.querySelector("[data-sentiment-unknown]");
  const error = scale.querySelector("[data-sentiment-error]");
  const category = scale.parentElement.matches(".sentiment-category") ? scale.parentElement : null;
  const drivers = category ? [...category.querySelectorAll("[data-driver-toggle]")] : [];
  let needsDriver = false;

  function updateGauge() {
    score.disabled = Boolean(unknown?.checked);
    const value = Number(score.value);
    const rated = !score.disabled && score.value.trim() !== "" && Number.isFinite(value)
      && Math.abs(value) <= 2;
    const text = rated ? (value > 0 ? "+" : "") + value.toFixed(2) : "";

    dial.toggleAttribute("data-unrated", !rated);
    control.value = rated ? score.value : "0";
    const direction = value < 0 ? "Oppose" : value > 0 ? "Support" : "Neutral";
    control.setAttribute("aria-valuetext", rated ? direction + " " + text :
      unknown?.checked ? "Insufficient information" : "Unrated. Press Enter for neutral.");
    if (rated) dial.style.setProperty("--thumb-angle", value * 45 + "deg");

    needsDriver = rated && category !== null && !drivers.some(driver => driver.checked);
    let message = "";
    if (needsDriver) {
      message = "Select at least one driver for this category.";
    } else if (!rated && !unknown?.checked) {
      message = unknown ? "Choose a rating or Insufficient information." : "Choose a rating for this driver.";
    }
    control.setCustomValidity(message);
    error.textContent = message;
    if (!message) {
      error.hidden = true;
      control.removeAttribute("aria-invalid");
      control.removeAttribute("aria-describedby");
    }
  }

  function selectScore(value) {
    if (unknown) unknown.checked = false;
    score.value = value;
    updateGauge();
  }

  function selectAngle(event) {
    const bounds = dial.getBoundingClientRect();
    const x = event.clientX - (bounds.left + bounds.width / 2);
    const y = Math.max(0, bounds.bottom - event.clientY);
    const value = 4 * Math.atan2(x, y) / Math.PI;
    selectScore((Math.round(value * 100) / 100).toFixed(2));
  }

  dial.addEventListener("pointerdown", event => {
    if (event.button !== 0) return;
    dial.setPointerCapture(event.pointerId);
    selectAngle(event);
  });
  dial.addEventListener("pointermove", event => {
    if (dial.hasPointerCapture(event.pointerId)) selectAngle(event);
  });

  control.addEventListener("input", () => selectScore(control.value));
  control.addEventListener("keydown", event => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      selectScore(control.value);
    }
  });
  control.addEventListener("invalid", () => {
    const details = needsDriver ? category.querySelector("details") : scale.closest("details");
    if (details) details.open = true;
    error.hidden = false;
    control.setAttribute("aria-invalid", "true");
    control.setAttribute("aria-describedby", error.id);
  });
  unknown?.addEventListener("change", updateGauge);
  for (const driver of drivers) driver.addEventListener("change", updateGauge);
  gauge.hidden = false;
  updateGauge();
}

for (const driver of document.querySelectorAll("[data-sentiment-driver]")) {
  const toggle = driver.querySelector("[data-driver-toggle]");
  const fields = driver.querySelector("[data-driver-fields]");

  function showDriverFields() {
    fields.hidden = !toggle.checked;
    fields.disabled = !toggle.checked;
  }

  toggle.addEventListener("change", showDriverFields);
  showDriverFields();
}
