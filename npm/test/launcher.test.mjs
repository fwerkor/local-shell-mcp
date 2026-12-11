import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { copyFile, mkdir, mkdtemp, rm, stat, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import test from "node:test";

const root = dirname(dirname(fileURLToPath(import.meta.url)));
const launcher = join(root, "bin", "local-shell-mcp.js");

test("launcher passes arguments to an explicitly configured executable", () => {
  const result = spawnSync(process.execPath, [launcher, "--version"], {
    encoding: "utf8",
    env: { ...process.env, LOCAL_SHELL_MCP_BINARY: process.execPath }
  });
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, new RegExp(`^v${process.versions.node.replaceAll(".", "\\.")}`));
});

test("launcher installs into a cache on another filesystem", {
  skip: process.platform !== "linux" || !["x64", "arm64"].includes(process.arch)
}, async (t) => {
  const sharedMemory = await stat("/dev/shm").catch(() => null);
  if (!sharedMemory || sharedMemory.dev === (await stat(tmpdir())).dev) {
    return t.skip("requires two filesystems");
  }

  const scratch = await mkdtemp(join(tmpdir(), "launcher-test-"));
  t.after(() => rm(scratch, { recursive: true, force: true }));
  const bin = join(scratch, "bin");
  await mkdir(bin);
  const entry = join(bin, "local-shell-mcp.js");
  await copyFile(launcher, entry);
  await writeFile(join(scratch, "package.json"), JSON.stringify({
    type: "module", version: "1.0.0", localShellMcp: { releaseTag: "v1.0.0" }
  }));

  const preload = join(scratch, "release.cjs");
  await writeFile(preload, [
    'const binary = "#!/bin/sh\\necho launcher-ready\\n";',
    'const hash = require("node:crypto").createHash("sha256").update(binary).digest("hex");',
    'const name = "local-shell-mcp-linux-" + (process.arch === "x64" ? "x86_64" : "aarch64");',
    'global.fetch = async url => new Response(url.endsWith("/SHA256SUMS") ? hash + "  " + name : binary);'
  ].join("\n"));
  const result = spawnSync(process.execPath, ["--require", preload, entry], {
    encoding: "utf8",
    env: { ...process.env, TMPDIR: "/dev/shm", LOCAL_SHELL_MCP_BINARY: "", LOCAL_SHELL_MCP_NPM_CACHE: join(scratch, "cache") }
  });
  assert.equal(result.status, 0, result.stderr);
  assert.equal(result.stdout.trim(), "launcher-ready");
});
