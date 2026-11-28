// Phone microphone client.
//
// Turns a joined phone into a remote microphone: it asks the browser for mic
// permission, runs the audio through an AudioWorklet that frames it into 20 ms
// int16 chunks, and streams those chunks over the existing Socket.IO fabric
// while mirroring the server's pushed state back into the UI.
//
// The file is a plain top-level script like splash.js: it defines its pieces,
// publishes them on `window.PhoneMic`, and lets the template decide when to
// initialize one (base.html calls `initPhoneMic`). State lives in JS memory
// only, so a reload always starts the mic off.

const PHONE_MIC_FRAME_START_DELAY_MS = 300;
const PHONE_MIC_MAX_NAME = 30;

// The wire format: 44.1 kHz mono s16le, the standard karaoke mic rate, framed
// into 20 ms chunks (882 samples, 1764 bytes).
const PHONE_MIC_SAMPLE_RATE = 44100;
const PHONE_MIC_FRAME_SAMPLES = Math.round(PHONE_MIC_SAMPLE_RATE * 0.02);

// The user-facing failures the spec pins down word for word. A page may supply
// translations with the same keys; these are the English defaults.
const PHONE_MIC_MESSAGES = {
  phoneMicPermissionDenied:
    "Microphone blocked — allow mic access in your browser settings to sing",
  phoneMicNoMicrophone: "No microphone found on this device",
  phoneMicUnsupported: "Phone mic needs a supported browser and HTTPS",
  phoneMicUnreachable: "Can't reach the karaoke host — try again",
  phoneMicNoiseCancellationUnavailable:
    "noise cancellation unavailable — singing without it",
  phoneMicCaptureFailed: "Phone mic couldn't start — try again",
  phoneMicTooMany: "Too many phone mics are active — try again in a moment",
  phoneMicFeatureDisabled: "Phone mic isn't available on this karaoke system",
  phoneMicSessionEnded: "Your mic session ended — tap to sing again",
};

// Server refusal codes carried on `phone_mic_state.error`, mapped to messages.
const PHONE_MIC_SERVER_ERROR_KEYS = {
  capacity: "phoneMicTooMany",
  feature_disabled: "phoneMicFeatureDisabled",
  session_ended: "phoneMicSessionEnded",
};

// A DOMException name from getUserMedia maps to a user-facing failure.
function mapCaptureError(error) {
  const name = error && error.name ? String(error.name) : "";
  if (/NotAllowed|Permission|Security/i.test(name)) {
    return { code: "permission_denied", messageKey: "phoneMicPermissionDenied" };
  }
  if (/NotFound|DevicesNotFound|Overconstrained|NotReadable|TrackStart/i.test(name)) {
    return { code: "no_microphone", messageKey: "phoneMicNoMicrophone" };
  }
  return { code: "capture_failed", messageKey: "phoneMicCaptureFailed" };
}

function truncatePhoneMicName(name) {
  const trimmed = typeof name === "string" ? name.trim() : "";
  return trimmed ? trimmed.slice(0, PHONE_MIC_MAX_NAME) : "";
}

// Which bucket of browsers a user agent looks like, used only as a roster label
// when the singer has not named their device.
function platformLabel(userAgent) {
  const ua = String(userAgent || "");
  if (/iPhone|iPod/i.test(ua)) return "iPhone";
  if (/iPad/i.test(ua) || (/Macintosh/i.test(ua) && /Mobile/i.test(ua))) return "iPad";
  if (/Android/i.test(ua)) return "Android";
  if (/Windows/i.test(ua)) return "Windows";
  if (/Macintosh|Mac OS X/i.test(ua)) return "Mac";
  if (/Linux/i.test(ua)) return "Linux";
  return "";
}

function readSingerName(env) {
  const win = env && env.window ? env.window : typeof window !== "undefined" ? window : undefined;
  const doc = env && env.document ? env.document : typeof document !== "undefined" ? document : undefined;
  try {
    if (win && win.Cookies && typeof win.Cookies.get === "function") {
      const cookieName = win.Cookies.get("user");
      if (cookieName && String(cookieName).trim()) return String(cookieName).trim();
    }
  } catch {
    // A cookie helper that throws (private mode) simply yields no name.
  }
  try {
    const cookie = doc && typeof doc.cookie === "string" ? doc.cookie : "";
    const pair = cookie
      .split(";")
      .map((part) => part.trim())
      .find((part) => part.startsWith("user="));
    if (pair) {
      const decoded = decodeURIComponent(pair.slice("user=".length)).trim();
      if (decoded) return decoded;
    }
  } catch {
    // Malformed cookie: fall through to the platform label.
  }
  return "";
}

