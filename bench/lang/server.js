// Minimal in-memory dispatch server (same wire protocol). Runs on node and bun.
const http = require("http"), crypto = require("crypto");
const port = +process.argv[2], token = process.argv[3];
const q = []; let head = 0, n = 0, done = 0;
http.createServer((req, res) => {
  const chunks = [];
  req.on("data", c => chunks.push(c));
  req.on("end", () => {
    const body = Buffer.concat(chunks);
    const mac = crypto.createHmac("sha256", token).update(`${req.headers["x-dh-ts"]}.${req.url}.`).update(body).digest("hex");
    let out = {}, code = 200;
    const sig = req.headers["x-dh-sig"] || "";
    if (mac.length !== sig.length || !crypto.timingSafeEqual(Buffer.from(mac), Buffer.from(sig))) { out = { error: "unauthorized" }; code = 401; }
    else {
      const b = JSON.parse(body);
      if (req.url === "/submit") for (const t of b.tasks) q.push({ id: "j." + (++n), kind: t.kind, payload: t.payload });
      else if (req.url === "/lease") out = { tasks: head < q.length ? [q[head++]] : [] };
      else if (req.url === "/complete") { done++; out = { accepted: true }; }
    }
    const data = JSON.stringify(out);
    res.writeHead(code, { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(data) });
    res.end(data);
  });
}).listen(port, "127.0.0.1");
