import test from "node:test";
import assert from "node:assert/strict";
import { parseSteps, parsePrediction } from "../src/predictions.ts";
import { readBaseline, writeBaseline, stepIncrement } from "../src/steps.ts";
import { subscribePredictions } from "../src/bluetooth.ts";

const memory = () => {
  const map = new Map();
  return { getItem: k => (map.has(k) ? map.get(k) : null), setItem: (k, v) => map.set(k, v), map };
};

test("parses the firmware step line and nothing else", () => {
  assert.equal(parseSteps("S 0"), 0);
  assert.equal(parseSteps("S 1234"), 1234);
  assert.equal(parseSteps("  S 42  "), 42);
  for (const bad of ["S", "S -1", "S 1.5", "S 1 2", "steps 5", "0 0.907 45200", "# pred t=1 class=Lying p=0.9", ""])
    assert.equal(parseSteps(bad), null, bad);
  // Рядок кроків не має виглядати як передбачення, інакше він пішов би не туди.
  assert.equal(parsePrediction("S 1234"), null);
});

test("the first reading is only a baseline, so nothing is counted twice", () => {
  const store = memory();
  const now = new Date("2026-12-11T10:00:00.000Z");
  // Плата вже накрутила 500 кроків до підключення. Опори немає -> у базу
  // не йде нічого, інакше при наступному підключенні ці 500 пішли б удруге.
  assert.equal(readBaseline("dev", store), null);
  assert.equal(stepIncrement(null, 500, "dev", now), null);
  writeBaseline("dev", 500, store);
  assert.equal(readBaseline("dev", store), 500);
});

test("counts the increment, not the counter", () => {
  const now = new Date("2026-12-11T10:00:11.000Z");
  const m = stepIncrement(500, 530, "dev", now);
  assert.equal(m.steps, 30);
  assert.equal(m.recordedAt, "2026-12-11T10:00:11.000Z");
  // sampleId стабільний: сервер глушить повтор через ON CONFLICT.
  assert.equal(m.sampleId, stepIncrement(500, 530, "dev", now).sampleId);
  // Інший пристрій — інший sampleId, інакше два трекери глушили б один одного.
  assert.notEqual(m.sampleId, stepIncrement(500, 530, "other", now).sampleId);
});

test("a board restart does not lose the steps after it", () => {
  const now = new Date("2026-12-11T10:05:00.000Z");
  // Лічильник поїхав назад: плату перезапустили, і 12 кроків на ньому — новi.
  assert.equal(stepIncrement(900, 12, "dev", now).steps, 12);
  // Нуль після перезапуску — приросту немає.
  assert.equal(stepIncrement(900, 0, "dev", now), null);
});

test("nothing to send when the counter has not moved, and junk is not treated as zero", () => {
  const now = new Date("2026-12-11T10:00:00.000Z");
  assert.equal(stepIncrement(530, 530, "dev", now), null);
  assert.equal(stepIncrement(0, -5, "dev", now), null);
  assert.equal(stepIncrement(0, 1.5, "dev", now), null);

  // Сміття у сховищі = немає опори. Якби воно читалося як 0, увесь лічильник
  // пішов би в базу як приріст, тобто подвійний залік.
  const store = memory();
  for (const junk of ["", "abc", "-3", "1e21", "NaN"]) {
    store.setItem("spokiy.steps.dev", junk);
    assert.equal(readBaseline("dev", store), null, junk);
  }
});

test("the reader routes step lines to steps and predictions to predictions", async () => {
  const characteristic = new EventTarget();
  characteristic.startNotifications = async () => characteristic;
  characteristic.stopNotifications = async () => characteristic;
  characteristic.readValue = async () => new DataView(new ArrayBuffer(0));
  const device = { gatt: { connected: true, async getPrimaryService() {
    return { async getCharacteristic() { return characteristic; } };
  } } };
  const preds = [], steps = [];
  const stop = await subscribePredictions(device, "svc", "chr",
    p => preds.push(p), total => steps.push(total));
  const send = text => {
    characteristic.value = new DataView(new TextEncoder().encode(text).buffer);
    characteristic.dispatchEvent(new Event("characteristicvaluechanged"));
  };
  send("1 0.835 48413\n");
  send("S 1234\n");
  send("# rate=27 Hz\n");
  assert.deepEqual(steps, [1234]);
  assert.equal(preds.length, 1);
  assert.equal(preds[0].activity, "Stationary");
  stop();
});

test("a reader without a step callback still works", async () => {
  const characteristic = new EventTarget();
  characteristic.startNotifications = async () => characteristic;
  characteristic.stopNotifications = async () => characteristic;
  const device = { gatt: { connected: true, async getPrimaryService() {
    return { async getCharacteristic() { return characteristic; } };
  } } };
  const preds = [];
  const stop = await subscribePredictions(device, "svc", "chr", p => preds.push(p));
  characteristic.value = new DataView(new TextEncoder().encode("S 7\n").buffer);
  characteristic.dispatchEvent(new Event("characteristicvaluechanged"));
  assert.equal(preds.length, 0);
  stop();
});
