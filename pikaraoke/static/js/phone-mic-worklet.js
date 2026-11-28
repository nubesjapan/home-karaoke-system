// AudioWorklet processor for the phone microphone.
//
// Its only job is framing: the browser hands it Float32 render quanta of the
// live microphone, and it accumulates them until one 20 ms frame is full,
// converts that frame to little-endian signed 16-bit PCM (the wire format the
// server's mixer expects), and posts it to the main thread as a transferable
// ArrayBuffer so the copy cost stays on the audio thread's side only.
//
// The frame length follows the AudioContext sample rate: the client asks for a
// 44.1 kHz context, so 20 ms is 882 samples / 1764 bytes, but the processor
// stays correct if a browser refuses that rate and runs faster.

const FRAME_SECONDS = 0.02;

class PhoneMicFrameProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const requested = options && options.processorOptions && options.processorOptions.frameSamples;
    const rate = typeof sampleRate === "number" ? sampleRate : 44100;
    this.frameSamples = requested && requested > 0 ? requested : Math.max(1, Math.round(rate * FRAME_SECONDS));
    this.frameBytes = this.frameSamples * 2;
    this._allocate();
    this._stopped = false;
    this.port.onmessage = (event) => {
      if (event && event.data === "stop") {
        this._stopped = true;
      }
    };
  }

  _allocate() {
    this._buffer = new ArrayBuffer(this.frameBytes);
    this._view = new DataView(this._buffer);
    this._offset = 0;
  }

  _flush() {
    const frame = this._buffer.slice(0);
    this.port.postMessage(frame, [frame]);
    this._allocate();
  }

  process(inputs) {
    const input = inputs[0];
    if (!input || input.length === 0) {
      return !this._stopped;
    }
    const channel = input[0];
    if (!channel || channel.length === 0) {
      return !this._stopped;
    }
    for (let i = 0; i < channel.length; i++) {
      let sample = channel[i];
      if (sample > 1) sample = 1;
      else if (sample < -1) sample = -1;
      const intSample = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
      this._view.setInt16(this._offset, intSample, true);
      this._offset += 2;
      if (this._offset >= this.frameBytes) {
        this._flush();
      }
    }
    return !this._stopped;
  }
}

registerProcessor("phone-mic-frame", PhoneMicFrameProcessor);