// ==UserScript==
// @name         iOS Manhwa Context-Aware Translator
// @namespace    http://tampermonkey.net/
// @version      2.7
// @description  แปล Manhwa อังกฤษ/ญี่ปุ่นเป็นไทย พร้อมจำบริบทแยกตามเรื่อง วางคำแปลกลืนกับภาพ
// @match        *://*/*
// @grant        GM_xmlhttpRequest
// @grant        GM.xmlHttpRequest
// @grant        GM_registerMenuCommand
// @connect      *
// @run-at       document-idle
// ==/UserScript==

(function () {
  'use strict';

  // ลิงก์จาก Render ของคุณ
  const API_BASE = 'https://translator-o53c.onrender.com';
  // ชื่อไฟล์ glossary ทางการบนเซิร์ฟเวอร์ (glossaries/<ชื่อ>.json) ใช้เป็นค่าเริ่มต้นของทุกเรื่อง เช่น 'genshin' ('' = ไม่ใช้)
  // เปลี่ยนเฉพาะเรื่องที่กำลังอ่านได้จากเมนู userscript "เลือก glossary" (ถ้าตัวจัดการ userscript มีเมนู)
  const DEFAULT_FRANCHISE = 'genshin';
  const API_URL = API_BASE + '/translate';
  const API_STREAM_URL = API_BASE + '/translate_stream'; // ทยอยส่งบับเบิลกลับมาทีละกรอบ

  const MAX_CONCURRENT = 4;          // แปลพร้อมกันได้กี่รูป
  const FAST_INTERVAL_MS = 1200;     // เว้นระยะระหว่างคำขอตามปกติ
  const SLOW_INTERVAL_MS = 6500;     // ถ้าเจอ 429 (โควต้าต่อนาทีเต็ม) จะเปลี่ยนมาใช้ค่านี้ไปจนปิดหน้า
  const USE_PREV_IMAGE = false;      // true = ส่งรูปก่อนหน้าไปช่วยดูบริบทตัวละคร (แม่นขึ้นเล็กน้อย แต่ช้าลงเกือบเท่าตัว)
  const LOOKAHEAD_PX = 5000;         // เริ่มแปลรูปที่อยู่ถัดลงไปล่วงหน้ากี่พิกเซล (ยิ่งมากยิ่งไม่ต้องรอ แต่ใช้โควต้าไวขึ้น)
  const PREFETCH_PAGES = 2;          // เว็บที่เปิดทีละหน้า: แปลหน้าถัดไปล่วงหน้ากี่หน้า (0 = ปิด)
  const PAGED_READER_MAX_IMAGES = 4; // ถ้าในหน้ามีรูปมังงะไม่เกินนี้ ถือว่าเป็นโหมดอ่านทีละหน้า
  const SLOW_MODE_RESET_MS = 120000; // ถ้าไม่เจอ 429 อีกนานเท่านี้ ให้กลับมาใช้จังหวะปกติ (เดิมช้าค้างจนปิดหน้า)
  const MAX_UPLOAD_WIDTH = 1600;     // ย่อรูปก่อนส่ง ให้ส่งเร็วและไม่เกินขนาดที่เซิร์ฟเวอร์รับ
  const MAX_CANVAS_PIXELS = 16000000; // ขีดจำกัด canvas ของ iOS Safari
  const REQUEST_TIMEOUT = 120000;    // Render ฟรีตื่นจากหลับได้นานถึง ~1 นาที
  const CACHE_PREFIX = 'mtc6:';      // แคชคำแปลในเครื่อง (อ่านซ้ำแล้วขึ้นทันที ไม่เสียโควต้า)

  let isEnabled = false;
  const processedImages = new WeakSet();
  const pendingImages = new WeakSet();
  let mangaImagesList = [];

  // GM_xmlhttpRequest ข้าม CORS และ CSP ของเว็บ (เว็บอย่าง Vortex Scan มักบล็อก fetch ไปโดเมนอื่น)
  const gmXhr =
    typeof GM_xmlhttpRequest === 'function'
      ? GM_xmlhttpRequest
      : typeof GM !== 'undefined' && GM && typeof GM.xmlHttpRequest === 'function'
        ? GM.xmlHttpRequest.bind(GM)
        : null;

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function gmRequest(opts) {
    return new Promise((resolve, reject) => {
      if (!gmXhr) return reject(new Error('ตัวจัดการ userscript ไม่รองรับ GM_xmlhttpRequest'));
      gmXhr({
        timeout: REQUEST_TIMEOUT,
        ...opts,
        onload: resolve,
        onerror: () => reject(new Error('เชื่อมต่อไม่ได้')),
        ontimeout: () => reject(new Error('หมดเวลารอ')),
        onabort: () => reject(new Error('ถูกยกเลิก')),
      });
    });
  }

  // ดึงชื่อเรื่องจาก URL เพื่อใช้แยกไฟล์ความจำ (รองรับทั้งเว็บมังฮวา มังงะ และโดจินที่เปลี่ยนเลขหน้าท้าย URL)
  function getSeriesId() {
    const cleanPath = window.location.pathname
      .replace(/\/s\/[a-f0-9]+\/(\d+)-\d+\/?$/i, '/g/$1') // รูปแบบ /s/<hash>/<gid>-<page>
      .replace(/\/(chapter|ch|ep|episode|vol|page|p)[-_\/]?\d+.*$/i, '')
      .replace(/(\/\d+)\/\d{1,4}\/?$/, '$1') // ตัดเลขหน้าท้าย URL เฉพาะที่ตามหลังเลข id อีกที เช่น /g/123456/2/ -> /g/123456 (ไม่ตัด id เรื่องเอง)
      .replace(/^\/+|\/+$/g, '')
      .replace(/[^a-zA-Z0-9]+/g, '_')
      .toLowerCase();
    return cleanPath || document.title.slice(0, 30).replace(/[^a-zA-Z0-9]+/g, '_');
  }

  // ---------- เลือก glossary ทางการ (franchise) ----------

  const FRANCHISE_KEY = 'mtc-franchise:';
  function getFranchise() {
    try {
      const v = localStorage.getItem(FRANCHISE_KEY + getSeriesId());
      return v === null ? DEFAULT_FRANCHISE : v;
    } catch (e) {
      return DEFAULT_FRANCHISE;
    }
  }

  if (typeof GM_registerMenuCommand === 'function') {
    GM_registerMenuCommand('เลือก glossary สำหรับเรื่องนี้', () => {
      const cur = getFranchise();
      const v = window.prompt('ชื่อไฟล์ glossary (เช่น genshin) เว้นว่าง = ไม่ใช้', cur);
      if (v === null) return;
      try {
        localStorage.setItem(FRANCHISE_KEY + getSeriesId(), v.trim().toLowerCase());
        // คำแปลที่แคชไว้ในเครื่องใช้ glossary เดิม -> ล้างเพื่อให้แปลใหม่
        Object.keys(localStorage)
          .filter((k) => k.startsWith(CACHE_PREFIX))
          .forEach((k) => localStorage.removeItem(k));
      } catch (e) {
        /* ไม่เป็นไร */
      }
      window.location.reload();
    });
  }

  // ---------- แคชคำแปลในเครื่อง ----------

  function cacheGet(src) {
    try {
      const raw = localStorage.getItem(CACHE_PREFIX + src);
      return raw ? JSON.parse(raw).d : null;
    } catch (e) {
      return null;
    }
  }

  function trimCache() {
    const items = [];
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (k && k.startsWith(CACHE_PREFIX)) {
        let t = 0;
        try {
          t = JSON.parse(localStorage.getItem(k)).t || 0;
        } catch (e) {
          /* ข้าม */
        }
        items.push([k, t]);
      }
    }
    items.sort((a, b) => a[1] - b[1]);
    items.slice(0, Math.ceil(items.length / 2)).forEach(([k]) => localStorage.removeItem(k));
  }

  function cacheSet(src, data) {
    const key = CACHE_PREFIX + src;
    const val = JSON.stringify({ t: Date.now(), d: data });
    try {
      localStorage.setItem(key, val);
    } catch (e) {
      try {
        trimCache();
        localStorage.setItem(key, val);
      } catch (e2) {
        /* แคชเต็ม/ใช้ไม่ได้ ข้ามไป */
      }
    }
  }

  // ---------- โหลดรูปผ่านเบราว์เซอร์ แล้วส่งให้เซิร์ฟเวอร์ ----------
  // (เซิร์ฟเวอร์ Render โหลดรูปเองมักโดน CDN ของเว็บมังงะบล็อก ได้ HTTP 403)

  async function downloadImage(url) {
    const res = await gmRequest({
      method: 'GET',
      url,
      responseType: 'arraybuffer',
      headers: {
        Referer: window.location.href,
        Accept: 'image/avif,image/webp,image/apng,image/*,*/*;q=0.8',
      },
    });
    if (res.status !== 200 || !res.response) {
      throw new Error(`โหลดรูปไม่ได้ (HTTP ${res.status})`);
    }
    return res.response; // ArrayBuffer
  }

  function bufferToBase64(buf) {
    const bytes = new Uint8Array(buf);
    const chunk = 0x8000;
    let binary = '';
    for (let i = 0; i < bytes.length; i += chunk) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
    }
    return btoa(binary);
  }

  // canvas ขนาดเล็กไว้เก็บสีพื้นของกรอบคำพูด (กว้างไม่เกิน 400px ประหยัดหน่วยความจำมือถือ)
  function makeSampleCanvas(srcCanvas) {
    const sw = Math.min(400, srcCanvas.width);
    const sh = Math.max(1, Math.round((srcCanvas.height * sw) / srcCanvas.width));
    const c = document.createElement('canvas');
    c.width = sw;
    c.height = sh;
    c.getContext('2d').drawImage(srcCanvas, 0, 0, sw, sh);
    return c;
  }

  // ย่อรูป + แปลงเป็น JPEG (ได้ทั้ง avif/webp ที่ Gemini ไม่รับ) ถ้าทำไม่ได้ก็ส่งไฟล์เดิม
  function prepareImage(buf) {
    return new Promise((resolve) => {
      const sendRaw = () => resolve({ b64: bufferToBase64(buf), mime: '', sample: null, w: 0, h: 0 });
      let objUrl;
      try {
        objUrl = URL.createObjectURL(new Blob([buf]));
        const im = new Image();
        im.onload = () => {
          try {
            const w = im.naturalWidth;
            const h = im.naturalHeight;
            let scale = Math.min(1, MAX_UPLOAD_WIDTH / w);
            scale = Math.min(scale, Math.sqrt(MAX_CANVAS_PIXELS / (w * h)));
            const canvas = document.createElement('canvas');
            canvas.width = Math.max(1, Math.round(w * scale));
            canvas.height = Math.max(1, Math.round(h * scale));
            const ctx = canvas.getContext('2d');
            ctx.fillStyle = '#fff';
            ctx.fillRect(0, 0, canvas.width, canvas.height);
            ctx.drawImage(im, 0, 0, canvas.width, canvas.height);
            const dataUrl = canvas.toDataURL('image/jpeg', 0.9);
            let sample = null;
            try {
              sample = makeSampleCanvas(canvas);
            } catch (e) {
              /* ไม่มีสีพื้นก็ใช้สีขาวแทน */
            }
            URL.revokeObjectURL(objUrl);
            resolve({ b64: dataUrl.split(',')[1], mime: 'image/jpeg', sample, w, h });
          } catch (e) {
            URL.revokeObjectURL(objUrl);
            sendRaw();
          }
        };
        im.onerror = () => {
          URL.revokeObjectURL(objUrl);
          sendRaw();
        };
        im.src = objUrl;
      } catch (e) {
        if (objUrl) URL.revokeObjectURL(objUrl);
        sendRaw();
      }
    });
  }

  // แคชรูปที่เตรียมแล้ว (กรณีเปิด USE_PREV_IMAGE รูปหนึ่งถูกใช้เป็น "รูปก่อนหน้า" ของรูปถัดไปด้วย)
  const prepCache = new Map();
  function getPrepared(src) {
    if (!prepCache.has(src)) {
      const p = downloadImage(src).then(prepareImage);
      p.catch(() => prepCache.delete(src));
      prepCache.set(src, p);
      if (prepCache.size > 16) prepCache.delete(prepCache.keys().next().value);
    }
    return prepCache.get(src);
  }

  async function buildPayload(src, prevSrc) {
    const payload = {
      series_id: getSeriesId(),
      franchise: getFranchise(),
      image_url: src,
      prev_image_url: USE_PREV_IMAGE ? prevSrc : null,
      referer: window.location.href,
    };
    let sample = null;
    if (!gmXhr) return { payload, sample }; // ไม่มี GM -> ให้เซิร์ฟเวอร์โหลดเอง
    try {
      const main = await getPrepared(src);
      payload.image_b64 = main.b64;
      payload.image_mime = main.mime;
      sample = main.sample || null;
      if (!USE_PREV_IMAGE) prepCache.delete(src); // ใช้แล้ว ไม่ต้องเก็บ (ประหยัดแรม)
    } catch (e) {
      console.warn('Translator: โหลดรูปผ่านเบราว์เซอร์ไม่ได้ ให้เซิร์ฟเวอร์ลองโหลดเอง', e);
      return { payload, sample };
    }
    if (USE_PREV_IMAGE && prevSrc) {
      try {
        const prev = await getPrepared(prevSrc);
        payload.prev_image_b64 = prev.b64;
        payload.prev_image_mime = prev.mime;
      } catch (e) {
        /* รูปก่อนหน้าเป็นแค่ตัวช่วย ข้ามได้ */
      }
    }
    return { payload, sample };
  }

  // ---------- เรียก API ----------

  async function callApi(payload) {
    const body = JSON.stringify(payload);
    let status;
    let text;
    let headersText = '';
    if (gmXhr) {
      const res = await gmRequest({
        method: 'POST',
        url: API_URL,
        data: body,
        headers: { 'Content-Type': 'application/json' },
        responseType: 'text',
      });
      status = res.status;
      text = res.responseText;
      headersText = res.responseHeaders || '';
    } else {
      const res = await fetch(API_URL, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body,
      });
      status = res.status;
      text = await res.text();
    }
    const tm = /server-timing:\s*([^\r\n]*)/i.exec(headersText);
    if (tm) console.log('Translator server-timing:', tm[1]);
    if (status < 200 || status >= 300) {
      let detail = '';
      try {
        const d = JSON.parse(text).detail;
        detail = typeof d === 'string' ? d : JSON.stringify(d);
      } catch (e) {
        /* ไม่ใช่ JSON */
      }
      const err = new Error(detail || `HTTP ${status}`);
      err.status = status;
      throw err;
    }
    return JSON.parse(text);
  }


  // ---------- เรียก API แบบสตรีม (ได้บับเบิลทีละกรอบ) ----------

  let streamSupported = true; // ถ้าเซิร์ฟเวอร์ยังไม่มี /translate_stream จะถอยกลับไปใช้แบบเดิมเอง

  function httpError(status, text) {
    let detail = '';
    try {
      const d = JSON.parse(text).detail;
      detail = typeof d === 'string' ? d : JSON.stringify(d);
    } catch (e) {
      /* ไม่ใช่ JSON */
    }
    const err = new Error(detail || `HTTP ${status}`);
    err.status = status;
    return err;
  }

  // h = { reset(), bubble(b) } ; ถ้าแปลไม่ครบจะ throw เพื่อให้ callApiWithRetry ลองใหม่ (reset จะล้างของเก่า)
  async function callApiStream(payload, h) {
    if (!streamSupported) {
      const data = await callApi(payload);
      h.reset();
      (data.bubbles || []).forEach((b) => h.bubble(b));
      return;
    }
    h.reset();
    const body = JSON.stringify(payload);
    let pos = 0;
    let done = false;
    let streamErr = null;

    // อ่านทีละบรรทัด (NDJSON) เฉพาะบรรทัดที่จบด้วย \n แล้ว
    const feed = (text) => {
      if (!text) return;
      let nl;
      while ((nl = text.indexOf('\n', pos)) >= 0) {
        const line = text.slice(pos, nl).trim();
        pos = nl + 1;
        if (!line) continue;
        let ev;
        try {
          ev = JSON.parse(line);
        } catch (e) {
          continue;
        }
        if (ev.t === 'bubble' && ev.b) h.bubble(ev.b);
        else if (ev.t === 'done') {
          done = true;
          if (ev.first_ms != null || ev.total_ms != null) {
            console.log(`Translator stream: บับเบิลแรก ${ev.first_ms}ms, ครบ ${ev.total_ms}ms (server)`);
          }
        } else if (ev.t === 'error') {
          streamErr = new Error(ev.detail || 'เกิดข้อผิดพลาด');
          streamErr.status = ev.status;
        }
      }
    };

    let status;
    let finalText = '';
    if (gmXhr) {
      const res = await gmRequest({
        method: 'POST',
        url: API_STREAM_URL,
        data: body,
        headers: { 'Content-Type': 'application/json' },
        responseType: 'text',
        onprogress: (r) => {
          try {
            feed(r && r.responseText);
          } catch (e) {
            /* ข้าม แล้วไปอ่านตอนจบ */
          }
        },
      });
      status = res.status;
      finalText = res.responseText || '';
      if (status >= 200 && status < 300) feed(finalText);
    } else {
      const res = await fetch(API_STREAM_URL, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body,
      });
      status = res.status;
      if (status >= 200 && status < 300 && res.body && res.body.getReader) {
        const reader = res.body.getReader();
        const dec = new TextDecoder();
        let acc = '';
        for (;;) {
          const { value, done: fin } = await reader.read();
          if (fin) break;
          acc += dec.decode(value, { stream: true });
          feed(acc);
        }
      } else {
        finalText = await res.text();
        if (status >= 200 && status < 300) feed(finalText);
      }
    }

    if (status === 404 || status === 405) {
      streamSupported = false; // เซิร์ฟเวอร์ยังเป็นเวอร์ชันเก่า
      return callApiStream(payload, h);
    }
    if (status < 200 || status >= 300) throw httpError(status, finalText);
    if (streamErr) throw streamErr;
    if (!done) throw new Error('การเชื่อมต่อขาดระหว่างแปล');
  }

  // เว้นจังหวะคำขอทั้งหมด (รวมที่ retry) ให้ไม่ถี่เกินโควต้าต่อนาที
  let nextSlot = 0;
  let intervalMs = FAST_INTERVAL_MS;
  let lastQuotaAt = 0;
  async function rateGate() {
    const now = Date.now();
    if (intervalMs !== FAST_INTERVAL_MS && now - lastQuotaAt > SLOW_MODE_RESET_MS) {
      intervalMs = FAST_INTERVAL_MS; // โควต้าน่าจะรีเซ็ตแล้ว กลับมาเร็วเหมือนเดิม
    }
    const wait = Math.max(0, nextSlot - now);
    nextSlot = Math.max(now, nextSlot) + intervalMs;
    if (wait) await sleep(wait);
  }

  // ลองใหม่เมื่อเซิร์ฟเวอร์เพิ่งตื่น/ไม่ว่าง (502/503/504), เน็ตสะดุด หรือโควต้าต่อนาทีเต็ม (429)
  // โควต้ารายวันหมดจะไม่ลองซ้ำ เพราะรอไปก็ไม่หาย
  async function callApiWithRetry(payload, onWait, caller = callApi) {
    for (let i = 0; ; i++) {
      await rateGate();
      try {
        return await caller(payload);
      } catch (e) {
        const quota = e.status === 429;
        if (quota) {
          intervalMs = SLOW_INTERVAL_MS; // เจอโควต้าเต็มแล้ว ชะลอจังหวะชั่วคราว
          lastQuotaAt = Date.now();
        }
        const daily = quota && /รายวัน/.test(e.message);
        const retriable =
          !daily && (e.status === undefined || quota || [502, 503, 504].includes(e.status));
        const delays = quota ? [20000, 40000] : [3000, 8000];
        if (!retriable || i >= delays.length) throw e;
        if (onWait) onWait(quota ? 'โควต้าเต็มชั่วคราว รอลองใหม่...' : 'เซิร์ฟเวอร์ไม่ว่าง รอลองใหม่...');
        await sleep(delays[i]);
      }
    }
  }

  // คิว: จำกัดจำนวนที่แปลพร้อมกัน และเลือกรูปที่ใกล้จุดที่กำลังอ่านอยู่ก่อน
  let running = 0;
  const queue = [];

  function priorityOf(img) {
    const r = img.getBoundingClientRect();
    if (r.bottom < 0) return 1e6 + Math.abs(r.bottom); // เลื่อนผ่านไปแล้ว ไว้ทำทีหลังสุด
    return Math.max(0, r.top); // รูปที่เห็นอยู่ก่อน แล้วค่อยรูปที่ใกล้ที่สุดถัดลงไป
  }

  function pump() {
    while (running < MAX_CONCURRENT && queue.length) {
      let bestIdx = 0;
      let bestP = Infinity;
      queue.forEach((job, i) => {
        const p = priorityOf(job.img);
        if (p < bestP) {
          bestP = p;
          bestIdx = i;
        }
      });
      const job = queue.splice(bestIdx, 1)[0];
      running++;
      job.task().then(job.resolve, job.reject).finally(() => {
        running--;
        pump();
      });
    }
  }

  function enqueue(task, img, holder) {
    return new Promise((resolve, reject) => {
      const job = { task, img, resolve, reject };
      if (holder) holder.job = job;
      queue.push(job);
      pump();
    });
  }

  // ปลุกเซิร์ฟเวอร์ Render ล่วงหน้าตอนกดเปิด
  function wakeServer() {
    if (gmXhr) {
      gmRequest({ method: 'GET', url: API_BASE + '/', timeout: 90000 }).catch(() => {});
    } else {
      fetch(API_BASE + '/', { mode: 'no-cors' }).catch(() => {});
    }
  }

  // ---------- สีพื้นกรอบคำพูด (ให้คำแปลกลืนกับภาพ) ----------

  // ประเมินสีพื้นจาก "ขอบด้านใน" ของกรอบแทนการสุ่มทั้งกรอบ
  // ช่วยลดโอกาสนำสีตัวอักษรเดิมมาปนเป็นสีพื้น โดยไม่ต้องใช้ API เพิ่ม
  function sampleBox(canvas, box) {
    try {
      if (!canvas || !Array.isArray(box) || box.length !== 4) return null;
      const cw = canvas.width;
      const ch = canvas.height;
      const ys = [Number(box[0]), Number(box[2])].sort((a, b) => a - b);
      const xs = [Number(box[1]), Number(box[3])].sort((a, b) => a - b);
      const x0 = Math.max(0, Math.floor((xs[0] / 1000) * cw));
      const x1 = Math.min(cw, Math.ceil((xs[1] / 1000) * cw));
      const y0 = Math.max(0, Math.floor((ys[0] / 1000) * ch));
      const y1 = Math.min(ch, Math.ceil((ys[1] / 1000) * ch));
      const w = x1 - x0;
      const h = y1 - y0;
      if (!(w >= 3 && h >= 3)) return null;

      const data = canvas.getContext('2d').getImageData(x0, y0, w, h).data;
      const step = Math.max(1, Math.floor(Math.sqrt((w * h) / 6000)));
      const bandX = Math.max(1, Math.floor(w * 0.18));
      const bandY = Math.max(1, Math.floor(h * 0.18));
      const buckets = new Map();

      // เก็บตัวอย่างจากขอบบน/ล่าง/ซ้าย/ขวา ไม่เน้นกลางกรอบที่มีตัวอักษร
      for (let y = 0; y < h; y += step) {
        for (let x = 0; x < w; x += step) {
          const inEdge = y < bandY || y >= h - bandY || x < bandX || x >= w - bandX;
          if (!inEdge) continue;
          const i = (y * w + x) * 4;
          const r = data[i];
          const g = data[i + 1];
          const b = data[i + 2];
          // แบ่งสีเป็นช่วงละ 16 ระดับ เพื่อรวมสีที่ใกล้เคียงกันจาก JPEG
          const key = ((r >> 4) << 8) | ((g >> 4) << 4) | (b >> 4);
          let e = buckets.get(key);
          if (!e) {
            e = { c: 0, r: 0, g: 0, b: 0 };
            buckets.set(key, e);
          }
          e.c++;
          e.r += r;
          e.g += g;
          e.b += b;
        }
      }

      let best = null;
      buckets.forEach((e) => {
        if (!best || e.c > best.c) best = e;
      });
      if (!best || !best.c) return null;
      const r = Math.round(best.r / best.c);
      const g = Math.round(best.g / best.c);
      const b = Math.round(best.b / best.c);
      const lum = (0.299 * r + 0.587 * g + 0.114 * b) / 255;
      return { bg: `rgb(${r},${g},${b})`, fg: lum > 0.55 ? '#111' : '#fff' };
    } catch (e) {
      return null;
    }
  }

  // ---------- UI ----------

  // ปุ่มเปิด/ปิด ลอยด้านบนขวา (พ้นแถบ Safari และเมนูเว็บ)
  const toggleBtn = document.createElement('button');
  toggleBtn.innerText = 'แปล Manhwa: OFF';
  Object.assign(toggleBtn.style, {
    position: 'fixed',
    top: '120px',
    right: '12px',
    zIndex: '2147483647',
    padding: '10px 14px',
    borderRadius: '20px',
    border: 'none',
    backgroundColor: '#333',
    color: '#fff',
    fontSize: '14px',
    fontWeight: 'bold',
    boxShadow: '0 4px 12px rgba(0,0,0,0.4)',
    cursor: 'pointer',
  });
  document.body.appendChild(toggleBtn);

  const observer = new IntersectionObserver(
    (entries) => {
      if (!isEnabled) return;
      entries.forEach((entry) => {
        if (entry.isIntersecting) {
          const img = entry.target;
          observer.unobserve(img);
          translateImage(img);
        }
      });
    },
    { rootMargin: `${LOOKAHEAD_PX}px 0px` }
  );

  function scanMangaImages() {
    const imgs = Array.from(document.querySelectorAll('img'));
    imgs.forEach((img) => {
      if (processedImages.has(img)) {
        if (!srcChanged(img)) return;
        resetForNewSrc(img); // เว็บสลับรูปในแท็ก img เดิม (โหมดอ่านทีละหน้า)
      } else if (pendingImages.has(img)) {
        return;
      }
      const checkAndObserve = () => {
        if (processedImages.has(img)) return;
        if (img.naturalWidth >= 400 && img.naturalHeight >= 300) {
          processedImages.add(img);
          if (!mangaImagesList.includes(img)) mangaImagesList.push(img);
          observer.observe(img);
        }
      };
      if (img.complete) {
        checkAndObserve();
      } else {
        pendingImages.add(img);
        img.addEventListener('load', checkAndObserve, { once: true });
      }
    });
  }

  // ปรับขนาดตัวอักษรให้พอดีกรอบ ไม่ล้นไม่ถูกตัด
  function fitFont(box, inner) {
    const availH = box.clientHeight - 4;
    const availW = box.clientWidth - 6;
    if (!(availH > 0 && availW > 0)) return;
    // เพดานฟอนต์อิงความกว้างหน้ามังงะด้วย (ไม่ใช่แค่ขนาดกรอบ) กรอบใหญ่ที่ข้อความสั้นจะได้ไม่ตัวโตเกิน
    const pageW = (box.parentElement && box.parentElement.clientWidth) || availW;
    const cap = Math.max(10, Math.min(pageW * 0.034, 30));
    let lo = 7;
    let hi = Math.max(lo, Math.min(availH * 0.8, availW * 0.5, cap));
    for (let i = 0; i < 7; i++) {
      const mid = (lo + hi) / 2;
      inner.style.fontSize = `${mid}px`;
      if (inner.offsetHeight <= availH && inner.scrollWidth <= availW) lo = mid;
      else hi = mid;
    }
    inner.style.fontSize = `${lo}px`;
  }

  const renderedBoxes = [];
  let resizeTimer;
  window.addEventListener('resize', () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => renderedBoxes.forEach((m) => fitFont(m.box, m.inner)), 250);
  });

  const rectsByWrapper = new WeakMap(); // wrapper -> กรอบที่วาดอยู่ (ไว้กันกรอบคำแปลทับกัน)

  function clearBoxes(wrapper) {
    wrapper.querySelectorAll('[data-mtc-box="1"]').forEach((b) => b.remove());
    rectsByWrapper.delete(wrapper);
  }

  // ถ้ากรอบทับกัน ให้แบ่งตรงกลางส่วนที่ทับ (บน/ล่าง หรือ ซ้าย/ขวา แล้วแต่ทิศที่ทับน้อยกว่า)
  // กรอบแต่ละอันจะไม่ถูกบีบเหลือน้อยกว่า 45% ของขนาดเดิม และกรอบที่ซ้อนกันเกือบหมดจะไม่แตะ
  // คืนชุดกรอบที่ถูกปรับ
  function separateRects(all, fresh, W, H) {
    const GAP = 0.2; // % เว้นช่องระหว่างกรอบ
    const KEEP = 0.45;
    const changed = new Set();
    fresh.forEach((e) => {
      all.forEach((o) => {
        if (o === e) return;
        const ox = Math.min(e.r, o.r) - Math.max(e.l, o.l);
        const oy = Math.min(e.b, o.b) - Math.max(e.t, o.t);
        if (ox <= 0 || oy <= 0) return;
        const smaller = Math.min((e.r - e.l) * (e.b - e.t), (o.r - o.l) * (o.b - o.t));
        if (ox * oy > 0.7 * smaller) return; // ซ้อนกันเกือบหมด (กรอบซ้อนในกรอบ) ไม่แตะ
        if (oy * H <= ox * W) {
          const [up, dn] = e.t + e.b <= o.t + o.b ? [e, o] : [o, e];
          const cut = (Math.max(e.t, o.t) + Math.min(e.b, o.b)) / 2;
          up.b = Math.min(up.b, Math.max(cut - GAP / 2, up.t + KEEP * up.oh));
          dn.t = Math.max(dn.t, Math.min(cut + GAP / 2, dn.b - KEEP * dn.oh));
        } else {
          const [lf, rt] = e.l + e.r <= o.l + o.r ? [e, o] : [o, e];
          const cut = (Math.max(e.l, o.l) + Math.min(e.r, o.r)) / 2;
          lf.r = Math.min(lf.r, Math.max(cut - GAP / 2, lf.l + KEEP * lf.ow));
          rt.l = Math.max(rt.l, Math.min(cut + GAP / 2, rt.r - KEEP * rt.ow));
        }
        changed.add(e);
        changed.add(o);
      });
    });
    return changed;
  }

  function applyRect(e, W, H) {
    const wPx = ((e.r - e.l) / 100) * W;
    const hPx = ((e.b - e.t) / 100) * H;
    Object.assign(e.box.style, {
      top: `${e.t}%`,
      left: `${e.l}%`,
      width: `${e.r - e.l}%`,
      height: `${e.b - e.t}%`,
      borderRadius: `${Math.round(Math.min(wPx, hPx) * 0.18)}px`,
      boxShadow: `0 0 2px 1px ${e.bg}`, // กรอบที่ถูกบีบ ลดเงาเบลอไม่ให้ล้ำไปทับข้างเคียง
    });
  }

  // ชั้นวางกล่องคำแปล: ขนาด/ตำแหน่งตรงกับตัวรูปจริงเสมอ (ไม่ใช่ wrapper)
  // กันกรณีเว็บจัดรูปให้อยู่กึ่งกลางหรือแคบกว่า wrapper ทำให้กล่องเลื่อนไปผิดที่
  function syncLayer(layer, img) {
    const cs = getComputedStyle(img);
    Object.assign(layer.style, {
      left: `${img.offsetLeft}px`,
      top: `${img.offsetTop}px`,
      width: `${img.offsetWidth}px`,
      height: `${img.offsetHeight}px`,
      transform: cs.transform === 'none' ? '' : cs.transform,
      transformOrigin: cs.transformOrigin,
    });
  }

  function getLayer(wrapper, img) {
    let layer = Array.from(wrapper.children).find((c) => c.dataset && c.dataset.mtcLayer === '1');
    if (!layer) {
      layer = document.createElement('div');
      layer.dataset.mtcLayer = '1';
      Object.assign(layer.style, { position: 'absolute', pointerEvents: 'none', zIndex: '9' });
      wrapper.appendChild(layer);
      if (typeof ResizeObserver !== 'undefined') {
        const ro = new ResizeObserver(() => syncLayer(layer, img));
        ro.observe(img);
        ro.observe(wrapper);
      }
    }
    syncLayer(layer, img);
    return layer;
  }

  function renderBubbles(wrapper, data, img) {
    const layer = getLayer(wrapper, img);
    const W = img.offsetWidth || wrapper.clientWidth;
    const H = img.offsetHeight || wrapper.clientHeight;
    const ratio = W && H ? W / H : 0.7;
    const padX = 0.8; // ขยายกรอบออกเล็กน้อย (% ของความกว้างรูป) ให้ปิดตัวอักษรเดิมมิด
    const padY = padX * ratio; // ระยะเท่ากันในแนวตั้ง

    const made = [];
    (data.bubbles || []).forEach((b) => {
      const bx = b.box_2d;
      if (!Array.isArray(bx) || bx.length !== 4 || !b.thai_text) return;
      const nums = bx.map(Number);
      if (nums.some((n) => !Number.isFinite(n) || n < 0 || n > 1000)) return;
      const ys = [nums[0], nums[2]].sort((a, c) => a - c);
      const xs = [nums[1], nums[3]].sort((a, c) => a - c);
      // กรอบที่แคบ/สูงเป็นศูนย์มักเป็นพิกัดผิดพลาดจากโมเดล
      if (xs[1] - xs[0] < 3 || ys[1] - ys[0] < 3) return;
      const left = Math.max(0, xs[0] / 10 - padX);
      const top = Math.max(0, ys[0] / 10 - padY);
      const right = Math.min(100, xs[1] / 10 + padX);
      const bottom = Math.min(100, ys[1] / 10 + padY);
      if (right <= left || bottom <= top) return;

      const bg = b.bg || '#fff';
      const fg = b.fg || '#111';
      const wPx = ((right - left) / 100) * W;
      const hPx = ((bottom - top) / 100) * H;

      const box = document.createElement('div');
      box.dataset.mtcBox = '1';
      box.lang = 'th'; // ให้เบราว์เซอร์ตัดบรรทัดตามขอบคำไทย
      const inner = document.createElement('span');
      inner.textContent = b.thai_text;
      Object.assign(inner.style, { display: 'block', maxWidth: '100%' });
      box.appendChild(inner);

      Object.assign(box.style, {
        position: 'absolute',
        top: `${top}%`,
        left: `${left}%`,
        width: `${right - left}%`,
        height: `${bottom - top}%`,
        backgroundColor: bg,
        color: fg,
        borderRadius: `${Math.round(Math.min(wPx, hPx) * 0.18)}px`,
        boxShadow: `0 0 4px 3px ${bg}`, // ขอบเบลอกลืนเข้าหาภาพ
        padding: '2px 3px',
        boxSizing: 'border-box',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        textAlign: 'center',
        lineHeight: '1.25',
        fontWeight: '700',
        fontFamily: '-apple-system, BlinkMacSystemFont, "Thonburi", sans-serif',
        overflow: 'hidden',
        overflowWrap: 'anywhere',
        textWrap: 'balance',
        zIndex: '9',
        opacity: '0',
        transition: 'opacity 0.25s ease',
      });

      // แตะที่กล่องเพื่อดูต้นฉบับชั่วคราว
      box.addEventListener('click', (e) => {
        e.stopPropagation();
        box.style.opacity = box.style.opacity === '0.1' ? '1' : '0.1';
      });

      box.style.pointerEvents = 'auto';
      layer.appendChild(box);
      made.push({ box, inner, l: left, t: top, r: right, b: bottom, ow: right - left, oh: bottom - top, bg });
    });

    // กันกรอบทับกัน (รวมกับกรอบที่วาดไปก่อนหน้าแล้วตอนสตรีม) แล้วค่อยวัดและปรับฟอนต์
    let list = rectsByWrapper.get(wrapper);
    if (!list) {
      list = [];
      rectsByWrapper.set(wrapper, list);
    }
    const changed = separateRects(list.concat(made), made, W, H);
    changed.forEach((e) => applyRect(e, W, H));
    list.push(...made);
    new Set([...made, ...changed]).forEach((m) => fitFont(m.box, m.inner));
    made.forEach((m) => renderedBoxes.push(m));
    requestAnimationFrame(() => {
      made.forEach((m) => {
        m.box.style.opacity = '1';
      });
    });
  }


  // ---------- แกนการแปล (ใช้ร่วมกันระหว่างรูปที่กำลังอ่านกับรูปที่แปลล่วงหน้า) ----------

  const translatedSrc = new WeakMap(); // img -> src ที่แปลอยู่ (ไว้จับเวลาเว็บสลับรูป)
  const inflight = new Map(); // src -> { promise, job } กันแปลรูปเดียวกันซ้ำ

  function srcChanged(img) {
    const was = translatedSrc.get(img);
    const cur = img.currentSrc || img.src;
    return !!(was && cur && !cur.startsWith('data:') && cur !== was && img.complete);
  }

  function resetForNewSrc(img) {
    const w = img.parentNode;
    if (w && w.dataset && w.dataset.mtcWrap === '1') {
      Array.from(w.children).forEach((c) => {
        if (c !== img) c.remove(); // ล้างคำแปล/ป้ายของรูปเก่า
      });
      rectsByWrapper.delete(w);
    }
    processedImages.delete(img);
    pendingImages.delete(img);
    translatedSrc.delete(img);
  }

  async function fetchTranslation(src, prevSrc, onWait, emit) {
    const t0 = performance.now();
    const built = await buildPayload(src, prevSrc);
    const t1 = performance.now();
    const sample = built.sample;
    let list = [];
    let tFirst = 0;
    await callApiWithRetry(built.payload, onWait, (p) =>
      callApiStream(p, {
        reset: () => {
          list = [];
          tFirst = 0;
          emit(null); // ล้างของรอบก่อน (กรณีลองใหม่)
        },
        bubble: (b) => {
          if (!tFirst) tFirst = performance.now();
          const c = sample ? sampleBox(sample, b.box_2d) : null;
          const sb = { box_2d: b.box_2d, thai_text: b.thai_text, bg: c && c.bg, fg: c && c.fg };
          list.push(sb);
          emit(sb);
        },
      })
    );
    const t2 = performance.now();
    console.log(
      `Translator timing: prep ${Math.round(t1 - t0)}ms, บับเบิลแรก ${tFirst ? Math.round(tFirst - t1) : '-'}ms, ` +
        `ครบ ${Math.round(t2 - t1)}ms (payload ~${Math.round(((built.payload.image_b64 || '').length * 0.75) / 1024)}KB)`
    );
    const slim = { bubbles: list };
    cacheSet(src, slim);
    return slim;
  }

  // onBubble(b) ถูกเรียกทีละกรอบ (ผู้ที่มาทีหลังจะได้กรอบที่มาก่อนหน้าแล้วเล่นซ้ำให้) ; onBubble(null) = ล้างของเก่า
  function getTranslation(src, prevSrc, img, onWait, onBubble) {
    const hit = cacheGet(src);
    if (hit) return Promise.resolve(hit);
    let entry = inflight.get(src);
    if (entry) {
      if (img && entry.job) entry.job.img = img; // ผู้อ่านมาถึงรูปนี้แล้ว ให้คิวจัดลำดับตามตำแหน่งจริง
    } else {
      entry = { listeners: [], emitted: [] };
      const emit = (b) => {
        if (b === null) entry.emitted = [];
        else entry.emitted.push(b);
        entry.listeners.forEach((f) => f(b));
      };
      entry.promise = enqueue(() => fetchTranslation(src, prevSrc, onWait, emit), img, entry).finally(() =>
        inflight.delete(src)
      );
      inflight.set(src, entry);
    }
    if (onBubble) {
      entry.emitted.forEach((b) => onBubble(b));
      entry.listeners.push(onBubble);
    }
    return entry.promise;
  }

  // ---------- แปลหน้าถัดไปล่วงหน้า (เว็บที่เปิดทีละหน้า รูปถัดไปยังไม่อยู่ในหน้า) ----------

  const prefetchedKeys = new Set();
  const farAway = { getBoundingClientRect: () => ({ top: 1e5, bottom: 1e5 }) }; // คิวทีหลังรูปที่กำลังอ่านเสมอ

  function hostOf(u) {
    try {
      return new URL(u, location.href).hostname;
    } catch (e) {
      return '';
    }
  }

  // เดารูปถัดไปจากเลขท้ายชื่อไฟล์ เช่น .../001.jpg -> 002.jpg, 003.jpg
  function guessNextUrls(src, n) {
    const m = /^(.*?)(\d+)(\.[a-zA-Z0-9]{2,5})(\?.*)?$/.exec(src);
    if (!m) return [];
    const [, pre, num, ext, q = ''] = m;
    const out = [];
    for (let i = 1; i <= n; i++) {
      out.push(pre + String(parseInt(num, 10) + i).padStart(num.length, '0') + ext + q);
    }
    return out;
  }

  function findNextHref() {
    const rel = document.querySelector('link[rel="next"], a[rel="next"]');
    if (rel && rel.href) return rel.href;
    const re = /^(next|next page|next chapter|ถัดไป|ตอนต่อไป|ต่อไป|›|»|>|→)$/i;
    const links = document.querySelectorAll('a[href]');
    for (let i = 0; i < links.length; i++) {
      const a = links[i];
      const t = (a.innerText || a.getAttribute('aria-label') || a.title || '').trim();
      if (t && t.length <= 20 && re.test(t) && a.href && !a.href.startsWith('javascript:')) return a.href;
    }
    return null;
  }

  async function imagesFromPage(url) {
    const res = await gmRequest({ method: 'GET', url, responseType: 'text', headers: { Referer: location.href } });
    if (res.status !== 200 || !res.responseText) return [];
    const doc = new DOMParser().parseFromString(res.responseText, 'text/html');
    const out = [];
    doc.querySelectorAll('img').forEach((im) => {
      const u =
        im.getAttribute('data-src') ||
        im.getAttribute('data-lazy-src') ||
        im.getAttribute('data-original') ||
        im.getAttribute('src');
      if (!u || u.startsWith('data:')) return;
      try {
        out.push(new URL(u.trim(), url).href);
      } catch (e) {
        /* ข้าม */
      }
    });
    return out;
  }

  function prefetchTranslate(src) {
    if (!gmXhr || cacheGet(src) || inflight.has(src)) return;
    getPrepared(src)
      .then((p) => {
        // โหลดไม่ได้/ถอดรหัสไม่ได้/เล็กเกินไป (ไอคอน โฆษณา) -> ไม่แปล ไม่เสียโควต้า
        if (!p.w || p.w < 400 || p.h < 300) return null;
        return getTranslation(src, null, farAway);
      })
      .catch(() => {});
  }

  async function prefetchAhead(src) {
    if (!gmXhr || !PREFETCH_PAGES || prefetchedKeys.has(src)) return;
    prefetchedKeys.add(src);
    try {
      guessNextUrls(src, PREFETCH_PAGES).forEach(prefetchTranslate);
      const href = findNextHref();
      if (href && !prefetchedKeys.has(href)) {
        prefetchedKeys.add(href);
        const hosts = new Set(mangaImagesList.map((i) => hostOf(i.currentSrc || i.src)));
        const urls = await imagesFromPage(href);
        urls
          .filter((u) => hosts.has(hostOf(u)))
          .slice(0, PREFETCH_PAGES)
          .forEach(prefetchTranslate);
      }
    } catch (e) {
      /* เป็นแค่ตัวช่วย ล้มเหลวได้ */
    }
  }

  async function translateImage(img) {
    const src = img.currentSrc || img.src;
    if (!src || src.startsWith('data:')) return;

    // หารูปก่อนหน้าในลำดับการอ่าน
    const idx = mangaImagesList.indexOf(img);
    const prevImg = idx > 0 ? mangaImagesList[idx - 1] : null;
    const prevSrc = prevImg ? prevImg.currentSrc || prevImg.src : null;

    let wrapper = img.parentNode && img.parentNode.dataset && img.parentNode.dataset.mtcWrap === '1' ? img.parentNode : null;
    if (!wrapper) {
      wrapper = document.createElement('div');
      wrapper.dataset.mtcWrap = '1';
      wrapper.style.position = 'relative';
      wrapper.style.display = 'inline-block';
      wrapper.style.verticalAlign = 'top';
      wrapper.style.width = img.style.width || '100%';
      img.parentNode.insertBefore(wrapper, img);
      wrapper.appendChild(img);
    }
    translatedSrc.set(img, src);

    // โหมดอ่านทีละหน้า (มีรูปมังงะในหน้าไม่กี่รูป) -> แปลหน้าถัดไปรอไว้ล่วงหน้า
    if (mangaImagesList.length <= PAGED_READER_MAX_IMAGES) prefetchAhead(src);

    // เคยแปลรูปนี้แล้ว -> แสดงทันที ไม่ต้องเรียกเซิร์ฟเวอร์
    const cached = cacheGet(src);
    if (cached) {
      renderBubbles(wrapper, cached, img);
      return;
    }

    // เริ่มโหลด+ย่อรูปทันที ระหว่างรอคิว (ไม่ต้องรอให้ได้คิวก่อนค่อยโหลด)
    if (gmXhr) getPrepared(src).catch(() => {});

    const badge = document.createElement('div');
    Object.assign(badge.style, {
      position: 'absolute',
      top: '8px',
      left: '8px',
      maxWidth: '90%',
      background: 'rgba(0,0,0,0.75)',
      color: '#fff',
      padding: '4px 8px',
      borderRadius: '6px',
      fontSize: '12px',
      lineHeight: '1.3',
      zIndex: '10',
    });
    wrapper.appendChild(badge);

    const run = async () => {
      badge.innerText = 'กำลังแปล...';
      clearBoxes(wrapper);
      badge.style.background = 'rgba(0,0,0,0.75)';
      badge.onclick = null;
      try {
        let rendered = 0;
        const slim = await getTranslation(
          src,
          prevSrc,
          img,
          (m) => {
            badge.innerText = m;
          },
          (b) => {
            if (translatedSrc.get(img) !== src) return;
            if (b === null) {
              clearBoxes(wrapper); // รอบใหม่/ลองใหม่ -> ล้างกรอบที่ค้างจากรอบก่อน
              rendered = 0;
              return;
            }
            renderBubbles(wrapper, { bubbles: [b] }, img);
            rendered++;
            badge.innerText = `กำลังแปล... (แล้ว ${rendered} กรอบ)`;
          }
        );
        if (translatedSrc.get(img) !== src) return; // เว็บสลับไปรูปอื่นแล้ว ทิ้งผลเก่า
        const rest = (slim.bubbles || []).slice(rendered); // กรอบที่ยังไม่ได้วาด (เช่น มาจากแคช)
        if (rest.length) renderBubbles(wrapper, { bubbles: rest }, img);
        badge.remove();
      } catch (err) {
        const reason = String((err && err.message) || err).slice(0, 90);
        badge.innerText = `แปลไม่สำเร็จ: ${reason} (แตะเพื่อลองใหม่)`;
        badge.style.background = 'rgba(200,0,0,0.85)';
        badge.onclick = run;
        console.error('Translator Error:', err);
      }
    };
    run();
  }

  toggleBtn.addEventListener('click', () => {
    isEnabled = !isEnabled;
    toggleBtn.innerText = isEnabled ? 'แปล Manhwa: ON' : 'แปล Manhwa: OFF';
    toggleBtn.style.backgroundColor = isEnabled ? '#10b981' : '#333';
    if (isEnabled) {
      wakeServer();
      scanMangaImages();
    }
  });

  // เว็บอ่านมังงะมักโหลดรูปแบบ lazy-load ระหว่างเลื่อน จึงสแกนซ้ำเป็นระยะ
  setInterval(() => {
    if (isEnabled) scanMangaImages();
  }, 2500);
})();
