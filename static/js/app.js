/* PulseRoom client.
 *
 * The server owns all state; this file only:
 *   1. keeps the composer honest (never silently lose typed text),
 *   2. reports the socket's real status to the user,
 *   3. asks for catch-up after a reconnect,
 *   4. shows only the affordances this user is actually allowed to use
 *      (the server re-checks every one of them).
 */
(function () {
  "use strict";

  var shell = document.querySelector("[data-room-shell]");
  if (!shell) return;

  var currentUserId = shell.dataset.currentUserId || "";
  var sendCapable = shell.dataset.sendCapable === "true" || shell.dataset.canSend === "true";
  var canSend = shell.dataset.canSend === "true";
  var canModerate = shell.dataset.canModerate === "true";

  var list = document.getElementById("message-list");
  var composer = document.getElementById("composer");
  var composerStatus = document.getElementById("composer-status");
  var composerStatusText = document.getElementById("composer-status-text");
  var bodyField = document.getElementById("message-body");
  var idField = document.getElementById("client-message-id");
  var actionForm = document.getElementById("action-form");
  var statePill = document.getElementById("connection-state");

  var pendingSend = null;
  var pendingThreadSend = null;
  var hasConnectedOnce = false;
  var liveSocket = null;
  var typingActive = false;
  var typingStopTimer = null;
  var heartbeatTimer = null;
  var heartbeatTicks = 0;
  var lastSeenHigh = 0;
  var catchupInFlight = false;
  var catchupWatchdog = null;
  var muteExpiryTimer = null;
  // Personal mute must survive peer mute OOB payloads that only carry the
  // latest muted member id (see room_state.html). Seed from SSR room-state.
  var selfMutedUntil = "";

  var TYPING_IDLE_MS = 4000;
  var HEARTBEAT_MS = 25000;
  var CATCHUP_WATCHDOG_MS = 20000;
  // Periodic catch-up covers silent channel-layer drops for slow consumers
  // that stay connected (channels-redis capacity overflow does not raise).
  var CATCHUP_EVERY_HEARTBEATS = 3;

  function uuid() {
    if (window.crypto && window.crypto.randomUUID) return window.crypto.randomUUID();
    return String(Date.now()) + "-" + String(Math.random()).slice(2);
  }

  function setState(text, kind) {
    if (!statePill) return;
    statePill.textContent = text;
    statePill.className = "connection-pill" + (kind ? " " + kind : "");
  }

  function highestSeq() {
    var seq = 0;
    document.querySelectorAll("[data-seq]").forEach(function (node) {
      var value = Number(node.dataset.seq || 0);
      if (value > seq) seq = value;
    });
    return seq;
  }

  function atBottom() {
    if (!list) return true;
    return list.scrollHeight - list.scrollTop - list.clientHeight < 80;
  }

  function scrollToBottom() {
    if (list) list.scrollTop = list.scrollHeight;
  }

  /* A replay frame can re-append a row that is already on screen. Keep the copy
   * with the highest room_state_seq - that is the freshest revision - not just
   * the first one we happened to render.
   *
   * Scoped per container on purpose: a thread root legitimately appears both in
   * the timeline and at the top of its thread panel, and a document-wide sweep
   * would delete one of them. */
  function dedupe(container) {
    if (!container) return;
    var best = Object.create(null);
    container.querySelectorAll("[data-message-id]").forEach(function (node) {
      var id = node.getAttribute("data-message-id");
      var stateSeq = Number(node.dataset.stateSeq || 0);
      var incumbent = best[id];
      if (!incumbent) {
        best[id] = node;
      } else if (stateSeq >= Number(incumbent.dataset.stateSeq || 0)) {
        incumbent.remove();
        best[id] = node;
      } else {
        node.remove();
      }
    });
  }

  function dedupeAll() {
    dedupe(list);
    dedupe(document.getElementById("thread-body"));
  }

  /* Order rows by commit_seq: a replay frame appends to the end of the list,
   * but its rows may be older than something already rendered. */
  function sortRows(container) {
    container = container || list;
    if (!container) return;
    var rows = Array.prototype.slice.call(container.querySelectorAll("[data-seq]"));
    var ordered = true;
    for (var i = 1; i < rows.length; i += 1) {
      if (Number(rows[i].dataset.seq || 0) < Number(rows[i - 1].dataset.seq || 0)) {
        ordered = false;
        break;
      }
    }
    if (ordered) return;
    rows
      .slice()
      .sort(function (a, b) {
        return Number(a.dataset.seq || 0) - Number(b.dataset.seq || 0);
      })
      .forEach(function (node) {
        container.appendChild(node);
      });
  }

  function scheduleMuteExpiry() {
    window.clearTimeout(muteExpiryTimer);
    muteExpiryTimer = null;
    if (!selfMutedUntil) return;
    var remaining = Date.parse(selfMutedUntil) - Date.now();
    if (remaining <= 0) {
      selfMutedUntil = "";
      applyRoomState();
      return;
    }
    muteExpiryTimer = window.setTimeout(function () {
      selfMutedUntil = "";
      applyRoomState();
    }, remaining + 50);
  }

  function applyRoomState() {
    var node = document.getElementById("room-state");
    if (!node) return;
    var state = node.dataset.roomState || "active";
    var mutedUser = node.dataset.mutedUserId || "";
    var mutedUntil = node.dataset.mutedUntil || "";
    // Only update personal mute from an OOB that targets this user. A peer's
    // mute must not clear ours when #room-state is replaced.
    if (mutedUser !== "" && mutedUser === currentUserId) {
      selfMutedUntil =
        mutedUntil && Date.parse(mutedUntil) > Date.now() ? mutedUntil : "";
    }
    if (selfMutedUntil && Date.parse(selfMutedUntil) <= Date.now()) {
      selfMutedUntil = "";
    }
    var mutedSelf = !!(selfMutedUntil && Date.parse(selfMutedUntil) > Date.now());

    var roomActive = state === "active";
    var roomLocked = state === "locked";
    // Mirror server policy: archived/deleted cannot send; locked only
    // moderators; mute blocks send. sendCapable ignores transient mute.
    if (!roomActive) {
      canSend = false;
    } else if (mutedSelf) {
      canSend = false;
    } else if (roomLocked) {
      canSend = canModerate;
    } else {
      canSend = sendCapable && !mutedSelf;
    }
    shell.dataset.canSend = canSend ? "true" : "false";

    if (composer) {
      composer.hidden = !canSend;
      composer.querySelectorAll("textarea, button, input").forEach(function (el) {
        el.disabled = !canSend;
      });
    }
    if (composerStatus) {
      composerStatus.hidden = canSend;
      if (!canSend && composerStatusText) {
        if (mutedSelf) {
          var when = new Date(selfMutedUntil);
          composerStatusText.textContent =
            "You are muted until " +
            when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) +
            ".";
        } else if (state === "archived") {
          composerStatusText.textContent = "This room is archived.";
        } else if (state === "locked") {
          composerStatusText.textContent = "This room is locked to moderators.";
        } else {
          composerStatusText.textContent = "You have read-only access to this room.";
        }
      }
    }
    var threadComposer = document.getElementById("thread-composer");
    if (threadComposer) {
      threadComposer.hidden = !canSend;
      threadComposer.querySelectorAll("textarea, button, input").forEach(function (el) {
        el.disabled = !canSend;
      });
    }
    scheduleMuteExpiry();
  }

  function syncThreadCopies() {
    var body = document.getElementById("thread-body");
    if (!body) return;
    body.querySelectorAll("[data-message-id]").forEach(function (threadNode) {
      var id = threadNode.getAttribute("data-message-id");
      var timeline = document.getElementById("timeline-msg-" + id);
      if (!timeline) return;
      var clone = timeline.cloneNode(true);
      clone.id = "thread-msg-" + id;
      clone.removeAttribute("hx-swap-oob");
      threadNode.replaceWith(clone);
    });
  }

  function applyAffordances(root) {
    applyRoomState();
    (root || document).querySelectorAll(".message").forEach(function (node) {
      var mine = node.dataset.senderId === currentUserId && currentUserId !== "";
      var tombstoned = node.classList.contains("tombstone");

      // Existing reaction counts and the "N replies" chip are information, not
      // affordances: they stay visible for everyone and are only made inert.
      node.querySelectorAll(".reaction-chip, .thread-chip").forEach(function (chip) {
        chip.disabled = chip.classList.contains("reaction-chip") ? !canSend : false;
      });

      // Only the hover toolbar is permission-gated.
      node.querySelectorAll(".message-actions [data-action]").forEach(function (button) {
        var action = button.dataset.action;
        var allowed = false;
        if (tombstoned) allowed = false;
        else if (action === "edit") allowed = mine && canSend;
        else if (action === "delete") allowed = canSend && (mine || canModerate);
        else if (action === "react") allowed = canSend;
        // Replying to a reply joins the same thread, so the affordance only
        // belongs on roots.
        else if (action === "thread") allowed = canSend && !node.dataset.parentId;
        else if (action === "pin") allowed = canModerate;
        button.hidden = !allowed;
      });
    });
  }

  // #notice is replaced wholesale by an out-of-band swap, so any cached
  // reference goes stale the first time the server says anything.
  function notice() {
    return document.getElementById("notice");
  }

  function noticeIsError() {
    var node = notice();
    return !!node && node.dataset.kind === "error";
  }

  function clearNotice() {
    var node = notice();
    if (node) {
      node.textContent = "";
      node.className = "notice";
      delete node.dataset.kind;
    }
  }

  // --- composer --------------------------------------------------------------

  function primeComposer() {
    if (idField && !idField.value) idField.value = uuid();
  }

  function submitForm(form) {
    if (!form) return;
    if (typeof form.requestSubmit === "function") form.requestSubmit();
    else form.dispatchEvent(new Event("submit", { cancelable: true, bubbles: true }));
  }

  function sendJSON(payload) {
    if (!liveSocket) return false;
    try {
      liveSocket.send(JSON.stringify(payload));
      return true;
    } catch (err) {
      return false;
    }
  }

  // --- typing indicator ------------------------------------------------------

  function stopTyping() {
    window.clearTimeout(typingStopTimer);
    typingStopTimer = null;
    if (!typingActive) return;
    typingActive = false;
    sendJSON({ type: "typing.stop" });
  }

  function noteTyping() {
    if (!typingActive) {
      typingActive = true;
      sendJSON({ type: "typing.start" });
    }
    // One "still typing" round trip at most every TYPING_IDLE_MS, and an
    // automatic stop once the person actually pauses.
    window.clearTimeout(typingStopTimer);
    typingStopTimer = window.setTimeout(stopTyping, TYPING_IDLE_MS);
  }

  // Delegated so the thread composer, which is swapped in later, is covered too.
  document.addEventListener("input", function (event) {
    if (event.target === bodyField || event.target.id === "thread-body-input") noteTyping();
  });

  document.addEventListener("keydown", function (event) {
    var target = event.target;
    var isComposerField = target === bodyField || target.id === "thread-body-input";
    if (!isComposerField) return;
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      stopTyping();
      submitForm(target.closest("form"));
    } else if (event.key === "Escape") {
      stopTyping();
    }
  });

  document.body.addEventListener("htmx:wsBeforeSend", function (event) {
    if (event.target && event.target.id === "thread-composer") {
      var threadId = event.target.querySelector("#thread-client-message-id");
      if (threadId && !threadId.value) threadId.value = uuid();
      var threadArea = event.target.querySelector("#thread-body-input");
      pendingThreadSend = {
        body: threadArea ? threadArea.value : "",
        clientMessageId: threadId ? threadId.value : "",
      };
      return;
    }
    if (event.target !== composer) return;
    // Stash what we are about to send so a server-side rejection can hand the
    // text back instead of dropping it on the floor. Do not clear the composer
    // until a correlated ack/error arrives.
    var tray = document.getElementById("attachment-tray");
    pendingSend = {
      body: bodyField ? bodyField.value : "",
      clientMessageId: idField ? idField.value : "",
      tray: tray ? tray.innerHTML : "",
    };
  });

  document.body.addEventListener("htmx:wsAfterSend", function (event) {
    if (event.target && event.target.id === "thread-composer") {
      stopTyping();
      return;
    }
    if (event.target !== composer) return;
    stopTyping();
  });

  function noticeClientMessageId() {
    var node = notice();
    return node ? node.dataset.clientMessageId || "" : "";
  }

  function messageEchoArrived(clientMessageId) {
    if (!clientMessageId) return false;
    return !!document.querySelector(
      '[data-client-message-id="' + clientMessageId.replace(/"/g, "") + '"]'
    );
  }

  function settleComposer() {
    if (pendingSend) {
      var pendingId = pendingSend.clientMessageId;
      var correlatedNotice = noticeClientMessageId() === pendingId && pendingId !== "";
      var echoed = messageEchoArrived(pendingId);
      if (correlatedNotice && noticeIsError()) {
        if (bodyField) bodyField.value = pendingSend.body;
        var tray = document.getElementById("attachment-tray");
        if (tray && pendingSend.tray) tray.innerHTML = pendingSend.tray;
        if (idField) idField.value = pendingSend.clientMessageId;
        pendingSend = null;
      } else if (correlatedNotice || echoed) {
        if (bodyField) {
          bodyField.value = "";
          bodyField.style.height = "";
        }
        var clearedTray = document.getElementById("attachment-tray");
        if (clearedTray) clearedTray.innerHTML = "";
        if (idField) idField.value = uuid();
        pendingSend = null;
      }
    }

    if (pendingThreadSend) {
      var threadForm = document.getElementById("thread-composer");
      var threadArea = threadForm
        ? threadForm.querySelector("#thread-body-input")
        : null;
      var threadId = threadForm
        ? threadForm.querySelector("#thread-client-message-id")
        : null;
      var threadPendingId = pendingThreadSend.clientMessageId;
      var threadNotice = noticeClientMessageId() === threadPendingId && threadPendingId !== "";
      var threadEchoed = messageEchoArrived(threadPendingId);
      if (threadNotice && noticeIsError()) {
        if (threadArea) threadArea.value = pendingThreadSend.body;
        if (threadId) threadId.value = pendingThreadSend.clientMessageId;
        pendingThreadSend = null;
      } else if (threadNotice || threadEchoed) {
        if (threadArea) threadArea.value = "";
        if (threadId) threadId.value = uuid();
        pendingThreadSend = null;
      }
    }
  }

  // --- attachments -----------------------------------------------------------

  function csrfToken() {
    var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : "";
  }

  function trayHasFiles() {
    var tray = document.getElementById("attachment-tray");
    return !!(tray && tray.querySelector("[data-attachment-id]"));
  }

  function uploadFile(file) {
    var tray = document.getElementById("attachment-tray");
    if (!composer || !tray) return;
    // Check the size before spending the upload; the server enforces the same
    // limit, this just avoids pushing megabytes only to be told no.
    var limit = Number(shell.dataset.attachmentMaxBytes || 0);
    if (limit && file.size > limit) {
      setNoticeError(
        file.name + " is larger than the " + Math.floor(limit / (1024 * 1024)) + " MB limit."
      );
      return;
    }
    var url = composer.dataset.uploadUrl;
    var form = new FormData();
    form.append("file", file);

    var placeholder = document.createElement("span");
    placeholder.className = "attachment-chip pending";
    placeholder.textContent = "Uploading " + file.name + "…";
    tray.appendChild(placeholder);

    fetch(url, {
      method: "POST",
      body: form,
      credentials: "same-origin",
      headers: { "X-CSRFToken": csrfToken(), "HX-Request": "true" },
    })
      .then(function (response) {
        return response.text().then(function (text) {
          return { ok: response.ok, text: text };
        });
      })
      .then(function (result) {
        placeholder.remove();
        if (!result.ok) {
          var message;
          try {
            message = JSON.parse(result.text).error;
          } catch (err) {
            message = "Upload failed.";
          }
          setNoticeError(message || "Upload failed.");
          return;
        }
        tray.insertAdjacentHTML("beforeend", result.text);
      })
      .catch(function () {
        placeholder.remove();
        setNoticeError("Upload failed. Check your connection and try again.");
      });
  }

  function setNoticeError(text) {
    var node = notice();
    if (!node) return;
    node.textContent = text;
    node.className = "notice error";
    node.dataset.kind = "error";
  }

  var fileInput = document.getElementById("attachment-input");
  if (fileInput) {
    fileInput.addEventListener("change", function () {
      Array.prototype.forEach.call(fileInput.files, uploadFile);
      fileInput.value = "";
    });
  }

  document.addEventListener("click", function (event) {
    var remove = event.target.closest("[data-remove-attachment]");
    if (!remove) return;
    var chip = remove.closest("[data-attachment-id]");
    // The row stays on the server until it is claimed or swept as an orphan;
    // dropping the chip simply means this message will not claim it.
    if (chip) chip.remove();
  });

  if (composer) {
    composer.addEventListener("submit", function (event) {
      // The textarea is not `required` any more, because a file-only message is
      // legitimate - so the empty case has to be rejected here instead.
      if (bodyField && !bodyField.value.trim() && !trayHasFiles()) {
        event.preventDefault();
        event.stopPropagation();
        setNoticeError("Type a message or attach a file.");
      }
    });
  }

  // --- socket lifecycle ------------------------------------------------------

  function clearCatchupWatchdog() {
    window.clearTimeout(catchupWatchdog);
    catchupWatchdog = null;
  }

  function armCatchupWatchdog() {
    clearCatchupWatchdog();
    catchupWatchdog = window.setTimeout(function () {
      // Lost/failed catch-up must not disable recovery forever.
      catchupInFlight = false;
      catchupWatchdog = null;
    }, CATCHUP_WATCHDOG_MS);
  }

  function requestCatchup(fromSeq) {
    var sent = sendJSON({
      type: "reconnect.catchup",
      payload: { last_seen_seq: fromSeq == null ? highestSeq() : fromSeq },
    });
    if (!sent) {
      catchupInFlight = false;
      clearCatchupWatchdog();
      return;
    }
    catchupInFlight = true;
    armCatchupWatchdog();
  }

  function noteCatchupSignal() {
    var node = notice();
    if (!node) return;
    var flag = node.dataset.catchup || "";
    if (flag === "more") {
      requestCatchup();
    } else if (flag === "done") {
      catchupInFlight = false;
      clearCatchupWatchdog();
    }
  }

  document.body.addEventListener("htmx:wsOpen", function (event) {
    setState("Live", "ok");
    liveSocket = (event.detail && event.detail.socketWrapper) || liveSocket;
    // Always claim the DOM watermark (including first connect) so a shared
    // session cursor advanced by another tab cannot skip messages this view
    // has not rendered.
    lastSeenHigh = highestSeq();
    heartbeatTicks = 0;
    catchupInFlight = false;
    clearCatchupWatchdog();
    requestCatchup(lastSeenHigh);
    hasConnectedOnce = true;
    window.clearInterval(heartbeatTimer);
    heartbeatTimer = window.setInterval(function () {
      sendJSON({ type: "presence.heartbeat" });
      heartbeatTicks += 1;
      if (!catchupInFlight && heartbeatTicks % CATCHUP_EVERY_HEARTBEATS === 0) {
        requestCatchup();
      }
    }, HEARTBEAT_MS);
  });

  document.body.addEventListener("htmx:wsClose", function () {
    setState("Reconnecting", "warn");
    liveSocket = null;
    typingActive = false;
    catchupInFlight = false;
    clearCatchupWatchdog();
    window.clearInterval(heartbeatTimer);
  });

  document.body.addEventListener("htmx:wsError", function () {
    setState("Connection problem", "error");
  });

  window.addEventListener("beforeunload", function () {
    stopTyping();
  });

  /* Replies are broadcast to the whole room and target #thread-body by id. Drop
   * the ones that belong to a thread this client does not currently have open. */
  function pruneForeignReplies() {
    var body = document.getElementById("thread-body");
    if (!body) return;
    var root = body.dataset.threadRoot || "";
    body.querySelectorAll("[data-parent-id]").forEach(function (node) {
      var parent = node.dataset.parentId || "";
      if (parent && parent !== root) node.remove();
    });
  }

  function maxSeqInDocument() {
    var seq = 0;
    document.querySelectorAll("[data-seq]").forEach(function (node) {
      var value = Number(node.dataset.seq || 0);
      if (value > seq) seq = value;
    });
    return seq;
  }

  document.body.addEventListener("htmx:wsAfterMessage", function (event) {
    var wasAtBottom = atBottom();
    liveSocket = (event.detail && event.detail.socketWrapper) || liveSocket;
    // Snapshot before prune: closed-thread replies still count for the
    // watermark so the next root message is not mistaken for a gap.
    var priorHigh = lastSeenHigh;
    var observedHigh = maxSeqInDocument();
    pruneForeignReplies();
    syncThreadCopies();
    dedupeAll();
    sortRows(list);
    sortRows(document.getElementById("thread-body"));
    applyAffordances();
    settleComposer();
    noteCatchupSignal();

    var seq = highestSeq();
    var watermark = Math.max(observedHigh, seq);
    // Gap-detect live drops only. Multi-message replay pages always jump by
    // more than one and must not re-trigger catch-up mid-drain.
    if (!catchupInFlight && priorHigh && watermark > priorHigh + 1) {
      requestCatchup(priorHigh);
    }
    if (watermark > lastSeenHigh) lastSeenHigh = watermark;
    if (seq) {
      sendJSON({ type: "client.ack", payload: { seq: seq } });
      if (document.visibilityState === "visible") {
        sendJSON({ type: "read.update", payload: { seq: seq } });
      }
    }
    if (wasAtBottom) scrollToBottom();
  });

  // Seed mute/composer state from SSR before the first socket frame.
  applyRoomState();
  applyAffordances();

  // --- message actions -------------------------------------------------------

  function sendAction(fields) {
    if (!actionForm) return;
    ["type", "message_id", "emoji", "body"].forEach(function (name) {
      var input = actionForm.querySelector('[name="' + name + '"]');
      if (input) input.value = fields[name] === undefined ? "" : fields[name];
    });
    if (typeof actionForm.requestSubmit === "function") actionForm.requestSubmit();
    else actionForm.dispatchEvent(new Event("submit", { cancelable: true, bubbles: true }));
  }

  function closeEditor(row) {
    var editor = row.querySelector(".inline-editor");
    if (editor) editor.remove();
    var text = row.querySelector(".message-text");
    if (text) text.hidden = false;
  }

  function openEditor(row) {
    if (row.querySelector(".inline-editor")) return;
    var text = row.querySelector(".message-text");
    if (!text) return;
    var editor = document.createElement("div");
    editor.className = "inline-editor";
    var area = document.createElement("textarea");
    area.rows = 2;
    area.value = row.dataset.rawBody || text.textContent.trim();
    var save = document.createElement("button");
    save.type = "button";
    save.className = "primary";
    save.textContent = "Save";
    var cancel = document.createElement("button");
    cancel.type = "button";
    cancel.textContent = "Cancel";
    editor.appendChild(area);
    editor.appendChild(save);
    editor.appendChild(cancel);
    text.hidden = true;
    text.parentNode.insertBefore(editor, text.nextSibling);
    area.focus();

    save.addEventListener("click", function () {
      var value = area.value.trim();
      if (!value) return;
      sendAction({ type: "message.edit", message_id: row.dataset.messageId, body: value });
      closeEditor(row);
    });
    cancel.addEventListener("click", function () {
      closeEditor(row);
    });
  }

  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-action]");
    if (!button) return;
    var row = button.closest(".message");
    if (!row) return;
    var messageId = row.dataset.messageId;
    var action = button.dataset.action;

    if (action === "react") {
      sendAction({ type: "message.react", message_id: messageId, emoji: button.dataset.emoji || "+1" });
    } else if (action === "edit") {
      openEditor(row);
    } else if (action === "thread") {
      // Open the thread of the *root*, so replying from inside a thread does
      // not try to nest a second level.
      sendJSON({
        type: "thread.open",
        payload: { message_id: row.dataset.parentId || messageId },
      });
    } else if (action === "pin") {
      sendAction({
        type: row.dataset.pinned === "1" ? "message.unpin" : "message.pin",
        message_id: messageId,
      });
    } else if (action === "delete") {
      if (window.confirm("Delete this message?")) {
        sendAction({ type: "message.delete", message_id: messageId });
      }
    }
  });

  document.addEventListener("click", function (event) {
    if (event.target.closest("[data-thread-close]")) {
      sendJSON({ type: "thread.close" });
    }
  });

  // --- history pagination ----------------------------------------------------

  document.body.addEventListener("htmx:beforeSwap", function (event) {
    if (event.target && event.target.id === "history-sentinel" && list) {
      // Remember the scroll anchor before older rows are prepended.
      list.dataset.previousHeight = String(list.scrollHeight);
      list.dataset.previousTop = String(list.scrollTop);
    }
  });

  document.body.addEventListener("htmx:afterSwap", function (event) {
    if (!list) return;
    if (event.target && event.target.closest && event.target.closest("#message-list")) {
      dedupe(list);
      sortRows(list);
      applyAffordances();
      if (list.dataset.previousHeight) {
        var delta = list.scrollHeight - Number(list.dataset.previousHeight);
        list.scrollTop = Number(list.dataset.previousTop) + delta;
        delete list.dataset.previousHeight;
        delete list.dataset.previousTop;
      }
    }
  });

  primeComposer();
  applyAffordances();
  scrollToBottom();
  setState("Connecting", "warn");
})();
