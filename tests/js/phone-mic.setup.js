// Test harness for phone-mic.js.
//
// phone-mic.js is a plain top-level <script> that defines its state machine
// and helpers and publishes them on window.PhoneMic. It has no load-time side
// effects, so this harness only needs to stand up the globals it reads and
// then load the served file through Node's CJS loader, so the tests exercise
// the real file rather than a copy.

import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";
import { beforeAll } from "vitest";

const require = createRequire(import.meta.url);

const STATIC_JS_DIR = path.join(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
  "..",
  "pikaraoke",
  "static",
  "js",
);

export const PHONE_MIC_JS = path.join(STATIC_JS_DIR, "phone-mic.js");
export const PHONE_MIC_WORKLET_JS = path.join(STATIC_JS_DIR, "phone-mic-worklet.js");

// Live binding to the loaded module's exports.
let phoneMicExports = {};
export { phoneMicExports as phoneMic };

// A socket stub shaped like socket.io-client: records emits, keeps handlers,
// reports a transport name, and can fire server events at the client.
export function makeSocketStub(overrides = {}) {
  const socket = {
    connected: true,
    emitted: [],
    handlers: {},
    io: { engine: { transport: { name: "websocket" } } },
    emit(event, ...args) {
      this.emitted.push([event, ...args]);
    },
    on(event, handler) {
      (this.handlers[event] ||= []).push(handler);
    },
    off(event, handler) {
      const list = this.handlers[event];
      if (!list) return;
      const index = list.indexOf(handler);
      if (index >= 0) list.splice(index, 1);
    },
    fire(event, ...args) {
      for (const handler of this.handlers[event] ?? []) handler(...args);
    },
    setTransport(name) {
      this.io.engine.transport.name = name;
    },
    // Convenience: the arguments of the last emit for an event.
    lastEmit(event) {
      for (let i = this.emitted.length - 1; i >= 0; i--) {
        if (this.emitted[i][0] === event) return this.emitted[i].slice(1);
      }
      return null;
    },
    countEmits(event) {
      return this.emitted.filter(([name]) => name === event).length;
    },
  };
  return Object.assign(socket, overrides);
}

// A capture fake with the same shape as createBrowserCapture: the tests drive
// the state machine without any real audio APIs.
export function makeCaptureFake(overrides = {}) {
  const capture = {
    started: 0,
    stopped: 0,
    lastConstraints: null,
    lastNoiseSuppression: null,
    noiseSuppressionSupported: true,
    startError: null,
    onFrame: null,
    async start({ noiseSuppression, onFrame }) {
      this.started += 1;
      this.lastConstraints = { noiseSuppression };
      this.onFrame = onFrame;
      if (this.startError) throw this.startError;
    },
    async setNoiseSuppression(enabled) {
      this.lastNoiseSuppression = enabled;
      return this.noiseSuppressionSupported;
    },
    stop() {
      this.stopped += 1;
      this.onFrame = null;
    },
    // Pretend the worklet delivered a framed chunk.
    deliverFrame(frame = new ArrayBuffer(640)) {
      if (this.onFrame) this.onFrame(frame);
    },
  };
  return Object.assign(capture, overrides);
}

beforeAll(() => {
  window.pikaraokeConfig = { basePath: "", socketioPath: "/socket.io", cookiePath: "/" };
  window.translations = {};
  window.isSecureContext = true;
  window.AudioContext = class AudioContextStub {};
  window.AudioWorkletNode = class AudioWorkletNodeStub {};

  const source = readFileSync(PHONE_MIC_JS, "utf8");
  if (!source.includes("module.exports")) {
    throw new Error("phone-mic.js is missing the test export guard");
  }
  phoneMicExports = require(PHONE_MIC_JS);
});