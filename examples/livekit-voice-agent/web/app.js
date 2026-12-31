/* Vartaloop voice agent — browser client.
 *
 * Plain JavaScript on top of the LiveKit JS SDK (global `LivekitClient`, loaded from a
 * pinned CDN URL in index.html). No bundler, no framework.
 *
 * What happens when the user presses "Connect & talk":
 *   1. GET /token            -> { url, token }   (token_server.py signs it; the secret stays there)
 *   2. room.connect(url, token)
 *   3. publish the microphone
 *   4. the agent worker is dispatched into the room by the LiveKit server, greets the user,
 *      and its audio track is attached to a hidden <audio> element here
 *   5. transcripts arrive as text streams on the `lk.transcription` topic and fill the panel
 *
 * The page lets the user pick the STT (Deepgram or our own Vartaloop STT), the voice, the
 * output sample rate and the speed. Voice and speed switch live; the STT and the sample rate
 * are fixed for a session (the pipeline is built with them), so changing either reconnects.
 */

(() => {
  "use strict";

  const { Room, RoomEvent, Track, ConnectionState } = LivekitClient;

  // -------------------------------------------------------------------------------------
  // DOM
  // -------------------------------------------------------------------------------------
  const $ = (id) => document.getElementById(id);
  const el = {
    connect: $("connect"),
    mute: $("mute"),
    disconnect: $("disconnect"),
    statusDot: $("status-dot"),
    statusText: $("status-text"),
    transcript: $("transcript"),
    textForm: $("text-form"),
    textInput: $("text-input"),
    textSend: $("text-send"),
    unmuteAudio: $("unmute-audio"),
    stt: $("stt"),
    voice: $("voice"),
    model: $("model"), // repurposed as a "voice set" family filter
    sampleRate: $("sample-rate"),
    speed: $("speed"),
    settingsNote: $("settings-note"),
  };

  // -------------------------------------------------------------------------------------
  // Voices
  //
  // The Voice <select> is filled from the token server's /voices endpoint (which lists the
  // voices its key may use — including the admin-only v6 `hx6_` voices). When that is empty
  // or unreachable the built-in list below is used, so the page always works. Each voice's
  // full id is the option value; the agent receives it verbatim.
  // -------------------------------------------------------------------------------------
  const DEFAULT_VOICE = "hx_bela"; // Hinglish v5 expressive: tags are performed, no admin key needed

  const FALLBACK_VOICES = [
    // Hinglish v5 · expressive (hx_…) — the tag system's home ground
    "hx_bela", "hx_saanvi", "hx_meera", "hx_mahi", "hx_mitali", "hx_mahesh",
    "hx_sahil", "hx_barun", "hx_gautam", "hx_gauri", "hx_diya", "hx_arnav",
    // Hinglish v6 (hx6_…) — served only to an admin-owned-org key
    "hx6_bela", "hx6_sahil", "hx6_saanvi", "hx6_meera", "hx6_mahi",
    // Hinglish v6 · expressive (hx6_…_x Hindi, hx6_…_x_en English)
    "hx6_meera_x", "hx6_meera_x_en", "hx6_mahi_x", "hx6_mahi_x_en",
    "hx6_mitali_x", "hx6_mahesh_x", "hx6_mohan_x", "hx6_mihir_x",
    // Hinglish v4 / base
    "saanvi", "sahil", "meera", "mahesh",
    // English
    "kiara", "kevin", "x_becca", "x_stanley",
  ];

  const ENGLISH_BASE = new Set(["kiara", "kevin"]);
  const FAMILY_LABEL = {
    v5: "Hinglish v5 · expressive",
    v6: "Hinglish v6",
    v6x: "Hinglish v6 · expressive",
    v4: "Hinglish v4 / base",
    en: "English",
  };
  // Order the optgroups appear in; v5 first since the default voice is an hx_ one.
  const FAMILY_ORDER = ["v5", "v6x", "v6", "v4", "en"];
  // Which filter value ("all" plus the #model options) shows each family.
  const FILTER_FAMILIES = {
    all: ["v5", "v6x", "v6", "v4", "en"],
    v6: ["v6x", "v6"],
    v5: ["v5"],
    v4: ["v4"],
    en: ["en"],
  };

  function titleCase(s) {
    return s.replace(/\b\w/g, (c) => c.toUpperCase());
  }

  /** The family bucket a voice id belongs to, used for grouping and filtering. */
  function familyOf(id, language) {
    if (id.startsWith("hx6_")) return id.endsWith("_x") || id.endsWith("_x_en") ? "v6x" : "v6";
    if (id.startsWith("hx_")) return "v5";
    if (id.startsWith("x_")) return "en";
    if (language && /^en/i.test(String(language))) return "en";
    if (ENGLISH_BASE.has(id)) return "en";
    return "v4";
  }

  /** A readable label from a voice id: the name, plus "· English" for the hx6 _x_en variants. */
  function labelOf(id) {
    const isEnglishExpressive = id.endsWith("_x_en");
    let name = id
      .replace(/^hx6_new_/, "")
      .replace(/^hx6_/, "")
      .replace(/^hx_/, "")
      .replace(/^x_/, "")
      .replace(/_x_en$/, "")
      .replace(/_x$/, "")
      .replace(/_human$/, " (human)")
      .replace(/_/g, " ");
    name = titleCase(name.trim());
    return isEnglishExpressive ? `${name} · English` : name;
  }

  /** Normalise /voices items (objects) or built-in ids (strings) to {id,label,family}. */
  function toEntries(list) {
    const out = [];
    const seen = new Set();
    for (const item of list) {
      const id = typeof item === "string" ? item : item.voice || item.name || item.id || "";
      if (!id || seen.has(id)) continue;
      seen.add(id);
      const language = typeof item === "object" ? item.language : undefined;
      out.push({ id, label: labelOf(id), family: familyOf(id, language) });
    }
    return out;
  }

  let VOICES = toEntries(FALLBACK_VOICES);

  /** Rebuild the Voice <select> from VOICES, filtered by the #model "voice set" and grouped. */
  function renderVoiceOptions() {
    const families = FILTER_FAMILIES[el.model.value] || FILTER_FAMILIES.all;
    const prev = el.voice.value || DEFAULT_VOICE;
    el.voice.innerHTML = "";
    const shownIds = [];
    for (const fam of FAMILY_ORDER) {
      if (!families.includes(fam)) continue;
      const group = VOICES.filter((v) => v.family === fam);
      if (!group.length) continue;
      const og = document.createElement("optgroup");
      og.label = FAMILY_LABEL[fam];
      for (const v of group) {
        const opt = document.createElement("option");
        opt.value = v.id;
        opt.textContent = v.label;
        og.appendChild(opt);
        shownIds.push(v.id);
      }
      el.voice.appendChild(og);
    }
    el.voice.value = shownIds.includes(prev)
      ? prev
      : shownIds.includes(DEFAULT_VOICE)
        ? DEFAULT_VOICE
        : shownIds[0] || "";
  }

  /** Replace the built-in list with the token server's authoritative one, if it has any. */
  async function loadVoices() {
    try {
      const res = await fetch(VOICES_URL);
      if (!res.ok) return;
      const data = await res.json();
      if (Array.isArray(data.voices) && data.voices.length) {
        VOICES = toEntries(data.voices);
        renderVoiceOptions();
      }
    } catch (err) {
      console.warn("voice list fetch failed, using the built-in list", err);
    }
  }

  function currentSettings() {
    const speed = parseFloat(el.speed.value);
    return {
      voice: el.voice.value,
      sample_rate: parseInt(el.sampleRate.value, 10),
      speed: Number.isFinite(speed) ? Math.min(2, Math.max(0.5, speed)) : 1.0,
      stt: el.stt.value,
    };
  }

  function settingsLabel() {
    const voiceText = el.voice.selectedOptions[0] ? el.voice.selectedOptions[0].text : el.voice.value;
    const sttText = el.stt.selectedOptions[0] ? el.stt.selectedOptions[0].text : el.stt.value;
    return `${sttText} STT · ${voiceText}`;
  }

  let sessionRate = null; // sample rate the connected session was started with
  let sessionStt = null; // STT the connected session was started with

  /** @type {import("livekit-client").Room | null} */
  let room = null;
  let micMuted = false;

  // -------------------------------------------------------------------------------------
  // UI helpers
  // -------------------------------------------------------------------------------------
  function setStatus(kind, text) {
    el.statusDot.className = `dot dot-${kind}`; // off | busy | on | error
    el.statusText.textContent = text;
  }

  function setConnectedUi(connected) {
    el.connect.disabled = connected;
    el.mute.disabled = !connected;
    el.disconnect.disabled = !connected;
    el.textInput.disabled = !connected;
    el.textSend.disabled = !connected;
    if (!connected) {
      el.mute.textContent = "Mute mic";
      micMuted = false;
      el.unmuteAudio.classList.add("hidden");
    }
  }

  function clearTranscript() {
    el.transcript.innerHTML = "";
  }

  /**
   * Render (or update) one turn. Segments arrive incrementally: the agent writes partial
   * text while it speaks, and the STT sends interim user transcripts before the final
   * one. Both carry a stable `lk.segment_id`, so we key bubbles on it and update in place.
   */
  function upsertTurn(segmentId, who, text, isFinal) {
    const hint = el.transcript.querySelector(".hint");
    if (hint) hint.remove();

    let node = el.transcript.querySelector(`[data-segment="${segmentId}"]`);
    if (!node) {
      node = document.createElement("div");
      node.dataset.segment = segmentId;
      node.className = `turn turn-${who}`;
      const label = document.createElement("span");
      label.className = "who";
      label.textContent = who === "user" ? "You" : "Agent";
      node.appendChild(label);
      node.appendChild(document.createElement("span"));
      el.transcript.appendChild(node);
    }
    node.lastChild.textContent = text;
    node.classList.toggle("turn-interim", !isFinal);
    el.transcript.scrollTop = el.transcript.scrollHeight;
  }

  // -------------------------------------------------------------------------------------
  // Transcripts
  // -------------------------------------------------------------------------------------
  /**
   * Handler for the `lk.transcription` text-stream topic.
   *
   * The agent worker publishes both sides of the conversation. It writes the user's
   * recognised speech *on behalf of the user* (the stream's sender is our own identity)
   * and its own words as itself, so the sender identity tells the two apart.
   * `lk.transcription_final` tells us whether the segment may still change.
   */
  async function onTranscription(reader, participantInfo) {
    const attrs = reader.info.attributes || {};
    const segmentId = attrs["lk.segment_id"] || reader.info.id;
    const fromUser = room && participantInfo.identity === room.localParticipant.identity;
    const who = fromUser ? "user" : "agent";

    // Stream the text in as it arrives so the agent's bubble grows while it speaks.
    let text = "";
    for await (const chunk of reader) {
      text += chunk;
      upsertTurn(segmentId, who, text, false);
    }
    const isFinal = attrs["lk.transcription_final"] !== "false";
    upsertTurn(segmentId, who, text, isFinal);
  }

  // -------------------------------------------------------------------------------------
  // Room lifecycle
  // -------------------------------------------------------------------------------------
  /**
   * Where to ask for a room token. Locally the page and token_server.py share an origin,
   * so "/token" works. When the page is hosted on a CDN and the token server elsewhere,
   * index.html sets <meta name="vartaloop-token-url" content="https://…/token">.
   */
  const TOKEN_URL =
    document.querySelector('meta[name="vartaloop-token-url"]')?.content || "/token";
  //: The voices endpoint sits beside the token endpoint on the same server.
  const VOICES_URL = TOKEN_URL.replace(/\/token(\?.*)?$/, "/voices");

  async function fetchToken() {
    const res = await fetch(TOKEN_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(currentSettings()),
    });
    if (res.status === 429) throw new Error("too many conversations from this network this hour, please try later");
    if (!res.ok) throw new Error(`token server replied ${res.status}`);
    return res.json(); // { url, token, room, identity }
  }

  async function connect() {
    setConnectedUi(true);
    setStatus("busy", "Requesting token…");
    clearTranscript();

    try {
      const { url, token, room: roomName } = await fetchToken();
      const s = currentSettings();
      sessionRate = s.sample_rate;
      sessionStt = s.stt;
      el.settingsNote.textContent = `${settingsLabel()} · ${sessionRate / 1000} kHz`;

      room = new Room({
        adaptiveStream: true,
        dynacast: true,
        // Echo cancellation + noise suppression matter a lot for a voice agent: without
        // them the agent hears itself through the speakers and interrupts its own replies.
        audioCaptureDefaults: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });

      room
        .on(RoomEvent.ConnectionStateChanged, (state) => {
          if (state === ConnectionState.Connected) setStatus("on", `Connected · room ${roomName}`);
          else if (state === ConnectionState.Reconnecting) setStatus("busy", "Reconnecting…");
          else if (state === ConnectionState.Disconnected) setStatus("off", "Not connected");
        })
        .on(RoomEvent.ParticipantConnected, (p) => {
          if (p.isAgent) setStatus("on", `Agent joined · room ${roomName}`);
        })
        .on(RoomEvent.TrackSubscribed, (track) => {
          // The agent's voice. attach() creates an <audio> element and starts playback.
          if (track.kind === Track.Kind.Audio) {
            const audio = track.attach();
            audio.dataset.agentAudio = "1";
            document.body.appendChild(audio);
          }
        })
        .on(RoomEvent.TrackUnsubscribed, (track) => {
          track.detach().forEach((node) => node.remove());
        })
        .on(RoomEvent.AudioPlaybackStatusChanged, () => {
          // Browsers block audio that starts without a user gesture. LiveKit tells us when
          // that happens; show a button whose click counts as the gesture.
          el.unmuteAudio.classList.toggle("hidden", room.canPlaybackAudio);
        })
        .on(RoomEvent.Disconnected, () => {
          setStatus("off", "Disconnected");
          setConnectedUi(false);
          room = null;
        });

      room.registerTextStreamHandler("lk.transcription", onTranscription);

      setStatus("busy", "Connecting…");
      await room.connect(url, token);

      setStatus("busy", "Enabling microphone…");
      try {
        await room.localParticipant.setMicrophoneEnabled(true);
        setStatus("on", `Connected · room ${roomName} · waiting for the agent`);
      } catch (micErr) {
        // No microphone or permission denied: stay connected, the typed box still works
        // and the agent's audio still plays.
        console.warn("microphone unavailable:", micErr);
        el.mute.disabled = true;
        setStatus("on", `Connected · room ${roomName} · no microphone, type below`);
      }
      el.textInput.focus();
    } catch (err) {
      console.error(err);
      setStatus("error", `Failed: ${err.message || err}`);
      if (room) {
        await room.disconnect();
        room = null;
      }
      setConnectedUi(false);
    }
  }

  async function disconnect() {
    if (!room) return;
    await room.disconnect();
    room = null;
    setStatus("off", "Not connected");
    setConnectedUi(false);
  }

  async function toggleMute() {
    if (!room) return;
    micMuted = !micMuted;
    await room.localParticipant.setMicrophoneEnabled(!micMuted);
    el.mute.textContent = micMuted ? "Unmute mic" : "Mute mic";
  }

  /** Typed input goes to the agent on the `lk.chat` topic, same pipeline minus STT. */
  async function sendText(event) {
    event.preventDefault();
    const text = el.textInput.value.trim();
    if (!text || !room) return;
    el.textInput.value = "";
    upsertTurn(`typed-${Date.now()}`, "user", text, true);
    await room.localParticipant.sendText(text, { topic: "lk.chat" });
  }

  /** Voice / speed change while connected: tell the agent, it switches without a reconnect. */
  async function pushVoice() {
    if (!room) return;
    const s = currentSettings();
    el.settingsNote.textContent = `${settingsLabel()} · ${sessionRate / 1000} kHz`;
    await room.localParticipant.sendText(JSON.stringify({ voice: s.voice, speed: s.speed }), {
      topic: "vartaloop.settings",
    });
  }

  /** STT and sample rate are fixed per session: reconnect when either changes. */
  async function onSessionSettingChange() {
    if (!room) return;
    const s = currentSettings();
    if (s.sample_rate === sessionRate && s.stt === sessionStt) return;
    await disconnect();
    await connect();
  }

  // -------------------------------------------------------------------------------------
  // Wire up
  // -------------------------------------------------------------------------------------
  el.connect.addEventListener("click", connect);
  el.disconnect.addEventListener("click", disconnect);
  el.mute.addEventListener("click", toggleMute);
  el.textForm.addEventListener("submit", sendText);
  el.voice.addEventListener("change", pushVoice);
  el.model.addEventListener("change", () => { renderVoiceOptions(); pushVoice(); });
  el.speed.addEventListener("change", pushVoice);
  el.sampleRate.addEventListener("change", onSessionSettingChange);
  el.stt.addEventListener("change", onSessionSettingChange);
  el.unmuteAudio.addEventListener("click", async () => {
    if (room) await room.startAudio(); // resumes playback after the user gesture
  });
  window.addEventListener("beforeunload", () => room && room.disconnect());

  // Fill the Voice dropdown: the built-in list first (instant), then the server's if available.
  renderVoiceOptions();
  loadVoices();
})();
