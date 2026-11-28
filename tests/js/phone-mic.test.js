// Unit tests for the phone microphone client and its worklet.
//
// phone-mic.js is the phone-side state machine: it acquires the mic, streams
// framed PCM over the socket, mirrors the server's pushed state, and renders
// the exact user-facing messages the spec pins down. These tests drive the
// real file through a stub socket and a fake capture, so the protocol and the
// failure paths are pinned the same way the Python suite pins the server.

import { describe, expect, it, vi, afterEach } from "vitest";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import {
  phoneMic,
  makeSocketStub,
  makeCaptureFake,
  PHONE_MIC_WORKLET_JS,
} from "./phone-mic.setup.js";

const SUPPORTED = {
  supported: true,
  hasMedia: true,
  hasWorklet: true,
  secure: true,
  reason: null,
};

function makeClient(overrides = {}) {
  const socket = overrides.socket || makeSocketStub();
  const capture = overrides.capture || makeCaptureFake();
  const client = new phoneMic.PhoneMicClient({
    socket,
    capture,
    capabilities: overrides.capabilities || { ...SUPPORTED },
    translations: overrides.translations || {},
    displayName: overrides.displayName,
    onUpdate: overrides.onUpdate,
  });
  return { client, socket, capture };
}

afterEach(() => {
  vi.useRealTimers();
});

describe("detectCapabilities", () => {
  const supportedEnv = () => ({
    window: {
      isSecureContext: true,
      AudioContext: function AudioContext() {},
      AudioWorkletNode: function AudioWorkletNode() {},
    },
    navigator: { mediaDevices: { getUserMedia() {} } },
  });

  it("is supported with a secure context, mediaDevices and AudioWorklet", () => {
    const caps = phoneMic.detectCapabilities(supportedEnv());
    expect(caps.supported).toBe(true);
    expect(caps.reason).toBe(null);
  });

  it("reports insecure when the page is not a secure context", () => {
    const env = supportedEnv();
    env.window.isSecureContext = false;
    const caps = phoneMic.detectCapabilities(env);
    expect(caps.supported).toBe(false);
    expect(caps.reason).toBe("insecure");
  });

  it("reports no_media_devices when getUserMedia is missing", () => {
    const env = supportedEnv();
    env.navigator = {};
    const caps = phoneMic.detectCapabilities(env);
    expect(caps.supported).toBe(false);
    expect(caps.reason).toBe("no_media_devices");
  });

  it("reports no_worklet when AudioWorklet is missing", () => {
    const env = supportedEnv();
    env.window.AudioWorkletNode = undefined;
    const caps = phoneMic.detectCapabilities(env);
    expect(caps.supported).toBe(false);
    expect(caps.reason).toBe("no_worklet");
  });
});

describe("defaultDisplayName", () => {
  it("prefers the singer cookie name", () => {
    const env = {
      window: { Cookies: { get: () => "Alice" } },
      navigator: { userAgent: "Mozilla/5.0 (iPhone)" },
    };
    expect(phoneMic.defaultDisplayName(env)).toBe("Alice");
  });

  it("falls back to the platform label", () => {
    const env = {
      window: { Cookies: { get: () => "" } },
      navigator: { userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)" },
    };
    expect(phoneMic.defaultDisplayName(env)).toBe("iPhone");
  });

  it("falls back to Phone when nothing is known", () => {
    const env = { window: { Cookies: { get: () => "" } }, navigator: { userAgent: "UnknownAgent" } };
    expect(phoneMic.defaultDisplayName(env)).toBe("Phone");
  });

  it("truncates a long singer name to 30 characters", () => {
    const long = "x".repeat(40);
    const env = { window: { Cookies: { get: () => long } }, navigator: { userAgent: "" } };
    expect(phoneMic.defaultDisplayName(env)).toHaveLength(30);
  });
});