// Default chain per the design: singer cookie name, then UA platform label,
// then "Phone".
function defaultDisplayName(env) {
  const singer = readSingerName(env);
  if (singer) return truncatePhoneMicName(singer);
  const nav = env && env.navigator ? env.navigator : typeof navigator !== "undefined" ? navigator : undefined;
  const label = platformLabel(nav ? nav.userAgent : "");
  return label || "Phone";
}

// Whether the page can capture at all: the API must exist and the page must be
// a secure context (HTTPS or localhost). Browsers expose no mic otherwise.
function detectCapabilities(env) {
  const win = env && env.window ? env.window : typeof window !== "undefined" ? window : undefined;
  const nav = env && env.navigator ? env.navigator : typeof navigator !== "undefined" ? navigator : undefined;
  const hasMedia = !!(
    nav &&
    nav.mediaDevices &&
    typeof nav.mediaDevices.getUserMedia === "function"
  );
  const hasWorklet = !!(
    win &&
    typeof win.AudioContext !== "undefined" &&
    (typeof win.AudioWorkletNode !== "undefined" ||
      (win.AudioContext.prototype && "audioWorklet" in win.AudioContext.prototype))
  );
  const secure = !!(win && win.isSecureContext === true);
  let reason = null;
  if (!secure) reason = "insecure";
  else if (!hasMedia) reason = "no_media_devices";
  else if (!hasWorklet) reason = "no_worklet";
  return { supported: hasMedia && hasWorklet && secure, hasMedia, hasWorklet, secure, reason };
}

function socketTransport(socket) {
  try {
    if (socket && socket.io && socket.io.engine && socket.io.engine.transport) {
      return socket.io.engine.transport.name;
    }
    if (socket && socket.engine && socket.engine.transport) {
      return socket.engine.transport.name;
    }
  } catch {
    // A stub without a transport is treated as unknown.
  }
  return "unknown";
}

function isWebsocket(socket) {
  return socketTransport(socket) === "websocket";
}

function defaultWorkletUrl() {
  const config = typeof window !== "undefined" ? window.pikaraokeConfig : undefined;
  const basePath = config && typeof config.basePath === "string" ? config.basePath : "";
  return `${basePath}/static/js/phone-mic-worklet.js`;
}

// The real capture pipeline: getUserMedia -> AudioWorklet -> framed posts.
// Kept behind the same shape as the test fake so the state machine never
// touches browser APIs directly.
function createBrowserCapture(options = {}) {
  const win = options.window || (typeof window !== "undefined" ? window : undefined);
  const nav = options.navigator || (typeof navigator !== "undefined" ? navigator : undefined);
  const workletUrl = options.workletUrl || defaultWorkletUrl();
  let context = null;
  let stream = null;
  let source = null;
  let node = null;
  let track = null;

  const teardown = () => {
    try {
      if (node) node.port.onmessage = null;
    } catch {
      // ignore
    }
    try {
      if (source) source.disconnect();
    } catch {
      // ignore
    }
    try {
      if (node) node.disconnect();
    } catch {
      // ignore
    }
    try {
      if (track) track.stop();
    } catch {
      // ignore
    }
    try {
      if (stream && typeof stream.getTracks === "function") {
        stream.getTracks().forEach((t) => t.stop());
      }
    } catch {
      // ignore
    }
    try {
      if (context && typeof context.close === "function") context.close();
    } catch {
      // ignore
    }
    context = null;
    stream = null;
    source = null;
    node = null;
    track = null;
  };

  return {
    async start({ noiseSuppression, onFrame }) {
      const constraints = {
        audio: {
          channelCount: 1,
          // Raw capture: the browser's echo canceller and gain controller
          // color the voice (the classic "robotic" sound), and neither can
          // help here - the far end (the display speakers) is not this
          // phone's own output, so there is nothing to cancel against.
          echoCancellation: false,
          autoGainControl: false,
          noiseSuppression: !!noiseSuppression,
        },
      };
      stream = await nav.mediaDevices.getUserMedia(constraints);
      const tracks = typeof stream.getAudioTracks === "function" ? stream.getAudioTracks() : [];
      if (!tracks || tracks.length === 0) {
        const error = new Error("no audio track");
        error.name = "NotFoundError";
        throw error;
      }
      track = tracks[0];
      const AudioContextCtor = win.AudioContext || win.webkitAudioContext;
      context = new AudioContextCtor({ sampleRate: PHONE_MIC_SAMPLE_RATE });
      await context.audioWorklet.addModule(workletUrl);
      source = context.createMediaStreamSource(stream);
      node = new win.AudioWorkletNode(context, "phone-mic-frame", {
        numberOfInputs: 1,
        numberOfOutputs: 0,
        channelCount: 1,
        processorOptions: { frameSamples: PHONE_MIC_FRAME_SAMPLES },
      });
      node.port.onmessage = (event) => onFrame(event.data);
      source.connect(node);
    },
    async setNoiseSuppression(enabled) {
      if (track && typeof track.applyConstraints === "function") {
        try {
          await track.applyConstraints({ noiseSuppression: !!enabled });
          return true;
        } catch {
          // Fall through: the caller re-acquires the track.
        }
      }
      return false;
    },
    stop() {
      teardown();
    },
  };
}

