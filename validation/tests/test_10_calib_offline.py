"""Тест 5b: калібрування орієнтації не псує метрику моделі.

Результат читається з results/05b_calib_offline.json. Якщо файлу немає —
SKIP, а не FAIL: щоб його порахувати, потрібен датасет (~125 МБ, лежить поза
репозиторієм), а домовленість у цьому наборі така, що відсутній вхід дає SKIP.
Порахувати: python -m validation.scripts.calib_offline
"""
from __future__ import annotations

import json

import pytest

from validation.scripts import config as C

RESULT = C.RESULTS_DIR / "05b_calib_offline.json"


def _load() -> dict:
    if not RESULT.exists():
        pytest.skip(f"немає {RESULT.name}: порахуй "
                    "python -m validation.scripts.calib_offline (потрібен датасет)")
    return json.loads(RESULT.read_text(encoding="utf-8"))


def test_calibration_does_not_hurt_macro_f1():
    """Основний варіант — рівно те, що робить плата: перше нерухоме вікно + зсув гіроскопа."""
    r = _load()
    h = r["headline"]
    assert h["passed"], (f'калібрування опустило macro-F1 на {-h["macro_f1_delta_pp"]:.2f} в.п. '
                         f'(дозволено {h["max_drop_pp"]}): {h}')


def test_baseline_reproduces_reported_metric():
    """Базова лінія мусить збігтися з метрикою моделі — інакше конвеєр міряє не те."""
    r = _load()
    reported = C.MODELS[C.CHOSEN]
    meta = json.loads((reported["dir"] / "model_meta.json").read_text(encoding="utf-8"))
    expected = meta["results"]["test"]["macro_f1"]
    assert abs(r["headline"]["baseline_macro_f1"] - expected) < 1e-9, (
        f'базова лінія {r["headline"]["baseline_macro_f1"]} != заявлена {expected}')


def test_firmware_constants_match_model():
    """Еталон «вниз» береться з HAR_NORM_MEAN, тож він мусить дорівнювати нормалізації моделі."""
    r = _load()
    fw = r["firmware"]
    assert fw["norm_mean_vs_model_meta_max_abs"] < 1e-6, fw
    assert fw["norm_std_vs_model_meta_max_abs"] < 1e-6, fw
    assert fw["window_samples"] == 55, fw


def test_calibration_pose_matters():
    """Нерухоме вікно в довільній позі (зокрема лежачи) ламає метрику.

    Це не дефект, а вимога до протоколу: кнопку натискають стоячи. Тест
    фіксує, що ціна порушення протоколу велика — щоб ніхто не «спростив»
    прошивку до пошуку будь-якого нерухомого вікна.
    """
    r = _load()
    upright = r["variants"]["still_stationary"]["estimators"]["first+gyro_bias"]["macro_f1"]
    any_pose = r["variants"]["still_any"]["estimators"]["first+gyro_bias"]["macro_f1"]
    assert any_pose < upright, (
        f"калібрування в довільній позі ({any_pose:.4f}) не гірше, ніж у вертикальній "
        f"({upright:.4f}) — перевір предикат нерухомості")
