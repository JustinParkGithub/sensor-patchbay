/*
  ESP32 guitar tuner + DAC passthrough

    Guitar -> (bias/buffer circuit) -> ADC1 GPIO34 -> ESP32
                                                       |-> DAC GPIO25 (raw samples, 8 bit)
                                                       '-> pitch detection -> USB serial

  Board:  original ESP32 (needs the built-in DAC; ESP32-S3/C3/C6 have none)
  Core:   works with arduino-esp32 2.x and 3.x
  Serial: 115200 baud

  The sensor-patchbay `guitar` source parses the lines loop() prints; keep
  their "<note><octave>  <hz> Hz  <cents> cents" shape if you change them.
*/
#include "pitch.h"

// ---------------- configuration ----------------
constexpr int      ADC_PIN = 34;      // ADC1_CH6, input-only pin. Use ADC1 pins (32-39)
constexpr int      DAC_PIN = 25;      // DAC1 (GPIO25). GPIO26 = DAC2
constexpr uint32_t FS      = 10000;   // sample rate in Hz
constexpr float    A4_HZ   = 440.0f;  // tuning reference
// ------------------------------------------------

// Two buffers: the sampler fills one while loop() analyses the other.
static uint16_t     bufs[2][pitch::N];
static uint16_t     analysisCopy[pitch::N];
static volatile int readyBuf = -1;   // index of a full buffer, -1 = none
static int          writeBuf = 0;
static int          writeIdx = 0;
static TaskHandle_t samplerTask;

// Timer interrupt: does nothing except wake the sampler task. We keep the
// ISR tiny because analogRead() is not safe to call from interrupt context.
void IRAM_ATTR onTimer() {
  BaseType_t woken = pdFALSE;
  vTaskNotifyGiveFromISR(samplerTask, &woken);
  if (woken) portYIELD_FROM_ISR();
}

// High-priority task: runs once per timer tick (every 1/FS seconds).
void samplerLoop(void*) {
  for (;;) {
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);  // sleep until the timer fires

    uint16_t v = analogRead(ADC_PIN);         // 12-bit: 0..4095
    dacWrite(DAC_PIN, v >> 4);                // DAC is 8-bit: 0..255

    bufs[writeBuf][writeIdx++] = v;
    if (writeIdx == pitch::N) {               // buffer full -> hand it to loop()
      readyBuf = writeBuf;
      writeBuf ^= 1;
      writeIdx = 0;
    }
  }
}

void setup() {
  Serial.begin(115200);

  analogReadResolution(12);
  analogSetPinAttenuation(ADC_PIN, ADC_11db);  // full ~0..3.3 V input range
  dacWrite(DAC_PIN, 128);                      // start at mid-scale

  // Pin the sampler to core 0 (loop() runs on core 1) at top priority.
  xTaskCreatePinnedToCore(samplerLoop, "sampler", 4096, nullptr,
                          configMAX_PRIORITIES - 1, &samplerTask, 0);

  // Hardware timer ticking at 1 MHz, alarm every 1e6/FS ticks.
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  hw_timer_t* timer = timerBegin(1000000);
  timerAttachInterrupt(timer, &onTimer);
  timerAlarm(timer, 1000000 / FS, true, 0);
#else
  hw_timer_t* timer = timerBegin(0, 80, true);  // 80 MHz / 80 = 1 MHz
  timerAttachInterrupt(timer, &onTimer, true);
  timerAlarmWrite(timer, 1000000 / FS, true);
  timerAlarmEnable(timer);
#endif

  Serial.println("Guitar tuner ready. Play a string.");
}

void loop() {
  if (readyBuf < 0) return;

  // Copy the finished buffer so the sampler can't overwrite it mid-analysis.
  int idx = readyBuf;
  readyBuf = -1;
  memcpy(analysisCopy, bufs[idx], sizeof(analysisCopy));

  pitch::Result r = pitch::detect(analysisCopy, (float)FS);

  if (r.freq > 0 && r.clarity > 0.8f) {
    int   octave;
    float cents;
    const char* note = pitch::noteInfo(r.freq, A4_HZ, octave, cents);
    Serial.printf("%-2s%d  %7.2f Hz  %+6.1f cents  %s\n", note, octave, r.freq, cents,
                  fabsf(cents) < 5.0f ? "IN TUNE" : (cents < 0 ? "flat  (tune up)" : "sharp (tune down)"));
  }
}