describe("enable", () => {
  it("requests the mic with noise suppression on and emits enable", async () => {
    const { client, socket, capture } = makeClient({ displayName: "Alice" });
    await client.enable();
    expect(capture.started).toBe(1);
    expect(capture.lastConstraints.noiseSuppression).toBe(true);

    expect(socket.lastEmit("phone_mic_enable")[0]).toEqual({ display_name: "Alice" });
    expect(client.status).toBe("connecting");
    expect(client.micId).toBe(null);
  });

  it("streams framed audio once the websocket is in place", async () => {
    const { client, socket, capture } = makeClient({ displayName: "Alice" });
    await client.enable();
    const frame = new ArrayBuffer(1764);
    capture.deliverFrame(frame);
    expect(socket.countEmits("phone_mic_audio")).toBe(1);
    expect(socket.lastEmit("phone_mic_audio")[0]).toBe(frame);
  });

  it("goes live and remembers the server mic id on the state push", async () => {
    const { client, socket } = makeClient({ displayName: "Alice" });
    await client.enable();
    socket.fire("phone_mic_state", {
      status: "live",
      mic_id: "mic-1",
      display_name: "Alice",
      noise_cancellation: true,
      volume: 100,
      sensitivity: 100,
      error: null,
    });
    expect(client.status).toBe("live");
    expect(client.micId).toBe("mic-1");
  });

  it("treats re-enabling an active mic as a no-op", async () => {
    const { client, socket, capture } = makeClient({ displayName: "Alice" });
    await client.enable();
    socket.fire("phone_mic_state", { status: "live", mic_id: "mic-1" });
    const before = socket.countEmits("phone_mic_enable");
    await client.enable();
    expect(socket.countEmits("phone_mic_enable")).toBe(before);
    expect(capture.started).toBe(1);
  });
});

describe("enable failures", () => {
  it("shows the permission-denied message when the browser blocks the mic", async () => {
    const capture = makeCaptureFake();
    const error = new Error("blocked");
    error.name = "NotAllowedError";
    capture.startError = error;
    const { client, socket } = makeClient({ capture, displayName: "Alice" });
    await client.enable();
    expect(client.status).toBe("off");
    expect(client.message).toBe(
      "Microphone blocked — allow mic access in your browser settings to sing",
    );
    expect(capture.stopped).toBeGreaterThanOrEqual(1);
    expect(socket.countEmits("phone_mic_enable")).toBe(0);
  });

  it("shows the no-microphone message when the device has no mic", async () => {
    const capture = makeCaptureFake();
    const error = new Error("none");
    error.name = "NotFoundError";
    capture.startError = error;
    const { client } = makeClient({ capture, displayName: "Alice" });
    await client.enable();
    expect(client.status).toBe("off");
    expect(client.message).toBe("No microphone found on this device");
  });

  it("shows the unsupported message when the browser or context cannot capture", async () => {
    const { client, capture } = makeClient({
      capabilities: { supported: false, reason: "insecure" },
      displayName: "Alice",
    });
    await client.enable();
    expect(client.status).toBe("off");
    expect(client.message).toBe("Phone mic needs a supported browser and HTTPS");
    expect(capture.started).toBe(0);
  });

  it("shows the unreachable message when the socket is down", async () => {
    const socket = makeSocketStub({ connected: false });
    const { client, capture } = makeClient({ socket, displayName: "Alice" });
    await client.enable();
    expect(client.status).toBe("off");
    expect(client.message).toBe("Can't reach the karaoke host — try again");
    expect(capture.started).toBe(0);
  });
});

describe("off by default", () => {
  it("starts off with no mic id held in memory", () => {
    const { client } = makeClient({ displayName: "Alice" });
    expect(client.status).toBe("off");
    expect(client.micId).toBe(null);
    expect(client.view().canEnable).toBe(true);
  });
});

describe("reconnect resume", () => {
  it("re-presents the mic id after a transport drop and reconnect", async () => {
    const { client, socket } = makeClient({ displayName: "Alice" });
    await client.enable();
    socket.fire("phone_mic_state", { status: "live", mic_id: "mic-9" });
    socket.fire("disconnect");
    expect(client.status).toBe("interrupted");
    socket.fire("connect");
    expect(socket.lastEmit("phone_mic_enable")[0]).toEqual({
      display_name: "Alice",
      mic_id: "mic-9",
    });
    expect(client.status).toBe("connecting");
  });

  it("does not re-present a mic id it never received", async () => {
    const { client, socket } = makeClient({ displayName: "Alice" });
    await client.enable();
    const before = socket.countEmits("phone_mic_enable");
    socket.fire("connect");
    expect(socket.countEmits("phone_mic_enable")).toBe(before);
  });
});

describe("transport", () => {
  it("waits briefly for a websocket upgrade, then streams over polling as a fallback", async () => {
    vi.useFakeTimers();
    const socket = makeSocketStub();
    socket.setTransport("polling");
    const { client, capture } = makeClient({ socket, displayName: "Alice" });
    await client.enable();
    capture.deliverFrame();
    expect(socket.countEmits("phone_mic_audio")).toBe(0);
    vi.advanceTimersByTime(phoneMic.FRAME_START_DELAY_MS);
    capture.deliverFrame();
    expect(socket.countEmits("phone_mic_audio")).toBe(1);
  });
});

