"""Офлайн-перевірка калібрування орієнтації: чи не псує воно метрику моделі.

Питання, на яке відповідає цей крок
-----------------------------------
`Core/Src/har_calib.c` повертає вхід так, щоб виміряний напрямок гравітації
збігся з еталонним. Еталон — нормований HAR_NORM_MEAN[0:3], тобто середній
вектор акселерометра НАВЧАЛЬНИХ даних. Але модель навчена на НЕвирівняних
вікнах, тому поправка зсуває розподіл входу відносно того, що модель бачила.
На платі видно лише, що поправка стабільна (розкид нахилу 0.046 градуса за
чотири прогони) — а не те, що від неї класифікація не гіршає.

Тут та сама математика застосовується офлайн до тестових суб'єктів (12, 14,
15) і macro-F1 міряється до і після. TensorFlow не потрібен: прямий прохід
моделі бере stign_numpy.py.

Що саме відтворюється з прошивки, рядок у рядок
-----------------------------------------------
* еталон `down_ref` = unit(HAR_NORM_MEAN[0:3])        — har_calib_init()
* предикат нерухомості: СКВ по найгіршій осі акселерометра <= 0.03 g,
  | |середнє a| - 1 g | <= 0.08 g, середнє |omega| за вікно <= 5 град/с,
  вікно 55 відліків                                   — window_is_still()
* поворот Родріга найкоротшим шляхом                  — rotation_between()
* зсув гіроскопа знімається В СЕНСОРНІЙ системі, до повороту — har_calib_apply()
Пороги й еталон не дублюються константами: вони читаються з заголовків
прошивки, тож розбіжність між скриптом і платою неможлива.

Нерухоме вікно шукається у сирих (нефільтрованих) вікнах — на платі
har_calib_push() теж отримує сирий відлік, а не вихід ФНЧ.

Про вибір пози калібрування
---------------------------
Прошивка калібрується одразу після натискання кнопки, тобто людина стоїть
нерухомо. У датасеті нерухомі вікна бувають і в класі Lying, а лежачи
гравітація дивиться зовсім в інший бік — поправка з такого вікна не має
нічого спільного з тим, що зробить плата на руці. Тому основний варіант —
`still_stationary`: нерухоме вікно шукається серед вікон класу Stationary.
Мітка тут не підглядає відповідь, а заміняє гарантію протоколу («кнопку
натискають стоячи»). Для повноти рахується й `still_any` — зовсім без міток.

Оцінювачі гравітації
--------------------
* `first`  — перше знайдене нерухоме вікно: рівно те, що робить плата.
* `median` — покоординатна медіана за всіма нерухомими вікнами суб'єкта,
  потім нормування: стеля того, що калібрування може дати в принципі.
Поворот на суб'єкта один, як і на платі один на сеанс, тому відносна
різниця між позами (зокрема Lying проти Stationary) зберігається.

Запуск:
    python -m validation.scripts.calib_offline
Результат: validation/results/05b_calib_offline.json
"""
from __future__ import annotations

import json
import re

import numpy as np

from . import config as C
from . import datasets, metrics
from .stign_numpy import load_model, normalize, predict_proba

STATIONARY = C.CLASS_NAMES.index("Stationary")


