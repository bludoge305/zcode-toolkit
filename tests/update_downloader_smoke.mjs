// 更新下载器注入块冒烟测试：用本地 HTTP 服务器 + mock httpExecutor 把注入块真跑一遍。
//
// 注入块由 zcode_patcher.py 生成（含 __ZP_MIRROR__ / __ZP_MIRRORS__ / __ZP_CONNECTIONS__
// 常量 + 下载器 IIFE），这里验证的是行为而不是字符串：
//   * 测速排序后选最快可用镜像；
//   * 多线程 Range 分块下载 + sha512 校验 + 进度 100%；
//   * 校验失败自动切换下一个镜像；全部失败给出带原因的明确错误；
//   * 取消返回 message === "cancelled"（客户端据此识别为主动取消）；
//   * 非 GitHub 地址透传原下载器；disableDifferentialDownload 被置 true；
//   * 连接数被夹紧到 16~32。
//
// 用法：
//   node tests/update_downloader_smoke.mjs <mixed.mjs> <failover.mjs> <dead.mjs> \
//        <slow.mjs> <clamp32.mjs> <clamp16.mjs>
// 退出码 0 = 通过；非 0 时逐条打印失败原因。
import http from "node:http";
import fs from "node:fs";
import fsp from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import crypto from "node:crypto";
import { EventEmitter } from "node:events";
import { pathToFileURL } from "node:url";

const [mixedPath, failoverPath, deadPath, slowPath, clamp32Path, clamp16Path] =
  process.argv.slice(2);
if (!mixedPath || !failoverPath || !deadPath || !slowPath || !clamp32Path || !clamp16Path) {
  console.error("用法：node tests/update_downloader_smoke.mjs <mixed> <failover> <dead> <slow> <clamp32> <clamp16>");
  process.exit(2);
}

const failures = [];
function check(cond, msg) {
  if (!cond) failures.push(msg);
  console.log((cond ? "ok   " : "FAIL ") + msg);
}

// ---------------------------------------------------------------- 本地镜像服务器
const PAYLOAD = crypto.randomBytes(2 * 1024 * 1024 + 12345); // 2MB+，多个分块
const CORRUPT = Buffer.from(PAYLOAD);
CORRUPT[123456] ^= 0xff;
const PROBE_LIMIT = 128 * 1024;

function parseRange(header, total) {
  const m = /^bytes=(\d+)-(\d*)$/.exec(String(header || ""));
  if (!m) return null;
  const start = parseInt(m[1], 10);
  const end = m[2] === "" ? total - 1 : parseInt(m[2], 10);
  if (!isFinite(start) || !isFinite(end) || start > end || start >= total) return null;
  return [start, Math.min(end, total - 1)];
}

function startServer(body, opts = {}) {
  const total = body.length;
  const server = http.createServer((req, res) => {
    if (opts.failAll) {
      res.writeHead(500);
      res.end("boom");
      return;
    }
    const range = parseRange(req.headers.range, total);
    if (range) {
      const [start, end] = range;
      const len = end - start + 1;
      const headers = {
        "Content-Type": "application/octet-stream",
        "Content-Length": String(len),
        "Content-Range": `bytes ${start}-${end}/${total}`,
        "Accept-Ranges": "bytes"
      };
      const slice = body.subarray(start, end + 1);
      let delay = 0;
      if (len <= PROBE_LIMIT && opts.probeDelayMs) delay = opts.probeDelayMs;
      if (len > PROBE_LIMIT && opts.chunkDelayMs) delay = opts.chunkDelayMs;
      const send = () => {
        if (res.destroyed) return;
        res.writeHead(206, headers);
        res.end(slice);
      };
      if (delay) setTimeout(send, delay);
      else send();
      return;
    }
    const sendFull = () => {
      if (res.destroyed) return;
      res.writeHead(200, {
        "Content-Type": "application/octet-stream",
        "Content-Length": String(total)
      });
      res.end(body);
    };
    if (opts.probeDelayMs) setTimeout(sendFull, opts.probeDelayMs);
    else sendFull();
  });
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => resolve({ server, port: server.address().port }));
  });
}