describe("noise cancellation", () => {
  it("is on by default and toggles the capture plus notifies the server", async () => {
    const { client, socket, capture } = makeClient({ displayName: "Alice" });
    await client.enable();
    socket.fire("phone_mic_state", { status: "live", mic_id: "mic-1" });
    expect(client.noiseCancellation).toBe(true);
    await client.setNoiseCancellation(false);
    expect(client.noiseCancellation).toBe(false);
    expect(capture.lastNoiseSuppression).toBe(false);
    expect(socket.lastEmit("phone_mic_set_noise_cancellation")[0]).toEqual({ enabled: false });
  });

  it("degrades gracefully when noise suppression cannot be applied", async () => {
    const capture = makeCaptureFake({ noiseSuppressionSupported: false });
    const { client, socket } = makeClient({ capture, displayName: "Alice" });
    await client.enable();
    socket.fire("phone_mic_state", { status: "live", mic_id: "mic-1" });
    await client.setNoiseCancellation(true);
    expect(client.status).toBe("live");
    expect(client.notice).toBe("noise cancellation unavailable — singing without it");
  });
});

describe("display name", () => {
  it("trims, truncates and sends a rename while live", async () => {
    const { client, socket } = makeClient({ displayName: "Alice" });
    await client.enable();
    socket.fire("phone_mic_state", { status: "live", mic_id: "mic-1" });
    client.setDisplayName("   Kitchen phone   ");
    expect(client.displayName).toBe("Kitchen phone");
    expect(socket.lastEmit("phone_mic_set_display_name")[0]).toEqual({ name: "Kitchen phone" });
  });

  it("ignores a blank name", async () => {
    const { client, socket } = makeClient({ displayName: "Alice" });
    await client.enable();
    socket.fire("phone_mic_state", { status: "live", mic_id: "mic-1" });
    const before = socket.countEmits("phone_mic_set_display_name");
    client.setDisplayName("   ");
    expect(socket.countEmits("phone_mic_set_display_name")).toBe(before);
    expect(client.displayName).toBe("Alice");
  });
});

describe("sensitivity", () => {
  it("tracks the server value and sends changes while live", async () => {
    const { client, socket } = makeClient({ displayName: "Alice" });
    await client.enable();
    socket.fire("phone_mic_state", { status: "live", mic_id: "mic-1", sensitivity: 60 });
    expect(client.sensitivity).toBe(60);

    client.setSensitivity(150);

    expect(client.sensitivity).toBe(150);
    expect(socket.lastEmit("phone_mic_set_sensitivity")[0]).toEqual({ sensitivity: 150 });
  });

  it("clamps out-of-range values", () => {
    const { client } = makeClient({ displayName: "Alice" });
    client.setSensitivity(999);
    expect(client.sensitivity).toBe(200);
    client.setSensitivity(-5);
    expect(client.sensitivity).toBe(0);
  });

  it("does not send anything while off", () => {
    const { client, socket } = makeClient({ displayName: "Alice" });
    client.setSensitivity(120);
    expect(socket.countEmits("phone_mic_set_sensitivity")).toBe(0);
  });
});

describe("disable", () => {
  it("stops capture, clears the mic id and tells the server", async () => {
    const { client, socket, capture } = makeClient({ displayName: "Alice" });
    await client.enable();
    socket.fire("phone_mic_state", { status: "live", mic_id: "mic-1" });
    client.disable();
    expect(client.status).toBe("off");
    expect(client.micId).toBe(null);
    expect(capture.stopped).toBeGreaterThanOrEqual(1);
    expect(socket.countEmits("phone_mic_disable")).toBe(1);
  });
});

describe("server refusal", () => {
  it("turns off and explains a capacity refusal", async () => {
    const { client, socket, capture } = makeClient({ displayName: "Alice" });
    await client.enable();
    socket.fire("phone_mic_state", { status: "off", error: "capacity" });
    expect(client.status).toBe("off");
    expect(client.error).toBe("capacity");
    expect(client.message).toBe("Too many phone mics are active — try again in a moment");
    expect(client.micId).toBe(null);
    expect(capture.stopped).toBeGreaterThanOrEqual(1);
  });
});

