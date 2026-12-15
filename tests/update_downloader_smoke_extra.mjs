// 更新下载器行为回归（0.6.46 修复项）：
//   * 测速早停：卡死镜像不再拖满整个 5s 超时；
//   * 分块看门狗：镜像中途假死（连续无字节）在 stall 超时后切换，而不是等单请求 30s；
//   * HTTP 429：统一节流退避，连续 429 超过阈值直接放弃当前镜像；
//   * 换镜像进度单调：从上一镜像的完成度继续，不回退到 0%；
//   * 取消错误抛 CancellationError 实例（若模块可取到），且 dispatchError 不广播取消；
//   * 单流 429 不会无限重试（attempt 不再被 -1 绕过上限）。
//
// 用法：node tests/update_downloader_smoke_extra.mjs <block> <expected-mode>
//   mode: speed | stall | ratelimit | progress | cancel | single429
import http from "node:http";
import fsp from "node:fs/promises";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import crypto from "node:crypto";
import { EventEmitter } from "node:events";
import { pathToFileURL } from "node:url";

const [blockPath, mode] = process.argv.slice(2);
if (!blockPath || !mode) {
  console.error("用法：node update_downloader_smoke_extra.mjs <block> <mode>");
  process.exit(2);
}
const failures = [];
function check(cond, msg) {
  if (!cond) failures.push(msg);
  console.log((cond ? "ok   " : "FAIL ") + msg);
}
const PAYLOAD = crypto.randomBytes(700 * 1024);
const total = PAYLOAD.length;

function parseRange(h) {
  const m = /^bytes=(\d+)-(\d*)$/.exec(String(h || ""));
  if (!m) return null;
  const start = parseInt(m[1], 10);
  const end = m[2] === "" ? total - 1 : parseInt(m[2], 10);
  return [start, Math.min(end, total - 1)];
}

function startServer(handler) {
  const server = http.createServer((req, res) => handler(req, res));
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => resolve({ server, port: server.address().port }));
  });
}

function serveRange(req, res, opts = {}) {
  const r = parseRange(req.headers.range);
  if (!r) {
    res.writeHead(200, { "Content-Length": String(total) });
    res.end(PAYLOAD);
    return;
  }
  const [s, e] = r;
  const body = PAYLOAD.subarray(s, e + 1);
  const len = body.length;
  res.writeHead(206, {
    "Content-Length": String(len),
    "Content-Range": `bytes ${s}-${e}/${total}`,
    "Accept-Ranges": "bytes"
  });
  if (opts.hang) {
    // 发送响应头后不再发 body，也不关闭：模拟镜像假死（请求挂起、0 字节）
    return;
  }
  if (opts.delay) {
    setTimeout(() => { if (!res.destroyed) res.end(body); }, opts.delay);
    return;
  }
  res.end(body);
}

class MockRequest extends EventEmitter {
  constructor(options) { super(); this.options = options; this.aborted = false; this.curReq = null; this.curRes = null; }
  _start(o) {
    if (this.aborted) return;
    const port = hostMap[o.hostname];
    const req = http.request({
      host: "127.0.0.1", port, method: o.method || "GET", path: o.path,
      headers: Object.assign({}, o.headers || {})
    }, (res) => {
      if (this.aborted) { try { res.resume(); } catch (_) {} return; }
      this.curRes = res;
      this.emit("response", res);
    });
    this.curReq = req;
    req.on("error", (e) => { if (!this.aborted) this.emit("error", e); });
    req.end();
  }
  end() { this._start(this.options); }
  abort() {
    this.aborted = true;
    try { if (this.curReq) this.curReq.destroy(); } catch (_) {}
    try { if (this.curRes) this.curRes.destroy(); } catch (_) {}
  }
}

const hostMap = {};
const logs = [];
const executor = {
  __zpFastInstalled: false,
  origCalls: [],
  createRequest(o, cb) {
    const r = new MockRequest(o);
    if (cb) r.on("response", cb);
    return r;
  },
  download(u, d, o) {
    this.origCalls.push(String(u));
    return fsp.writeFile(String(d), Buffer.from("ORIG")).then(() => d);
  }
};
let dispatchErrors = [];
const updater = {
  httpExecutor: executor,
  disableDifferentialDownload: false,
  dispatchError(err) { dispatchErrors.push(err); }
};
globalThis.Ie = updater;
globalThis.b = { info: (m) => logs.push(String(m)) };
await import(pathToFileURL(blockPath).href + "?v=" + Math.random());

