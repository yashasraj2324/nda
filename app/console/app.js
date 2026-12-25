"use strict";
document.addEventListener("click", (event) => {
  const id = event.target.dataset && event.target.dataset.copy;
  if (!id) return;
  const field = document.getElementById(id);
  field.select(); // if the clipboard is refused, Ctrl+C still works
  if (navigator.clipboard) {
    navigator.clipboard.writeText(field.value).then(() => { event.target.textContent = "Copied"; }, () => {});
  }
});

// Refreshes the parts marked data-live every 10 s without touching a half-typed form.
document.addEventListener("submit", (event) => {
  const question = event.target.dataset.confirm;
  if (question && !window.confirm(question)) { event.preventDefault(); return; }
  if (event.target.method === "post") {
    for (const button of event.target.querySelectorAll("button")) button.disabled = true;
  }
});

setInterval(async () => {
  if (document.hidden || !document.querySelector("[data-live]")) return;
  try {
    const response = await fetch(document.body.dataset.refresh || window.location.href, { credentials: "same-origin" });
    if (!response.ok) return;
    const fresh = new DOMParser().parseFromString(await response.text(), "text/html");
    for (const old of document.querySelectorAll("[data-live]")) {
      const next = fresh.getElementById(old.id);
      if (next) old.replaceWith(document.importNode(next, true));
    }
    const controls = document.getElementById("controls");
    const freshControls = fresh.getElementById("controls");
    if (controls && freshControls && controls.dataset.state !== freshControls.dataset.state) {
      document.getElementById("stale").hidden = false;
    }
  } catch (error) { /* offline: try again on the next tick */ }
}, 10000);
