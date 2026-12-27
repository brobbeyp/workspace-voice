"use strict";

// Shows what window.py says and sends it clicks. All text goes in with textContent, never as HTML.

const PHASES = {
  ready: "Ready", connecting: "Connecting", listening: "Listening", thinking: "Thinking", speaking: "Speaking",
  recording: "Recording", sending: "Sending", reconnecting: "Reconnecting", stopping: "Stopping", problem: "Problem",
};
const INTENTS = { start: "Start call", end: "End call", send: "Send" };
const SERVICES = ["openai", "eleven"];
const RATE = 24000;

const $ = (id) => document.getElementById(id);
const state = {};
const entries = new Map(); // Entry number to its element
let api = null;

// Whether the conversation is shown: unknown until Python says. An answer from before the newest
// change of that choice has a lower "chat" number, and its conversation text is not used.
let shown = null;
let chatFrom = 0;
let refetch = false;
let stick = true; // The conversation is scrolled to the bottom

let page = "call";
let setup = 0; // The step of the first-time setup, or 0
let started = false; // The first answer has arrived
let settingsWanted = 0;
let saving = null; // The save waiting for its result
let leaveAsked = false;
const touched = { voice: false, input: false, output: false };
const removed = { openai: false, eleven: false };
let useId = false;
let voiceChanged = false;
let micRequest = 0; // The newest list of microphones shown or dismissed
let micAsked = false;
let decoded = 0; // The newest preview decoded
let dismissed = 0; // The newest message closed

function setText(element, text) {
  if (element.textContent !== (text || "")) element.textContent = text || "";
}

function note(element, text) {
  setText(element, text);
  element.hidden = !text;
}

