"""Калібрування орієнтації: збірка har_calib.c на ПК і перевірка математики.

Модуль не залежить від HAL, тому компілюється звичайним gcc разом із
справжнім har_model_config.h — жодних підмін, перевіряється той самий код,
що йде на плату.
"""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CORE = ROOT / 'firmware' / 'activity_tracker_fw' / 'Core'

HARNESS = r'''
#include "har_calib.h"
#include "har_preproc.h"
#include <assert.h>
#include <math.h>
#include <stdio.h>
#include <string.h>

#define FS_MS 36.43f   /* 1/27.45 Гц */

static float ref[3];

/* Еталон читаємо з того ж місця, що й модуль, щоб тест не дублював число. */
static void load_ref(void)
{
  const float mean[HAR_CHANNELS] = HAR_NORM_MEAN;
  const float n = sqrtf(mean[0]*mean[0] + mean[1]*mean[1] + mean[2]*mean[2]);
  ref[0] = mean[0]/n; ref[1] = mean[1]/n; ref[2] = mean[2]/n;
}

static int tick;   /* номер відліку, щоб «дрижання» було детермінованим */

/* Подати n відліків: гравітація по напрямку down, зсув гіроскопа bias, плюс
   детерміноване «дрижання» амплітудою jitter. */
static har_calib_state_t feed(const float down[3], const float bias[3],
                              float jitter, int n, uint32_t *t)
{
  har_calib_state_t st = har_calib_state();
  for (int i = 0; i < n; i++) {
    const float w = jitter * ((tick++ % 7) - 3) / 3.0f;
    float s[HAR_CHANNELS];
    for (int c = 0; c < 3; c++) {
      s[c] = down[c] + w;
      s[3+c] = bias[c] + w;
    }
    st = har_calib_push(s, *t);
    *t += (uint32_t)FS_MS;
  }
  return st;
}

/* Подавати по одному відліку, поки стан не зміниться. Повертає, скільки
   відліків на це пішло; 0 означає, що не дочекалися. Так тест не залежить
   від того, як мілісекунди діляться на період вибірки. */
static int feed_until_change(const float down[3], const float bias[3],
                             float jitter, int budget, uint32_t *t)
{
  const har_calib_state_t was = har_calib_state();
  for (int i = 1; i <= budget; i++) {
    if (feed(down, bias, jitter, 1, t) != was) {
      return i;
    }
  }
  return 0;
}

int main(void)
{
  load_ref();

  /* ── 1. Повний цикл: нахилена плата, нерухома людина ──────────────── */
  har_calib_init();
  /* Плата надягнута з перекосом: гравітація дивиться не туди, куди в
     навчальних даних. Нормуємо, щоб |a| = 1 g. */
  float down[3] = { 0.40f, 0.80f, -0.45f };
  const float dn = sqrtf(down[0]*down[0] + down[1]*down[1] + down[2]*down[2]);
  for (int c = 0; c < 3; c++) down[c] /= dn;
  const float bias[3] = { 0.168f, -0.179f, 0.076f };

  uint32_t t = 1000u;   /* стартуємо не з нуля: час іде від першого push */

  /* Фаза 1 -> 2: відкидання стартових відліків триває HAR_CALIB_SETTLE_MS. */
  const int settle_n = feed_until_change(down, bias, 0.0f, 200, &t);
  assert(settle_n > 0);
  assert(har_calib_state() == HAR_CALIB_SEARCH);
  /* Рівно стільки відліків, скільки вкладається у SETTLE_MS, плюс той, на
     якому межа перейдена. */
  assert(settle_n >= (int)(HAR_CALIB_SETTLE_MS / (uint32_t)FS_MS));
  assert(settle_n <= (int)(HAR_CALIB_SETTLE_MS / (uint32_t)FS_MS) + 2);

  /* Фаза 2 -> 3: вікно нерухомості треба НАБРАТИ заново, бо стартові відліки
     у буфер не потрапили. Той відлік, на якому скінчилося відкидання, уже
     став першим у вікні, тому лишається STILL_SAMPLES - 1. */
  const int search_n = feed_until_change(down, bias, 0.0f, 500, &t);
  assert(search_n > 0);
  har_calib_state_t st = har_calib_state();
  assert(st == HAR_CALIB_DONE);
  assert(search_n == HAR_CALIB_STILL_SAMPLES - 1);
  printf("відкинуто %d відліків, замір за %d відліків, усього %u мс, нахил %d мгр\n",
         settle_n, search_n, (unsigned)har_calib_elapsed_ms(),
         (int)har_calib_tilt_mdeg());

  /* Зсув гіроскопа виміряний правильно. */
  const float *b = har_calib_gyro_bias();
  for (int c = 0; c < 3; c++) assert(fabsf(b[c] - bias[c]) < 1e-4f);

  /* ГОЛОВНЕ: після поправки гравітація дивиться туди, куди в навчальних
     даних, а гіроскоп у спокої дає нуль. */
  float s[HAR_CHANNELS];
  for (int c = 0; c < 3; c++) { s[c] = down[c]; s[3+c] = bias[c]; }
  har_calib_apply(s);
  for (int c = 0; c < 3; c++) {
    assert(fabsf(s[c] - ref[c]) < 1e-5f);
    assert(fabsf(s[3+c]) < 1e-5f);
  }
  printf("після поправки a = (%.4f, %.4f, %.4f), еталон (%.4f, %.4f, %.4f)\n",
         s[0], s[1], s[2], ref[0], ref[1], ref[2]);

  /* Поворот не змінює довжин: це справжній поворот, а не перекіс. */
  float v[HAR_CHANNELS] = { 0.3f, -1.2f, 0.7f, 40.0f, -11.0f, 5.0f };
  const float an0 = sqrtf(v[0]*v[0] + v[1]*v[1] + v[2]*v[2]);
  const float gn0 = sqrtf((v[3]-bias[0])*(v[3]-bias[0]) + (v[4]-bias[1])*(v[4]-bias[1])
                        + (v[5]-bias[2])*(v[5]-bias[2]));
  har_calib_apply(v);
  const float an1 = sqrtf(v[0]*v[0] + v[1]*v[1] + v[2]*v[2]);
  const float gn1 = sqrtf(v[3]*v[3] + v[4]*v[4] + v[5]*v[5]);
  assert(fabsf(an1 - an0) < 1e-4f);
  assert(fabsf(gn1 - gn0) < 1e-4f);

  /* ── 2. Сміття на старті не псує замір ───────────────────────────────
     Перші 0.3 с датчик ще не усталився. Подаємо туди свідому нісенітницю:
     якби вона потрапила у вікно заміру, нахил поїхав би. */
  har_calib_init();
  t = 0u;
  {
    const float junk[3] = { 0.9f, -0.9f, 0.9f };
    st = feed(junk, bias, 0.0f, (int)(250/FS_MS), &t);
    assert(st == HAR_CALIB_SETTLE);
  }
  tick = 0;
  st = feed(down, bias, 0.0f, (int)(2500/FS_MS), &t);
  assert(st == HAR_CALIB_DONE);
  {
    /* Напрямок має бути від down, а не змішаний зі сміттям. */
    const float *d = har_calib_down();
    for (int c = 0; c < 3; c++) assert(fabsf(d[c] - down[c]) < 1e-4f);
    printf("стартове сміття відкинуто: напрямок чистий\n");
  }

  /* ── 3. Людина не стоїть спокійно -> таймаут, дані не крутимо ──────── */
  har_calib_init();
  t = 0u;
  /* Дрижання 0.5 g на вісь — свідомо більше за поріг 0.03 g. */
  st = feed(down, bias, 0.5f, (int)((HAR_CALIB_SETTLE_MS + HAR_CALIB_SEARCH_MS + 2000)/FS_MS), &t);
  assert(st == HAR_CALIB_TIMEOUT);
  float u[HAR_CHANNELS] = { 1.0f, 2.0f, 3.0f, 4.0f, 5.0f, 6.0f };
  float u0[HAR_CHANNELS];
  memcpy(u0, u, sizeof(u));
  har_calib_apply(u);
  for (int c = 0; c < HAR_CHANNELS; c++) assert(u[c] == u0[c]);
  printf("без спокою: стан TIMEOUT, відлік не змінений\n");

  /* ── 4. Плата вже стоїть як у навчальних даних -> поправка одинична ── */
  har_calib_init();
  t = 0u;
  st = feed(ref, bias, 0.0f, (int)((HAR_CALIB_SETTLE_MS + 2500)/FS_MS), &t);
  assert(st == HAR_CALIB_DONE);
  assert(har_calib_tilt_mdeg() < 100);   /* менше 0.1 градуса */
  printf("плата вже вирівняна: нахил %d мгр\n", (int)har_calib_tilt_mdeg());

  /* ── 5. Перезапуск: відлік іде заново ─────────────────────────────── */
  har_calib_restart();
  assert(har_calib_state() == HAR_CALIB_SETTLE);
  st = feed(down, bias, 0.0f, (int)(200/FS_MS), &t);
  assert(st == HAR_CALIB_SETTLE);
  printf("перезапуск: відлік пішов заново\n");

  /* ── 6. Віконна поправка дає те саме, що поодинока ────────────────────
     Це те, на чому тримається економія 2 с: вікно набирається в сенсорній
     системі ПОКИ йде калібрування, а повертається цілим перед нормалізацією.
     Порівнюємо два шляхи на справжньому har_preproc.c:
       A: поправка на кожен сирий відлік -> ФНЧ -> вікно
       B: сирий відлік -> ФНЧ -> вікно -> поправка на все вікно           */
  {
    /* Блок 5 лишив стан SETTLE, а в ньому обидві функції поправки — пустишки,
       і порівняння було б порожнім. Калібруємося заново і вимагаємо DONE. */
    har_calib_init();
    t = 0u;
    st = feed(down, bias, 0.0f, (int)((HAR_CALIB_SETTLE_MS + 2500)/FS_MS), &t);
    assert(st == HAR_CALIB_DONE);
    assert(har_calib_tilt_mdeg() > 50000);   /* поправка справді ненульова */
    {
      /* І зсув гіроскопа теж ненульовий, інакше гілка з ним не перевіриться. */
      const float *bb = har_calib_gyro_bias();
      assert(fabsf(bb[0]) + fabsf(bb[1]) + fabsf(bb[2]) > 0.3f);
    }

    static float raw[240][HAR_CHANNELS];
    static float winA_first[HAR_WINDOW_SAMPLES][HAR_CHANNELS];
    static float winA_last[HAR_WINDOW_SAMPLES][HAR_CHANNELS];
    static float winB_first[HAR_WINDOW_SAMPLES][HAR_CHANNELS];
    static float winB_last[HAR_WINDOW_SAMPLES][HAR_CHANNELS];
    const int n = (int)(sizeof(raw)/sizeof(raw[0]));

    /* Детермінований «рух»: синусоїди різних частот на всіх шести каналах. */
    for (int i = 0; i < n; i++) {
      for (int c = 0; c < 3; c++) {
        raw[i][c]   = down[c] + 0.30f * sinf(0.21f * i + c);
        raw[i][3+c] = bias[c] + 25.0f * sinf(0.37f * i + 2.0f * c);
      }
    }

    for (int pass = 0; pass < 2; pass++) {
      int got = 0;
      har_preproc_init();
      for (int i = 0; i < n; i++) {
        float s2[HAR_CHANNELS];
        memcpy(s2, raw[i], sizeof(s2));
        if (pass == 0) {
          har_calib_apply(s2);            /* шлях A: до фільтра */
        }
        if (har_preproc_push(s2)) {
          float *w = har_preproc_window();
          if (pass == 1) {
            har_calib_apply_window(w, HAR_WINDOW_SAMPLES);   /* шлях B */
          }
          memcpy(pass == 0 ? (got == 0 ? winA_first : winA_last)
                           : (got == 0 ? winB_first : winB_last),
                 w, HAR_WINDOW_SAMPLES * HAR_CHANNELS * sizeof(float));
          got++;
        }
      }
      assert(got >= 2);
    }

    /* Акселерометр: поворот без зсуву — має збігатися до шуму float навіть
       на першому вікні, де ще йде перехідний процес ФНЧ. */
    float acc_max = 0.0f, gyr_first = 0.0f, gyr_last = 0.0f;
    for (int t = 0; t < HAR_WINDOW_SAMPLES; t++) {
      for (int c = 0; c < 3; c++) {
        const float d1 = fabsf(winA_first[t][c] - winB_first[t][c]);
        const float d2 = fabsf(winA_last[t][c] - winB_last[t][c]);
        if (d1 > acc_max) acc_max = d1;
        if (d2 > acc_max) acc_max = d2;
        const float g1 = fabsf(winA_first[t][3+c] - winB_first[t][3+c]);
        const float g2 = fabsf(winA_last[t][3+c] - winB_last[t][3+c]);
        if (g1 > gyr_first) gyr_first = g1;
        if (g2 > gyr_last) gyr_last = g2;
      }
    }
    printf("вікно проти відліку: акселерометр %.2e g, гіроскоп %.3e / %.3e °/с\n",
           (double)acc_max, (double)gyr_first, (double)gyr_last);
    assert(acc_max < 1e-5f);

    /* Гіроскоп: зняття зсуву — це віднімання константи, а воно комутує з ФНЧ
       лише в усталеному режимі. Тому на ПЕРШОМУ вікні допускаємо похибку
       порядку самого зсуву (|bias| ~ 0.26 °/с), а на наступних вона мусить
       впасти практично в нуль. СКВ каналів гіроскопа в навчальних даних
       28-76 °/с, тож навіть перше вікно зсунуте менш як на 1 % СКВ. */
    assert(gyr_first < 0.15f);
    assert(gyr_last  < 1e-3f);
  }

  printf("OK\n");
  return 0;
}
'''


class CalibTest(unittest.TestCase):
    def test_orientation_bias_and_timing(self):
        gcc = shutil.which('gcc')
        if not gcc:
            self.skipTest('gcc is required for the host build')
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / 'harness.c').write_text(HARNESS, encoding='utf-8')
            exe = tmp / 'calib.exe'
            build = subprocess.run(
                [gcc, '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                 '-I', str(CORE / 'Inc'),
                 str(tmp / 'harness.c'), str(CORE / 'Src' / 'har_calib.c'),
                 str(CORE / 'Src' / 'har_preproc.c'),
                 '-lm', '-o', str(exe)],
                capture_output=True, text=True)
            self.assertEqual(build.returncode, 0, build.stderr)
            self.assertEqual(build.stderr, '', build.stderr)
            run = subprocess.run([str(exe)], capture_output=True, text=True)
            print(run.stdout)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn('OK', run.stdout)


if __name__ == '__main__':
    unittest.main()
