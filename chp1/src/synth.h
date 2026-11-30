/* synth.h - standalone monophonic sine synth.
 */
#ifndef SYNTH_H
#define SYNTH_H

#include <stdint.h>

typedef struct {
  double sample_rate;
  double phase;     /* 0..1 */
  double phase_inc; /* cycles per sample */
  int gate;         /* 1 = sounding & 0 = mute */
  int note;         /* midi notes */
} synth_t;

void synth_init(synth_t *s, double sample_rate);
void synth_note_on(synth_t *s, int midi_note);
void synth_note_off(synth_t *s, int midi_note);
void synth_all_off(synth_t *s);

/* Writes `frames` mono samples into `out` (overwrites). */
void synth_process(synth_t *s, float *out, uint32_t frames);

#endif
