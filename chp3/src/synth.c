#include "synth.h"
#include <math.h>
#include <stdbool.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

#define TWO_PI (2 * M_PI)

#define ATTACK_T 0.005f
#define DECAY_T 0.002f
#define RELEASE_T 0.5f
#define SUSTAIN_V 0.8f

void synth_init(synth_t *s, double sample_rate) {
  s->sample_rate = sample_rate;
  s->voice.phase = 0;
  s->voice.phase_inc = 0;
  s->voice.attack_inc = 1 / (0.005f * s->sample_rate); /*5ms */
  s->voice.release_inc = 1 / (0.05f * s->sample_rate); /*50ms*/
  s->voice.env = 0.0f;
  s->voice.note = -1;

  s->voice.env_stage = ENV_IDLE;
  s->voice.adsr = (adsr_t){0};

  s->voice.adsr.sustain = SUSTAIN_V;
  s->voice.adsr.attack_inc = 1 / (ATTACK_T * s->sample_rate);
  s->voice.adsr.decay_inc =
      (s->voice.adsr.sustain - 1) / (DECAY_T * s->sample_rate);
  s->voice.adsr.release_inc =
      (0 - s->voice.adsr.sustain) / (RELEASE_T * s->sample_rate);
}

void synth_note_on(synth_t *s, int midi_note) {
  s->voice.note = midi_note;
  double freq = 440.0 * pow(2.0, (s->voice.note - 69) / 12.0);
  s->voice.phase_inc = freq / s->sample_rate;

  s->voice.adsr.attack_inc = (1 - s->voice.env) / (ATTACK_T * s->sample_rate);
  s->voice.env_stage = ENV_ATTACK;
}

void synth_note_off(synth_t *s, int midi_note) {
  if (s->voice.env_stage != ENV_IDLE && s->voice.note == midi_note) {
    s->voice.adsr.release_inc =
        (0 - s->voice.env) / (RELEASE_T * s->sample_rate);
    s->voice.env_stage = ENV_RELEASE;
  }

  return;
}

void synth_all_off(synth_t *s) { s->voice.env_stage = ENV_IDLE; }

void process_env(voice_t *v) {
  switch (v->env_stage) {
  case ENV_IDLE:
    v->env = 0.0f;
    break;
  case ENV_ATTACK:
    v->env += v->adsr.attack_inc;
    if (v->env >= 1.0) {
      v->env = 1.0f;
      v->env_stage = ENV_DECAY;
    }
    break;
  case ENV_DECAY:
    v->env += v->adsr.decay_inc;
    if (v->env <= v->adsr.sustain) {
      v->env = v->adsr.sustain;
      v->env_stage = ENV_SUSTAIN;
    }
    break;
  case ENV_SUSTAIN:
    v->env = v->adsr.sustain;
    break;
  case ENV_RELEASE:
    v->env += v->adsr.release_inc;
    if (v->env <= 0.0f) {
      v->env = 0.0f;
      v->env_stage = ENV_IDLE;
    }
    break;
  }
}

void synth_process(synth_t *s, float *out, uint32_t frames) {
  for (uint32_t i = 0; i < frames; i++) {

    process_env(&s->voice);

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