function startHtmlServer() {
  const server = http.createServer((req, res) => {
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    res.end("<!doctype html><html><body>blocked</body></html>");
  });
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => resolve({ server, port: server.address().port }));
  });
}

// ---------------------------------------------------------------- mock Electron net
function makeExecutor(hostMap) {
  class MockRequest extends EventEmitter {
    constructor(options) {
      super();
      this.options = options;
      this.aborted = false;
      this.curReq = null;
      this.curRes = null;
      this.pendingRedirect = null;
    }
    _start(options) {
      if (this.aborted) return;
      const mapped = hostMap[options.hostname];
      const host = mapped ? "127.0.0.1" : options.hostname;
      const port = mapped ? mapped.port : (options.port ? Number(options.port) : 80);
      const headers = Object.assign({}, options.headers || {});
      delete headers.Host;
      const req = http.request({
        host, port, method: options.method || "GET", path: options.path, headers
      }, (res) => {
        if (this.aborted) { try { res.resume(); } catch (_) {} return; }
        const loc = res.headers.location;
        if (res.statusCode >= 300 && res.statusCode < 400 && loc && options.redirect === "manual") {
          this.pendingRedirect = {
            statusCode: res.statusCode,
            method: options.method || "GET",
            location: loc,
            options
          };
          try { res.resume(); } catch (_) {}
          this.emit("redirect", res.statusCode, options.method || "GET", loc);
          return;
        }
        this.curRes = res;
        this.emit("response", res);
      });
      this.curReq = req;
      req.on("error", (err) => { if (!this.aborted) this.emit("error", err); });
      req.end();
    }
    end() { this._start(this.options); }
    followRedirect() {
      if (!this.pendingRedirect) return;
      const { location, options } = this.pendingRedirect;
      this.pendingRedirect = null;
      let u;
      try { u = new URL(location); } catch (_) { return; }
      const next = Object.assign({}, options, {
        protocol: u.protocol,
        hostname: u.hostname,
        path: u.pathname + u.search
      });
      if (u.port) next.port = u.port; else delete next.port;
      this._start(next);
    }
    abort() {
      this.aborted = true;
      try { if (this.curReq) this.curReq.destroy(); } catch (_) {}
      try { if (this.curRes) this.curRes.destroy(); } catch (_) {}
    }
  }
  return {
    __zpFastInstalled: false,
    origCalls: [],
    createRequest(options, callback) {
      const req = new MockRequest(options);
      if (callback) req.on("response", callback);
      return req;
    },
    download(url, destination, options) {
      this.origCalls.push({ url: String(url), destination, options });
      return fsp.writeFile(String(destination), Buffer.from("ORIGINAL-DOWNLOADER"))
        .then(() => destination);
    }
  };
}

function makeToken() {
  const listeners = [];
  let cancelled = false;
  return {
    get cancelled() { return cancelled; },
    onCancel(h) {
      if (cancelled) { try { h(); } catch (_) {} }
      else listeners.push(h);
    },
    removeListener(ev, h) {
      if (ev !== "cancel") return;
      const i = listeners.indexOf(h);
      if (i >= 0) listeners.splice(i, 1);
    },
    cancel() {
      if (cancelled) return;
      cancelled = true;
      const hs = listeners.splice(0);
      for (const h of hs) { try { h(); } catch (_) {} }
    },
    createPromise(cb) {
      if (cancelled) return Promise.reject(new Error("cancelled"));
      return new Promise((resolve, reject) => {
        let added = null;
        let settled = false;
        const cancelHandler = () => {
          if (settled) return;
          try { if (added) added(); } finally {
            settled = true;
            const i = listeners.indexOf(cancelHandler);
            if (i >= 0) listeners.splice(i, 1);
            reject(new Error("cancelled"));
          }
        };
        listeners.push(cancelHandler);
        cb((v) => {
          if (settled) return;
          settled = true;
          const i = listeners.indexOf(cancelHandler);
          if (i >= 0) listeners.splice(i, 1);
          resolve(v);
        }, (e) => {
          if (settled) return;
          settled = true;
          const i = listeners.indexOf(cancelHandler);
          if (i >= 0) listeners.splice(i, 1);
          reject(e);
        }, (h) => { added = h; });
      });
    }
  };
}

