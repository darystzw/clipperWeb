// Drives the real page in jsdom against a live server. Usage: node ui_test.js <url-with-token> <video-path>
const {JSDOM, VirtualConsole} = require("jsdom");
const url = process.argv[2], video = process.argv[3];
const token = new URL(url).searchParams.get("t");
const errors = [];
const vc = new VirtualConsole();
vc.on("jsdomError", e => { if (!/Not implemented/.test(e.message)) errors.push("jsdomError: " + e.message); });
vc.on("error", (...a) => errors.push("console.error: " + a.join(" ")));
const sleep = ms => new Promise(r => setTimeout(r, ms));
let DOC = null;
(async () => {
  const dom = await JSDOM.fromURL(url, {runScripts: "dangerously", pretendToBeVisual: true, virtualConsole: vc,
    beforeParse(w) { w.fetch = (u, o) => fetch(new URL(u, url).toString(), o); w.confirm = () => true; }});
  const {window} = dom, {document} = window; DOC = document;
  window.addEventListener("error", e => errors.push("window error: " + e.message));
  window.addEventListener("unhandledrejection", e => errors.push("unhandled rejection: " + e.reason));
  async function waitFor(fn, msg, t = 10000) {
    const end = Date.now() + t;
    while (Date.now() < end) { try { const v = fn(); if (v) return v; } catch (e) {} await sleep(40); }
    throw new Error("timeout waiting for: " + msg + "\n--- page text ---\n" + document.querySelector("main").textContent.slice(0, 1500));
  }
  const text = () => document.querySelector("main").textContent;
  const click = el => { if (!el) throw new Error("nothing to click"); el.dispatchEvent(new window.MouseEvent("click", {bubbles: true})); };
  const nav = n => click([...document.querySelectorAll("nav a")].find(a => a.textContent.startsWith(n)));
  const btn = t => [...document.querySelectorAll("button")].find(b => b.textContent.trim() === t);
  const ev = (el, type) => el.dispatchEvent(new window.Event(type, {bubbles: true}));
  const setv = (el, v) => { el.value = v; ev(el, "input"); ev(el, "change"); };
  const api = (p, o) => fetch(new URL(p + (p.includes("?") ? "&" : "?") + "t=" + token, url), o).then(r => r.json());
  const card = t => [...document.querySelectorAll(".card")].reverse().find(c => c.textContent.includes(t));
  const step = n => console.log("ok ui:", n);

  // ---- dashboard
  await waitFor(() => document.querySelectorAll(".stat").length === 5, "5 stat cards");
  if (!text().includes("waiting for review")) throw new Error("no review stat");
  await waitFor(() => document.querySelector("nav .count") && document.querySelector("nav .count").textContent === "2", "pending badge = 2");
  step("dashboard shows stats and the pending-review badge");

  // ---- accounts: add, edit
  nav("Accounts");
  await waitFor(() => text().includes("Add an account"), "accounts view");
  const sel = document.querySelector("select"); sel.value = "dryrun"; ev(sel, "change");
  setv([...document.querySelectorAll("input")].find(i => i.placeholder === "e.g. main-channel"), "ui-account");
  click(btn("Add account"));
  await waitFor(() => card("dryrun-ui-account"), "new account card");
  const per = card("dryrun-ui-account").querySelector('input[type=number]');
  setv(per, "4");
  await waitFor(async () => true, "tick");
  await waitFor(() => { return globalThis.__p4; }, "x", 1).catch(() => {});
  for (let i = 0; i < 50; i++) { const a = (await api("/api/accounts")).accounts.find(x => x.id === "dryrun-ui-account"); if (a && a.posts_per_day === 4) break; await sleep(60); if (i === 49) throw new Error("posts/day not saved"); }
  step("add an account and edit its posts per day");

  // ---- accounts: X connect panel
  nav("Accounts");
  await waitFor(() => card("x-ui"), "x account card");
  click([...card("x-ui").querySelectorAll("button")].find(b => b.textContent === "Connect…"));
  await waitFor(() => text().includes("Step 1: app credentials"), "credentials step");
  const panel = card("x-ui");
  const ins = [...panel.querySelectorAll("input[type=text]")].filter(i => !i.placeholder.startsWith("all") && i.placeholder !== "default");
  const [cid, csec, redir] = ins.slice(-3);
  setv(cid, "client-id-1"); setv(csec, ""); setv(redir, "https://example.test/cb");
  click(btn("Save app credentials"));
  await waitFor(() => card("x-ui") && !card("x-ui").textContent.includes("Step 1"), "re-render after save");
  click([...card("x-ui").querySelectorAll("button")].find(b => b.textContent === "Connect…"));
  await waitFor(() => btn("Get login link"), "login link button");
  click(btn("Get login link"));
  await waitFor(() => document.querySelector('a[href^="https://x.com/i/oauth2/authorize"]'), "authorize link");
  step("X connect: save credentials, get a login link");

  // ---- settings
  nav("Settings");
  await waitFor(() => text().includes("Detection threshold"), "settings view");
  const thr = [...document.querySelectorAll("label")].find(l => l.textContent === "Detection threshold").nextSibling;
  setv(thr, "99"); click(btn("Save settings"));
  await waitFor(() => document.querySelector(".err") && /between/.test(document.querySelector(".err").textContent), "validation error shown");
  setv(thr, "3.7"); click(btn("Save settings"));
  for (let i = 0; i < 50; i++) { const s = await api("/api/settings"); if (s.values.threshold === 3.7) break; await sleep(60); if (i === 49) throw new Error("settings not saved"); }
  step("settings: validation error shown, valid value saved");

  // ---- new job: bad input then a real job
  nav("New job");
  await waitFor(() => text().includes("What do you want to clip?"), "new job view");
  click(btn("Live stream (clip while it runs)"));
  await waitFor(() => text().includes("Twitch chat channel"), "live-only fields");
  click(btn("Video or old stream"));
  const srcIn = [...document.querySelectorAll("input")].find(i => (i.placeholder || "").startsWith("https://… or"));
  setv(srcIn, "/definitely/not/here.mp4"); click(btn("Start"));
  await waitFor(() => /isn’t a link/.test(document.querySelector("#toast").textContent), "error toast");
  setv(srcIn, video); click(btn("Start"));
  await waitFor(() => text().includes("Jobs") && card("Video " + video.slice(0, 20)), "job card on dashboard");
  await waitFor(() => /finished/.test(card("Video " + video.slice(0, 20)).textContent), "job finished", 60000);
  step("new job: bad input rejected, valid job runs and finishes");

  // ---- review
  nav("Review");
  await waitFor(() => text().includes("1 of 2"), "two pending clips");
  const v = document.querySelector("video"); if (!v || !/\/video\/\d+/.test(v.getAttribute("src"))) throw new Error("no video element");
  click(btn("Approve"));
  await waitFor(() => text().includes("1 of 1"), "after approve");
  await waitFor(() => document.querySelector("nav .count").textContent === "1", "badge = 1");
  document.dispatchEvent(new window.KeyboardEvent("keydown", {key: "r", bubbles: true}));
  await waitFor(() => text().includes("Nothing pending"), "after keyboard reject");
  const cl = await api("/api/clips?review=all");
  const st = Object.fromEntries(["approved", "rejected", "pending"].map(k => [k, cl.filter(c => c.review === k).length]));
  if (st.approved !== 1 || st.rejected !== 1 || st.pending !== 0) throw new Error("unexpected review state " + JSON.stringify(st));
  step("review: approve by button, reject by keyboard, counts update");

  // ---- posting
  nav("Posting");
  await waitFor(() => text().includes("Posting worker") && text().includes("dryrun-ui-account"), "posting view");
  click(btn("Start posting"));
  await waitFor(() => btn("Stop posting"), "worker running");
  click(btn("Stop posting"));
  await waitFor(() => btn("Start posting"), "worker stopped");
  step("posting: plan shown, worker starts and stops");

  if (errors.length) throw new Error("page errors:\n" + errors.join("\n"));
  console.log("UI OK");
  process.exit(0);
})().catch(e => { console.error("UI TEST FAILED:", e.message, e.stack ? e.stack.split("\n").slice(1, 3).join("\n") : ""); if (DOC) console.error("--- page text ---\n" + DOC.querySelector("main").textContent.slice(0, 1200)); if (errors.length) console.error(errors.join("\n")); process.exit(1); });
