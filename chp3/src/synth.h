/* synth.h - standalone monophonic sine synth.
 */
#ifndef SYNTH_H
#define SYNTH_H

#include <stdbool.h>
#include <stdint.h>

/* ADSR */
typedef enum {
  ENV_IDLE,
  ENV_ATTACK,
  ENV_DECAY,
  ENV_SUSTAIN,
  ENV_RELEASE,
} env_stage_t;

typedef struct {
  float attack_inc;
  float decay_inc;
  float release_inc;
  float sustain;
} adsr_t;

typedef struct {
  double phase;     /* 0..1 */
  double phase_inc; /* cycles per sample */
  int note;         /* midi notes */
  double attack_inc;
  double release_inc;
  adsr_t adsr;
  env_stage_t env_stage;
  double env; /* envelop 0..1*/
} voice_t;

typedef struct {
  double sample_rate;
  voice_t voice; /*single voice*/
} synth_t;

void synth_init(synth_t *s, double sample_rate);
void synth_note_on(synth_t *s, int midi_note);
void synth_note_off(synth_t *s, int midi_note);
void synth_all_off(synth_t *s);

/* Writes `frames` mono samples into `out` (overwrites). */
void synth_process(synth_t *s, float *out, uint32_t frames);

#endif
