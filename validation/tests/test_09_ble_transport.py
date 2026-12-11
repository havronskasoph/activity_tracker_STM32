import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

class BLETransportTest(unittest.TestCase):
    def test_commands_chunks_and_timeout(self):
        gcc = shutil.which('gcc')
        if not gcc:
            self.skipTest('gcc is required for the host HAL simulation')
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / 'main.h').write_text('''#include <stdint.h>
typedef struct { int Instance; int ErrorCode; } UART_HandleTypeDef;
#define HAL_OK 0
#define HAL_UART_ERROR_NONE 0
#define UART4 4
#define UART4_IRQn 0
#define WRLS_WKUP_B_GPIO_Port 0
#define WRLS_WKUP_B_Pin 0
#define GPIO_PIN_RESET 0
#define GPIO_PIN_SET 1
#define HAL_GPIO_WritePin(port, pin, state) ((void) 0)
#define HAL_NVIC_SetPriority(irq, p, s) ((void) 0)
#define HAL_NVIC_EnableIRQ(irq) ((void) 0)
#define HAL_UART_IRQHandler(h) ((void) (h))
#define __HAL_UART_CLEAR_OREFLAG(h) ((void) 0)
#define __HAL_UART_CLEAR_NEFLAG(h) ((void) 0)
#define __HAL_UART_CLEAR_FEFLAG(h) ((void) 0)
#define __HAL_UART_CLEAR_PEFLAG(h) ((void) 0)
int HAL_UART_Transmit(UART_HandleTypeDef*, uint8_t*, uint16_t, uint32_t);
int HAL_UART_Receive_IT(UART_HandleTypeDef*, uint8_t*, uint16_t);
void HAL_UART_RxCpltCallback(UART_HandleTypeDef*);
uint32_t HAL_GetTick(void);
void HAL_Delay(uint32_t);
''')
            (tmp / 'test.c').write_text(r'''#include "main.h"
#include "har_ble.h"
#include <assert.h>
#include <string.h>
UART_HandleTypeDef huart4 = { UART4, 0 };
static unsigned tick, cmd_count;
static int reply = 1;
static const char *reject;
static char commands[16][80];
static uint8_t *rx_dest;
uint32_t HAL_GetTick(void) { return tick++; }
void HAL_Delay(uint32_t n) { tick += n; }
int HAL_UART_Receive_IT(UART_HandleTypeDef *p, uint8_t *data, uint16_t n) {
  (void)p; (void)n; rx_dest = data; return HAL_OK;
}
int HAL_UART_Transmit(UART_HandleTypeDef *p, uint8_t *data, uint16_t n, uint32_t timeout) {
  (void)timeout; assert(cmd_count < 16 && n < 80);
  memcpy(commands[cmd_count], data, n); commands[cmd_count][n] = 0;
  if (reply) {
    const char *r = (reject && strstr(commands[cmd_count], reject)) ? "ERROR\r\n" : "OK\r\n";
    while (*r) { *rx_dest = (uint8_t)*r++; HAL_UART_RxCpltCallback(p); }
  }
  cmd_count++; return HAL_OK;
}
int main(void) {
  assert(har_ble_init() == 0); assert(cmd_count == 8);
  assert(strcmp(commands[3], "AT+BLE_IO_CAPA=3\r\n") == 0);
  assert(strcmp(commands[4], "AT+BLE_SET_AUTHEN_REQ=1,0,2,1,0\r\n") == 0);
  assert(strcmp(commands[5], "AT+BLE_SVC=3,2,0xaabb,10\r\n") == 0);
  assert(strcmp(commands[6], "AT+BLE_CHAR_ADD=3,1,2,0x3344,20,0x12,0x24,0\r\n") == 0);
  const char *data = "# pred t=7 class=Lying p=0.969\r\n";
  assert(har_ble_send(data, (uint16_t)strlen(data)) == 0); assert(cmd_count == 10);
  assert(strcmp(commands[8], "AT+BLE_NOTIF_VAL=3,1,0x23207072656420743d3720636c6173733d4c\r\n") == 0);
  assert(strcmp(commands[9], "AT+BLE_NOTIF_VAL=3,1,0x79696e6720703d302e3936390d0a\r\n") == 0);
  /* A rejected security setting must stop bring-up before advertising. */
  cmd_count = 0; reject = "SET_AUTHEN_REQ";
  assert(har_ble_init() == 8); assert(cmd_count == 5); assert(!har_ble_ready());
  cmd_count = 0; reply = 0; assert(har_ble_init() == 1); assert(har_ble_send(data, 1) != 0);
  return 0;
}
''')
            exe = tmp / 'ble_test.exe'
            subprocess.run([gcc, '-std=c11', '-Wall', '-Wextra', '-Werror', '-I', str(tmp), '-I', str(ROOT / 'firmware/activity_tracker_fw/Core/Inc'), str(ROOT / 'firmware/activity_tracker_fw/Core/Src/har_ble.c'), str(tmp / 'test.c'), '-o', str(exe)], check=True)
            subprocess.run([str(exe)], check=True)

if __name__ == '__main__':
    unittest.main()
