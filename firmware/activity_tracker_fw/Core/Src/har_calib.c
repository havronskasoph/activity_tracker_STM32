/* Реалізація калібрування орієнтації. Див. har_calib.h. */
#include "har_calib.h"

#include <math.h>
#include <string.h>

/* Кільцевий буфер сирих відліків для перевірки нерухомості. 55 x 6 float =
   1320 байт — на 768 КБ SRAM дрібниця. */
static float ring[HAR_CALIB_STILL_SAMPLES][HAR_CHANNELS];
static uint16_t head;
static uint16_t filled;

static har_calib_state_t state;
static uint32_t start_ms;
static uint8_t have_start;
static uint32_t done_ms;

/* Поправка. rot — поворот сенсорної системи в систему навчальних даних. */
static float rot[3][3];
static float gyro_bias[3];
static float down_meas[3];
static float tilt_rad;

/* Еталонний напрямок «вниз» у сенсорній системі: нормований середній вектор
   акселерометра з навчальних даних. Беремо його з HAR_NORM_MEAN, а не окремою
   константою, щоб при перегенерації har_model_config.h під іншу модель він
   оновився сам і не розійшовся з вагами.

   Зауваження про точність: HAR_NORM_MEAN — середнє по ВСІХ активностях, тому
   його модуль 0.7518 g, а не 1 g (рух і різні пози розмивають). Напрямок при
   цьому лишається валідним, бо гравітація в сумі домінує. Якщо знадобиться
   точніший еталон — його треба порахувати по статичних класах датасету
   окремим скриптом і підставити сюди. */
static float down_ref[3];

static void unit3(const float in[3], float out[3])
{
	const float n = sqrtf(in[0] * in[0] + in[1] * in[1] + in[2] * in[2]);

	if (n > 1e-6f) {
		out[0] = in[0] / n;
		out[1] = in[1] / n;
		out[2] = in[2] / n;
	} else {
		out[0] = 0.0f;
		out[1] = 0.0f;
		out[2] = 1.0f;
	}
}

static void identity(float m[3][3])
{
	memset(m, 0, 9u * sizeof(float));
	m[0][0] = 1.0f;
	m[1][1] = 1.0f;
	m[2][2] = 1.0f;
}

void har_calib_init(void)
{
	const float mean[HAR_CHANNELS] = HAR_NORM_MEAN;
	float acc_mean[3];

	acc_mean[0] = mean[0];
	acc_mean[1] = mean[1];
	acc_mean[2] = mean[2];
	unit3(acc_mean, down_ref);

	har_calib_restart();
}

void har_calib_restart(void)
{
	head = 0u;
	filled = 0u;
	state = HAR_CALIB_SETTLE;
	have_start = 0u;
	start_ms = 0u;
	done_ms = 0u;
	identity(rot);
	memset(gyro_bias, 0, sizeof(gyro_bias));
	memset(down_meas, 0, sizeof(down_meas));
	tilt_rad = 0.0f;
}

/* Поворот, що переводить одиничний вектор u в одиничний v (формула Родріга,
   найкоротший шлях). sin(theta) = |u x v|, cos(theta) = u . v, тому ні асинус,
   ні арккосинус не потрібні. */
static void rotation_between(const float u[3], const float v[3], float m[3][3])
{
	const float c = u[0] * v[0] + u[1] * v[1] + u[2] * v[2];
	float w[3];
	float s;

	w[0] = u[1] * v[2] - u[2] * v[1];
	w[1] = u[2] * v[0] - u[0] * v[2];
	w[2] = u[0] * v[1] - u[1] * v[0];
	s = sqrtf(w[0] * w[0] + w[1] * w[1] + w[2] * w[2]);

	if (s < 1e-6f) {
		/* Вектори колінеарні. Або вже збігаються — тоді нічого робити, або
		   протилежні; друге на руці не трапляється (це означало б, що плата
		   надягнута догори дриґом), тож теж лишаємо одиничну матрицю, а не
		   вигадуємо вісь повороту на 180 градусів. */
		identity(m);
		return;
	}

	{
		const float k[3] = { w[0] / s, w[1] / s, w[2] / s };
		const float t = 1.0f - c;

		/* R = I + sin(theta) * K + (1 - cos(theta)) * (k k^T - I) */
		m[0][0] = c + t * k[0] * k[0];
		m[0][1] = t * k[0] * k[1] - s * k[2];
		m[0][2] = t * k[0] * k[2] + s * k[1];

		m[1][0] = t * k[1] * k[0] + s * k[2];
		m[1][1] = c + t * k[1] * k[1];
		m[1][2] = t * k[1] * k[2] - s * k[0];

		m[2][0] = t * k[2] * k[0] - s * k[1];
		m[2][1] = t * k[2] * k[1] + s * k[0];
		m[2][2] = c + t * k[2] * k[2];
	}
}

/* Нерухоме вікно? Рахуємо у два проходи по буферу (середнє, потім СКВ) —
   через суму квадратів у float32 на значеннях близько 1 g дисперсія 1e-5
   втратила б більшість значущих цифр. 55 x 6 множень при 27 Гц — ніщо. */