function make(tag, className, text) {
  const element = document.createElement(tag);
  element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

// The conversation

function purge() {
  $("entries").textContent = "";
  entries.clear();
  $("unsent-text").textContent = "";
  state.unsent = "";
  state.memory_changes = state.memory_changes ? "Memory changed." : "";
  setText($("memory-changes"), state.memory_changes);
  window.getSelection().removeAllRanges();
}

function whoSaid(entry) {
  if (entry.who === "assistant") return "Assistant";
  if (entry.who === "agent") return entry.name;
  return entry.name ? `You, to ${entry.name}` : "You";
}

function drawEntry(entry) {
  let element = entries.get(entry.number);
  if (!element) {
    element = make("div", `entry ${entry.who}`);
    element.dataset.number = entry.number;
    if (entry.who === "divider") {
      element.append(make("span", "said"));
    } else {
      element.append(make("p", "who"), make("p", "said"));
    }
    const after = [...$("entries").children].find((other) => Number(other.dataset.number) > entry.number);
    $("entries").insertBefore(element, after || null);
    entries.set(entry.number, element);
  }
  if (entry.who !== "divider") setText(element.querySelector(".who"), whoSaid(entry));
  setText(element.querySelector(".said"), entry.text);
}

function drawEntries(answer) {
  const listed = new Set(answer.entries.map((entry) => entry.number));
  for (const [number, element] of entries) {
    if (number < answer.first || (answer.full && !listed.has(number))) {
      element.remove();
      entries.delete(number);
    }
  }
  answer.entries.forEach(drawEntry);
}

function apply(answer) {
  const current = answer.chat >= chatFrom;
  const changes = answer.state;
  if (current) {
    chatFrom = answer.chat;
    if (shown !== answer.shown) {
      shown = answer.shown;
      stick = true;
      if (!shown) purge();
    }
  } else {
    delete changes.unsent;
    delete changes.has_unsent;
    delete changes.memory_changes;
  }
  if (["voice", "voice_choice", "voice_options", "voice_note"].some((name) => name in changes)) voiceChanged = true;
  Object.assign(state, changes);
  if (current && shown) drawEntries(answer);
  if (!started) {
    started = true;
    settingsWanted = state.settings_wanted || 0;
    $("open-settings").disabled = false;
    if (state.setup) openSettings(1);
  }
  render();
  if (answer.gone) {
    $("gone").textContent = "The app stopped working. Close the window and open it again.";
    $("gone").hidden = false;
    for (const element of document.querySelectorAll("button, select, input")) element.disabled = true;
  }
}

// The call screen

// Fill a list, but never change one that may be open under the pointer. Returns false if it must wait.
function fill(select, options) {
  const key = JSON.stringify(options);
  if (select.dataset.key === key) return true;
  if (document.activeElement === select && select.options.length) return false;
  select.textContent = "";
  for (const [value, label] of options) select.append(new Option(label, value));
  select.dataset.key = key;
  return true;
}

function voiceOptions() {
  return (state.voice_options || []).map((option) => [option.id, option.label]);
}

function renderCall() {
  const phase = state.phase || "ready";
  $("state").dataset.phase = phase;
  setText($("state-word"), PHASES[phase] || phase);
  setText($("status"), state.status);

  const intent = state.talk_label === "Send" ? "send" : state.stop_enabled ? "end" : "start";
  $("main").dataset.intent = intent;
  setText($("main"), INTENTS[intent]);
  $("main").disabled = intent === "start" && !state.start_enabled;
  $("meter-level").style.transform = `scaleX(${Math.min(1, Math.sqrt(state.meter || 0))})`;
  $("interrupt").disabled = !state.interrupt_enabled;
  $("replay").disabled = !state.replay_enabled;
  $("talk").hidden = !state.agent_on || intent === "send";
  $("talk").disabled = !state.talk_enabled;
  note($("agent"), state.agent_on ? `Agent voice: ${state.agent_name}` : "");

  if (fill($("voice"), voiceOptions()) && voiceChanged) {
    $("voice").value = state.voice;
    voiceChanged = false;
  }
  $("voice").disabled = false;
  $("refresh").disabled = !state.refresh_enabled;
  note($("voice-note"), state.voice_note);

  if (shown !== null) {
    $("chat").hidden = false;
    $("call").classList.toggle("chat-hidden", !shown);
    setText($("toggle-chat"), shown ? "Hide conversation" : "Show conversation");
    setText($("chat-title"), shown ? "Conversation" : "Conversation hidden");
    $("empty").hidden = !shown || entries.size > 0;
    if (shown && stick) $("entries").scrollTop = $("entries").scrollHeight;
  }
  note($("chat-note"), state.chat_note);

  $("unsent").hidden = !state.has_unsent;
  setText($("unsent-label"), shown ? "Not sent. You can copy your words:"
    : "A message was not sent. Show the conversation to copy it.");
  note($("unsent-text"), shown ? state.unsent : "");
  note($("memory-warnings"), state.memory_warnings);
  $("mic-alert").hidden = !state.mic_lost;
  $("mic-alert-reconnect").disabled = !state.reconnect_enabled;
  $("speaker-alert").hidden = !state.speaker_lost;
  note($("device-notice"), state.device_notice);

  setText($("model"), state.model);
  setText($("speech-model"), state.speech_model);
  setText($("mic-name"), state.mic_name);
  setText($("mic-status"), state.mic_status);
  setText($("speaker-name"), state.speaker_name);
  setText($("speaker-status"), state.speaker_status);
  setText($("spoken-voice"), state.spoken_voice);
  setText($("memory-changes"), [state.memory_changes, state.memory_warnings].filter(Boolean).join("\n")
    || "No changes to report.");
  $("reconnect").disabled = !state.reconnect_enabled;
  renderMicrophones();
}

function renderMicrophones() {
  const list = state.microphones;
  if (!micAsked || !list || list.request <= micRequest) {
    if (!state.reconnect_enabled && !(list && list.problem)) $("mic-panel").hidden = true;
    return;
  }
  micRequest = list.request;
  micAsked = false;
  $("mic-panel").hidden = false;
  note($("mic-problem"), list.problem);
  $("mic-choice").textContent = "";
  delete $("mic-choice").dataset.key;
  for (const label of list.labels) $("mic-choice").append(new Option(label, label));
  $("mic-choice").dataset.request = list.request;
  $("mic-choice").disabled = $("mic-connect").disabled = !list.labels.length;
  (list.labels.length ? $("mic-choice") : $("mic-cancel")).focus();
}

// Settings

function keyBox(service) {
  return document.querySelector(`.key[data-service="${service}"]`);
}

// What a key field means: null if untouched, "" to remove the saved key, or the typed text
function keyValue(service) {
  const typed = $(`${service}-key`).value.trim();
  return typed || (removed[service] ? "" : null);
}

function voiceValue() {
  return (useId ? $("voice-id").value : $("settings-voice").value).trim();
}

function clearForm() {
  for (const service of SERVICES) {
    const field = $(`${service}-key`);
    field.value = "";
    field.type = "password";
    removed[service] = false;
    const reveal = keyBox(service).querySelector(".reveal");
    reveal.textContent = "Show";
    reveal.setAttribute("aria-pressed", "false");
  }
  touched.voice = touched.input = touched.output = false;
}

function dirty() {
  return SERVICES.some((service) => keyValue(service) !== null)
    || (touched.voice && voiceValue() !== state.voice)
    || (touched.input && $("input").value !== state.input_selected)
    || (touched.output && $("output").value !== state.output_selected);
}

function renderSettings() {
  const keys = state.keys || {};
  const saved = state.saved_keys || {};
  for (const service of SERVICES) {
    const box = keyBox(service);
    const source = keys[service] ? keys[service].note : "";
    $(`${service}-key`).placeholder = keys[service] && keys[service].set ? "Leave empty to keep it" : "Paste the key";
    setText(box.querySelector(".source"), source);
    const remove = box.querySelector(".remove");
    remove.disabled = !saved[service];
    remove.hidden = !saved[service];
    setText(remove, removed[service] ? "Undo" : "Remove saved key");
    box.querySelector(".removal").hidden = !removed[service];
    setText(box.querySelector(".result"), state[`${service}_test`]);
  }

  if (fill($("settings-voice"), voiceOptions()) && !touched.voice) $("settings-voice").value = state.voice;
  if (!touched.voice) $("voice-id").value = state.voice || "";
  for (const [name, options, selected] of [["input", state.input_options, state.input_selected],
    ["output", state.output_options, state.output_selected]]) {
    if (fill($(name), (options || []).map((label) => [label, label])) && !touched[name]) $(name).value = selected;
  }
  $("settings-voice").hidden = useId;
  $("voice-id").hidden = !useId;
  setText($("use-id"), useId ? "Choose from the list instead" : "Use a voice ID instead");
  $("use-id").setAttribute("aria-pressed", String(useId));
  note($("list-note"), state.voice_note);
  const stage = state.preview ? state.preview.stage : "idle";
  setText($("preview"), stage === "idle" ? "Preview" : "Stop preview");
  $("preview").disabled = stage === "idle" && !state.preview_enabled;
  setText($("preview-note"), state.preview_note);
  note($("settings-device-notice"), state.device_notice);
  setText($("settings-status"), state.settings_status);

  setText($("settings-title"), setup ? "Set up Workspace Voice" : "Settings");
  note($("setup-intro"), setup === 1 ? "Step 1 of 2. Enter your keys and test them."
    : setup === 2 ? "Step 2 of 2. Choose a voice, a microphone and speakers." : "");
  $("keys-section").hidden = setup === 2;
  $("voice-section").hidden = $("devices-section").hidden = setup === 1;
  setText($("back"), setup ? "Skip for now" : "Back");
  setText($("save"), setup === 1 ? "Save keys and continue" : setup === 2 ? "Finish" : "Save");
}

function render() {
  if ((state.settings_wanted || 0) > settingsWanted) {
    settingsWanted = state.settings_wanted;
    if (page === "call") openSettings(0);
  }
  renderCall();
  renderSettings();
  checkSave();
  const message = state.message;
  $("message").hidden = !message || message.number <= dismissed;
  setText($("message-text"), message ? message.text : "");
  decodeSample();
}

function openSettings(step) {
  setup = step;
  page = "settings";
  clearForm();
  useId = false;
  $("confirm").hidden = true;
  $("call").hidden = true;
  $("settings").hidden = false;
  renderSettings();
  (step ? $("openai-key") : $("back")).focus();
}

function leaveSettings() {
  if (state.preview && state.preview.stage !== "idle") api.stop_preview();
  clearForm();
  setup = 0;
  page = "call";
  leaveAsked = false;
  $("confirm").hidden = true;
  $("settings").hidden = true;
  $("call").hidden = false;
  renderCall();
  $("open-settings").focus();
}

async function save(then) {
  if (saving) return;
  saving = { number: null, then };
  const number = await api.save({
    openai: keyValue("openai"), eleven: keyValue("eleven"), voice: voiceValue(),
    input: $("input").value, output: $("output").value,
  });
  if (number === null || number === undefined) {
    saving = null;
    return;
  }
  saving.number = number;
  checkSave();
}

function checkSave() {
  const result = state.saved;
  if (!saving || saving.number === null || !result || result.number < saving.number) return;
  const { then } = saving;
  saving = null;
  if (!result.ok) return;
  clearForm();
  renderSettings();
  if (then) then();
}

// Preview: Python fetches the MP3, the page decodes it, and Python plays it

async function decodeSample() {
  const preview = state.preview;
  if (!preview || preview.stage !== "sample" || preview.number === decoded) return;
  const { number } = preview;
  decoded = number;
  try {
    const mp3 = await api.preview_sample(number);
    if (!mp3) return;
    const bytes = Uint8Array.from(atob(mp3), (character) => character.charCodeAt(0));
    const audio = await new OfflineAudioContext(1, 1, RATE).decodeAudioData(bytes.buffer);
    const length = Math.min(audio.length, 30 * RATE);
    const channels = Array.from({ length: audio.numberOfChannels }, (_, index) => audio.getChannelData(index));
    const samples = new DataView(new ArrayBuffer(length * 2));
    for (let index = 0; index < length; index += 1) {
      let value = 0;
      for (const channel of channels) value += channel[index];
      value = Math.max(-1, Math.min(1, value / channels.length));
      samples.setInt16(index * 2, Math.round(value * 32767), true);
    }
    const out = new Uint8Array(samples.buffer);
    let text = "";
    for (let start = 0; start < out.length; start += 32768) {
      text += String.fromCharCode(...out.subarray(start, start + 32768));
    }
    await api.preview_play(number, btoa(text));
  } catch {
    await api.preview_failed(number);
  }
}

// Clicks

async function toggleChat() {
  const show = !shown;
  chatFrom += 1; // Nothing that is already on its way counts
  shown = show;
  stick = true;
  if (!show) purge();
  render();
  const result = await api.show_conversation(show);
  if (result) chatFrom = result.chat;
  refetch = true;
}

function listMicrophones() {
  micAsked = true;
  micRequest = state.microphones ? state.microphones.request : 0;
  api.list_microphones();
}

function connect() {
  $("main").addEventListener("click", () => api.press($("main").dataset.intent));
  $("interrupt").addEventListener("click", () => api.interrupt());
  $("replay").addEventListener("click", () => api.replay());
  $("talk").addEventListener("click", () => api.talk());
  $("refresh").addEventListener("click", () => api.refresh_voices());
  $("clear").addEventListener("click", () => api.clear());
  $("toggle-chat").addEventListener("click", toggleChat);
  $("voice").addEventListener("change", () => api.choose_voice($("voice").value));
  $("voice").addEventListener("blur", () => render());
  $("entries").addEventListener("scroll", () => {
    const list = $("entries");
    stick = list.scrollHeight - list.scrollTop - list.clientHeight < 24;
  });
  $("open-memory").addEventListener("click", () => api.open_memory());
  $("reconnect").addEventListener("click", listMicrophones);
  $("mic-alert-reconnect").addEventListener("click", listMicrophones);
  $("mic-cancel").addEventListener("click", () => { $("mic-panel").hidden = true; });
  $("mic-connect").addEventListener("click", () => {
    api.reconnect_microphone(Number($("mic-choice").dataset.request), $("mic-choice").value);
    $("mic-panel").hidden = true;
  });

  $("open-settings").addEventListener("click", () => openSettings(0));
  $("back").addEventListener("click", () => {
    if (!dirty()) {
      leaveSettings();
      return;
    }
    leaveAsked = true;
    $("confirm").hidden = false;
    $("confirm-keep").focus();
  });
  $("confirm-keep").addEventListener("click", () => {
    $("confirm").hidden = true;
    $("back").focus();
  });
  $("confirm-discard").addEventListener("click", leaveSettings);
  $("confirm-save").addEventListener("click", () => {
    $("confirm").hidden = true;
    save(leaveSettings);
  });
  $("save").addEventListener("click", () => {
    if (setup === 1) {
      save(() => { setup = 2; renderSettings(); $("preview").focus(); });
    } else if (setup === 2) {
      save(leaveSettings);
    } else {
      save(null);
    }
  });
  $("open-log").addEventListener("click", () => api.open_log());

  for (const service of SERVICES) {
    const box = keyBox(service);
    const field = $(`${service}-key`);
    field.addEventListener("input", () => {
      if (field.value) removed[service] = false;
      renderSettings();
    });
    box.querySelector(".reveal").addEventListener("click", (event) => {
      const show = field.type === "password";
      field.type = show ? "text" : "password";
      event.target.textContent = show ? "Hide" : "Show";
      event.target.setAttribute("aria-pressed", String(show));
    });
    box.querySelector(".test").addEventListener("click", () => api.test_key(service, keyValue(service)));
    box.querySelector(".remove").addEventListener("click", () => {
      removed[service] = !removed[service];
      field.value = "";
      renderSettings();
    });
  }

  $("settings-voice").addEventListener("change", () => {
    touched.voice = true;
    $("voice-id").value = $("settings-voice").value;
  });
  $("voice-id").addEventListener("input", () => { touched.voice = true; });
  $("use-id").addEventListener("click", () => {
    useId = !useId;
    renderSettings();
    (useId ? $("voice-id") : $("settings-voice")).focus();
  });
  for (const name of ["input", "output"]) $(name).addEventListener("change", () => { touched[name] = true; });
  for (const name of ["settings-voice", "input", "output"]) $(name).addEventListener("blur", () => renderSettings());
  $("preview").addEventListener("click", () => {
    if (state.preview && state.preview.stage !== "idle") {
      api.stop_preview();
    } else {
      api.preview(voiceValue(), keyValue("eleven"), $("output").value);
    }
  });

  $("message-close").addEventListener("click", () => {
    dismissed = state.message ? state.message.number : 0;
    $("message").hidden = true;
  });

  // Esc is Interrupt. Space and Enter are left to the focused button.
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !event.repeat && state.interrupt_enabled) {
      event.preventDefault();
      api.interrupt();
    }
  });
}

async function follow() {
  let since = null;
  for (;;) {
    if (refetch) since = null;
    refetch = false;
    try {
      const answer = await api.changes(since);
      if (!answer) throw new Error("No answer");
      since = answer.number;
      apply(answer);
      if (answer.closed || answer.gone) return;
    } catch {
      since = null;
      await new Promise((resolve) => setTimeout(resolve, 500));
    }
  }
}

function start() {
  if (api || !window.pywebview || !window.pywebview.api || !window.pywebview.api.changes) return;
  api = window.pywebview.api;
  connect();
  follow();
}

// A dropped file would open in place of the page
for (const name of ["dragover", "drop"]) document.addEventListener(name, (event) => event.preventDefault());
window.addEventListener("pywebviewready", start);
start();
