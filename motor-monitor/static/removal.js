"use strict";

async function removalRequest(path, payload) {
  const response = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload)});
  const reply = await response.json();
  if (!response.ok) throw new Error(reply.error || "The request could not be confirmed.");
  return reply;
}

function confirmRemoval(title, description, path, data, onSuccess) {
  const dialog = document.createElement("dialog");
  dialog.className = "removal";
  dialog.setAttribute("aria-labelledby", "remove-title");
  dialog.innerHTML = '<form><h2 id="remove-title"></h2><p></p>' +
    '<label>Deletion code<input type="password" required autocomplete="off" maxlength="128"></label>' +
    '<p role="alert"></p><div><button type="button" autofocus>Cancel</button>' +
    '<button class="danger" type="submit">Delete permanently</button></div></form>';
  dialog.querySelector("h2").textContent = title;
  dialog.querySelector("p").textContent = description;
  const input = dialog.querySelector("input");
  const buttons = dialog.querySelectorAll("button");
  buttons[0].onclick = () => dialog.close();
  dialog.oncancel = event => { if (buttons[1].disabled) event.preventDefault(); };
  dialog.onclose = () => dialog.remove();
  dialog.querySelector("form").onsubmit = async e => {
    e.preventDefault();
    buttons.forEach(b => b.disabled = true);
    try {
      const result = await removalRequest(path, {...data, code: input.value.trim()});
      dialog.close();
      onSuccess(result);
    } catch (err) {
      dialog.querySelector('[role="alert"]').textContent = err.message;
      buttons.forEach(b => b.disabled = false);
    } finally {
      input.value = "";
    }
  };
  document.body.append(dialog);
  dialog.showModal();
}
