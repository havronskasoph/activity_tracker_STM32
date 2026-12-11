// Крокомір плати віддає НАКОПИЧЕНИЙ лічильник від моменту увімкнення
// ("S <кроки>" раз на ~10.8 с), а сервер чекає ПРИРІСТ: у нього поле steps
// описане як "step increment" і сумується по вікну часу. Перетворення тут.
//
// Навіщо пам'ять між підключеннями. Якщо після перепідключення взяти
// лічильник за приріст, у базу піде вся сума вдруге, і денний підсумок
// роздується. Тому останній побачений лічильник зберігається на кожен
// пристрій і переживає перезавантаження сторінки.
//
// СВІДОМИЙ КОМПРОМІС. Коли збереженого значення немає (перше підключення або
// очищене сховище), перше читання стає ЛИШЕ опорною точкою й у базу не йде.
// Так губляться кроки, накручені до першого читання, зате вже залічені
// ніколи не подвоюються. Втратити трохи кроків краще, ніж показати людині
// неправдиво великий день.
import type { Measurement } from "./api";

const key = (deviceId: string) => `spokiy.steps.${deviceId}`;

type Store = Pick<Storage, "getItem" | "setItem">;

export function readBaseline(deviceId: string, store: Store): number | null {
  const raw = store.getItem(key(deviceId));
  // Сміття у сховищі трактуємо як відсутність опори, а не як нуль: нуль
  // означав би «усе, що на лічильнику, — новеньке», тобто подвійний залік.
  // Перевірка саме рядком, а не через Number(): Number("") дає 0, і порожнє
  // значення пройшло б як опора-нуль. Тест на це є.
  if (raw === null || !/^\d+$/.test(raw.trim())) return null;
  const value = Number(raw.trim());
  return Number.isSafeInteger(value) ? value : null;
}

export function writeBaseline(deviceId: string, total: number, store: Store): void {
  store.setItem(key(deviceId), String(total));
}

// null означає «приросту для сервера немає»: або це опорне читання, або
// лічильник не зрушив.
export function stepIncrement(
  previous: number | null,
  total: number,
  deviceId: string,
  now: Date,
): Measurement | null {
  if (!Number.isSafeInteger(total) || total < 0) return null;
  if (previous === null) return null;
  // Лічильник поїхав назад — плату перезапустили, і він рахує з нуля, тож
  // новими є всі кроки на ньому.
  const steps = total < previous ? total : total - previous;
  if (steps <= 0) return null;
  // sampleId мусить бути стабільним: сервер глушить повтори через
  // ON CONFLICT(device_id, sample_id), тому при повторі того самого об'єкта
  // другого запису не буде.
  return {
    sampleId: `${deviceId}:${now.toISOString()}:${total}`,
    recordedAt: now.toISOString(),
    steps,
  };
}
