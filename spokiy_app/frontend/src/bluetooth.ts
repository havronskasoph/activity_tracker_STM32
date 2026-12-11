import { parsePrediction, parseSteps, type Prediction } from "./predictions.ts";

// Minimal Web Bluetooth types used here; the DOM library does not include them.
export interface BluetoothCharacteristic extends EventTarget {
  value?: DataView;
  readValue?(): Promise<DataView>;
  startNotifications(): Promise<BluetoothCharacteristic>;
  stopNotifications(): Promise<BluetoothCharacteristic>;
}
export interface BluetoothService {
  getCharacteristic(uuid: string): Promise<BluetoothCharacteristic>;
}
export interface BluetoothDevice extends EventTarget {
  id: string;
  name?: string;
  gatt?: { connected: boolean; connect(): Promise<unknown>; disconnect(): void; getPrimaryService(uuid: string): Promise<BluetoothService> };
}
export interface Bluetooth {
  requestDevice(options: {
    acceptAllDevices: true;
    optionalServices: string[];
  }): Promise<BluetoothDevice>;
}

export async function pairDevice(
  bluetooth: Bluetooth | undefined,
  service?: string,
): Promise<BluetoothDevice> {
  if (!bluetooth)
    throw new Error(
      "Bluetooth is unavailable. Open this app in Chrome or Edge on localhost or HTTPS.",
    );
  // Keep requestDevice before any await: the browser requires a user gesture.
  const device = await bluetooth.requestDevice({
    acceptAllDevices: true,
    optionalServices: service ? [service] : [],
  });
  if (!device.gatt)
    throw new Error("This device does not offer a Bluetooth Low Energy GATT connection.");
  try {
    await device.gatt.connect();
    if (!device.gatt.connected)
      throw new Error("The Bluetooth device disconnected. Please try again.");
    return device;
  } catch (error) {
    device.gatt.disconnect();
    throw error;
  }
}

// The firmware ends each line with a bare "\n", not CRLF — decoded from the
// board: 0x3120302e38333520323336383235 0A is "1 0.835 236825\n". Lines are
// split across notifications of at most 18 bytes (HAR_BLE_CHUNK_SIZE), so a
// short prediction arrives whole but a long one does not: once the tick passes
// 10 digits the line is 19 bytes and comes in two. Payloads are therefore
// accumulated until a "\n" arrives. See firmware/BLE_SETUP.md.
// Windows answers a GATT operation issued too soon after the connection with
// "Connection already in progress" / "Operation already in progress". It is a
// race, not a refusal: the WinRT session is still settling while Chrome already
// hands the request over. Retrying a few times costs nothing and removes a
// failure that looked like a security problem but is not one.
const TRANSIENT = /already in progress|gatt operation in progress|device is busy/i;

const describe = (e: unknown) =>
  e instanceof Error ? `${e.name}: ${e.message}` : String(e);

async function retrying<T>(run: () => Promise<T>, attempts = 4, stepMs = 350): Promise<T> {
  let last: unknown;
  for (let i = 0; i < attempts; i += 1) {
    try {
      return await run();
    } catch (error) {
      last = error;
      if (!TRANSIENT.test(describe(error))) throw error;
      await new Promise((done) => setTimeout(done, stepMs * (i + 1)));
    }
  }
  throw last;
}

export async function subscribePredictions(
  device: BluetoothDevice,
  serviceUuid: string,
  characteristicUuid: string,
  onPrediction: (prediction: Prediction) => void,
  // Прошивка надсилає рядок крокоміра замість передбачення, тим самим
  // каналом. Необов'язковий, щоб того, кому кроки не потрібні, не змушувати
  // їх обробляти.
  onSteps?: (total: number) => void,
): Promise<() => void> {
  if (!serviceUuid || !characteristicUuid)
    throw new Error("Set both VITE_BLE_SERVICE_UUID and VITE_BLE_CHARACTERISTIC_UUID to receive predictions.");
  if (!device.gatt?.connected) throw new Error("Bluetooth device is not connected.");
  const service = await device.gatt.getPrimaryService(serviceUuid);
  const characteristic = await service.getCharacteristic(characteristicUuid);
  // The board only serves this characteristic over an encrypted link, so the
  // read is here to make the system pair before notifications are turned on.
  //
  // A failed read is NOT fatal on its own. Browsers differ in what they allow:
  // on Windows the pairing is done by the operating system and Chrome may
  // refuse the read while still delivering notifications. Aborting here would
  // throw away a connection that works. The error is kept and only reported if
  // the subscription fails too — and then it is reported verbatim, because
  // replacing it with a guess about pairing hides the real cause.
  let readError = "";
  try {
    if (characteristic.readValue) await retrying(() => characteristic.readValue!());
  } catch (cause) {
    readError = describe(cause);
  }
  const decoder = new TextDecoder();
  let pending = "";
  const listener = () => {
    if (!characteristic.value) return;
    pending += decoder.decode(characteristic.value, { stream: true });
    const lines = pending.split("\n");
    pending = lines.pop() || "";
    if (pending.length > 512) pending = "";
    for (const line of lines) {
      const prediction = parsePrediction(line);
      if (prediction) {
        onPrediction(prediction);
        continue;
      }
      const steps = parseSteps(line);
      if (steps !== null) onSteps?.(steps);
    }
  };
  characteristic.addEventListener("characteristicvaluechanged", listener);
  try {
    await retrying(() => characteristic.startNotifications());
  } catch (error) {
    characteristic.removeEventListener("characteristicvaluechanged", listener);
    const subscribeError = describe(error);
    const both = [readError, subscribeError].filter(Boolean).join(" / ");
    // The board serves this characteristic only over an encrypted link, and on
    // Windows the browser cannot start pairing itself — the operating system
    // has to do it. "Not paired" therefore means a missing system bond, not a
    // broken board, and the user needs the system step, not a retry.
    throw new Error(
      /not paired|insufficient (authentication|encryption)|security/i.test(both)
        ? "The board allows this data only over an encrypted link, and the browser "
          + "cannot pair on its own. Open Windows Settings → Bluetooth, remove "
          + "“Spokiy” if it is listed, add it again with “Add device "
          + "→ Bluetooth”, and then connect here. "
          + `(${both})`
        : `Could not subscribe to the board (${both}).`,
    );
  }
  let stopped = false;
  return () => {
    if (stopped) return;
    stopped = true;
    characteristic.removeEventListener("characteristicvaluechanged", listener);
    void characteristic.stopNotifications().catch(() => {});
  };
}