// The phone-side state machine. It owns the capture lifecycle, mirrors the
// server's pushed `phone_mic_state`, and decides when frames may flow.
class PhoneMicClient {
  constructor(options = {}) {
    this.getSocket =
      typeof options.socket === "function" ? options.socket : () => options.socket;
    this.capture = options.capture || null;
    this.workletUrl = options.workletUrl || defaultWorkletUrl();
    this.translations =
      options.translations ||
      (typeof window !== "undefined" && window.translations) ||
      {};
    this.onUpdate = typeof options.onUpdate === "function" ? options.onUpdate : null;
    this.capabilities = options.capabilities || detectCapabilities();
    this.displayName =
      typeof options.displayName === "string"
        ? truncatePhoneMicName(options.displayName) || "Phone"
        : defaultDisplayName();
    this.noiseCancellation = true;
    this.status = "off";
    this.micId = null;
    this.volume = 100;
    this.sensitivity = 100;
    this.error = null;
    this.message = null;
    this.notice = null;
    this._captureReady = false;
    this._frameEmitActive = false;
    this._frameTimer = null;
    this._boundSocket = null;
    this._onState = (state) => this.handleState(state);
    this._onConnect = () => this.handleConnect();
    this._onDisconnect = () => this.handleDisconnect();
    this._ensureBound();
  }

  msg(key) {
    return this.translations[key] || PHONE_MIC_MESSAGES[key] || "";
  }

  // Resolve and (once) subscribe to the socket. The socket may not exist at
  // construction time, so this is also retried on each enable.
  _ensureBound() {
    const socket = this.getSocket();
    if (!socket || socket === this._boundSocket) return socket;
    this._boundSocket = socket;
    if (typeof socket.on === "function") {
      socket.on("phone_mic_state", this._onState);
      socket.on("connect", this._onConnect);
      socket.on("disconnect", this._onDisconnect);
    }
    return socket;
  }

  view() {
    const active = this.status !== "off";
    return {
      status: this.status,
      active,
      connecting: this.status === "connecting",
      live: this.status === "live",
      muted: this.status === "muted",
      interrupted: this.status === "interrupted",
      micId: this.micId,
      displayName: this.displayName,
      noiseCancellation: this.noiseCancellation,
      volume: this.volume,
      sensitivity: this.sensitivity,
      error: this.error,
      message: this.message,
      notice: this.notice,
      supported: this.capabilities.supported,
      capabilityReason: this.capabilities.reason,
      canEnable: !active && this.capabilities.supported,
      canDisable: active,
    };
  }

  emitUpdate() {
    const view = this.view();
    if (this.onUpdate) this.onUpdate(view);
    if (
      typeof window !== "undefined" &&
      typeof CustomEvent !== "undefined" &&
      typeof window.dispatchEvent === "function"
    ) {
      window.dispatchEvent(new CustomEvent("phone_mic_update", { detail: view }));
    }
  }

  _clearFrameTimer() {
    if (this._frameTimer !== null) {
      clearTimeout(this._frameTimer);
      this._frameTimer = null;
    }
  }

  _stopCapture() {
    this._captureReady = false;
    this._frameEmitActive = false;
    this._clearFrameTimer();
    if (this.capture && typeof this.capture.stop === "function") {
      try {
        this.capture.stop();
      } catch {
        // A capture teardown failure must not block the state transition.
      }
    }
  }

  _fail(code, messageKey) {
    this.error = code;
    this.message = this.msg(messageKey);
    this.status = "off";
    this._stopCapture();
    this.emitUpdate();
  }

