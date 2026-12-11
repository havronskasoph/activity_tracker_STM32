import test from "node:test";
import assert from "node:assert/strict";
import { once } from "node:events";
import { spawn } from "node:child_process";
import { createServer as netServer } from "node:net";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { existsSync } from "node:fs";
import { createServer, preview } from "vite";
import { parseSteps } from "../src/predictions.ts";
import { stepIncrement } from "../src/steps.ts";

// Інтерпретатор бекенда: явна змінна, інакше venv самого бекенда, інакше
// системний python. Без цього тест падав на машині, де python не в PATH, і
// виглядало це як поломка проксі, хоча проксі тут ні до чого.
function backendPython() {
  if (process.env.SPOKIY_PYTHON) return process.env.SPOKIY_PYTHON;
  const root = new URL("../../backend/.venv/", import.meta.url);
  for (const rel of ["Scripts/python.exe", "bin/python3", "bin/python"]) {
    const candidate = fileURLToPath(new URL(rel, root));
    if (existsSync(candidate)) return candidate;
  }
  return "python";
}

// На Windows uvicorn відпускає файл бази не одразу після kill, і rm падає з
// EBUSY уже ПІСЛЯ того, як усі перевірки пройшли — тест виглядав проваленим
// через прибирання. Пробуємо кілька разів, а як не вийшло — лишаємо файл у
// тимчасовій теці: це не причина валити тест.
async function removeQuietly(directory) {
  for (let attempt = 0; attempt < 20; attempt++) {
    try {
      await rm(directory, { recursive: true, force: true });
      return;
    } catch {
      await new Promise(resolve => setTimeout(resolve, 100));
    }
  }
}

// Exercise the real Vite config: cookies and /api requests must work through
// the same frontend origin in development and production preview.
test("frontend dev and preview proxy authenticated API requests", async () => {
  const socket = netServer();
  socket.listen(0, "127.0.0.1");
  await once(socket, "listening");
  const port = socket.address().port;
  await new Promise(resolve => socket.close(resolve));
  const directory = await mkdtemp(join(tmpdir(), "spokiy-proxy-"));
  const backend = spawn(backendPython(), ["-m", "uvicorn", "server:create_app", "--factory", "--host", "127.0.0.1", "--port", String(port)], {
    cwd: fileURLToPath(new URL("../../backend/", import.meta.url)),
    env: { ...process.env, DATABASE_PATH: join(directory, "test.sqlite") }, stdio: "ignore"
  });
  const oldTarget = process.env.API_PROXY_TARGET;
  process.env.API_PROXY_TARGET = `http://127.0.0.1:${port}`;
  let ready = false;
  for (let i = 0; i < 100; i++) {
    try { if ((await fetch(`${process.env.API_PROXY_TARGET}/api/health`)).ok) { ready = true; break; } } catch {}
    if (backend.exitCode !== null) break;
    await new Promise(resolve => setTimeout(resolve, 100));
  }
  if (!ready) { backend.kill(); await removeQuietly(directory); throw new Error(`FastAPI backend did not start with ${backendPython()}; install backend requirements or set SPOKIY_PYTHON`); }
  const root = fileURLToPath(new URL("../", import.meta.url));
  let dev;
  let built;
  try {
    dev = await createServer({ root, server: { host: "127.0.0.1", port: 0 } });
    await dev.listen();
    built = await preview({ root, preview: { host: "127.0.0.1", port: 0 } });
    for (const [index, server] of [dev.httpServer, built.httpServer].entries()) {
      const base = `http://127.0.0.1:${server.address().port}`;
      const request = (path, method = "GET", body, cookie) =>
        fetch(base + "/api" + path, {
          method,
          headers: {
            Origin: "http://localhost:8443",
            ...(body ? { "Content-Type": "application/json" } : {}),
            ...(cookie ? { Cookie: cookie } : {}),
          },
          body: body ? JSON.stringify(body) : undefined,
        });
      assert.equal((await request("/health")).status, 200);
      const registration = await request("/auth/register", "POST", {
        email: `proxy${index}@example.com`,
        password: "a-long-test-password",
      });
      assert.equal(registration.status, 201);
      const cookie = registration.headers.get("set-cookie").split(";")[0];
      assert.match(registration.headers.get("set-cookie"), /HttpOnly/);
      assert.equal((await request("/auth/me", "GET", undefined, cookie)).status, 200);
      const save = await request(
        "/profile",
        "PATCH",
        { firstName: "Proxy", dailyStepGoal: 9000 },
        cookie,
      );
      assert.equal(save.status, 200);
      const profile = await (await request("/profile", "GET", undefined, cookie)).json();
      assert.equal(profile.profile.firstName, "Proxy");
      assert.equal(profile.profile.dailyStepGoal, 9000);
      const device = await (
        await request("/devices", "POST", { identifier: "stm32", name: "Tracker" }, cookie)
      ).json();
      const now = new Date();
      const from = new Date(now);
      from.setHours(0, 0, 0, 0);
      const upload = await request(
        `/devices/${device.device.id}/measurements`,
        "POST",
        { measurements: [{ sampleId: "boot:1", recordedAt: now.toISOString(), steps: 42 }] },
        cookie,
      );
      assert.equal(upload.status, 200);

      // Повний ланцюг крокоміра, як на платі: прошивка надсилає НАКОПИЧЕНИЙ
      // лічильник ("S <кроки>"), а сервер приймає ПРИРІСТ. Перше читання лише
      // опорне, інакше при перепідключенні вся сума пішла б удруге.
      assert.equal(parseSteps("S 1200"), 1200);
      assert.equal(stepIncrement(null, parseSteps("S 1200"), device.device.id, now), null);
      const increment = stepIncrement(1200, parseSteps("S 1230"), device.device.id, now);
      assert.equal(increment.steps, 30);
      const stepsUpload = await request(
        `/devices/${device.device.id}/measurements`, "POST", { measurements: [increment] }, cookie);
      assert.equal(stepsUpload.status, 200);
      // І захист від подвійного заліку: та сама вимірка вдруге не додає нічого.
      const repeat = await (await request(
        `/devices/${device.device.id}/measurements`, "POST", { measurements: [increment] }, cookie)).json();
      assert.equal(repeat.inserted, 0);
      assert.equal(repeat.duplicates, 1);

      const range = `?from=${encodeURIComponent(from.toISOString())}&to=${encodeURIComponent(new Date(Date.now() + 1000).toISOString())}`;
      const summary = await (
        await request("/activity/summary" + range, "GET", undefined, cookie)
      ).json();
      assert.equal(summary.steps, 72);   // 42 вручну + 30 з крокоміра
      assert.equal((await request("/auth/logout", "POST", {}, cookie)).status, 200);
      assert.equal((await request("/auth/me", "GET", undefined, cookie)).status, 401);
    }
  } finally {
    if (dev) await dev.close();
    if (built) await new Promise((resolve) => built.httpServer.close(resolve));
    if (backend.exitCode === null) { backend.kill(); await once(backend, "exit"); }
    await removeQuietly(directory);
    if (oldTarget === undefined) delete process.env.API_PROXY_TARGET;
    else process.env.API_PROXY_TARGET = oldTarget;
  }
});
