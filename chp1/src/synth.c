#include "synth.h"
#include <math.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

#define TWO_PI (2 * M_PI)

void synth_init(synth_t *s, double sample_rate) {
  s->sample_rate = sample_rate;
  s->phase = 0;
  s->phase_inc = 0;
  s->gate = 0;
  s->note = -1;
}

void synth_note_on(synth_t *s, int midi_note) {
  s->note = midi_note;
  double freq = 440.0 * pow(2.0, (s->note - 69) / 12.0);
  s->phase_inc = freq / s->sample_rate;
  s->gate = 1;
}

void synth_note_off(synth_t *s, int midi_note) {
  if (s->gate == 1 && s->note == midi_note)
    s->gate = 0;

  return;
}

void synth_all_off(synth_t *s) { s->gate = 0; }

void synth_process(synth_t *s, float *out, uint32_t frames) {
  if (s->gate == 0) {
    for (uint32_t i = 0; i < frames; i++) {
      out[i] = 0.0;
    }
    return;
  }

  for (uint32_t i = 0; i < frames; i++) {
    float wv = (float)sin(s->phase * TWO_PI);
    float wv2 = (float)sin(s->phase * TWO_PI * 2);
    out[i] = wv * 0.5f + wv2 * 0.25f;
    s->phase += s->phase_inc;

    if (s->phase >= 1.0)
      s->phase -= 1.0;
  }
}