  // Start forwarding frames. Prefer the websocket transport, but if the
  // handshake has not upgraded yet, wait a moment and then stream anyway:
  // binary over polling still works as a fallback.
  _scheduleFrameEmit() {
    this._frameEmitActive = false;
    this._clearFrameTimer();
    const socket = this.getSocket();
    if (isWebsocket(socket)) {
      this._frameEmitActive = true;
      return;
    }
    this._frameTimer = setTimeout(() => {
      this._frameTimer = null;
      this._frameEmitActive = true;
    }, PHONE_MIC_FRAME_START_DELAY_MS);
  }

  _onFrame(frame) {
    if (!this._captureReady || !this._frameEmitActive) return;
    if (this.status !== "connecting" && this.status !== "live" && this.status !== "muted") {
      return;
    }
    const socket = this.getSocket();
    if (!socket || typeof socket.emit !== "function" || socket.connected === false) {
      return;
    }
    socket.emit("phone_mic_audio", frame);
  }

  async enable() {
    // One stream per phone: re-activating an active mic is a no-op.
    if (this.status !== "off") {
      this.emitUpdate();
      return this.view();
    }
    if (!this.capabilities.supported) {
      this._fail("unsupported", "phoneMicUnsupported");
      return this.view();
    }
    const socket = this._ensureBound();
    if (!socket || socket.connected === false) {
      this._fail("unreachable", "phoneMicUnreachable");
      return this.view();
    }
    if (!this.capture) {
      this._fail("unsupported", "phoneMicUnsupported");
      return this.view();
    }

    this.error = null;
    this.message = null;
    this.notice = null;
    this.status = "connecting";
    this.emitUpdate();

    try {
      await this.capture.start({
        noiseSuppression: this.noiseCancellation,
        onFrame: (frame) => this._onFrame(frame),
      });
      this._captureReady = true;
    } catch (error) {
      const mapped = mapCaptureError(error);
      this._fail(mapped.code, mapped.messageKey);
      return this.view();
    }

    const payload = { display_name: this.displayName };
    if (this.micId) payload.mic_id = this.micId;
    socket.emit("phone_mic_enable", payload);
    this._scheduleFrameEmit();
    return this.view();
  }

  disable() {
    const socket = this.getSocket();
    this._stopCapture();
    this.status = "off";
    this.micId = null;
    this.error = null;
    this.message = null;
    this.notice = null;
    if (socket && typeof socket.emit === "function" && socket.connected !== false) {
      socket.emit("phone_mic_disable");
    }
    this.emitUpdate();
    return this.view();
  }

  handleState(state) {
    if (!state || typeof state !== "object") return;
    if ("mic_id" in state) {
      this.micId = state.mic_id || null;
    }
    if (typeof state.display_name === "string") {
      this.displayName = state.display_name;
    }
    if (typeof state.noise_cancellation === "boolean") {
      this.noiseCancellation = state.noise_cancellation;
    }
    if (typeof state.volume === "number") {
      this.volume = state.volume;
    }
    if (typeof state.sensitivity === "number") {
      this.sensitivity = state.sensitivity;
    }

    const status = state.status || this.status;
    this.status = status;

    if (state.error) {
      this.error = state.error;
      this.message = this.msg(
        PHONE_MIC_SERVER_ERROR_KEYS[state.error] || "phoneMicCaptureFailed",
      );
    } else {
      this.error = null;
      this.message = null;
    }

    if (status === "off") {
      this._stopCapture();
      this.micId = null;
    } else if (status === "interrupted") {
      // Connection lost: hold the capture, but stop streaming until resume.
      this._frameEmitActive = false;
      this._clearFrameTimer();
    } else if (this._captureReady && !this._frameEmitActive) {
      this._scheduleFrameEmit();
    }

    this.emitUpdate();
  }

  // The transport reconnected after a drop. A reload would have wiped micId,
  // but a mere reconnect keeps it: re-present it to resume within the window.
  handleConnect() {
    if (!this.micId) return;
    if (
      this.status !== "interrupted" &&
      this.status !== "live" &&
      this.status !== "muted" &&
      this.status !== "connecting"
    ) {
      return;
    }
    const socket = this.getSocket();
    if (!socket || typeof socket.emit !== "function") return;
    this.status = "connecting";
    this.emitUpdate();
    socket.emit("phone_mic_enable", {
      display_name: this.displayName,
      mic_id: this.micId,
    });
    if (this._captureReady) this._scheduleFrameEmit();
  }

