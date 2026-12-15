/* zcode-tokenspeed 更新下载器（由 zcode_patcher.py --update-mirror 注入 out/main/index.js）
 *
 * 注入块在它前面声明模块级常量：
 *   __ZP_MIRROR__        feed 基址前缀
 *   __ZP_MIRRORS__       候选镜像列表 [{name, url}, ...]（统一来自 github_download.GITHUB_MIRRORS）
 *   __ZP_CONNECTIONS__   默认并发连接数（16~32）
 *   __ZP_RELEASE_PAGE__  手动下载页
 * 并把 __ZP_UPDATER__ / __ZP_LOGGER__ 替换成客户端里 autoUpdater / logger 的实际别名。
 *
 * 行为：
 *   1. 只接管 GitHub releases 下载（含镜像前缀形态），其它 URL 走原下载器；
 *   2. 每次下载前并发测速全部镜像，按可用且最快排序；
 *   3. 多线程分块下载（Range 请求原位写入临时文件后原子替换），连接数 16~32 可配；
 *   4. 测速/分块/校验失败自动切换下一个镜像，全部失败时抛出带逐镜像原因的明确错误；
 *   5. 支持取消（cancelled）、进度回调、sha512/sha256 校验、异常清理与客户端日志。
 */
(function () {
  "use strict";

  var MIN_CONN = 16;
  var MAX_CONN = 32;
  var SPEED_TIMEOUT = 3000;
  var SPEED_GRACE = 800;            // 首个可用镜像出现后最多再等这么久，让更快的镜像有机会完成
  var PROBE_BYTES = 128 * 1024;
  var IDLE_TIMEOUT = 30000;
  var STALL_TIMEOUT = 10000;        // 所有连接连续这么久没有新字节就判定当前镜像假死，切换下一个
  var RETRIES = 3;
  var RATE_LIMIT_BACKOFF = 800;     // HTTP 429/503 且无 Retry-After 时的退避
  var RATE_LIMIT_SWITCH_AT = 4;     // 同一镜像在本次下载中收到这么多次 429/503 就放弃它换下一个
  var CHUNK_MIN = 256 * 1024;
  var CHUNK_MAX = 4 * 1024 * 1024;
  var DEFAULT_UA = "electron-builder";
  var modsCache = null;

  function log(msg) {
    var line = "[update-downloader] " + msg;
    try {
      if (typeof __ZP_LOGGER__ !== "undefined" && __ZP_LOGGER__ &&
          typeof __ZP_LOGGER__.info === "function") {
        __ZP_LOGGER__.info(line);
        return;
      }
    } catch (_) {}
    try {
      if (typeof console !== "undefined" && console.log) console.log(line);
    } catch (_) {}
  }

  var CancellationErrorCtor = null;

  function loadMods() {
    if (modsCache) return Promise.resolve(modsCache);
    return Promise.all([
      import("node:fs"),
      import("node:fs/promises"),
      import("node:crypto")
    ]).then(function (mods) {
      modsCache = { fs: mods[0], fsp: mods[1], crypto: mods[2] };
      return modsCache;
    });
  }

  // 取消时抛出的错误：客户端的 electron-updater 只把 CancellationError 当作「主动取消」
  // （不会走 dispatchError → 日志里不会出现 Error: cancelled 堆栈）。优先用
  // builder-util-runtime 导出的真 CancellationError；取不到时退回 message 恰为
  // "cancelled" 的 Error（客户端自己靠 message==="cancelled" 识别）。
  function pickCancellationCtor(m) {
    if (!m) return null;
    var C = m.CancellationError || (m.default && m.default.CancellationError);
    return typeof C === "function" ? C : null;
  }

  function initCancellationError() {
    if (CancellationErrorCtor) return Promise.resolve(CancellationErrorCtor);
    // 先走 ESM 动态 import（Electron 主进程 bundle 是 ESM，按 asar 内 node_modules 解析）；
    // CJS 包的具名导出有时不被 cjs-module-lexer 静态识别，再补一条 createRequire 兜底。
    return import("builder-util-runtime").then(function (m) {
      var C = pickCancellationCtor(m);
      if (C) {
        CancellationErrorCtor = C;
        return C;
      }
      throw new Error("CancellationError not exported");
    }).catch(function () {
      return import("node:module").then(function (nm) {
        var req = nm.createRequire(import.meta.url);
        var C = pickCancellationCtor(req("builder-util-runtime"));
        if (C) CancellationErrorCtor = C;
        return C;
      });
    }).catch(function () { return null; });
  }

  function makeCancelledError() {
    if (CancellationErrorCtor) {
      try {
        var e = new CancellationErrorCtor();
        if (e && e.message === "cancelled") return e;
      } catch (_) {}
    }
    var fallback = new Error("cancelled");
    fallback.__zpCancelled = true;
    return fallback;
  }

  function sleep(ms) {
    return new Promise(function (resolve) { setTimeout(resolve, ms); });
  }

  function normMirror(u) {
    u = String(u || "").trim();
    if (!u) return "";
    return u.charAt(u.length - 1) === "/" ? u : u + "/";
  }

  function mirrorList() {
    var out = [];
    var raw = (typeof __ZP_MIRRORS__ !== "undefined" && Array.isArray(__ZP_MIRRORS__))
      ? __ZP_MIRRORS__ : [];
    for (var i = 0; i < raw.length; i++) {
      var item = raw[i];
      var url = normMirror(typeof item === "string" ? item : (item && item.url));
      var name = (item && typeof item === "object" && item.name) ? String(item.name) : url;
      if (!url) continue;
      var dup = false;
      for (var j = 0; j < out.length; j++) {
        if (out[j].url === url) { dup = true; break; }
      }
      if (!dup) out.push({ name: name, url: url });
    }
    if (!out.length && typeof __ZP_MIRROR__ !== "undefined" && __ZP_MIRROR__) {
      out.push({ name: "default", url: normMirror(__ZP_MIRROR__) });
    }
    return out;
  }

  function stripMirror(url) {
    url = String(url || "");
    var ms = mirrorList().slice().sort(function (a, b) {
      return b.url.length - a.url.length;
    });
    for (var i = 0; i < ms.length; i++) {
      if (url.indexOf(ms[i].url) === 0) return url.slice(ms[i].url.length);
    }
    var m = /^https?:\/\/[^/]+\/(https?:\/\/github\.com\/.*)$/i.exec(url);
    return m ? m[1] : url;
  }

  function isGithubRelease(url) {
    return /^https?:\/\/github\.com\/[^/]+\/[^/]+\/releases\/(?:[^/]+\/)?download\//i
      .test(String(url || ""));
  }

  function clampConn(n) {
    n = parseInt(n, 10);
    if (!isFinite(n)) {
      n = (typeof __ZP_CONNECTIONS__ !== "undefined" ? __ZP_CONNECTIONS__ : 24);
    }
    if (!isFinite(n)) n = 24;
    return Math.max(MIN_CONN, Math.min(MAX_CONN, n));
  }

  function resolveConnections() {
    var n = (typeof __ZP_CONNECTIONS__ !== "undefined" ? __ZP_CONNECTIONS__ : 24);
    try {
      if (typeof process !== "undefined" && process.env &&
          process.env.ZCODE_UPDATE_CONNECTIONS != null &&
          String(process.env.ZCODE_UPDATE_CONNECTIONS).trim() !== "") {
        n = process.env.ZCODE_UPDATE_CONNECTIONS;
      }
    } catch (_) {}
    return clampConn(n);
  }

  function resolveStallTimeout() {
    var ms = STALL_TIMEOUT;
    try {
      if (typeof process !== "undefined" && process.env &&
          process.env.ZCODE_UPDATE_STALL_MS != null &&
          String(process.env.ZCODE_UPDATE_STALL_MS).trim() !== "") {
        var v = parseInt(process.env.ZCODE_UPDATE_STALL_MS, 10);
        if (isFinite(v) && v >= 200) ms = v;
      }
    } catch (_) {}
    return ms;
  }

  function parseRetryAfter(value) {
    var v = String(value || "").trim();
    if (!v) return 0;
    if (/^[0-9]+(?:\.[0-9]+)?$/.test(v)) {
      return Math.min(Math.round(parseFloat(v) * 1000), 30000);
    }
    var t = Date.parse(v);
    if (isFinite(t)) {
      var d = t - Date.now();
      return d > 0 ? Math.min(d, 30000) : 0;
    }
    return 0;
  }

  function hget(headers, key) {
    if (!headers) return "";
    var v = headers[key];
    if (v == null) {
      var lower = key.toLowerCase();
      for (var k in headers) {
        if (String(k).toLowerCase() === lower) { v = headers[k]; break; }
      }
    }
    if (Array.isArray(v)) return v.length ? String(v[v.length - 1]) : "";
    return v == null ? "" : String(v);
  }

  // 通过客户端 httpExecutor.createRequest 发一个 GET 请求（走 Electron net / 系统代理），
  // 手动跟随 3xx（最多 maxRedirects 跳）。响应头到达后 resolve entry；body 由调用方消费。
  function httpGet(ctx, urlStr, headers, opts) {
    opts = opts || {};
    return new Promise(function (resolve, reject) {
      var executor = ctx && ctx.executor;
      if (!executor || typeof executor.createRequest !== "function") {
        reject(new Error("httpExecutor.createRequest unavailable"));
        return;
      }
      var hardTimeout = opts.hardTimeout || 0;
      var maxRedirects = opts.maxRedirects == null ? 5 : opts.maxRedirects;
      var redirects = 0;
      var settled = false;
      var req = null;
      var res = null;
      var timer = null;
      var entry = {
        status: 0,
        headers: {},
        finalUrl: String(urlStr),
        res: null,
        abort: function (err) {
          if (!settled) fail(err || new Error("aborted"));
          cleanupTimer();
          untrack();
          try { if (res && typeof res.destroy === "function") res.destroy(); } catch (_) {}
          try { if (req && typeof req.abort === "function") req.abort(); } catch (_) {}
        }
      };
      function untrack() {
        if (ctx && ctx.active) {
          try { ctx.active.delete(entry); } catch (_) {}
        }
      }
      function cleanupTimer() {
        if (timer) { clearTimeout(timer); timer = null; }
      }
      function fail(err) {
        if (settled) return;
        settled = true;
        cleanupTimer();
        untrack();
        try { if (res && typeof res.destroy === "function") res.destroy(err || undefined); } catch (_) {}
        try { if (req && typeof req.abort === "function") req.abort(); } catch (_) {}
        reject(err);
      }
      function succeed() {
        if (settled) return;
        settled = true;
        cleanupTimer();
        entry.res = res;
        // 保持 entry 在 active 里直到响应体消费完（调用方 finally 里 abort() 时移除），
        // 这样取消时能立刻中止正在读 body 的请求。
        resolve(entry);
      }
      if (ctx && ctx.active) {
        try { ctx.active.add(entry); } catch (_) {}
      }
      var u;
      try {
        u = new URL(String(urlStr));
      } catch (e) {
        fail(e);
        return;
      }
      if (u.protocol !== "http:" && u.protocol !== "https:") {
        fail(new Error("unsupported protocol: " + u.protocol));
        return;
      }
      var options = {
        method: "GET",
        headers: Object.assign({}, headers || {}),
        redirect: "manual",
        protocol: u.protocol,
        hostname: u.hostname.replace(/^\[|\]$/g, ""),
        path: u.pathname + u.search
      };
      if (u.port) options.port = u.port;
      if (hardTimeout > 0) {
        timer = setTimeout(function () {
          fail(new Error("timeout"));
        }, hardTimeout);
      }
      try {
        req = executor.createRequest(options, function (response) {
          res = response;
          try { if (response && typeof response.on === "function") response.on("error", function () {}); } catch (_) {}
          if (!res || res.statusCode == null) {
            fail(new Error("invalid response"));
            return;
          }
          entry.status = res.statusCode || 0;
          entry.headers = res.headers || {};
          succeed();
        });
      } catch (e) {
        fail(e);
        return;
      }
      if (!req || typeof req.on !== "function") {
        fail(new Error("createRequest returned invalid request"));
        return;
      }
      req.on("error", function (err) {
        if (!settled) fail(err || new Error("request error"));
      });
      req.on("redirect", function (statusCode, method, redirectUrl) {
        if (settled) return;
        if (++redirects > maxRedirects) {
          fail(new Error("too many redirects"));
          try { req.abort(); } catch (_) {}
          return;
        }
        entry.finalUrl = String(redirectUrl || entry.finalUrl);
        try {
          req.followRedirect();
        } catch (e) {
          fail(e);
        }
      });
      try {
        if (typeof req.end === "function") req.end();
      } catch (e) {
        fail(e);
      }
    });
  }

  // 消费响应流：onChunk 返回 Promise 时暂停流等待写盘完成（背压）；支持空闲超时与字节上限。
  function readResponse(res, onChunk, opts) {
    opts = opts || {};
    return new Promise(function (resolve, reject) {
      var done = false;
      var ended = false;
      var waiting = false;
      var received = 0;
      var idleTimer = null;
      var pending = [];
      function cleanup() {
        if (idleTimer) { clearTimeout(idleTimer); idleTimer = null; }
        try { res.removeListener("data", onData); } catch (_) {}
        try { res.removeListener("end", onEnd); } catch (_) {}
        try { res.removeListener("aborted", onAborted); } catch (_) {}
        try { res.removeListener("error", onError); } catch (_) {}
        try { res.removeListener("close", onClose); } catch (_) {}
      }
      function finish(err) {
        if (done) return;
        done = true;
        cleanup();
        if (err) reject(err); else resolve(received);
      }
      function maybeFinishEnd() {
        if (done) return;
        if (ended && !waiting && !pending.length) finish(null);
      }
      function armIdle() {
        if (!opts.idleTimeout) return;
        if (idleTimer) clearTimeout(idleTimer);
        idleTimer = setTimeout(function () {
          finish(new Error("timeout"));
          if (opts.onTimeout) {
            try { opts.onTimeout(); } catch (_) {}
          }
        }, opts.idleTimeout);
      }
      function processChunk(buf) {
        if (done) return;
        if (opts.maxBytes != null) {
          if (received >= opts.maxBytes) return finish(null);
          if (received + buf.length > opts.maxBytes) {
            buf = buf.slice(0, opts.maxBytes - received);
          }
        }
        if (!buf.length) return maybeFinishEnd();
        received += buf.length;
        armIdle();
        var ret;
        try {
          ret = onChunk(buf);
        } catch (e) {
          return finish(e);
        }
        var capped = opts.maxBytes != null && received >= opts.maxBytes;
        if (ret && typeof ret.then === "function") {
          waiting = true;
          try { res.pause(); } catch (_) {}
          ret.then(function () {
            waiting = false;
            if (done) return;
            if (capped) return finish(null);
            if (pending.length) return processChunk(pending.shift());
            if (ended) return maybeFinishEnd();
            try { res.resume(); } catch (_) {}
          }, function (e) { finish(e); });
        } else if (capped) {
          finish(null);
        } else {
          maybeFinishEnd();
        }
      }
      function onData(d) {
        if (done) return;
        var buf = Buffer.isBuffer(d) ? d : Buffer.from(d);
        if (!buf.length) return;
        if (waiting) {
          pending.push(buf);
          return;
        }
        processChunk(buf);
      }
      function onEnd() { ended = true; maybeFinishEnd(); }
      function onAborted() { finish(new Error("response aborted by server")); }
      function onError(e) { finish(e || new Error("response error")); }
      function onClose() {
        if (done) return;
        if (ended) return maybeFinishEnd();
        finish(new Error("response closed prematurely"));
      }
      res.on("data", onData);
      res.on("end", onEnd);
      res.on("aborted", onAborted);
      res.on("error", onError);
      res.on("close", onClose);
      armIdle();
    });
  }

  function readUpTo(res, maxBytes, idleTimeout, onTimeout) {
    var chunks = [];
    var total = 0;
    return readResponse(res, function (buf) {
      chunks.push(buf);
      total += buf.length;
    }, { maxBytes: maxBytes, idleTimeout: idleTimeout, onTimeout: onTimeout })
      .then(function () { return Buffer.concat(chunks, total); });
  }

  function discardEntry(entry) {
    if (!entry) return;
    try { if (entry.res && typeof entry.res.resume === "function") entry.res.resume(); } catch (_) {}
    try { entry.abort(); } catch (_) {}
  }

  async function speedTest(ctx, original) {
    var mirrors = mirrorList();
    if (!mirrors.length) return [];
    // 并发测速，但不等最慢的镜像：一旦出现可用结果，再等最多 SPEED_GRACE 收集其它结果，
    // 之后立刻中止尚未完成的探测（卡死的镜像不再拖满整个超时）。
    var results = new Array(mirrors.length);
    var settledCount = 0;
    var usableCount = 0;
    var finishEarly = null;
    var allDone = new Promise(function (resolve) { finishEarly = resolve; });
    var firstUsableAt = 0;
    var earlyTimer = null;
    function maybeEarly() {
      if (usableCount <= 0) return;
      if (!firstUsableAt) firstUsableAt = Date.now();
      var elapsed = Date.now() - firstUsableAt;
      if (settledCount === mirrors.length || elapsed >= SPEED_GRACE) {
        if (earlyTimer) { clearTimeout(earlyTimer); earlyTimer = null; }
        finishEarly(true);
        return;
      }
      if (!earlyTimer) {
        earlyTimer = setTimeout(function () {
          finishEarly(true);
        }, SPEED_GRACE - elapsed);
      }
    }
    var jobs = mirrors.map(function (m, idx) {
      var t0 = Date.now();
      var timedOut = false;
      var entry = null;
      var timer = setTimeout(function () {
        timedOut = true;
        if (entry) {
          try { entry.abort(new Error("timeout")); } catch (_) {}
        }
      }, SPEED_TIMEOUT);
      return (async function () {
        try {
          entry = await httpGet(ctx, m.url + original, {
            "User-Agent": DEFAULT_UA,
            "Accept": "*/*",
            "Cache-Control": "no-cache",
            "Range": "bytes=0-" + (PROBE_BYTES - 1)
          }, { hardTimeout: SPEED_TIMEOUT });
          if (timedOut) throw new Error("timeout");
          if (ctx.isCancelled()) throw new Error("cancelled");
          var remaining = Math.max(1, SPEED_TIMEOUT - (Date.now() - t0));
          var firstByteAt = 0;
          var chunks = [];
          var totalGot = 0;
          var buf = await readResponse(entry.res, function (chunk) {
            if (!firstByteAt) firstByteAt = Date.now();
            chunks.push(chunk);
            totalGot += chunk.length;
          }, {
            maxBytes: PROBE_BYTES,
            idleTimeout: remaining,
            onTimeout: function () {
              try { entry.abort(new Error("timeout")); } catch (_) {}
            }
          }).then(function () { return Buffer.concat(chunks, totalGot); });
          if (timedOut) throw new Error("timeout");
          var ms = Math.max(Date.now() - t0, 1);
          var status = entry.status;
          if (status !== 200 && status !== 206) throw new Error("HTTP " + status);
          if (!buf.length) throw new Error("empty response");
          var ct = hget(entry.headers, "content-type").toLowerCase();
          var head = buf.slice(0, 64).toString("utf8").trim().toLowerCase();
          if (ct.indexOf("text/html") >= 0 || head.indexOf("<!doctype html") === 0 ||
              head.indexOf("<html") === 0) {
            throw new Error("mirror returned HTML page");
          }
          var total = 0;
          var rangeSupported = false;
          if (status === 206) {
            var cr = hget(entry.headers, "content-range");
            var mm = /\/\s*(\d+)\s*$/.exec(cr);
            if (mm) {
              total = parseInt(mm[1], 10) || 0;
              rangeSupported = total > 0;
            }
          } else {
            var cl = parseInt(hget(entry.headers, "content-length") || "0", 10);
            if (isFinite(cl) && cl > 0) total = cl;
            rangeSupported = false;
          }
          // 传输耗时 = 首字节到达 → 读完；TTFB（建连 + 等待响应头）不计入传输速率，
          // 避免 128KB 探测被 1~2 秒建连延迟主导、把 10MB/s 的镜像测成 60KB/s。
          // 首字节到读完不足 30ms 时测不准（本地/高速链路会虚高），退回整体耗时口径。
          var ttfb = firstByteAt ? (firstByteAt - t0) : 0;
          var transferMs = Math.max((Date.now() - t0) - ttfb, 1);
          var speedMs = transferMs >= 30 ? transferMs : ms;
          results[idx] = {
            name: m.name,
            mirror: m.url,
            ok: true,
            ms: ms,
            speed: buf.length / (speedMs / 1000),
            bytes: buf.length,
            status: status,
            total: total,
            rangeSupported: rangeSupported,
            error: ""
          };
          usableCount += 1;
        } catch (e) {
          results[idx] = {
            name: m.name,
            mirror: m.url,
            ok: false,
            ms: Math.max(Date.now() - t0, 1),
            speed: 0,
            bytes: 0,
            status: 0,
            total: 0,
            rangeSupported: false,
            error: (function (msg) {
            if (/early finish/i.test(msg)) return "skipped (slower than fastest)";
            return msg;
          })(String(e && e.message ? e.message : e))
          };
        } finally {
          clearTimeout(timer);
          if (entry) {
            try { entry.abort(); } catch (_) {}
          }
          settledCount += 1;
          maybeEarly();
        }
      })();
    });

    // 早停：只有仍在探测中的请求被 abort；已完成的保持不变。
    var abortedEarly = false;
    await Promise.race([
      Promise.all(jobs),
      allDone.then(function () {
        abortedEarly = true;
        // 中止尚未完成的探测（entry 里的 abort 会让对应 job 走 catch 分支）
        try {
          ctx.active.forEach(function (en) {
            try { en.abort(new Error("speedtest early finish")); } catch (_) {}
          });
        } catch (_) {}
      })
    ]);
    if (abortedEarly) {
      // 给被中止的 job 一点时间把失败结果落进 results（被 abort 时 httpGet 会 reject）
      var deadline = Date.now() + 500;
      while (settledCount < mirrors.length && Date.now() < deadline) {
        await sleep(20);
      }
    }
    if (earlyTimer) { clearTimeout(earlyTimer); earlyTimer = null; }

    var out = [];
    for (var i = 0; i < mirrors.length; i++) {
      if (results[i]) {
        out.push(results[i]);
      } else {
        var m = mirrors[i];
        out.push({
          name: m.name, mirror: m.url, ok: false, ms: SPEED_TIMEOUT, speed: 0,
          bytes: 0, status: 0, total: 0, rangeSupported: false,
          error: "timeout"
        });
      }
    }
    out.sort(function (a, b) {
      if (a.ok !== b.ok) return a.ok ? -1 : 1;
      if (b.speed !== a.speed) return b.speed - a.speed;
      return a.ms - b.ms;
    });
    for (var j = 0; j < out.length; j++) {
      var r = out[j];
      if (r.ok) {
        log("speedtest " + r.name + " " + r.mirror + " ok " + r.ms + "ms " +
            Math.round(r.speed / 1024) + "KB/s " +
            (r.rangeSupported ? "range" : "no-range"));
      } else {
        log("speedtest " + r.name + " " + r.mirror + " failed: " + r.error);
      }
    }
    return out;
  }

  function makeProgress(total, onProgress, carry) {
    var transferred = 0;
    var lastBytes = 0;
    var lastEmit = 0;
    var start = Date.now();
    var floor = carry && isFinite(carry.floor) ? Math.max(0, carry.floor) : 0;
    var highWater = floor;
    if (carry && carry.total > 0 && carry.total > total) total = carry.total;
    if (floor > total && total > 0) floor = total;
    lastBytes = floor;
    // 对外进度保持单调：换镜像后从上一个镜像已完成的进度（floor）起算，
    // 把本镜像的完成比例线性映射到 [floor, total]，绝不回退到 0%。
    function absNow() {
      var frac;
      if (total > 0) {
        frac = Math.min(1, Math.max(0, transferred / total));
        var abs = floor + frac * (total - floor);
        return Math.max(highWater, Math.min(total, abs));
      }
      return Math.max(highWater, floor + Math.max(0, transferred));
    }
    function emit(force, pctOverride, absOverride) {
      if (!onProgress) return;
      var now = Date.now();
      if (!force && now - lastEmit < 1000) return;
      var abs = absOverride != null ? absOverride : absNow();
      if (abs > highWater) highWater = abs;
      if (!force && abs === lastBytes && abs !== total) return;
      var delta = abs - lastBytes;
      lastBytes = abs;
      lastEmit = now;
      var tot = total > 0 ? Math.max(total, abs) : abs;
      var pct = pctOverride != null ? pctOverride
        : (tot > 0 ? Math.max(0, Math.min(100, (abs / tot) * 100)) : 0);
      try {
        onProgress({
          total: tot,
          delta: delta,
          transferred: abs,
          percent: pct,
          bytesPerSecond: Math.round(abs / Math.max((now - start) / 1000, 0.001))
        });
      } catch (_) {}
    }
    return {
      add: function (n) {
        transferred += n;
        if (transferred < 0) transferred = 0;
        emit(false);
      },
      reset: function (t) {
        // 单流重试时从 0 重新累计；floor/highWater 不变，对外进度仍不倒退
        transferred = 0;
        lastEmit = 0;
        if (t != null && t > 0 && t > total) total = t;
      },
      finish: function () {
        if (total <= 0) total = Math.max(floor + transferred, highWater);
        if (total < highWater) total = highWater;
        highWater = total;
        emit(true, 100, total);
      },
      value: function () { return absNow(); },
      local: function () { return transferred > 0 ? transferred : 0; },
      total: function () { return total; },
      carry: function () {
        return { floor: Math.max(floor, highWater), total: total };
      }
    };
  }

  async function writeAll(fh, buf, pos) {
    var off = 0;
    while (off < buf.length) {
      var r = await fh.write(buf, off, buf.length - off, pos + off);
      if (!r || !r.bytesWritten) throw new Error("short write");
      off += r.bytesWritten;
    }
  }

  function isRateLimitStatus(status) {
    return status === 429 || status === 503;
  }

  function httpError(status, headers) {
    var e = new Error("HTTP " + status + " (expected 206)");
    e.__status = status;
    if (isRateLimitStatus(status)) {
      e.__retryAfterMs = parseRetryAfter(hget(headers, "retry-after"));
    }
    return e;
  }

  async function fetchRange(ctx, entryUrl, start, end, headers, fh, onBytes) {
    var expected = end - start + 1;
    var entry = await httpGet(ctx, entryUrl,
      Object.assign({}, headers, { "Range": "bytes=" + start + "-" + end }),
      { hardTimeout: IDLE_TIMEOUT });
    try {
      if (ctx.isCancelled()) throw new Error("cancelled");
      if (entry.status !== 206) {
        var code = entry.status;
        var hdrs = entry.headers;
        discardEntry(entry);
        throw httpError(code, hdrs);
      }
      var cr = hget(entry.headers, "content-range").trim();
      var mm = /^bytes\s+(\d+)-(\d+)\/(\d+|\*)$/i.exec(cr);
      if (mm && (parseInt(mm[1], 10) !== start || parseInt(mm[2], 10) !== end)) {
        throw new Error("unexpected Content-Range: " + cr);
      }
      var got = 0;
      var pos = start;
      await readResponse(entry.res, function (buf) {
        if (got + buf.length > expected) throw new Error("range overrun");
        var writePos = pos;
        pos += buf.length;
        got += buf.length;
        return writeAll(fh, buf, writePos).then(function () {
          if (onBytes) onBytes(buf.length);
        });
      }, {
        idleTimeout: IDLE_TIMEOUT,
        onTimeout: function () {
          try { entry.abort(new Error("timeout")); } catch (_) {}
        }
      });
      if (ctx.isCancelled()) throw new Error("cancelled");
      if (got !== expected) {
        throw new Error("range " + start + "-" + end + " incomplete: " +
                        got + "/" + expected);
      }
    } finally {
      try { entry.abort(); } catch (_) {}
    }
  }

  async function downloadChunked(ctx, mods, opts) {
    var fsp = mods.fsp;
    var total = opts.total;
    var conn = opts.connections;
    var reporter = opts.reporter;
    var chunkSize = Math.ceil(total / (conn * 4));
    chunkSize = Math.max(CHUNK_MIN, Math.min(CHUNK_MAX, chunkSize));
    chunkSize = Math.min(chunkSize, total);
    var ranges = [];
    for (var s = 0; s < total; s += chunkSize) {
      ranges.push([s, Math.min(total - 1, s + chunkSize - 1)]);
    }
    var workers = Math.min(conn, ranges.length);
    var stallMs = resolveStallTimeout();
    log("chunked download total=" + total + " chunk=" + chunkSize + " chunks=" +
        ranges.length + " connections=" + conn + " workers=" + workers);
    var init = await fsp.open(opts.tmp, "w+");
    try {
      await init.truncate(total);
    } finally {
      try { await init.close(); } catch (_) {}
    }
    var handles = [];
    try {
      for (var h = 0; h < workers; h++) handles.push(await fsp.open(opts.tmp, "r+"));
      var nextIdx = 0;
      var firstErr = null;
      var lastActivity = Date.now();
      var throttleUntil = 0;
      var rateLimitHits = 0;
      var stallAborted = false;
      function abortAll(err) {
        try {
          ctx.active.forEach(function (en) {
            try { en.abort(err || new Error("aborted")); } catch (_) {}
          });
        } catch (_) {}
      }
      // 看门狗：所有连接连续 stallMs 没有收到任何字节 → 判定当前镜像假死，立即抄掉它换下一个
      var stallTimer = setInterval(function () {
        if (firstErr || ctx.isCancelled()) return;
        if (Date.now() - lastActivity > stallMs) {
          stallAborted = true;
          if (!firstErr) {
            firstErr = new Error("stalled: no data for " + Math.round(stallMs / 1000) +
              "s (mirror " + opts.mirrorName + ")");
          }
          abortAll(new Error("stalled"));
        }
      }, Math.max(250, Math.min(1000, Math.floor(stallMs / 2))));
      try {
        async function worker(fh) {
          while (true) {
            if (ctx.isCancelled()) throw new Error("cancelled");
            if (firstErr) throw firstErr;
            var my = nextIdx++;
            if (my >= ranges.length) return;
            var range = ranges[my];
            var lastErr = null;
            for (var attempt = 0; attempt <= RETRIES; attempt++) {
              if (ctx.isCancelled()) throw new Error("cancelled");
              if (firstErr) throw firstErr;
              // 限流窗口：所有 worker 一起等，避免同一时刻继续撞墙
              var waitThrottle = throttleUntil - Date.now();
              if (waitThrottle > 0) {
                await sleep(waitThrottle);
                lastActivity = Date.now();
              }
              if (ctx.isCancelled()) throw new Error("cancelled");
              if (firstErr) throw firstErr;
              lastActivity = Date.now();
              var attemptBytes = 0;
              try {
                await fetchRange(ctx, opts.entryUrl, range[0], range[1],
                  opts.headers, fh, function (n) {
                    attemptBytes += n;
                    lastActivity = Date.now();
                    reporter.add(n);
                  });
                lastErr = null;
                break;
              } catch (e) {
                if (attemptBytes) reporter.add(-attemptBytes);
                lastErr = e;
                if (ctx.isCancelled() || (e && e.message === "cancelled")) {
                  throw new Error("cancelled");
                }
                if (firstErr) throw firstErr;
                var status = e && e.__status;
                if (isRateLimitStatus(status)) {
                  rateLimitHits += 1;
                  if (rateLimitHits >= RATE_LIMIT_SWITCH_AT) {
                    throw new Error("rate limited (" + status + " x" + rateLimitHits +
                      "), switching mirror");
                  }
                  var backoff = (e.__retryAfterMs || 0) ||
                    Math.min(RATE_LIMIT_BACKOFF * Math.pow(2, rateLimitHits - 1), 8000);
                  var until = Date.now() + backoff;
                  if (until > throttleUntil) throttleUntil = until;
                  log("chunk " + range[0] + "-" + range[1] + " rate limited (" +
                      status + "), backing off " + backoff + "ms");
                  attempt -= 1;
                  continue;
                }
                if (attempt >= RETRIES) break;
                var wait = Math.min(500 * Math.pow(2, attempt), 5000);
                log("chunk " + range[0] + "-" + range[1] + " retry " + (attempt + 1) +
                    ": " + (e && e.message ? e.message : e));
                await sleep(wait);
              }
            }
            if (lastErr) {
              throw new Error("chunk " + range[0] + "-" + range[1] + " failed: " +
                (lastErr && lastErr.message ? lastErr.message : lastErr));
            }
          }
        }
        var jobs = handles.map(function (fh) {
          return worker(fh).catch(function (e) {
            if (!firstErr) {
              firstErr = e;
              abortAll();
            }
            throw e;
          });
        });
        var settled = await Promise.allSettled(jobs);
        for (var k = 0; k < settled.length; k++) {
          if (settled[k].status === "rejected" && !firstErr) firstErr = settled[k].reason;
        }
        if (firstErr) {
          if (stallAborted) log("mirror " + opts.mirrorName +
            " stalled for " + Math.round(stallMs / 1000) + "s, aborting");
          throw firstErr;
        }
        reporter.finish();
      } finally {
        clearInterval(stallTimer);
      }
    } finally {
      for (var j = 0; j < handles.length; j++) {
        try { await handles[j].close(); } catch (_) {}
      }
    }
  }

  async function downloadSingle(ctx, mods, opts) {
    var fsp = mods.fsp;
    var lastErr = null;
    var rateLimitHits = 0;
    for (var attempt = 0; attempt <= RETRIES; attempt++) {
      if (ctx.isCancelled()) throw new Error("cancelled");
      var entry = null;
      var fh = null;
      try {
        entry = await httpGet(ctx, opts.entryUrl, opts.headers,
          { hardTimeout: IDLE_TIMEOUT });
        if (ctx.isCancelled()) throw new Error("cancelled");
        if (entry.status !== 200 && entry.status !== 206) {
          var code = entry.status;
          var hdrs = entry.headers;
          discardEntry(entry);
          var he = httpError(code, hdrs);
          if (isRateLimitStatus(code)) {
            rateLimitHits += 1;
            if (rateLimitHits >= RATE_LIMIT_SWITCH_AT) {
              lastErr = new Error("rate limited (" + code + " x" + rateLimitHits + ")");
              break;
            }
            var backoff = he.__retryAfterMs ||
              Math.min(RATE_LIMIT_BACKOFF * Math.pow(2, rateLimitHits - 1), 8000);
            log("single stream rate limited (" + code + "), backing off " + backoff + "ms");
            await sleep(backoff);
            attempt -= 1;
            continue;
          }
          throw new Error("HTTP " + code);
        }
        var total = parseInt(hget(entry.headers, "content-length") || "0", 10);
        if (!isFinite(total) || total < 0) total = 0;
        opts.reporter.reset(total);
        fh = await fsp.open(opts.tmp, "w");
        var pos = 0;
        var got = 0;
        await readResponse(entry.res, function (buf) {
          var writePos = pos;
          pos += buf.length;
          got += buf.length;
          return writeAll(fh, buf, writePos).then(function () {
            opts.reporter.add(buf.length);
          });
        }, {
          idleTimeout: IDLE_TIMEOUT,
          onTimeout: function () {
            try { entry.abort(new Error("timeout")); } catch (_) {}
          }
        });
        if (ctx.isCancelled()) throw new Error("cancelled");
        if (total > 0 && got !== total) {
          throw new Error("incomplete: " + got + "/" + total);
        }
        opts.reporter.finish();
        return;
      } catch (e) {
        lastErr = e;
        if (ctx.isCancelled() || (e && e.message === "cancelled")) {
          throw new Error("cancelled");
        }
        if (attempt >= RETRIES) break;
        var wait = Math.min(500 * Math.pow(2, attempt), 5000);
        log("single stream retry " + (attempt + 1) + ": " +
            (e && e.message ? e.message : e));
        await sleep(wait);
      } finally {
        if (fh) {
          try { await fh.close(); } catch (_) {}
        }
        if (entry) {
          try { entry.abort(); } catch (_) {}
        }
      }
    }
    throw new Error("single stream failed: " +
      (lastErr && lastErr.message ? lastErr.message : lastErr));
  }

  function verifyChecksum(mods, file, options) {
    return new Promise(function (resolve, reject) {
      var sha512 = options && options.sha512;
      var sha2 = options && options.sha2;
      if (!sha512 && !sha2) return resolve();
      var algo;
      var expected;
      var enc;
      if (sha512) {
        algo = "sha512";
        expected = String(sha512);
        enc = (/^[0-9a-fA-F]{128}$/.test(expected) && expected.indexOf("+") < 0 &&
               expected.indexOf("Z") < 0 && expected.indexOf("=") < 0) ? "hex" : "base64";
      } else {
        algo = "sha256";
        expected = String(sha2);
        enc = "hex";
      }
      var h = mods.crypto.createHash(algo);
      var stream = mods.fs.createReadStream(file);
      stream.on("data", function (d) { h.update(d); });
      stream.on("error", reject);
      stream.on("end", function () {
        var got = h.digest(enc);
        if (got !== expected) {
          reject(new Error(algo + " checksum mismatch: expected " + expected +
                           ", got " + got));
        } else {
          resolve();
        }
      });
    });
  }

  async function downloadFromMirror(ctx, mods, info, original, dest, options) {
    var fsp = mods.fsp;
    var headers = Object.assign({
      "User-Agent": DEFAULT_UA,
      "Accept": "*/*",
      "Cache-Control": "no-cache"
    }, (options && options.headers) || {});
    var entryUrl = info.mirror + original;
    var pid = (typeof process !== "undefined" && process.pid) ? process.pid : 0;
    var tmp = dest + ".zp-part-" + pid + "-" + Math.random().toString(36).slice(2, 10);
    var reporter = makeProgress(info.total || 0, options && options.onProgress,
                                info.progressCarry || null);
    info.__reporter = reporter;
    log("mirror " + info.name + " start " + entryUrl + " connections=" + info.connections +
        " total=" + (info.total || "?"));
    try {
      if (info.rangeSupported && info.total > 0) {
        await downloadChunked(ctx, mods, {
          entryUrl: entryUrl,
          mirrorName: info.name,
          total: info.total,
          connections: info.connections,
          headers: headers,
          reporter: reporter,
          tmp: tmp
        });
      } else {
        log("mirror " + info.name + " does not support Range, single stream fallback");
        await downloadSingle(ctx, mods, {
          entryUrl: entryUrl,
          headers: headers,
          reporter: reporter,
          tmp: tmp
        });
      }
      await verifyChecksum(mods, tmp, options);
      try {
        await fsp.rename(tmp, dest);
      } catch (e) {
        try { await fsp.unlink(dest); } catch (_) {}
        await fsp.rename(tmp, dest);
      }
      log("done via " + info.name + " -> " + dest);
      return dest;
    } catch (e) {
      try { await fsp.unlink(tmp); } catch (_) {}
      throw e;
    }
  }

  async function fastDownloadInner(ctx, url, destination, options) {
    var mods = await loadMods();
    initCancellationError();
    options = options || {};
    if (ctx.isCancelled()) throw makeCancelledError();
    var href = String(url && url.href ? url.href : url);
    var original = stripMirror(href);
    log("start " + original + " -> " + destination +
        " connections=" + resolveConnections());
    var results = await speedTest(ctx, original);
    if (ctx.isCancelled()) throw makeCancelledError();
    var usable = results.filter(function (r) { return r.ok; });
    if (!usable.length) {
      var detail = results.map(function (r) {
        return "  - " + r.name + " " + r.mirror + ": " + r.error;
      }).join("\n");
      var e0 = new Error("所有 GitHub 镜像测速均失败（update download）：\n" + detail +
        "\n可手动到 " + __ZP_RELEASE_PAGE__ + " 下载安装包");
      e0.__zpFast = true;
      throw e0;
    }
    log("fastest mirror " + usable[0].name + " " + usable[0].mirror + " (" +
        usable[0].ms + "ms, " + Math.round(usable[0].speed / 1024) + "KB/s)");
    var errors = [];
    var connections = resolveConnections();
    var progressCarry = { floor: 0, total: usable[0].total || 0 };
    for (var i = 0; i < usable.length; i++) {
      if (ctx.isCancelled()) throw new Error("cancelled");
      var info = Object.assign({}, usable[i], {
        connections: connections,
        progressCarry: { floor: progressCarry.floor, total: progressCarry.total }
      });
      try {
        await downloadFromMirror(ctx, mods, info, original, String(destination), options);
        return destination;
      } catch (e) {
        if (info.__reporter) {
          var c = info.__reporter.carry();
          if (c.floor > progressCarry.floor) progressCarry.floor = c.floor;
          if (c.total > progressCarry.total) progressCarry.total = c.total;
        }
        if (ctx.isCancelled() || (e && e.message === "cancelled")) {
          throw new Error("cancelled");
        }
        var msg = e && e.message ? e.message : String(e);
        errors.push("  - " + info.name + " " + info.mirror + ": " + msg);
        log("mirror " + info.name + " failed: " + msg + "; trying next");
      }
    }
    var e1 = new Error("所有 GitHub 镜像下载均失败（update download）：\n" +
      errors.join("\n") + "\n可手动到 " + __ZP_RELEASE_PAGE__ + " 下载安装包");
    e1.__zpFast = true;
    throw e1;
  }

  function runWithToken(token, ctx, fn) {
    if (token && typeof token.createPromise === "function") {
      var inner = fn();
      var wrapped = token.createPromise(function (resolve, reject, onCancel) {
        if (typeof onCancel === "function") {
          onCancel(function () { ctx.cancel(); });
        }
        inner.then(resolve, reject);
      });
      return wrapped.catch(function (e) {
        // 取消时 createPromise 会立刻 reject（早于下载器清理完临时文件）。
        // 等内部 promise 落定（清理完成）再向上抛，保证调用方拿到 cancelled 时临时文件已删。
        if (e && e.message === "cancelled") {
          return inner.then(function () {
            throw makeCancelledError();
          }, function () {
            throw makeCancelledError();
          });
        }
        throw e;
      });
    }
    var handler = function () { ctx.cancel(); };
    if (token && typeof token.onCancel === "function") token.onCancel(handler);
    return fn().then(function (v) {
      if (token && typeof token.removeListener === "function") {
        try { token.removeListener("cancel", handler); } catch (_) {}
      }
      return v;
    }, function (e) {
      if (token && typeof token.removeListener === "function") {
        try { token.removeListener("cancel", handler); } catch (_) {}
      }
      throw e;
    });
  }

  function install(updater) {
    var exec = updater && updater.httpExecutor;
    if (!exec || exec.__zpFastInstalled) return;
    var orig = exec.download;
    if (typeof orig !== "function") return;
    exec.__zpFastInstalled = true;
    // 取消下载时 electron-updater 默认会把错误广播给 "error" 监听器（客户端日志里就是
    // 一条带堆栈的 `Error: cancelled`）。这里把取消类错误从 dispatchError 里滤掉，
    // 与它自己的 CancellationError 语义一致。
    if (typeof updater.dispatchError === "function" && !updater.__zpDispatchWrapped) {
      var origDispatch = updater.dispatchError.bind(updater);
      updater.__zpDispatchWrapped = true;
      updater.dispatchError = function (err) {
        if (err && (err.message === "cancelled" || err.__zpCancelled ||
            (err.constructor && err.constructor.name === "CancellationError"))) {
          return;
        }
        return origDispatch(err);
      };
    }
    exec.download = function (url, destination, options) {
      options = options || {};
      var href = "";
      try {
        href = String(url && url.href ? url.href : url);
      } catch (_) {
        href = "";
      }
      var original = stripMirror(href);
      if (!isGithubRelease(original)) {
        return orig.call(exec, url, destination, options);
      }
      var token = options.cancellationToken;
      var cancelled = false;
      var active = new Set();
      var ctx = {
        executor: exec,
        active: active,
        isCancelled: function () {
          return cancelled || !!(token && token.cancelled);
        },
        cancel: function () {
          cancelled = true;
          active.forEach(function (en) {
            try { en.abort(new Error("cancelled")); } catch (_) {}
          });
        }
      };
      function run() {
        return fastDownloadInner(ctx, url, destination, options).catch(function (err) {
          if (ctx.isCancelled() || (err && (err.message === "cancelled" || err.__zpCancelled))) {
            throw makeCancelledError();
          }
          if (err && err.__zpFast) throw err;
          log("unexpected error, fallback to built-in downloader: " +
              (err && err.message ? err.message : err));
          return orig.call(exec, url, destination, options);
        });
      }
      return runWithToken(token, ctx, run);
    };
  }

  try {
    if (typeof __ZP_UPDATER__ !== "undefined" && __ZP_UPDATER__) {
      try { __ZP_UPDATER__.disableDifferentialDownload = true; } catch (_) {}
      try { __ZP_UPDATER__.disableWebInstaller = true; } catch (_) {}
      install(__ZP_UPDATER__);
    }
  } catch (_) {}
  try { initCancellationError(); } catch (_) {}

  try {
    globalThis.__ZP_UPDATE_DL__ = {
      mirrors: mirrorList(),
      connections: resolveConnections(),
      stripMirror: stripMirror,
      isGithubRelease: isGithubRelease
    };
  } catch (_) {}
})();
