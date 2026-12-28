// pnpm install from a lock whose tarballs are store paths (pnpm-lock.nix, `installer`).
//
//   pnpm-install.mjs LOCK [pnpm install's arguments]
//
// LOCK is pnpm2nix's rewrite of a lock, as JSON: every package's resolution is
// `file:<store path>`. pnpm 11.29 refuses that shape for a package from a registry, and
// no setting turns the check off. A tarball at an http URL is a shape it takes, so this
// serves the lock's own store paths on the loopback for the length of the install. Nix
// has already checked each one against the original lock's hash; pnpm gets a hash of the
// file as it is, since a git dependency's tarball is made here and has none in the lock.
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { createReadStream, existsSync, readFileSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";

const [lockFile, ...args] = process.argv.slice(2);
const lock = JSON.parse(readFileSync(lockFile, "utf8"));
const served = new Set();

const server = createServer((req, res) => {
  const file = decodeURIComponent(req.url);
  if (!served.has(file)) {
    console.error(`pnpm-install: asked for ${req.url}, which the lock does not name`);
    res.writeHead(404).end();
    return;
  }
  res.writeHead(200, { "content-type": "application/octet-stream" });
  createReadStream(file).pipe(res);
});

server.listen(0, "127.0.0.1", () => {
  const base = `http://127.0.0.1:${server.address().port}`;
  for (const pkg of Object.values(lock.packages ?? {})) {
    const file = pkg.resolution?.tarball?.replace(/^file:/, "");
    if (!file) continue;
    served.add(file);
    const hash = createHash("sha512").update(readFileSync(file)).digest("base64");
    pkg.resolution = { integrity: `sha512-${hash}`, tarball: base + encodeURI(file) };
  }
  writeFileSync("pnpm-lock.yaml", JSON.stringify(lock));

  const env = { ...process.env, no_proxy: "127.0.0.1", NO_PROXY: "127.0.0.1" };
  const pnpm = spawn("pnpm", ["install", "--frozen-lockfile", ...args], { stdio: "inherit", env });
  pnpm.on("error", (e) => {
    console.error(`pnpm-install: ${e.message}`);
    process.exit(1);
  });
  pnpm.on("exit", (code) => {
    // The port is another one each time; what pnpm keeps of the lock must not differ by it.
    for (const kept of ["pnpm-lock.yaml", "node_modules/.pnpm/lock.yaml"]) {
      if (existsSync(kept))
        writeFileSync(kept, readFileSync(kept, "utf8").replaceAll(`${base}/`, "file:/"));
    }
    process.exit(code ?? 1);
  });
});