  handleDisconnect() {
    if (this.status === "off") return;
    this.status = "interrupted";
    this._frameEmitActive = false;
    this._clearFrameTimer();
    this.emitUpdate();
  }

  async setNoiseCancellation(enabled) {
    this.noiseCancellation = !!enabled;
    let applied = true;
    if (this.capture && typeof this.capture.setNoiseSuppression === "function") {
      try {
        applied = await this.capture.setNoiseSuppression(this.noiseCancellation);
      } catch {
        applied = false;
      }
    }
    this.notice = applied === false ? this.msg("phoneMicNoiseCancellationUnavailable") : null;
    const socket = this.getSocket();
    if (
      this.status !== "off" &&
      socket &&
      typeof socket.emit === "function" &&
      socket.connected !== false
    ) {
      socket.emit("phone_mic_set_noise_cancellation", { enabled: this.noiseCancellation });
    }
    this.emitUpdate();
    return this.view();
  }

  setDisplayName(name) {
    const trimmed = truncatePhoneMicName(name);
    if (!trimmed) return this.view();
    this.displayName = trimmed;
    const socket = this.getSocket();
    if (
      this.status !== "off" &&
      socket &&
      typeof socket.emit === "function" &&
      socket.connected !== false
    ) {
      socket.emit("phone_mic_set_display_name", { name: trimmed });
    }
    this.emitUpdate();
    return this.view();
  }

  setSensitivity(value) {
    const sensitivity = Math.max(0, Math.min(200, Math.round(Number(value) || 0)));
    this.sensitivity = sensitivity;
    const socket = this.getSocket();
    if (
      this.status !== "off" &&
      socket &&
      typeof socket.emit === "function" &&
      socket.connected !== false
    ) {
      socket.emit("phone_mic_set_sensitivity", { sensitivity });
    }
    this.emitUpdate();
    return this.view();
  }

  destroy() {
    this._stopCapture();
    const socket = this._boundSocket;
    if (socket && typeof socket.off === "function") {
      socket.off("phone_mic_state", this._onState);
      socket.off("connect", this._onConnect);
      socket.off("disconnect", this._onDisconnect);
    }
    this._boundSocket = null;
    this.status = "off";
    this.micId = null;
  }
}

// Build a client wired to the globals: capabilities detected from the page,
// capture via getUserMedia/AudioWorklet when supported.
function createPhoneMicClient(options = {}) {
  const win = typeof window !== "undefined" ? window : undefined;
  const capabilities = options.capabilities || detectCapabilities();
  const capture =
    options.capture ||
    (capabilities.supported
      ? createBrowserCapture({ workletUrl: options.workletUrl || defaultWorkletUrl() })
      : null);
  return new PhoneMicClient({
    ...options,
    capture,
    capabilities,
    workletUrl: options.workletUrl || defaultWorkletUrl(),
    translations: options.translations || (win && win.translations) || {},
  });
}

// Called by the template once the page is ready. Idempotent across the SPA
// re-running its scripts on navigation.
function initPhoneMic(options = {}) {
  if (typeof window === "undefined") return null;
  if (window.__phoneMicClient) return window.__phoneMicClient;
  const client = createPhoneMicClient({
    ...options,
    socket: () => window.socket,
  });
  window.__phoneMicClient = client;
  return client;
}

if (typeof window !== "undefined") {
  window.PhoneMic = {
    PhoneMicClient,
    createPhoneMicClient,
    createBrowserCapture,
    initPhoneMic,
    detectCapabilities,
    defaultDisplayName,
    platformLabel,
    truncatePhoneMicName,
    readSingerName,
    mapCaptureError,
    socketTransport,
    isWebsocket,
    defaultWorkletUrl,
    PHONE_MIC_MESSAGES,
  };
}

// Test exports. Under the browser `module` is undefined, so this is a no-op;
// under the vitest CommonJS load the class and helpers become importable.
if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    PhoneMicClient,
    createPhoneMicClient,
    createBrowserCapture,
    initPhoneMic,
    detectCapabilities,
    defaultDisplayName,
    platformLabel,
    truncatePhoneMicName,
    readSingerName,
    mapCaptureError,
    socketTransport,
    isWebsocket,
    defaultWorkletUrl,
    PHONE_MIC_MESSAGES,
    FRAME_START_DELAY_MS: PHONE_MIC_FRAME_START_DELAY_MS,
  };
}