async function loadBlock(blockPath, hostMap) {
  const logs = [];
  const executor = makeExecutor(hostMap);
  const updater = {
    httpExecutor: executor,
    disableDifferentialDownload: false
  };
  globalThis.Ie = updater;
  globalThis.b = { info: (m) => logs.push(String(m)) };
  await import(pathToFileURL(blockPath).href + "?v=" + Math.random());
  return { updater, executor, logs };
}

function resetGlobals() {
  try { delete globalThis.__ZP_UPDATE_DL__; } catch (_) {}
}

const GITHUB_URL = "https://github.com/ZCodium-project/ZCodium/releases/latest/download/test.bin";

async function main() {
  const good = await startServer(PAYLOAD);
  const slowProbe = await startServer(PAYLOAD, { probeDelayMs: 350 });
  const corrupt = await startServer(CORRUPT);
  const corruptGoodDelayed = await startServer(PAYLOAD, { probeDelayMs: 350 });
  const slowChunks = await startServer(PAYLOAD, { chunkDelayMs: 800 });
  const html = await startHtmlServer();
  const hostMap = {
    "mirror-good.test": { port: good.port },
    "mirror-slowprobe.test": { port: slowProbe.port },
    "mirror-corrupt.test": { port: corrupt.port },
    "mirror-good-delayed.test": { port: corruptGoodDelayed.port },
    "mirror-slow.test": { port: slowChunks.port },
    "mirror-html.test": { port: html.port },
    "mirror-dead.test": { port: 1 }
  };
  const tmp = await fsp.mkdtemp(path.join(os.tmpdir(), "zp-dl-smoke-"));
  try {
    // ---------- 1. 混合镜像：测速选优 + 分块下载 + 校验 + 进度
    resetGlobals();
    let ctx = await loadBlock(mixedPath, hostMap);
    check(ctx.updater.disableDifferentialDownload === true,
          "disableDifferentialDownload 被置为 true（关闭单连接串行差分下载）");
    check(ctx.executor.__zpFastInstalled === true, "httpExecutor.download 已被接管");
    const dl = globalThis.__ZP_UPDATE_DL__;
    check(dl && dl.connections === 16, "连接数 16 写入运行时配置");
    check(dl && dl.mirrors.length === 4, "候选镜像列表完整嵌入（4 个）");
    check(dl && dl.mirrors[0].url === "http://mirror-good.test/", "镜像统一配置顺序保留");

    const sha512 = crypto.createHash("sha512").update(PAYLOAD).digest("base64");
    const progress = [];
    const dest1 = path.join(tmp, "ok.bin");
    const token1 = makeToken();
    const ret1 = await ctx.executor.download(GITHUB_URL, dest1, {
      cancellationToken: token1,
      sha512,
      onProgress: (p) => progress.push(p)
    });
    check(ret1 === dest1, "download 返回目标路径（与原实现一致）");
    check(fs.existsSync(dest1) && Buffer.compare(fs.readFileSync(dest1), PAYLOAD) === 0,
          "分块合并后的文件内容与源文件逐字节一致");
    check(progress.length > 0 && progress[progress.length - 1].percent === 100,
          "进度最终报告 100%");
    check(progress[progress.length - 1].transferred === PAYLOAD.length,
          "进度 transferred 等于文件总大小");
    check(ctx.logs.some((l) => l.includes("fastest mirror good")),
          "日志记录选中最快镜像（good 击败 slowprobe/dead/html）");
    check(ctx.logs.some((l) => /chunked download total=\d+ .*connections=16/.test(l)),
          "日志确认走分块下载且连接数为 16");
    check(!fs.readdirSync(tmp).some((f) => f.includes(".zp-part-")),
          "成功后不残留临时分块文件");
    check(ctx.executor.origCalls.length === 0, "GitHub 下载成功时不调用原下载器");

    // ---------- 2. 非 GitHub 地址透传原下载器
    const dest2 = path.join(tmp, "other.bin");
    const ret2 = await ctx.executor.download("https://example.com/not-github.bin", dest2, {});
    check(ret2 === dest2 && ctx.executor.origCalls.length === 1,
          "非 GitHub release 地址走原下载器");

    // ---------- 3. 最快镜像数据损坏 → sha512 校验失败 → 自动切换下一个镜像
    resetGlobals();
    ctx = await loadBlock(failoverPath, hostMap);
    const dest3 = path.join(tmp, "failover.bin");
    const ret3 = await ctx.executor.download(GITHUB_URL, dest3, {
      cancellationToken: makeToken(),
      sha512
    });
    check(ret3 === dest3 && Buffer.compare(fs.readFileSync(dest3), PAYLOAD) === 0,
          "最快镜像校验失败后自动切换到下一个镜像并下载成功");
    check(ctx.logs.some((l) => l.includes("fastest mirror corrupt")),
          "切换前先选中了最快的 corrupt 镜像");
    check(ctx.logs.some((l) => l.includes("sha512 checksum mismatch")),
          "切换原因记录为 sha512 校验失败");
    check(ctx.logs.some((l) => l.includes("done via good-delayed")),
          "最终由第二个镜像完成下载");

    // ---------- 4. 全部测速失败：明确错误
    resetGlobals();
    const deadCtx = await loadBlock(deadPath, hostMap);
    const dest4 = path.join(tmp, "dead.bin");
    let err4 = null;
    try {
      await deadCtx.executor.download(GITHUB_URL, dest4, { cancellationToken: makeToken() });
    } catch (e) { err4 = e; }
    check(err4 && /所有 GitHub 镜像测速均失败/.test(err4.message || ""),
          "全部镜像测速失败时抛出明确错误（含「所有 GitHub 镜像测速均失败」）");
    check(err4 && /mirror-dead/.test(err4.message || "") && /mirror-html/.test(err4.message || ""),
          "错误信息包含逐镜像原因");
    check(err4 && err4.__zpFast === true, "测速失败错误带 __zpFast 标记（不再回退原下载器）");
    check(deadCtx.executor.origCalls.length === 0, "测速全失败时不回退原下载器");
    check(!fs.existsSync(dest4), "测速全失败时不产生目标文件");

    // ---------- 5. 慢镜像取消 → message === "cancelled"
    resetGlobals();
    const slowCtx = await loadBlock(slowPath, hostMap);
    const dest5 = path.join(tmp, "cancel.bin");
    const token5 = makeToken();
    const p5 = slowCtx.executor.download(GITHUB_URL, dest5, {
      cancellationToken: token5,
      onProgress: () => {}
    });
    setTimeout(() => token5.cancel(), 400);
    let err5 = null;
    try { await p5; } catch (e) { err5 = e; }
    check(err5 && err5.message === "cancelled",
          "取消后 reject 的错误 message 恰为 cancelled（客户端据此识别主动取消）");
    check(!fs.existsSync(dest5), "取消后不产生目标文件");
    check(!fs.readdirSync(tmp).some((f) => f.includes(".zp-part-")),
          "取消后清理临时分块文件");

    // ---------- 6. 连接数夹紧
    resetGlobals();
    await loadBlock(clamp32Path, hostMap);
    check(globalThis.__ZP_UPDATE_DL__ && globalThis.__ZP_UPDATE_DL__.connections === 32,
          "连接数超过 32 时夹紧到 32");
    resetGlobals();
    await loadBlock(clamp16Path, hostMap);
    check(globalThis.__ZP_UPDATE_DL__ && globalThis.__ZP_UPDATE_DL__.connections === 16,
          "连接数低于 16 时夹紧到 16");
  } finally {
    good.server.close();
    slowProbe.server.close();
    corrupt.server.close();
    corruptGoodDelayed.server.close();
    slowChunks.server.close();
    html.server.close();
    try { await fsp.rm(tmp, { recursive: true, force: true }); } catch (_) {}
  }

  if (failures.length) {
    console.error("\n失败 " + failures.length + " 项：");
    for (const f of failures) console.error("  - " + f);
    process.exit(1);
  }
  console.log("update downloader smoke OK");
}

main().catch((e) => {
  console.error("smoke 异常：" + (e && e.stack ? e.stack : e));
  process.exit(1);
});