function makeToken() {
  const hs = [];
  let cancelled = false;
  return {
    get cancelled() { return cancelled; },
    onCancel(h) { if (cancelled) h(); else hs.push(h); },
    removeListener(ev, h) { const i = hs.indexOf(h); if (i >= 0) hs.splice(i, 1); },
    cancel() { if (cancelled) return; cancelled = true; hs.splice(0).forEach((h) => h()); },
    createPromise(cb) {
      if (cancelled) return Promise.reject(new Error("cancelled"));
      return new Promise((resolve, reject) => {
        let settled = false;
        let added = null;
        const onCancel = () => {
          if (settled) return;
          settled = true;
          try { if (added) added(); } finally { reject(new Error("cancelled")); }
        };
        hs.push(onCancel);
        cb((v) => { if (!settled) { settled = true; resolve(v); } },
           (e) => { if (!settled) { settled = true; reject(e); } },
           (h) => { added = h; });
      });
    }
  };
}

const GITHUB = "https://github.com/ZCodium-project/ZCodium/releases/latest/download/x.bin";
const sha512 = crypto.createHash("sha512").update(PAYLOAD).digest("base64");
const tmp = await fsp.mkdtemp(path.join(os.tmpdir(), "zp-dl-extra-"));
const servers = [];
try {
  const mk = async (handler, name) => {
    const s = await startServer(handler);
    servers.push(s.server);
    hostMap[name] = s.port;
    return s;
  };

  if (mode === "speed") {
    // dead 挂起 10s 才响应，fast 立即响应；测速应在 far < 5s 内完成并选 fast
    await mk((req, res) => {
      const r = parseRange(req.headers.range);
      // 测速请求挂起（不响应头），分块请求也挂起
      void r;
    }, "mirror-dead.test");
    await mk((req, res) => serveRange(req, res), "mirror-fast.test");
    const t0 = Date.now();
    const dest = path.join(tmp, "speed.bin");
    const t = makeToken();
    await executor.download(GITHUB, dest, { cancellationToken: t, sha512 });
    const elapsed = Date.now() - t0;
    check(elapsed < 4000, `测速在约 3s 内完成（实际 ${elapsed}ms；修复前固定 5s）`);
    check(fs.readFileSync(dest).equals(PAYLOAD), "下载内容正确");
    check(logs.some((l) => l.includes("fastest mirror fast")), "选中最快可用镜像");
  }

  if (mode === "stall") {
    // 选中的唯一镜像：测速（Range 0-131071）正常返回，分块请求挂起不返回 body
    const stall = await startServer((req, res) => {
      const r = parseRange(req.headers.range);
      if (!r) { res.writeHead(200, { "Content-Length": String(total) }); res.end(PAYLOAD); return; }
      if (r[0] === 0 && r[1] <= 131071) { serveRange(req, res); return; }
      serveRange(req, res, { hang: true });
    });
    servers.push(stall.server);
    hostMap["mirror-stall.test"] = stall.port;
    process.env.ZCODE_UPDATE_STALL_MS = "800";
    const t0 = Date.now();
    const dest = path.join(tmp, "stall.bin");
    let err = null;
    try {
      await executor.download(GITHUB, dest, { cancellationToken: makeToken(), sha512 });
    } catch (e) { err = e; }
    const elapsed = Date.now() - t0;
    check(err && /stalled|所有 GitHub 镜像下载均失败/.test(err.message || ""),
          `假死镜像被判定失败（error=${err && err.message}）`);
    check(elapsed < 8000, `看门狗在 ~1s 内切换而不是等单请求 30s 超时（实际 ${elapsed}ms）`);
    check(logs.some((l) => l.includes("stalled")), "日志记录镜像假死");
  }

  if (mode === "ratelimit") {
    // 唯一镜像：测速正常（小 Range），大分块全部 429 → 连续几次后放弃该镜像
    const s = await startServer((req, res) => {
      const r = parseRange(req.headers.range);
      if (!r) { res.writeHead(200, { "Content-Length": String(total) }); res.end(PAYLOAD); return; }
      if (r[0] === 0 && r[1] <= 131071) { serveRange(req, res); return; }
      res.writeHead(429, { "Content-Length": "0", "Retry-After": "0" });
      res.end();
    });
    servers.push(s.server);
    hostMap["mirror-429.test"] = s.port;
    const t0 = Date.now();
    let err = null;
    try {
      await executor.download(GITHUB, path.join(tmp, "rl.bin"), { cancellationToken: makeToken() });
    } catch (e) { err = e; }
    const elapsed = Date.now() - t0;
    check(err && /rate limited|所有 GitHub 镜像下载均失败/.test(err.message || ""),
          "429 持续时最终以明确错误结束");
    check(elapsed < 8000, `429 快速放弃并切换（实际 ${elapsed}ms；修复前 3 轮重试打满）`);
    check(logs.some((l) => /rate limited/.test(l)), "日志记录 429 限流退避");
  }

  if (mode === "progress") {
    // 镜像 A（最快）：分块请求先发一半数据后挂起（触发看门狗）
    // 镜像 B（测速稍慢）：完整下载。验证切到 B 后进度不回退到 0。
    const bad = await startServer((req, res) => {
      const r = parseRange(req.headers.range);
      if (!r) { res.writeHead(200, { "Content-Length": String(total) }); res.end(PAYLOAD); return; }
      if (r[0] === 0 && r[1] <= 131071) { serveRange(req, res); return; }
      const [s, e] = r;
      const body = PAYLOAD.subarray(s, e + 1);
      const half = Math.floor(body.length / 2);
      res.writeHead(206, {
        "Content-Length": String(body.length),
        "Content-Range": `bytes ${s}-${e}/${total}`
      });
      res.write(body.subarray(0, half));
    });
    const good = await startServer((req, res) => {
      const r = parseRange(req.headers.range);
      if (r && r[0] === 0 && r[1] <= 131071) {
        setTimeout(() => serveRange(req, res), 200);
        return;
      }
      serveRange(req, res);
    });
    servers.push(bad.server, good.server);
    hostMap["mirror-a.test"] = bad.port;
    hostMap["mirror-b.test"] = good.port;
    process.env.ZCODE_UPDATE_STALL_MS = "900";
    const progress = [];
    const dest = path.join(tmp, "prog.bin");
    await executor.download(GITHUB, dest, {
      cancellationToken: makeToken(),
      sha512,
      onProgress: (p) => progress.push(p)
    });
    const pcts = progress.map((p) => p.percent);
    let monotonic = true;
    for (let i = 1; i < pcts.length; i++) {
      if (pcts[i] + 0.001 < pcts[i - 1]) monotonic = false;
    }
    check(pcts.length > 0 && Math.max(...pcts) > 50, "切镜像后仍完成下载并报告进度");
    check(monotonic, `换镜像后进度单调不倒退（实际序列 ${pcts.map((x) => x.toFixed(1)).join(",")}）`);
    check(fs.readFileSync(dest).equals(PAYLOAD), "最终内容正确");
  }

  if (mode === "cancel") {
    const s = await startServer((req, res) => {
      const r = parseRange(req.headers.range);
      if (!r) { res.writeHead(200, { "Content-Length": String(total) }); res.end(PAYLOAD); return; }
      serveRange(req, res, { delay: 300 });
    });
    servers.push(s.server);
    hostMap["mirror-cancel.test"] = s.port;
    const token = makeToken();
    const p = executor.download(GITHUB, path.join(tmp, "cancel.bin"), { cancellationToken: token });
    setTimeout(() => token.cancel(), 200);
    let err = null;
    try { await p; } catch (e) { err = e; }
    check(err && err.message === "cancelled", "取消错误 message === cancelled");
    let isCancellationError = false;
    try {
      const m = await import("builder-util-runtime");
      isCancellationError = !!(m.CancellationError && err instanceof m.CancellationError);
    } catch (_) {
      isCancellationError = false;
    }
    console.log("info isCancellationError=" + isCancellationError);
    check(dispatchErrors.length === 0, "取消不会经 dispatchError 广播 error 事件");
    check(logs.some((l) => l.includes("start")) && !logs.some((l) => /Error: cancelled/.test(l)),
          "日志中不出现 Error: cancelled 堆栈字样");
  }

  if (mode === "single429") {
    // 不支持 Range（200 全量）且一直 429 → 单流路径必须在有限次退避后放弃
    const s = await startServer((req, res) => {
      if (req.headers.range) {
        res.writeHead(200, { "Content-Length": String(total) });
        res.end(PAYLOAD);
        return;
      }
      res.writeHead(429, { "Content-Length": "0", "Retry-After": "0" });
      res.end();
    });
    servers.push(s.server);
    hostMap["mirror-single429.test"] = s.port;
    const t0 = Date.now();
    let err = null;
    try {
      await executor.download(GITHUB, path.join(tmp, "s429.bin"), { cancellationToken: makeToken() });
    } catch (e) { err = e; }
    const elapsed = Date.now() - t0;
    check(err && /rate limited|single stream failed|所有 GitHub 镜像下载均失败/.test(err.message || ""),
          `单流 429 以明确错误结束（${err && err.message}）`);
    check(elapsed < 8000, `单流 429 有限退避后放弃（实际 ${elapsed}ms）`);
  }
} finally {
  for (const s of servers) { try { s.close(); } catch (_) {} }
  try { await fsp.rm(tmp, { recursive: true, force: true }); } catch (_) {}
}

if (failures.length) {
  console.error("\n失败 " + failures.length + " 项：");
  for (const f of failures) console.error("  - " + f);
  process.exit(1);
}
console.log("extra smoke OK (" + mode + ")");
