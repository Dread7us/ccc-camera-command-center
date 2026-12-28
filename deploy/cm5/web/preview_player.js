/* A single MJPEG connection, complete JPEGs only, and at most one pending decode. */
(function (root) {
  'use strict';
  const HEADER_LIMIT = 8192, FRAME_LIMIT = 8 * 1024 * 1024;
  function decodeJpeg(blob) {
    return new Promise((resolve, reject) => {
      let settled = false;
      const timer = root.setTimeout(() => { settled = true; reject(Error('Preview decode timed out')); }, 5000);
      Promise.resolve().then(() => root.createImageBitmap(blob)).then(bitmap => {
        if (settled) { bitmap.close?.(); return; }
        settled = true; root.clearTimeout(timer); resolve(bitmap);
      }, error => {
        if (settled) return;
        settled = true; root.clearTimeout(timer); reject(error);
      });
    });
  }
  function findBytes(bytes, needle, start = 0) {
    outer: for (let i = start; i <= bytes.length - needle.length; i++) {
      for (let j = 0; j < needle.length; j++) if (bytes[i + j] !== needle[j]) continue outer;
      return i;
    }
    return -1;
  }
  class MultipartJpeg {
    constructor(contentType, onFrame, maxFrame = FRAME_LIMIT) {
      const match = /^multipart\/x-mixed-replace\s*;.*?boundary=(?:"([^"\r\n]+)"|([^;\s\r\n]+))/i.exec(contentType || '');
      const boundary = match && (match[1] || match[2]);
      if (!boundary || boundary.length > 200) throw Error('Invalid preview stream type');
      this.boundary = new TextEncoder().encode('--' + boundary);
      this.onFrame = onFrame;
      this.maxFrame = maxFrame;
      this.buffer = new Uint8Array(0);
      this.length = null;
      this.ended = false;
    }
    push(chunk) {
      if (!(chunk instanceof Uint8Array)) throw Error('Invalid preview stream bytes');
      if (this.buffer.length + chunk.length > this.maxFrame * 2 + HEADER_LIMIT) throw Error('Preview stream buffer exceeded');
      const joined = new Uint8Array(this.buffer.length + chunk.length);
      joined.set(this.buffer); joined.set(chunk, this.buffer.length); this.buffer = joined;
      while (!this.ended) {
        if (this.length === null) {
          const end = findBytes(this.buffer, [13, 10, 13, 10]);
          if (end < 0) {
            if (this.buffer.length > HEADER_LIMIT) throw Error('Preview header exceeded');
            return;
          }
          if (end > HEADER_LIMIT) throw Error('Preview header exceeded');
          let offset = this.buffer[0] === 13 && this.buffer[1] === 10 ? 2 : 0;
          if (findBytes(this.buffer, this.boundary, offset) !== offset) throw Error('Invalid preview boundary');
          offset += this.boundary.length;
          if (this.buffer[offset] !== 13 || this.buffer[offset + 1] !== 10) throw Error('Invalid preview part');
          const header = new TextDecoder().decode(this.buffer.subarray(offset + 2, end));
          const lengths = [...header.matchAll(/^Content-Length:\s*(\d+)\s*$/gim)];
          if (lengths.length !== 1 || !/^Content-Type:\s*image\/jpeg\s*$/im.test(header)) throw Error('Invalid preview JPEG header');
          const length = Number(lengths[0][1]);
          if (!Number.isSafeInteger(length) || length < 4 || length > this.maxFrame) throw Error('Invalid preview frame size');
          this.length = length;
          this.buffer = this.buffer.slice(end + 4);
        }
        if (this.buffer.length < this.length) return;
        const frame = this.buffer.slice(0, this.length);
        this.buffer = this.buffer.slice(this.length); this.length = null;
        if (frame[0] !== 255 || frame[1] !== 216 || frame[frame.length - 2] !== 255 || frame[frame.length - 1] !== 217) throw Error('Incomplete preview JPEG');
        this.onFrame(frame);
      }
    }
    finish() {
      // A closing boundary is legal; any partial header/frame must not be painted.
      const tail = new TextDecoder().decode(this.buffer).trim();
      const close = new TextDecoder().decode(this.boundary) + '--';
      if (this.length !== null || (tail && tail !== close)) throw Error('Truncated preview stream');
      this.ended = true;
    }
  }
  class TCameraPreview {
    constructor(canvas, options = {}) {
      this.canvas = canvas; this.options = options;
      this.fetch = options.fetch || root.fetch.bind(root);
      this.decode = options.decode || (bytes => decodeJpeg(new Blob([bytes], {type: 'image/jpeg'})));
      this.now = options.now || (() => performance.now());
      this.setTimer = options.setTimeout || root.setTimeout.bind(root);
      this.clearTimer = options.clearTimeout || root.clearTimeout.bind(root);
      this.makeCanvas = options.makeCanvas || (() => document.createElement('canvas'));
      this.timeout = options.frameTimeoutMs || 8000;
      this.retryMin = options.reconnectMinMs || 400; this.retryMax = options.reconnectMaxMs || 5000;
      this.generation = 0; this.running = false; this.retryCount = 0;
      this.pending = null; this.decoding = false; this.retryTimer = 0; this.watchTimer = 0;
    }
    start(url) {
      this.stop(); this.url = url; this.running = true; this.retryCount = 0;
      this.connect();
    }
    stop() {
      this.running = false; this.generation++; this.pending = null;
      this.clearTimer(this.retryTimer); this.clearTimer(this.watchTimer);
      this.retryTimer = 0; this.watchTimer = 0;
      this.controller?.abort(); this.reader?.cancel().catch(() => {});
      this.reader = null;
    }
    current(generation) { return this.running && generation === this.generation; }
    report(kind, detail) { this.options.onState?.(kind, detail); }
    reconnect(generation, reason) {
      if (!this.current(generation)) return;
      this.generation++; this.pending = null;
      this.controller?.abort(); this.reader?.cancel().catch(() => {}); this.reader = null;
      this.clearTimer(this.watchTimer);
      const delay = Math.min(this.retryMax, this.retryMin * 2 ** Math.min(this.retryCount++, 8));
      this.report('reconnecting', reason);
      this.retryTimer = this.setTimer(() => { this.retryTimer = 0; if (this.running) this.connect(); }, delay);
    }
    watch(generation) {
      this.clearTimer(this.watchTimer);
      if (!this.current(generation)) return;
      if (this.now() - this.lastPaint >= this.timeout) { this.reconnect(generation, 'No complete preview frame received'); return; }
      this.watchTimer = this.setTimer(() => this.watch(generation), Math.min(1000, this.timeout));
    }
    async connect() {
      if (!this.running) return;
      const generation = ++this.generation;
      this.controller = new AbortController(); this.lastPaint = this.now();
      this.frames = 0; this.fpsStart = this.lastPaint;
      this.report('connecting'); this.watch(generation);
      try {
        const response = await this.fetch(this.url, {cache: 'no-store', signal: this.controller.signal});
        if (!this.current(generation)) { response.body?.cancel().catch(() => {}); return; }
        if (!response.ok || !response.body) throw Error('Preview temporarily unavailable');
        const parser = new MultipartJpeg(response.headers.get('content-type'), bytes => {
          if (this.current(generation)) { this.pending = {bytes, generation}; this.paintLatest(); }
        });
        const reader = response.body.getReader(); this.reader = reader;
        while (this.current(generation)) {
          const {done, value} = await reader.read();
          if (!this.current(generation)) return;
          if (done) { parser.finish(); throw Error('Preview stream ended'); }
          parser.push(value);
        }
      } catch (error) { this.reconnect(generation, error.message); }
    }
    async paintLatest() {
      if (this.decoding) return;
      this.decoding = true;
      try {
        while (this.pending) {
          const {bytes, generation} = this.pending; this.pending = null;
          let bitmap;
          try {
            bitmap = await this.decode(bytes);
            if (!this.current(generation)) continue;
            const width = bitmap.width, height = bitmap.height;
            if (!Number.isInteger(width) || !Number.isInteger(height) || width < 1 || height < 1 || width * height > 16777216) throw Error('Invalid decoded preview dimensions');
            // Decode and stage completely before touching the visible frame.
            const staging = this.staging || (this.staging = this.makeCanvas());
            if (staging.width !== width) staging.width = width;
            if (staging.height !== height) staging.height = height;
            staging.getContext('2d', {alpha: false}).drawImage(bitmap, 0, 0);
            if (!this.current(generation)) continue;
            if (this.canvas.width !== width) this.canvas.width = width;
            if (this.canvas.height !== height) this.canvas.height = height;
            this.canvas.getContext('2d', {alpha: false}).drawImage(staging, 0, 0);
            this.lastPaint = this.now(); this.retryCount = 0; this.frames++;
            const elapsed = this.lastPaint - this.fpsStart;
            const fps = elapsed >= 1000 ? this.frames * 1000 / elapsed : null;
            if (fps !== null) { this.frames = 0; this.fpsStart = this.lastPaint; }
            this.options.onFrame?.({width, height, fps});
          } catch (error) { this.reconnect(generation, error.message); }
          finally { bitmap?.close?.(); }
        }
      } finally { this.decoding = false; }
    }
  }
  TCameraPreview.MultipartJpeg = MultipartJpeg;
  TCameraPreview.decodeJpeg = decodeJpeg;
  root.TCameraPreview = TCameraPreview;
})(typeof window === 'undefined' ? globalThis : window);