describe("update events", () => {
  it("calls the onUpdate callback with a view of the state", async () => {
    const views = [];
    const { client } = makeClient({ displayName: "Alice", onUpdate: (view) => views.push(view) });
    await client.enable();
    expect(views.at(-1).status).toBe("connecting");
    expect(views.at(-1).displayName).toBe("Alice");
    expect(views.at(-1).canDisable).toBe(true);
  });
});

  function loadWorklet(sampleRate = 44100) {
  const code = readFileSync(PHONE_MIC_WORKLET_JS, "utf8");
  const posted = [];
  let Processor = null;
  const context = {
    sampleRate,
    AudioWorkletProcessor: class {
      constructor() {
        this.port = {
          onmessage: null,
          postMessage: (buffer) => posted.push(new Int16Array(buffer)),
        };
      }
    },
    registerProcessor: (name, cls) => {
      Processor = cls;
      Processor.registeredName = name;
    },
    Math,
  };
  vm.createContext(context);
  vm.runInContext(code, context, { filename: "phone-mic-worklet.js" });
  return { Processor, posted };
}

function constantChunk(value, length) {
  const channel = new Float32Array(length);
  channel.fill(value);
  return [[channel]];
}

describe("createBrowserCapture", () => {
  it("captures raw audio without echo cancellation or gain control", async () => {
    // The browser's echo canceller and gain controller color the voice, and
    // neither can help a phone whose far end is the display speakers, so the
    // real capture must ask for them off.
    let asked = null;
    const track = { applyConstraints: () => Promise.resolve(true), stop() {} };
    const stream = { getAudioTracks: () => [track], getTracks: () => [track] };
    const nav = {
      mediaDevices: {
        getUserMedia(constraints) {
          asked = constraints;
          return Promise.resolve(stream);
        },
      },
    };
    let contextOptions = null;
    let nodeOptions = null;
    const win = {
      AudioContext: function AudioContext(options) {
        contextOptions = options;
        this.audioWorklet = { addModule: () => Promise.resolve() };
        this.createMediaStreamSource = () => ({ connect() {} });
        this.close = () => {};
      },
      AudioWorkletNode: function AudioWorkletNode(context, name, options) {
        nodeOptions = options;
        return { port: {} };
      },
    };
    const capture = phoneMic.createBrowserCapture({
      window: win,
      navigator: nav,
      workletUrl: "/static/js/phone-mic-worklet.js",
    });

    await capture.start({ noiseSuppression: true, onFrame() {} });
    capture.stop();

    expect(asked.audio.echoCancellation).toBe(false);
    expect(asked.audio.autoGainControl).toBe(false);
    expect(asked.audio.noiseSuppression).toBe(true);
    expect(asked.audio.channelCount).toBe(1);
    expect(contextOptions.sampleRate).toBe(44100);
    expect(nodeOptions.processorOptions.frameSamples).toBe(882);
  });
});

describe("phone-mic-worklet", () => {
  it("registers the phone-mic-frame processor", () => {
    const { Processor } = loadWorklet();
    expect(Processor).toBeTruthy();
    expect(Processor.registeredName).toBe("phone-mic-frame");
  });

  it("accumulates 20 ms into one 882-sample int16 frame at 44.1 kHz", () => {
    const { Processor, posted } = loadWorklet(44100);
    const processor = new Processor();
    processor.process(constantChunk(0.5, 500));
    expect(posted.length).toBe(0);
    processor.process(constantChunk(0.5, 382));
    expect(posted.length).toBe(1);
    expect(posted[0].length).toBe(882);
    expect(posted[0][0]).toBe(16383);
  });

  it("sizes the frame from the actual sample rate", () => {
    const { Processor, posted } = loadWorklet(48000);
    const processor = new Processor();
    processor.process(constantChunk(0, 960));
    expect(posted.length).toBe(1);
    expect(posted[0].length).toBe(960);
  });

  it("clips and converts to signed 16-bit", () => {
    const { Processor, posted } = loadWorklet(44100);
    const processor = new Processor();
    const channel = new Float32Array(882);
    channel[0] = -1;
    channel[1] = 1;
    channel[2] = 2;
    channel[3] = -2;
    processor.process([[channel]]);
    expect(posted[0][0]).toBe(-32768);
    expect(posted[0][1]).toBe(32767);
    expect(posted[0][2]).toBe(32767);
    expect(posted[0][3]).toBe(-32768);
  });

  it("returns false after a stop message so it is torn down", () => {
    const { Processor } = loadWorklet();
    const processor = new Processor();
    expect(processor.process(constantChunk(0, 320))).toBe(true);
    processor.port.onmessage({ data: "stop" });
    expect(processor.process(constantChunk(0, 320))).toBe(false);
  });
});
