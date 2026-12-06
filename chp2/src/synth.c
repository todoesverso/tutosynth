#include "synth.h"
#include <math.h>
#include <stdbool.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

#define TWO_PI (2 * M_PI)

void synth_init(synth_t *s, double sample_rate) {
  s->sample_rate = sample_rate;
  s->voice.phase = 0;
  s->voice.phase_inc = 0;
  s->voice.activated = false;
  s->voice.attack_inc = 1 / (0.005f * s->sample_rate); /*5ms */
  s->voice.release_inc = 1 / (0.05f * s->sample_rate); /*50ms*/
  s->voice.env = 0.0f;
  s->voice.note = -1;
}

void synth_note_on(synth_t *s, int midi_note) {
  s->voice.note = midi_note;
  double freq = 440.0 * pow(2.0, (s->voice.note - 69) / 12.0);
  s->voice.phase_inc = freq / s->sample_rate;
  s->voice.activated = true;
}

void synth_note_off(synth_t *s, int midi_note) {
  if (s->voice.activated == true && s->voice.note == midi_note)
    s->voice.activated = false;

  return;
}

void synth_all_off(synth_t *s) { s->voice.activated = false; }

void synth_process(synth_t *s, float *out, uint32_t frames) {
  for (uint32_t i = 0; i < frames; i++) {

    if (s->voice.activated) {
      s->voice.env += s->voice.attack_inc;
      if (s->voice.env >= 1.0)
        s->voice.env = 1.0;
    } else {
      s->voice.env -= s->voice.release_inc;
      if (s->voice.env <= 0.0)
        s->voice.env = 0.0;
    }

    /*if the envelop is 0 then just output 0
     * and do not calcule the sine which is cpu expensive
     */
    if (s->voice.env == 0.0) {
      out[i] = 0.0;
      continue;
    }

    float wv = (float)sin(s->voice.phase * TWO_PI);
    out[i] = wv * 0.5f * s->voice.env;
    s->voice.phase += s->voice.phase_inc;

    if (s->voice.phase >= 1.0)
      s->voice.phase -= 1.0;
  }
}