static int window_is_still(float acc_mean[3], float gyr_mean[3])
{
	float mean[HAR_CHANNELS];
	float acc_var[3] = { 0.0f, 0.0f, 0.0f };
	float gyr_norm_sum = 0.0f;
	const float n = (float) HAR_CALIB_STILL_SAMPLES;
	int c;
	uint16_t i;

	for (c = 0; c < HAR_CHANNELS; c++) {
		float sum = 0.0f;

		for (i = 0u; i < HAR_CALIB_STILL_SAMPLES; i++) {
			sum += ring[i][c];
		}
		mean[c] = sum / n;
	}

	for (i = 0u; i < HAR_CALIB_STILL_SAMPLES; i++) {
		float gx, gy, gz;

		for (c = 0; c < 3; c++) {
			const float d = ring[i][c] - mean[c];

			acc_var[c] += d * d;
		}
		gx = ring[i][3];
		gy = ring[i][4];
		gz = ring[i][5];
		gyr_norm_sum += sqrtf(gx * gx + gy * gy + gz * gz);
	}

	for (c = 0; c < 3; c++) {
		acc_mean[c] = mean[c];
		gyr_mean[c] = mean[3 + c];
		if (sqrtf(acc_var[c] / n) > HAR_CALIB_ACC_STD_G) {
			return 0;
		}
	}

	{
		const float norm = sqrtf(acc_mean[0] * acc_mean[0]
		                       + acc_mean[1] * acc_mean[1]
		                       + acc_mean[2] * acc_mean[2]);

		if (fabsf(norm - 1.0f) > HAR_CALIB_ACC_NORM_G) {
			return 0;
		}
	}

	return (gyr_norm_sum / n) <= HAR_CALIB_GYR_MEAN_DPS;
}

har_calib_state_t har_calib_push(const float sample[HAR_CHANNELS], uint32_t now_ms)
{
#if !HAR_CALIB_ENABLED
	(void) sample;
	(void) now_ms;
	state = HAR_CALIB_TIMEOUT;   /* поправка одинична, дані йдуть як є */
	return state;
#else
	if (!have_start) {
		start_ms = now_ms;
		have_start = 1u;
	}

	if (state == HAR_CALIB_DONE || state == HAR_CALIB_TIMEOUT) {
		return state;
	}

	{
		const uint32_t elapsed = now_ms - start_ms;

		/* Фаза відкидання — ДО буфера: стартові відліки датчика не повинні
		   потрапити у вікно, по якому міряємо гравітацію. */
		if (state == HAR_CALIB_SETTLE) {
			if (elapsed < HAR_CALIB_SETTLE_MS) {
				return state;
			}
			state = HAR_CALIB_SEARCH;
		}

		memcpy(ring[head], sample, HAR_CHANNELS * sizeof(float));
		head = (uint16_t) ((head + 1u) % HAR_CALIB_STILL_SAMPLES);
		if (filled < HAR_CALIB_STILL_SAMPLES) {
			filled++;
		}

		if (filled >= HAR_CALIB_STILL_SAMPLES) {
			float acc_mean[3], gyr_mean[3];

			if (window_is_still(acc_mean, gyr_mean)) {
				unit3(acc_mean, down_meas);
				rotation_between(down_meas, down_ref, rot);
				memcpy(gyro_bias, gyr_mean, sizeof(gyro_bias));
				{
					const float c = down_meas[0] * down_ref[0]
					              + down_meas[1] * down_ref[1]
					              + down_meas[2] * down_ref[2];

					tilt_rad = acosf((c > 1.0f) ? 1.0f : ((c < -1.0f) ? -1.0f : c));
				}
				done_ms = elapsed;
				state = HAR_CALIB_DONE;
				return state;
			}
		}

		if (elapsed >= (HAR_CALIB_SETTLE_MS + HAR_CALIB_SEARCH_MS)) {
			/* Спокою так і не було. Віддавати дані повернутими навмання
			   гірше, ніж не повертати зовсім, тому лишаємо як є. */
			identity(rot);
			memset(gyro_bias, 0, sizeof(gyro_bias));
			done_ms = elapsed;
			state = HAR_CALIB_TIMEOUT;
		}
	}
	return state;
#endif
}

void har_calib_apply(float sample[HAR_CHANNELS])
{
	float a[3], g[3];
	int r;

	if (state != HAR_CALIB_DONE) {
		return;
	}

	/* Зсув знімаємо в сенсорній системі: це властивість самого датчика. */
	for (r = 0; r < 3; r++) {
		a[r] = sample[r];
		g[r] = sample[3 + r] - gyro_bias[r];
	}

	for (r = 0; r < 3; r++) {
		sample[r]     = rot[r][0] * a[0] + rot[r][1] * a[1] + rot[r][2] * a[2];
		sample[3 + r] = rot[r][0] * g[0] + rot[r][1] * g[1] + rot[r][2] * g[2];
	}
}

void har_calib_apply_window(float *window, uint16_t rows)
{
	if (state != HAR_CALIB_DONE) {
		return;
	}
	for (uint16_t t = 0u; t < rows; t++) {
		har_calib_apply(window + (size_t) t * HAR_CHANNELS);
	}
}

har_calib_state_t har_calib_state(void)
{
	return state;
}

int32_t har_calib_tilt_mdeg(void)
{
	return (int32_t) (tilt_rad * (180000.0f / 3.14159265358979f));
}

const float *har_calib_gyro_bias(void)
{
	return gyro_bias;
}

const float *har_calib_down(void)
{
	return down_meas;
}

uint32_t har_calib_elapsed_ms(void)
{
	return done_ms;
}