# ── константи з прошивки, щоб не розійтися з платою ──────────────────────────
def firmware_constants() -> dict:
    """Пороги з har_calib.h і еталонне середнє з har_model_config.h."""
    calib_h = (C.FIRMWARE_HEADER.parent / "har_calib.h").read_text(encoding="utf-8")
    model_h = C.FIRMWARE_HEADER.read_text(encoding="utf-8")

    def define(text: str, name: str) -> str:
        m = re.search(rf"^#define\s+{name}\s+(.+?)\s*(?:/\*.*)?$", text, re.M)
        if not m:
            raise ValueError(f"у заголовку немає #define {name}")
        return m.group(1).strip()

    def number(text: str, name: str) -> float:
        return float(define(text, name).rstrip("fu"))

    def vector(text: str, name: str) -> np.ndarray:
        body = define(text, name)
        vals = re.findall(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", body.strip("{} "))
        return np.asarray([float(v) for v in vals], dtype=np.float64)

    return {
        "acc_std_g": number(calib_h, "HAR_CALIB_ACC_STD_G"),
        "acc_norm_g": number(calib_h, "HAR_CALIB_ACC_NORM_G"),
        "gyr_mean_dps": number(calib_h, "HAR_CALIB_GYR_MEAN_DPS"),
        "window_samples": int(number(model_h, "HAR_WINDOW_SAMPLES")),
        "norm_mean": vector(model_h, "HAR_NORM_MEAN"),
        "norm_std": vector(model_h, "HAR_NORM_STD"),
    }


# ── математика, перенесена з har_calib.c ─────────────────────────────────────
def unit3(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return v / n if n > 1e-6 else np.asarray([0.0, 0.0, 1.0])


def rotation_between(u: np.ndarray, v: np.ndarray) -> np.ndarray:
    """Поворот, що переводить одиничний u в одиничний v. Формула як у прошивці."""
    c = float(np.dot(u, v))
    w = np.cross(u, v)
    s = float(np.linalg.norm(w))
    if s < 1e-6:
        return np.eye(3)
    k = w / s
    t = 1.0 - c
    return np.asarray([
        [c + t * k[0] * k[0], t * k[0] * k[1] - s * k[2], t * k[0] * k[2] + s * k[1]],
        [t * k[1] * k[0] + s * k[2], c + t * k[1] * k[1], t * k[1] * k[2] - s * k[0]],
        [t * k[2] * k[0] - s * k[1], t * k[2] * k[1] + s * k[0], c + t * k[2] * k[2]],
    ])


def still_mask(X: np.ndarray, fw: dict) -> np.ndarray:
    """Для кожного вікна (N,55,6) — чи воно нерухоме за предикатом прошивки."""
    acc, gyr = X[:, :, 0:3], X[:, :, 3:6]
    acc_mean = acc.mean(axis=1)
    # СКВ населення (ділення на n), як у window_is_still().
    acc_std_worst = acc.std(axis=1).max(axis=1)
    gyr_norm_mean = np.linalg.norm(gyr, axis=2).mean(axis=1)
    return ((acc_std_worst <= fw["acc_std_g"])
            & (np.abs(np.linalg.norm(acc_mean, axis=1) - 1.0) <= fw["acc_norm_g"])
            & (gyr_norm_mean <= fw["gyr_mean_dps"]))


def apply_correction(X: np.ndarray, rot: np.ndarray, gyro_bias: np.ndarray | None) -> np.ndarray:
    """Те саме, що har_calib_apply() на кожному рядку вікна.

    У прошивці sample[r] = sum_k rot[r][k] * a[k], тобто a_out = rot @ a.
    Для набору рядків це X @ rot.T. Зсув гіроскопа знімається ДО повороту.
    """
    out = np.empty_like(X)
    acc = X[..., 0:3]
    gyr = X[..., 3:6] if gyro_bias is None else X[..., 3:6] - gyro_bias
    out[..., 0:3] = acc @ rot.T
    out[..., 3:6] = gyr @ rot.T
    return out


# ── оцінка гравітації на суб'єкта ────────────────────────────────────────────
def subject_corrections(X: np.ndarray, y: np.ndarray, subject: np.ndarray,
                        down_ref: np.ndarray, fw: dict, stationary_only: bool) -> dict:
    """Повертає на кожного суб'єкта поворот, зсув гіроскопа і діагностику."""
    still = still_mask(X, fw)
    if stationary_only:
        still = still & (y == STATIONARY)

    out = {}
    for s in sorted(set(int(v) for v in subject)):
        mine = (subject == s)
        idx = np.flatnonzero(mine & still)
        entry: dict = {"n_windows": int(mine.sum()), "n_still": int(len(idx))}
        if len(idx) == 0:
            # Нерухомого вікна немає — на платі це HAR_CALIB_TIMEOUT: поправка
            # одинична, дані йдуть як є. Відтворюємо саме це, а не пропуск.
            entry["state"] = "timeout"
            out[s] = {**entry, "first": (np.eye(3), np.zeros(3), 0.0),
                      "median": (np.eye(3), np.zeros(3), 0.0)}
            continue
        entry["state"] = "ok"

        acc_means = X[idx, :, 0:3].mean(axis=1)
        gyr_means = X[idx, :, 3:6].mean(axis=1)
        dirs = acc_means / np.linalg.norm(acc_means, axis=1, keepdims=True)

        est = {}
        # `first` — перше нерухоме вікно в порядку рядків: аналог плати.
        est["first"] = (dirs[0], gyr_means[0])
        # `median` — покоординатна медіана напрямків, потім нормування.
        est["median"] = (unit3(np.median(dirs, axis=0)), np.median(gyr_means, axis=0))

        for tag, (down, gbias) in est.items():
            rot = rotation_between(down, down_ref)
            tilt = float(np.degrees(np.arccos(np.clip(np.dot(down, down_ref), -1.0, 1.0))))
            entry[tag] = (rot, np.asarray(gbias, np.float32), tilt)

        # Наскільки взагалі розходяться нерухомі вікна одного суб'єкта: якщо
        # розкид малий, то вибір між first і median не має значення.
        cos = np.clip(dirs @ est["median"][0], -1.0, 1.0)
        spread = np.degrees(np.arccos(cos))
        entry["still_spread_deg"] = {
            "median": float(np.median(spread)), "p90": float(np.percentile(spread, 90)),
            "max": float(spread.max()),
        }
        out[s] = entry
    return out


# ── основний крок ────────────────────────────────────────────────────────────
def step_calib_offline() -> dict:
    key = C.CHOSEN
    spec = C.MODELS[key]
    fw = firmware_constants()

    print("  завантаження датасету (передискретизація до 27.45 Гц) ...", flush=True)
    ds = datasets.load_for(key)
    mean, std = datasets.norm_stats(key, ds)
    w, _ = load_model(C.require(spec["dir"] / "model.keras", f"модель {spec['name']}"))

    # Еталон рахуємо з заголовка прошивки і зразу перевіряємо, що він не
    # розійшовся з нормалізацією, якою годується модель.
    delta_mean = float(np.abs(fw["norm_mean"] - mean).max())
    delta_std = float(np.abs(fw["norm_std"] - std).max())
    down_ref = unit3(fw["norm_mean"][0:3])

    X, y, subject = ds.test.X, ds.test.y, ds.test.subject
    print(f"  тестових вікон: {len(X)}, суб'єкти {sorted(set(int(v) for v in subject))}", flush=True)

    res: dict = {
        "status": "ok",
        "model": spec["name"],
        "test_subjects": sorted(set(int(v) for v in subject)),
        "firmware": {
            "acc_std_g": fw["acc_std_g"], "acc_norm_g": fw["acc_norm_g"],
            "gyr_mean_dps": fw["gyr_mean_dps"], "window_samples": fw["window_samples"],
            "down_ref": down_ref.tolist(),
            "norm_mean_vs_model_meta_max_abs": delta_mean,
            "norm_std_vs_model_meta_max_abs": delta_std,
        },
        "variants": {},
    }
    if fw["window_samples"] != ds.window_samples:
        raise ValueError(f"вікно прошивки {fw['window_samples']} != вікна датасету {ds.window_samples}")

    def evaluate(Xv: np.ndarray) -> dict:
        pred = predict_proba(normalize(Xv, mean, std), w).argmax(1)
        return metrics.compute(y, pred, subject)

    print("  базова лінія (без калібрування) ...", flush=True)
    base = evaluate(X)
    res["baseline"] = base

    for pose, stationary_only in (("still_stationary", True), ("still_any", False)):
        corr = subject_corrections(X, y, subject, down_ref, fw, stationary_only)
        pose_out: dict = {"per_subject": {}, "estimators": {}}
        for s, entry in corr.items():
            pose_out["per_subject"][str(s)] = {
                "n_windows": entry["n_windows"], "n_still": entry["n_still"],
                "state": entry["state"],
                "tilt_deg_first": entry["first"][2], "tilt_deg_median": entry["median"][2],
                "gyro_bias_dps_median": np.asarray(entry["median"][1]).round(4).tolist(),
                "still_spread_deg": entry.get("still_spread_deg"),
            }

        for est in ("first", "median"):
            for gyro in (False, True):
                Xc = X.copy()
                for s, entry in corr.items():
                    rot, gbias, _ = entry[est]
                    m = (subject == s)
                    Xc[m] = apply_correction(X[m], rot, gbias if gyro else None)
                tag = f"{est}+gyro_bias" if gyro else f"{est}"
                print(f"  {pose} / {tag} ...", flush=True)
                m = evaluate(Xc)
                pose_out["estimators"][tag] = {
                    "macro_f1": m["macro_f1"], "accuracy": m["accuracy"],
                    "macro_f1_delta_pp": (m["macro_f1"] - base["macro_f1"]) * 100.0,
                    "f1_per_class": m["f1_per_class"],
                    "per_subject": {k: v["macro_f1"] for k, v in m["per_subject"].items()},
                    "confusion_matrix": m["confusion_matrix"],
                }
        res["variants"][pose] = pose_out

    # Критерій: основний варіант — той, що робить плата (нерухоме вікно в позі
    # Stationary, перше знайдене, зі зняттям зсуву гіроскопа).
    main = res["variants"]["still_stationary"]["estimators"]["first+gyro_bias"]
    res["headline"] = {
        "baseline_macro_f1": base["macro_f1"],
        "calibrated_macro_f1": main["macro_f1"],
        "macro_f1_delta_pp": main["macro_f1_delta_pp"],
        "criterion": "калібрування не повинне опускати macro-F1 більш ніж на "
                     f"{C.CRITERIA['calib_macro_f1_drop_pp']} в.п.",
        "max_drop_pp": C.CRITERIA["calib_macro_f1_drop_pp"],
        "passed": bool(main["macro_f1_delta_pp"] >= -C.CRITERIA["calib_macro_f1_drop_pp"]),
    }
    return res


def main() -> int:
    out = step_calib_offline()
    C.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = C.RESULTS_DIR / "05b_calib_offline.json"
    path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")

    h = out["headline"]
    print()
    print(f"базова лінія macro-F1      {h['baseline_macro_f1']:.4f}")
    print(f"з калібруванням macro-F1   {h['calibrated_macro_f1']:.4f}")
    print(f"зміна                      {h['macro_f1_delta_pp']:+.2f} в.п.")
    print(f"критерій (не нижче -{h['max_drop_pp']} в.п.): {'PASS' if h['passed'] else 'FAIL'}")
    print(f"\nзаписано {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
