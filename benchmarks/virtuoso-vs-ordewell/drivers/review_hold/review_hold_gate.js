// ---- virtuoso benchmark POC: daemon-side review hold for @ordewell/core 0.13.1 (not upstream code) ----
// Inserted once, at module scope, right before `var TaskOrchestrator = class _TaskOrchestrator {`.
// TaskOrchestrator.startRefusal() asks refusal(); TaskOrchestrator.claim() asks consume() in the same
// synchronous step that reserves the lease and calls Attempts.start(), the single call site of every
// task attempt (run_task, run_plan, retry, force_start, approve_review, run_script, scheduler/autorun,
// supervisor, MCP and HTTP commands, auto-resume, repairs, child plans).
//
// Trust model: the daemon holds NO secret. An ACCEPT is an Ed25519 signature by the operator key whose
// public half is given at launch (ORDEWELL_REVIEW_HOLD_CONFIG). The signed payload is bound to this
// daemon instance (random, memory-only), session, plan digest, previous/next task, task body digest,
// workspace, base commit and HEAD snapshot. Each signature starts at most one attempt per instance;
// a restart mints a new instance, so every signature issued before it is void. Any error refuses.
//
// Signer trust domain: an ACCEPT file is honoured only if the KERNEL says it was written by
// `signerUid`, a UID other than the daemon's own (regular file, opened O_NOFOLLOW, nlink 1, not
// group/other-writable, same device + hold directory inode as at launch, so neither a symlink, a
// hardlink, a swapped directory nor a FUSE mount can impersonate it). A process running as the daemon
// UID (every agent / task child) cannot create such a file even with a stolen operator key, so on a
// host without a second UID no ACCEPT is ever honoured (fail closed). `simulateSameUidSigner: true`
// lifts only this owner check and exists solely for model-free tests of the rest of the protocol.
var __owReviewHold = (() => {
  const crypto = require("crypto");
  const fs = require("fs");
  const path = require("path");
  const PREFIX = "REVIEW_HOLD: ";
  const HEX40 = /^[0-9a-f]{40}$/;
  const instance = crypto.randomBytes(24).toString("hex");
  const consumed = /* @__PURE__ */ new Set();
  const bootstrapped = /* @__PURE__ */ new Set();
  let config = null;
  let configError = null;
  try {
    const raw = process.env.ORDEWELL_REVIEW_HOLD_CONFIG;
    if (!raw) throw new Error("ORDEWELL_REVIEW_HOLD_CONFIG is not set");
    const parsed = JSON.parse(Buffer.from(raw, "base64").toString("utf8"));
    if (!parsed || parsed.v !== 1) throw new Error("unsupported review hold config version");
    if (typeof parsed.operatorPublicKey !== "string" || !/^[A-Za-z0-9_-]{43}$/.test(parsed.operatorPublicKey)) throw new Error("operatorPublicKey must be a base64url Ed25519 key");
    const key = crypto.createPublicKey({ key: { kty: "OKP", crv: "Ed25519", x: parsed.operatorPublicKey }, format: "jwk" });
    if (typeof parsed.dir !== "string" || !path.isAbsolute(parsed.dir)) throw new Error("dir must be an absolute path");
    const sessions = /* @__PURE__ */ new Map();
    for (const [sid, s] of Object.entries(parsed.sessions ?? {})) {
      const chain = s && s.chain;
      if (!Array.isArray(chain) || chain.length < 1 || chain.some((id2) => typeof id2 !== "string" || !id2) || new Set(chain).size !== chain.length) throw new Error(`session ${sid}: chain must list distinct task ids`);
      if (typeof s.workspace !== "string" || !path.isAbsolute(s.workspace)) throw new Error(`session ${sid}: workspace must be absolute`);
      if (typeof s.base !== "string" || !HEX40.test(s.base)) throw new Error(`session ${sid}: base must be a full commit id`);
      sessions.set(sid, { chain: [...chain], workspace: fs.realpathSync(s.workspace), base: s.base });
    }
    if (sessions.size === 0) throw new Error("no session is configured");
    const daemonUid = process.getuid();
    let acceptUid;
    if (parsed.simulateSameUidSigner === true) acceptUid = daemonUid;
    else if (Number.isInteger(parsed.signerUid) && parsed.signerUid >= 0 && parsed.signerUid !== daemonUid) acceptUid = parsed.signerUid;
    else throw new Error("signerUid must be the UID of a separate signing trust domain, never the daemon's own UID");
    fs.mkdirSync(parsed.dir, { recursive: true, mode: 448 });
    const dir = fs.realpathSync(parsed.dir);
    const dirStat = fs.statSync(dir);
    config = { key, dir, dirDev: dirStat.dev, dirIno: dirStat.ino, acceptUid, sessions };
  } catch (err) {
    configError = String(err && err.message || err);
  }
  const canonical = (v) => v === null || typeof v !== "object" ? JSON.stringify(v) : Array.isArray(v) ? "[" + v.map(canonical).join(",") + "]" : "{" + Object.keys(v).filter((k) => v[k] !== void 0).sort().map((k) => JSON.stringify(k) + ":" + canonical(v[k])).join(",") + "}";
  const sha = (text6) => crypto.createHash("sha256").update(text6, "utf8").digest("hex");
  const safe = (s) => String(s).replace(/[^A-Za-z0-9._-]/g, "_");
  function gitDirOf(root) {
    const dotgit = path.join(root, ".git");
    if (fs.statSync(dotgit).isDirectory()) return dotgit;
    const m = /^gitdir: (.+)$/m.exec(fs.readFileSync(dotgit, "utf8"));
    if (!m) throw new Error("unreadable .git file");
    return path.resolve(root, m[1].trim());
  }
  function headOf(root) {
    const gd = gitDirOf(root);
    let common = gd;
    try {
      common = path.resolve(gd, fs.readFileSync(path.join(gd, "commondir"), "utf8").trim());
    } catch {
    }
    let ref = fs.readFileSync(path.join(gd, "HEAD"), "utf8").trim();
    for (let i = 0; i < 5; i++) {
      if (HEX40.test(ref)) return ref;
      const m = /^ref: (refs\/[A-Za-z0-9._\/-]+)$/.exec(ref);
      if (!m || m[1].includes("..")) throw new Error("unreadable HEAD");
      let next = null;
      for (const dir of [gd, common]) {
        try {
          next = fs.readFileSync(path.join(dir, m[1]), "utf8").trim();
          break;
        } catch {
        }
      }
      if (next === null) {
        try {
          for (const line of fs.readFileSync(path.join(common, "packed-refs"), "utf8").split("\n")) {
            const [oid, name] = line.trim().split(" ");
            if (name === m[1] && HEX40.test(oid)) {
              next = oid;
              break;
            }
          }
        } catch {
        }
      }
      if (next === null) throw new Error("unresolvable HEAD ref");
      ref = next;
    }
    throw new Error("HEAD ref loop");
  }
  function bodyOf(orch, t) {
    return {
      id: t.id,
      type: t.type ?? null,
      title: t.title ?? null,
      description: t.description ?? null,
      dependencies: [...t.dependencies ?? []],
      readOnly: t.readOnly === true,
      script: t.type === "script" ? scriptBodyOf(t) : null,
      runner: t.type === "script" ? null : orch.store.resolveTaskRunner(t) ?? null,
      taskMode: t.taskMode ?? null,
      model: t.model ?? null
    };
  }
  function contextOf(orch, sid, cfg, k) {
    const tasks = cfg.chain.map((id2) => orch.store.get(id2));
    if (tasks.some((t) => !t)) throw new Error("a review-hold chain task is missing from the plan");
    const bodies = tasks.map((t) => bodyOf(orch, t));
    return {
      signed: {
        v: 1,
        kind: "ordewell-review-accept",
        instance,
        session: sid,
        plan: sha(canonical(bodies)),
        prev: cfg.chain[k - 1],
        task: cfg.chain[k],
        taskDigest: sha(canonical(bodies[k])),
        workspace: cfg.workspace,
        base: cfg.base,
        snapshot: headOf(cfg.workspace)
      },
      taskBody: bodies[k]
    };
  }
  function writeAtomic(file, text6) {
    try {
      if (fs.readFileSync(file, "utf8") === text6) return;
    } catch {
    }
    const tmp = `${file}.${process.pid}.${crypto.randomBytes(6).toString("hex")}.tmp`;
    fs.writeFileSync(tmp, text6, { mode: 420 }); // public context, readable by a separate signer UID
    fs.renameSync(tmp, file);
  }
  function findAccept(ctx) {
    const want = canonical(ctx.signed);
    const dirStat = fs.statSync(config.dir);
    if (dirStat.dev !== config.dirDev || dirStat.ino !== config.dirIno) throw new Error("the review hold directory was replaced");
    for (const name of fs.readdirSync(config.dir).sort()) {
      if (!/^accept-[A-Za-z0-9._-]+\.json$/.test(name)) continue;
      let doc;
      try {
        const file = path.join(config.dir, name);
        const fd = fs.openSync(file, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK);
        try {
          const st = fs.fstatSync(fd);
          if (!st.isFile() || st.nlink !== 1 || st.uid !== config.acceptUid || st.dev !== config.dirDev || (st.mode & 18) !== 0) continue;
          doc = JSON.parse(fs.readFileSync(fd, "utf8"));
        } finally {
          fs.closeSync(fd);
        }
      } catch {
        continue;
      }
      const payload = doc && doc.payload;
      if (!payload || typeof payload !== "object" || Array.isArray(payload) || typeof doc.signature !== "string") continue;
      if (typeof payload.nonce !== "string" || !/^[0-9a-f]{32,128}$/.test(payload.nonce)) continue;
      const { nonce, ...rest } = payload;
      if (canonical(rest) !== want) continue;
      const sig = Buffer.from(doc.signature, "base64");
      if (sig.length !== 64) continue;
      const sigKey = sig.toString("hex");
      if (consumed.has(sigKey) || consumed.has("nonce:" + nonce)) continue;
      if (!crypto.verify(null, Buffer.from(canonical(payload), "utf8"), config.key, sig)) continue;
      return { sigKey, nonce, name };
    }
    return null;
  }
  function evaluate(orch, task2, take) {
    if (configError || !config) return PREFIX + `the daemon-side review hold is not configured (${configError}); every task start is refused.`;
    if (!task2) return PREFIX + "unknown task.";
    const sid = orch.sessionId();
    const cfg = config.sessions.get(sid);
    if (!cfg) return PREFIX + `session "${sid}" is not under the review hold; its tasks never start.`;
    if (fs.realpathSync(orch.deps.workspaceRoot()) !== cfg.workspace) return PREFIX + "the session workspace differs from the configured one.";
    const k = cfg.chain.indexOf(task2.id);
    if (k < 0) return PREFIX + `task "${task2.id}" is not in the reviewed chain; it never starts.`;
    if (task2.status !== "pending" && task2.status !== "approved") return PREFIX + `task "${task2.id}" is ${task2.status}, not unstarted; a start needs a fresh review.`;
    if (cfg.chain.some((id2) => orch.attempts.has(id2))) return PREFIX + "another task of the reviewed chain is live.";
    if (k === 0) {
      if (bootstrapped.has(sid) || orch.attempts.latestAttempt(task2) > 0) return PREFIX + `task "${task2.id}" already ran once; a re-run is not allowed under the review hold.`;
      if (take) bootstrapped.add(sid);
      return null;
    }
    const prev = orch.store.get(cfg.chain[k - 1]);
    if (!prev || prev.status !== "completed") return PREFIX + `task "${task2.id}" waits for "${cfg.chain[k - 1]}" to complete successfully and for an operator ACCEPT.`;
    const ctx = contextOf(orch, sid, cfg, k);
    const found = findAccept(ctx);
    if (!found) {
      const request = path.join(config.dir, `request-${safe(sid)}-${safe(task2.id)}.json`);
      writeAtomic(request, JSON.stringify({ ...ctx.signed, taskBody: ctx.taskBody }, null, 2) + "\n");
      return PREFIX + `task "${task2.id}" waits for an operator ACCEPT signed for this exact context (request: ${request}).`;
    }
    if (take) {
      consumed.add(found.sigKey);
      consumed.add("nonce:" + found.nonce);
      try {
        fs.renameSync(path.join(config.dir, found.name), path.join(config.dir, `consumed-${instance.slice(0, 12)}-${found.name}`));
      } catch {
      }
    }
    return null;
  }
  return {
    refusal(orch, task2) {
      try {
        return evaluate(orch, task2, false);
      } catch (err) {
        return PREFIX + `fail-closed: ${String(err && err.message || err)}`;
      }
    },
    consume(orch, taskId) {
      try {
        return evaluate(orch, orch.store.get(taskId), true);
      } catch (err) {
        return PREFIX + `fail-closed: ${String(err && err.message || err)}`;
      }
    }
  };
})();
// ---- end of virtuoso review hold POC block ----
