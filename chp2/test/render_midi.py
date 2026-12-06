#!/usr/bin/env python3
"""
render_midi.py - offline test harness for the synth in src/synth.c.

What it does
------------
1. Loads the synth, compiled as a shared library (`make lib`), with ctypes.
2. Parses a Standard MIDI File into a time-ordered list of tempo / note-on /
   note-off events.
3. Plays those events into the synth in order, asking it for audio in small
   blocks between events, so every note starts and stops on the right sample.
4. Writes the result to a WAV file.
5. Reports how fast the synth rendered (real-time factor / CPU load) and does
   a harmonic analysis (THD) of the longest note that was played on its own.
6. Can generate a one-note MIDI file and optionally plot its waveform and
   harmonic amplitudes using only Python's standard library (Tkinter).

Usage (from the project root):   make render            (uses test/test.mid)
                                 make render MIDI=my.mid
Or directly:                     python3 test/render_midi.py test/test.mid
Generate and render a single note: python3 test/render_midi.py --generate-single-note
Plot waveform and harmonics:       python3 test/render_midi.py test/test.mid --plot

Changing the synth's C API
--------------------------
Everything that depends on the signatures in src/synth.h lives in ONE place:
the "SYNTH API" section below (the API table and the Synth class). When you
add arguments or functions to the synth (velocity, parameters, stereo...),
edit only that section; the MIDI parser, analysis and main loop don't care.

About the constants
-------------------
Every "magic number" in this script is given a named constant in the
CONSTANTS section right below, with a comment explaining where it comes from
(the MIDI spec, the WAV/PCM format, music theory, or a tuning choice of this
test harness). Constants fall into two groups:
  * fixed by a standard (MIDI, 16-bit PCM, A440 tuning): never change these;
  * tuning knobs of this harness (block size, analysis window, ...): safe to
    adjust to taste.

Style note
----------
The script avoids implicit behaviour on purpose: every value passed to C is
wrapped in an explicit ctypes type, parsed events and analysed notes are named
tuples instead of positional tuples, and numeric tests are written out
(`x > 0`, not `if x`).
"""

import argparse
import ctypes
import math
import struct
import sys
import time
import wave
from pathlib import Path
from typing import NamedTuple

# =============================================================================
# CONSTANTS
# =============================================================================

# ---- Synth state allocation -------------------------------------------------

# Size, in bytes, of the opaque memory block handed to the synth as its
# synth_t. synth_t is a plain struct that the caller allocates; instead of
# mirroring its fields here (a second thing to keep in sync) we allocate a
# zeroed block that is comfortably larger than the struct. Raise this if
# synth_t ever outgrows it. (Tuning knob.)
STATE_BYTES = 64 * 1024

# The state block is built as an array of 64-bit integers so that it is
# 8-byte aligned, which satisfies the alignment of any member of a typical C
# struct (double, pointers, uint64_t).
STATE_ELEMENT_TYPE = ctypes.c_uint64
STATE_ELEMENT_COUNT = STATE_BYTES // ctypes.sizeof(STATE_ELEMENT_TYPE)

# ---- Audio / rendering defaults --------------------------------------------

# Default output sample rate in Hz (the "professional video" standard;
# CD audio would be 44100). Overridable with --rate. (Tuning knob.)
DEFAULT_SAMPLE_RATE_HZ = 48000

# Default number of frames requested from the synth per synth_process() call.
# Small blocks mimic what a real-time audio callback would do and let events
# land on the exact sample they are scheduled for. Overridable with --block.
# (Tuning knob.)
DEFAULT_BLOCK_FRAMES = 256

# Default seconds of audio rendered after the last MIDI event, so release
# tails of the final note are not cut off. Overridable with --tail.
# (Tuning knob.)
DEFAULT_TAIL_SECONDS = 0.1

# Default location of the rendered WAV file (relative to the project root).
DEFAULT_WAV_PATH = "build/render.wav"

# ---- WAV / PCM output -------------------------------------------------------

# The output WAV is always stereo (the synth is mono, so both channels carry
# the same signal) ...
WAV_CHANNELS = 2

# ... and 16-bit, i.e. 2 bytes per sample.
WAV_SAMPLE_WIDTH_BYTES = 2

# Float samples are expected in [-FULL_SCALE, +FULL_SCALE]; anything louder is
# clipped to that range before conversion to integers.
FULL_SCALE = 1.0

# Largest positive value of a signed 16-bit integer (2**15 - 1). A float sample
# of +FULL_SCALE maps to this value.
PCM16_MAX = 32767

# ---- Standard MIDI File format: chunks and header ---------------------------

# Four-character chunk identifiers that start the header and each track.
MIDI_HEADER_CHUNK_ID = b"MThd"
MIDI_TRACK_CHUNK_ID = b"MTrk"

# Every chunk starts with a 4-byte ID followed by a 4-byte big-endian length,
# so a chunk's payload begins 8 bytes after the chunk start. The header chunk
# length field itself is also 4 bytes, hence the same offset when skipping
# over the header.
MIDI_CHUNK_HEADER_BYTES = 8

# Offset of the length field inside a chunk (right after the 4-byte ID).
MIDI_CHUNK_ID_BYTES = 4

# SMF formats this script can read: 0 = single track, 1 = several simultaneous
# tracks. Format 2 (independent sequences) is not supported.
SUPPORTED_MIDI_FORMATS = (0, 1)

# If the top bit of the header's "division" field is set, time is expressed in
# SMPTE frames instead of ticks per quarter note. Not supported here.
MIDI_DIVISION_SMPTE_FLAG = 0x8000

# ---- MIDI bytes and messages ------------------------------------------------

# Default tempo until a "set tempo" meta event says otherwise: 500 000
# microseconds per quarter note = 120 beats per minute (set by the MIDI spec).
MIDI_DEFAULT_TEMPO_US = 500_000

# Microseconds per second, to convert tempo (us per quarter note) to seconds.
MICROSECONDS_PER_SECOND = 1_000_000.0

# Variable-length quantities store 7 payload bits per byte...
VLQ_DATA_MASK = 0x7F
VLQ_BITS_PER_BYTE = 7
# ...and the top bit means "another byte follows".
MIDI_HIGH_BIT = 0x80

# A byte >= 0x80 is a status byte; a byte < 0x80 is a data byte. Status bytes
# below 0xF0 are channel messages; 0xF0 and above are system messages.
MIDI_STATUS_BIT = 0x80
MIDI_FIRST_SYSTEM_STATUS = 0xF0

# Mask to extract the channel number (0-15) from a channel message's status
# byte, and mask to extract the message kind (the upper nibble).
MIDI_CHANNEL_MASK = 0x0F
MIDI_KIND_MASK = 0xF0

# Channel message kinds (upper nibble of the status byte).
MIDI_NOTE_OFF = 0x80
MIDI_NOTE_ON = 0x90
MIDI_PROGRAM_CHANGE = 0xC0  # has ONE data byte
MIDI_CHANNEL_PRESSURE = 0xD0  # has ONE data byte (all other kinds have two)

# System status bytes.
MIDI_SYSEX_START = 0xF0  # system exclusive: skipped
MIDI_SYSEX_ESCAPE = 0xF7  # sysex continuation / escape: skipped
MIDI_META_EVENT = 0xFF  # meta event (tempo, end of track, text, ...)

# Meta event types we care about.
MIDI_META_SET_TEMPO = 0x51  # payload: 3-byte big-endian us per quarter note
MIDI_META_END_OF_TRACK = 0x2F
MIDI_SET_TEMPO_PAYLOAD_BYTES = 3

# Highest MIDI velocity / data value; used to normalise velocity to 0.0..1.0.
MIDI_MAX_DATA_VALUE = 127.0

# Kinds of event that parse_midi() produces (the MidiEvent.kind field).
EVENT_TEMPO = "tempo"
EVENT_NOTE_ON = "on"
EVENT_NOTE_OFF = "off"

# ---- Pitch -------------------------------------------------------------------

# Concert pitch: MIDI note 69 (A4) is 440 Hz, and each semitone is a factor of
# 2**(1/12) (12-tone equal temperament).
A4_FREQUENCY_HZ = 440.0
A4_MIDI_NOTE = 69
SEMITONES_PER_OCTAVE = 12.0

# ---- Harmonic analysis (THD) tuning ----------------------------------------

# Shortest note, in seconds, that is long enough to give a meaningful
# spectrum measurement. (Tuning knob.)
MIN_ANALYSIS_NOTE_SECONDS = 0.25

# Fraction of the note's length that is discarded at the start and at the end
# before measuring, so that note-on / note-off transients (attack, release,
# click) do not pollute the steady-state spectrum. The measured segment is
# from 20% to 80% of the note. (Tuning knob.)
ANALYSIS_TRIM_START = 0.2
ANALYSIS_TRIM_END = 0.8

# Harmonics included in the THD sum: H2 up to and including H8. The fundamental
# is H1. Harmonics above the Nyquist frequency are skipped automatically.
# (Tuning knob.)
THD_FIRST_HARMONIC = 2
THD_LAST_HARMONIC = 8

# Goertzel needs at least this many samples to say anything useful; with fewer
# it returns 0.
GOERTZEL_MIN_SAMPLES = 8

# Factor of 2 in the Goertzel amplitude formula: a real sinusoid's energy is
# split between a positive and a negative frequency bin, so the single-bin
# magnitude must be doubled to recover the sine's amplitude.
GOERTZEL_REAL_SIGNAL_GAIN = 2.0

# ---- Plotting ----------------------------------------------------------------

# Number of harmonics shown in the optional plot. (Tuning knob.)
PLOT_HARMONIC_COUNT = 16

# Canvas dimensions used by the optional Tkinter plot. (Display tuning knobs.)
PLOT_WIDTH = 1000
PLOT_HEIGHT = 650
PLOT_MARGIN = 60

# Maximum number of waveform points drawn. The signal itself is not modified;
# this only limits the amount of work needed to draw the plot. (Display knob.)
PLOT_MAX_WAVEFORM_POINTS = 2000

# Default settings for the generated single-note MIDI file.
GENERATED_MIDI_PATH = "test/single_note.mid"
GENERATED_NOTE = 69  # A4, 440 Hz
GENERATED_VELOCITY = 100  # MIDI velocity, range 1-127
GENERATED_DURATION = 2.0  # seconds
GENERATED_TEMPO = 120  # beats per minute

# ---- Report formatting -------------------------------------------------------

# Percentage conversion for the printed report.
PERCENT = 100.0

# Milliseconds per second, for printing the minimum note length.
MILLISECONDS_PER_SECOND = 1000

# =============================================================================
# SYNTH API  --  the only part that mirrors src/synth.h. Edit here when the
# synth's functions change.
# =============================================================================

# Signatures of the C functions we call: name -> (return type, [arg types]).
# These must match src/synth.h. ctypes can't read headers, so keep them in
# sync by hand. `c_void_p` is the synth_t* state pointer.
API = {
    "synth_init": (None, [ctypes.c_void_p, ctypes.c_double]),  # (state, sample_rate)
    "synth_note_on": (None, [ctypes.c_void_p, ctypes.c_int]),  # (state, midi_note)
    "synth_note_off": (None, [ctypes.c_void_p, ctypes.c_int]),  # (state, midi_note)
    "synth_all_off": (None, [ctypes.c_void_p]),  # (state)
    "synth_process": (
        None,
        [ctypes.c_void_p, ctypes.POINTER(ctypes.c_float), ctypes.c_uint32],
    ),  # (state, out, frames)
}

# Pointer-to-float type of the audio output buffer argument of synth_process.
FLOAT_POINTER = ctypes.POINTER(ctypes.c_float)


class Synth:
    """Python-side adapter: turns MIDI-ish calls into calls on the C synth.

    The rest of the script only uses note_on / note_off / render, so if the C
    signatures change, adapt the bodies of these three methods (and API above).
    Every argument is wrapped in the explicit ctypes type from the API table,
    so nothing relies on ctypes' implicit conversions.
    """

    def __init__(self, libpath, rate):
        self.lib = ctypes.CDLL(str(Path(libpath).resolve()))
        # Look up each C function, tell ctypes its argument/return types, and
        # keep the configured function object in self.fns so that every call
        # below goes through an object whose types are known to be set.
        self.fns = {}
        for name, (restype, argtypes) in API.items():
            try:
                fn = getattr(self.lib, name)
            except AttributeError:
                raise RuntimeError(
                    f"'{name}' not found in {libpath} - is the API table in "
                    "render_midi.py in sync with src/synth.h?"
                )
            fn.restype = restype
            fn.argtypes = argtypes
            self.fns[name] = fn
        # Allocate the synth's state (zero-initialised by ctypes) and get an
        # explicit void* to it, which is what the C functions take. The cast
        # keeps the underlying array alive for as long as the pointer exists.
        state_array = (STATE_ELEMENT_TYPE * STATE_ELEMENT_COUNT)()
        self.state = ctypes.cast(state_array, ctypes.c_void_p)
        self.fns["synth_init"](self.state, ctypes.c_double(rate))
        self.dsp_time = 0.0  # seconds spent inside the C render call only

    def note_on(self, channel, note, velocity):
        # The synth is monophonic, single-channel and has no velocity yet,
        # so only the note number is passed on.
        self.fns["synth_note_on"](self.state, ctypes.c_int(note))

    def note_off(self, channel, note):
        self.fns["synth_note_off"](self.state, ctypes.c_int(note))

    def render(self, n):
        """Render n frames. Returns a list of n (left, right) float pairs."""
        buf = (ctypes.c_float * n)()
        t = time.perf_counter()
        self.fns["synth_process"](
            self.state, ctypes.cast(buf, FLOAT_POINTER), ctypes.c_uint32(n)
        )
        self.dsp_time += time.perf_counter() - t
        # The synth is mono: put the same sample on both channels.
        return [(sample, sample) for sample in buf]


# =============================================================================
# MIDI FILE PARSING
# =============================================================================


class MidiEvent(NamedTuple):
    """One parsed MIDI event. Fields that don't apply to a kind keep defaults."""

    tick: int  # absolute time, in MIDI ticks
    order: int  # position in the file, to keep same-tick events in file order
    kind: str  # EVENT_TEMPO, EVENT_NOTE_ON or EVENT_NOTE_OFF
    channel: int = 0  # MIDI channel 0-15 (notes only)
    note: int = 0  # MIDI note number 0-127 (notes only)
    velocity: float = 0.0  # 0.0-1.0 (note-on only)
    tempo_us: int = 0  # microseconds per quarter note (tempo only)


def read_vlq(data, pos):
    """Read a MIDI variable-length quantity (7 bits per byte, high bit = more)."""
    value = 0
    while True:
        b = data[pos]
        pos += 1
        value = (value << VLQ_BITS_PER_BYTE) | (b & VLQ_DATA_MASK)
        if (b & MIDI_HIGH_BIT) == 0:  # high bit clear: this was the last byte
            return value, pos


def parse_midi(path):
    """Parse a format 0/1 Standard MIDI File.

    Returns (ticks_per_quarter_note, events) where events is a list of
    MidiEvent sorted by time. `order` keeps events that share a tick in file
    order.
    """
    data = Path(path).read_bytes()
    if data[:MIDI_CHUNK_ID_BYTES] != MIDI_HEADER_CHUNK_ID:
        raise ValueError("not a Standard MIDI File")
    # Header layout (big-endian): length (u32), format (u16), number of
    # tracks (u16), time division (u16). It starts right after "MThd".
    hlen, fmt, ntracks, division = struct.unpack_from(
        ">IHHH", data, MIDI_CHUNK_ID_BYTES
    )
    if fmt not in SUPPORTED_MIDI_FORMATS:
        raise ValueError("only MIDI formats 0 and 1 are supported")
    if division & MIDI_DIVISION_SMPTE_FLAG:
        raise ValueError("SMPTE time division is not supported")
    # Skip the 8-byte chunk header plus however long the header payload is
    # (normally 6 bytes, but the spec allows more).
    pos = MIDI_CHUNK_HEADER_BYTES + hlen
    events = []
    order = 0
    for _ in range(ntracks):
        if data[pos : pos + MIDI_CHUNK_ID_BYTES] != MIDI_TRACK_CHUNK_ID:
            raise ValueError("missing MTrk chunk")
        length = struct.unpack_from(">I", data, pos + MIDI_CHUNK_ID_BYTES)[0]
        chunk_start = pos + MIDI_CHUNK_HEADER_BYTES
        chunk = data[chunk_start : chunk_start + length]
        pos = chunk_start + length

        # Parser state for this track.
        p = 0  # read position inside the chunk
        tick = 0  # absolute time, in MIDI ticks
        running = 0  # last channel status byte, for "running status" (0 = none yet)
        while p < len(chunk):
            delta, p = read_vlq(chunk, p)  # time since the previous event
            tick += delta
            status = chunk[p]
            if status & MIDI_STATUS_BIT:
                p += 1
                if status < MIDI_FIRST_SYSTEM_STATUS:
                    running = status  # remember for "running status" shortcuts
            else:
                # No status byte: reuse the previous channel message's status.
                # (The byte at p is then the first data byte, so p is not advanced.)
                if running == 0:
                    raise ValueError("invalid running status")
                status = running
            if status == MIDI_META_EVENT:
                typ = chunk[p]
                p += 1
                size, p = read_vlq(chunk, p)
                payload = chunk[p : p + size]
                p += size
                if typ == MIDI_META_SET_TEMPO and size == MIDI_SET_TEMPO_PAYLOAD_BYTES:
                    tempo_us = int.from_bytes(payload, "big")  # MIDI is big-endian
                    events.append(
                        MidiEvent(tick, order, EVENT_TEMPO, tempo_us=tempo_us)
                    )
                    order += 1
                elif typ == MIDI_META_END_OF_TRACK:
                    break
            elif status in (MIDI_SYSEX_START, MIDI_SYSEX_ESCAPE):  # skip sysex
                size, p = read_vlq(chunk, p)
                p += size
            else:  # channel message
                kind = status & MIDI_KIND_MASK
                channel = status & MIDI_CHANNEL_MASK
                # Program change and channel pressure carry one data byte;
                # every other channel message carries two.
                if kind in (MIDI_PROGRAM_CHANGE, MIDI_CHANNEL_PRESSURE):
                    data_byte_count = 1
                else:
                    data_byte_count = 2
                data1 = chunk[p]  # for note messages: the note number
                p += 1
                data2 = 0  # for note messages: the velocity
                if data_byte_count == 2:
                    data2 = chunk[p]
                    p += 1
                if kind == MIDI_NOTE_ON and data2 > 0:
                    events.append(
                        MidiEvent(
                            tick,
                            order,
                            EVENT_NOTE_ON,
                            channel=channel,
                            note=data1,
                            velocity=data2 / MIDI_MAX_DATA_VALUE,  # 0.0..1.0
                        )
                    )
                    order += 1
                elif kind == MIDI_NOTE_OFF or (kind == MIDI_NOTE_ON and data2 == 0):
                    # Note-on with velocity 0 is the standard alternative
                    # spelling of note-off.
                    events.append(
                        MidiEvent(
                            tick, order, EVENT_NOTE_OFF, channel=channel, note=data1
                        )
                    )
                    order += 1
    events.sort(key=lambda e: (e.tick, e.order))
    return division, events


# =============================================================================
# ANALYSIS AND OUTPUT
# =============================================================================


class PlayedNote(NamedTuple):
    """A note that was played on its own and is clean enough to analyse."""

    start: int  # sample index at which the note-on was applied
    end: int  # sample index at which the note-off was applied
    note: int  # MIDI note number

    @property
    def length(self):
        """Length of the note in samples."""
        return self.end - self.start


def default_lib():
    """Where `make lib` puts the shared library on this OS."""
    if sys.platform == "win32":
        name = "synth.dll"
    elif sys.platform == "darwin":
        name = "libsynth.dylib"
    else:
        name = "libsynth.so"
    return Path("build") / name


def midi_note_to_hz(note):
    """Frequency of a MIDI note in 12-tone equal temperament (A4 = 440 Hz)."""
    return A4_FREQUENCY_HZ * 2.0 ** ((note - A4_MIDI_NOTE) / SEMITONES_PER_OCTAVE)


def percent_of(amplitude, reference):
    """`amplitude` as a percentage of `reference`; 0 if the reference is silent."""
    if reference > 0.0:
        return PERCENT * amplitude / reference
    return 0.0


def was_interrupted(start, end, note_on_samples):
    """True if some other note-on was applied strictly between start and end.

    The synth is monophonic (last note wins), so such a note was cut short and
    isn't a clean single tone. Both bounds are exclusive: a note-on at `start`
    is the note itself, and one at `end` happens after the note has finished.
    (Side effect: a second note-on at exactly the same sample as `start`, as in
    a chord, is not detected.)
    """
    return any(s > start and s < end for s in note_on_samples)


def goertzel(samples, freq, rate):
    """Amplitude of a single frequency in `samples` (a cheap one-bin DFT).

    A Hann window is applied first: the segment rarely contains a whole number
    of cycles, and without a window the fundamental's energy would smear into
    the harmonic bins and be mistaken for distortion. Dividing by the window's
    sum restores the true amplitude.
    """
    n = len(samples)
    if n < GOERTZEL_MIN_SAMPLES:
        return 0.0
    coeff = 2.0 * math.cos(2.0 * math.pi * freq / rate)
    s1 = 0.0  # filter state one step ago
    s2 = 0.0  # filter state two steps ago
    wsum = 0.0  # sum of the window values, used to normalise the amplitude
    for i, x in enumerate(samples):
        # Hann window: 0.5 - 0.5*cos(2*pi*i/(n-1)) goes smoothly 0 -> 1 -> 0.
        w = 0.5 - 0.5 * math.cos(2.0 * math.pi * i / (n - 1))
        wsum += w
        # Goertzel recurrence: s[i] = x[i] + coeff*s[i-1] - s[i-2].
        s0 = w * x + coeff * s1 - s2
        s2 = s1  # shift the history by one step
        s1 = s0
    # Squared magnitude of the DFT bin, computed from the last two states.
    power = s1 * s1 + s2 * s2 - coeff * s1 * s2
    return GOERTZEL_REAL_SIGNAL_GAIN * math.sqrt(max(0.0, power)) / wsum


def write_wav(path, samples, rate):
    """Write a list of (left, right) float frames as a 16-bit stereo WAV."""

    def to_pcm16(x):
        # Clip to full scale so loud samples don't wrap around, then scale to
        # the integer range (int() truncates towards zero).
        return int(max(-FULL_SCALE, min(FULL_SCALE, x)) * PCM16_MAX)

    with wave.open(str(path), "wb") as w:
        w.setnchannels(WAV_CHANNELS)
        w.setsampwidth(WAV_SAMPLE_WIDTH_BYTES)
        w.setframerate(rate)
        frames = bytearray()
        for left, right in samples:
            # "<hh" = two little-endian signed 16-bit ints (left, right).
            frames += struct.pack("<hh", to_pcm16(left), to_pcm16(right))
        w.writeframes(frames)


def render_frames(synth, audio, frame_count, block):
    """Append `frame_count` rendered frames to `audio`, `block` frames at a time."""
    remaining = frame_count
    while remaining > 0:
        n = min(block, remaining)
        audio.extend(synth.render(n))
        remaining -= n


# =============================================================================
# MIDI GENERATION
# =============================================================================


def encode_vlq(value):
    """Encode a non-negative integer as a MIDI variable-length quantity."""
    if value < 0 or value > 0x0FFFFFFF:
        raise ValueError("MIDI delta time must be between 0 and 0x0FFFFFFF")

    buffer = value & VLQ_DATA_MASK
    result = bytearray()

    while value >> VLQ_BITS_PER_BYTE:
        value >>= VLQ_BITS_PER_BYTE
        buffer <<= 8
        buffer |= MIDI_HIGH_BIT | (value & VLQ_DATA_MASK)

    while True:
        result.append(buffer & 0xFF)
        if buffer & MIDI_HIGH_BIT:
            buffer >>= 8
        else:
            break

    return bytes(result)


def generate_single_note_midi(
    filename=GENERATED_MIDI_PATH,
    note=GENERATED_NOTE,
    velocity=GENERATED_VELOCITY,
    duration=GENERATED_DURATION,
    tempo=GENERATED_TEMPO,
):
    """Write a format-0 MIDI file containing one note-on and one note-off."""
    if not 0 <= note <= 127:
        raise ValueError("MIDI note must be between 0 and 127")
    if not 1 <= velocity <= 127:
        raise ValueError("MIDI velocity must be between 1 and 127")
    if duration <= 0.0:
        raise ValueError("Note duration must be greater than zero")
    if not 1 <= tempo <= 0xFFFFFF:
        raise ValueError("Tempo must be between 1 and 16777215 BPM")

    ticks_per_beat = 480
    ticks_per_second = ticks_per_beat * tempo / 60.0
    duration_ticks = round(duration * ticks_per_second)
    if duration_ticks > 0x0FFFFFFF:
        raise ValueError("Note duration is too long for a MIDI delta time")

    # MIDI tempo is stored as microseconds per quarter note, not BPM.
    tempo_us = round(60_000_000 / tempo)
    if tempo_us > 0xFFFFFF:
        raise ValueError("Tempo cannot be represented by a MIDI tempo event")

    track = bytearray()

    # Set tempo meta event: delta=0, FF 51 03, then 3-byte big-endian tempo.
    track += b"\x00\xff\x51\x03"
    track += tempo_us.to_bytes(3, "big")

    # Note-on at tick zero, on MIDI channel 1 (status 0x90).
    track += b"\x00"
    track += bytes((MIDI_NOTE_ON, note, velocity))

    # Note-off after the requested duration.
    track += encode_vlq(duration_ticks)
    track += bytes((MIDI_NOTE_OFF, note, 0))

    # End-of-track meta event.
    track += b"\x00\xff\x2f\x00"

    # Standard MIDI File header: format 0, one track, 480 ticks per beat.
    header = struct.pack(">4sIHHH", MIDI_HEADER_CHUNK_ID, 6, 0, 1, ticks_per_beat)
    track_chunk = struct.pack(">4sI", MIDI_TRACK_CHUNK_ID, len(track)) + track

    path = Path(filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + track_chunk)
    print(
        f"Generated MIDI: {path} "
        f"(note={note}, velocity={velocity}, duration={duration:.3f}s, tempo={tempo} BPM)"
    )
    return path


# =============================================================================
# PLOTTING (Python standard library only)
# =============================================================================


def plot_waveform_and_harmonics(samples, sample_rate, note):
    """Display a waveform and H1..Hn amplitudes using Tkinter Canvas.

    Tkinter is part of Python's standard library on most desktop installations.
    No third-party Python packages are required. The harmonic measurements use
    the same Goertzel implementation and Hann window as the THD report.
    """
    if not samples:
        raise ValueError("Cannot plot an empty audio signal")

    try:
        import tkinter as tk
    except ImportError as exc:
        raise RuntimeError(
            "Tkinter is not available in this Python installation; "
            "install your OS Python Tk package to enable --plot."
        ) from exc

    fundamental_hz = midi_note_to_hz(note)
    sample_count = len(samples)

    # Use the central 60% for harmonic analysis, matching the THD report's
    # trimming strategy and avoiding note-on / note-off transients.
    analysis_start = int(sample_count * ANALYSIS_TRIM_START)
    analysis_end = int(sample_count * ANALYSIS_TRIM_END)
    analysis_samples = samples[analysis_start:analysis_end]
    if len(analysis_samples) < GOERTZEL_MIN_SAMPLES:
        raise ValueError("Not enough samples to plot harmonic amplitudes")

    harmonic_data = []
    nyquist = sample_rate / 2.0
    for harmonic in range(1, PLOT_HARMONIC_COUNT + 1):
        frequency = fundamental_hz * harmonic
        if frequency >= nyquist:
            break
        amplitude = goertzel(analysis_samples, frequency, sample_rate)
        harmonic_data.append((harmonic, frequency, amplitude))

    h1 = harmonic_data[0][2] if harmonic_data else 0.0

    root = tk.Tk()
    root.title(f"Synth analysis — MIDI note {note} ({fundamental_hz:.2f} Hz)")
    canvas = tk.Canvas(
        root,
        width=PLOT_WIDTH,
        height=PLOT_HEIGHT,
        background="white",
        highlightthickness=0,
    )
    canvas.pack(fill="both", expand=True)
    # Force a readable text color: on macOS dark mode, Tk's default canvas
    # text color is white, which is invisible on our white background.
    TEXT_COLOR = "#222222"
    _create_text = canvas.create_text

    def create_text(*args, **kwargs):
        kwargs.setdefault("fill", TEXT_COLOR)
        return _create_text(*args, **kwargs)

    canvas.create_text = create_text

    def draw_line(x1, y1, x2, y2, color="#555555", width=1):
        canvas.create_line(x1, y1, x2, y2, fill=color, width=width)

    # ---- Waveform plot ----------------------------------------------------
    canvas.create_text(
        PLOT_WIDTH / 2,
        20,
        text="Waveform",
        font=("TkDefaultFont", 14, "bold"),
    )

    wave_left = PLOT_MARGIN
    wave_right = PLOT_WIDTH - PLOT_MARGIN
    wave_top = 45
    wave_bottom = 285
    wave_center = (wave_top + wave_bottom) / 2.0
    draw_line(wave_left, wave_center, wave_right, wave_center, "#999999")
    draw_line(wave_left, wave_top, wave_left, wave_bottom, "#555555")
    draw_line(wave_left, wave_bottom, wave_right, wave_bottom, "#555555")

    # Show only a few cycles from the steady-state part of the note. Plotting
    # the whole note would put hundreds of cycles into ~1000 pixels and render
    # as a solid block.
    WAVE_CYCLES = 4
    cycle_samples = sample_rate / fundamental_hz
    view_len = max(GOERTZEL_MIN_SAMPLES, int(cycle_samples * WAVE_CYCLES))
    view_start = analysis_start
    view = samples[view_start : view_start + view_len]
    view_count = len(view)

    peak = max((abs(value) for value in view), default=0.0)
    if peak <= 0.0:
        peak = 1.0

    amp_scale = (wave_bottom - wave_top) * 0.45
    coords = []
    for i, value in enumerate(view):
        x = wave_left + i * (wave_right - wave_left) / max(1, view_count - 1)
        y = wave_center - value / peak * amp_scale
        coords.extend((x, y))
    if len(coords) >= 4:
        canvas.create_line(*coords, fill="#1769aa", width=2)

    start_ms = view_start / sample_rate * 1000.0
    span_ms = view_count / sample_rate * 1000.0
    canvas.create_text(
        wave_left, wave_bottom + 15, text=f"{start_ms:.1f} ms", anchor="w"
    )
    canvas.create_text(
        wave_right,
        wave_bottom + 15,
        text=f"{start_ms + span_ms:.1f} ms  ({WAVE_CYCLES} cycles)",
        anchor="e",
    )
    canvas.create_text(
        wave_left,
        wave_top - 8,
        text=f"Peak amplitude (whole note): {max(abs(v) for v in samples):.5f}",
        anchor="w",
    )
    # ---- Harmonic bar plot -----------------------------------------------
    chart_title_y = 330
    canvas.create_text(
        PLOT_WIDTH / 2,
        chart_title_y,
        text="Harmonic amplitudes (relative to H1)",
        font=("TkDefaultFont", 14, "bold"),
    )

    chart_left = PLOT_MARGIN
    chart_right = PLOT_WIDTH - PLOT_MARGIN
    chart_top = 375
    chart_bottom = 555
    draw_line(chart_left, chart_top, chart_left, chart_bottom)
    draw_line(chart_left, chart_bottom, chart_right, chart_bottom)

    percentages = [percent_of(amplitude, h1) for _, _, amplitude in harmonic_data]
    max_percent = max([100.0] + percentages)
    # Round the vertical scale up to a readable 1/2/5/10-style boundary.
    scale_step = 10.0 ** math.floor(math.log10(max_percent))
    scale_max = math.ceil(max_percent / scale_step) * scale_step
    if scale_max < max_percent:
        scale_max = max_percent

    for grid in range(5):
        value = scale_max * grid / 4.0
        y = chart_bottom - (value / scale_max) * (chart_bottom - chart_top)
        draw_line(chart_left, y, chart_right, y, "#dddddd")
        canvas.create_text(chart_left - 8, y, text=f"{value:.0f}%", anchor="e")

    if harmonic_data:
        slot_width = (chart_right - chart_left) / len(harmonic_data)
        bar_width = slot_width * 0.58
        for index, (harmonic, frequency, amplitude) in enumerate(harmonic_data):
            percent = percent_of(amplitude, h1)
            bar_height = percent / scale_max * (chart_bottom - chart_top)
            center_x = chart_left + (index + 0.5) * slot_width
            canvas.create_rectangle(
                center_x - bar_width / 2,
                chart_bottom - bar_height,
                center_x + bar_width / 2,
                chart_bottom,
                fill="#3979a8",
                outline="",
            )
            canvas.create_text(
                center_x,
                chart_bottom + 13,
                text=f"H{harmonic}",
                anchor="n",
            )
            canvas.create_text(
                center_x,
                chart_bottom - bar_height - 9,
                text=f"{percent:.1f}%",
                anchor="s",
                font=("TkDefaultFont", 8),
            )

    canvas.create_text(
        PLOT_WIDTH / 2,
        625,
        text=(
            f"Fundamental: {fundamental_hz:.2f} Hz | "
            f"H1 amplitude: {h1:.6f} | "
            f"Analysis: {len(analysis_samples)} samples"
        ),
    )

    root.mainloop()


# =============================================================================
# MAIN: play the MIDI events into the synth, then report
# =============================================================================


def main():
    ap = argparse.ArgumentParser(
        description="Render a MIDI file through the synth, report THD, and optionally plot it."
    )
    ap.add_argument("midi", nargs="?", help="input MIDI file")
    ap.add_argument(
        "--generate-single-note",
        nargs="?",
        const=GENERATED_MIDI_PATH,
        metavar="PATH",
        help="generate a one-note MIDI file and render it (default: %(const)s)",
    )
    ap.add_argument(
        "--note", type=int, default=GENERATED_NOTE, help="generated MIDI note (0-127)"
    )
    ap.add_argument(
        "--velocity",
        type=int,
        default=GENERATED_VELOCITY,
        help="generated note velocity (1-127)",
    )
    ap.add_argument(
        "--duration",
        type=float,
        default=GENERATED_DURATION,
        help="generated note duration in seconds",
    )
    ap.add_argument(
        "--tempo", type=int, default=GENERATED_TEMPO, help="generated MIDI tempo in BPM"
    )
    ap.add_argument(
        "--plot",
        action="store_true",
        help="plot the longest clean note waveform and harmonics",
    )
    ap.add_argument("--lib", default=str(default_lib()), help="synth shared library")
    ap.add_argument("--wav", default=DEFAULT_WAV_PATH)
    ap.add_argument("--rate", type=int, default=DEFAULT_SAMPLE_RATE_HZ)
    ap.add_argument(
        "--block",
        type=int,
        default=DEFAULT_BLOCK_FRAMES,
        help="frames per render call",
    )
    ap.add_argument(
        "--tail",
        type=float,
        default=DEFAULT_TAIL_SECONDS,
        help=f"seconds rendered after the last event (default {DEFAULT_TAIL_SECONDS})",
    )
    args = ap.parse_args()

    if args.generate_single_note is not None:
        midi_path = generate_single_note_midi(
            args.generate_single_note,
            note=args.note,
            velocity=args.velocity,
            duration=args.duration,
            tempo=args.tempo,
        )
    elif args.midi:
        midi_path = Path(args.midi)
    else:
        ap.error("provide an input MIDI file or use --generate-single-note")

    ppq, events = parse_midi(midi_path)
    synth = Synth(args.lib, args.rate)

    tempo = MIDI_DEFAULT_TEMPO_US  # microseconds per quarter note
    tick = 0  # MIDI time of the previous event
    seconds = 0.0  # wall-clock position of the current event in the song
    sample_cursor = 0  # how many audio frames have been rendered so far
    audio = []  # rendered (left, right) frames
    active_starts = {}  # (channel, note) -> sample position where it started
    on_log = []  # sample position of every note-on (to spot overlaps)
    analysis_candidates = []  # PlayedNote list: notes clean enough to analyse
    min_analysis_frames = int(args.rate * MIN_ANALYSIS_NOTE_SECONDS)
    t0 = time.perf_counter()

    for ev in events:
        # Convert the event's MIDI tick to a time using the current tempo, then
        # to a sample position, and render audio up to that point first.
        # (ticks) * (us per quarter) / (ticks per quarter) = microseconds.
        seconds += (ev.tick - tick) * tempo / MICROSECONDS_PER_SECOND / ppq
        tick = ev.tick
        # round() rounds halves to the nearest even integer; the resulting
        # difference of at most one sample is inaudible.
        target = round(seconds * args.rate)
        if target > sample_cursor:
            render_frames(synth, audio, target - sample_cursor, args.block)
            sample_cursor = target

        # Now apply the event itself.
        if ev.kind == EVENT_TEMPO:
            tempo = ev.tempo_us  # affects the time of all later events
        elif ev.kind == EVENT_NOTE_ON:
            synth.note_on(ev.channel, ev.note, ev.velocity)
            active_starts[(ev.channel, ev.note)] = sample_cursor
            on_log.append(sample_cursor)
        elif ev.kind == EVENT_NOTE_OFF:
            synth.note_off(ev.channel, ev.note)
            key = (ev.channel, ev.note)
            if key in active_starts:
                start = active_starts.pop(key)
                end = sample_cursor
                # Only keep notes that nothing interrupted and that last at
                # least MIN_ANALYSIS_NOTE_SECONDS.
                if (
                    not was_interrupted(start, end, on_log)
                    and end - start >= min_analysis_frames
                ):
                    analysis_candidates.append(PlayedNote(start, end, ev.note))

    # Render a short tail after the last event.
    render_frames(synth, audio, int(args.rate * args.tail), args.block)

    elapsed = time.perf_counter() - t0
    dsp = synth.dsp_time
    Path(args.wav).parent.mkdir(parents=True, exist_ok=True)
    write_wav(args.wav, audio, args.rate)

    # ---- performance report ----
    # "Synth render time" counts only time inside the C synth, so it isn't
    # swamped by Python/ctypes overhead. Real-time factor = how many times
    # faster than real time it rendered.
    audio_duration = len(audio) / args.rate
    print(f"WAV: {args.wav}")
    print(
        f"Sample rate: {args.rate} Hz | Frames: {len(audio)} | Duration: {audio_duration:.3f} s"
    )
    print(f"Total wall time (incl. Python overhead): {elapsed:.4f} s")
    if dsp > 0.0 and audio_duration > 0.0:
        print(f"Synth render time: {dsp:.4f} s")
        print(f"Real-time factor: {audio_duration / dsp:.1f}x")
        print(
            f"Estimated synth CPU load: {PERCENT * dsp / audio_duration:.3f}% of one real-time core"
        )

    # ---- harmonic analysis ----
    # Take the longest clean note, skip its first and last 20% (note-on/off
    # transitions), and measure the fundamental and harmonics 2-8 with a
    # Goertzel filter. THD = sqrt(sum of harmonic^2) / fundamental. A pure
    # sine should give ~0%.
    if analysis_candidates:
        # If several notes are equally long, the earliest one is used.
        longest = max(analysis_candidates, key=lambda n: n.length)
        lo = longest.start + int(longest.length * ANALYSIS_TRIM_START)
        hi = longest.start + int(longest.length * ANALYSIS_TRIM_END)
        # Average the two channels to mono (they are identical for this synth,
        # but this stays correct if the synth ever becomes stereo).
        segment = [(left + right) / 2.0 for left, right in audio[lo:hi]]
        freq = midi_note_to_hz(longest.note)
        nyquist = args.rate / 2  # highest frequency representable at this rate
        fundamental = goertzel(segment, freq, args.rate)
        harmonics = [
            goertzel(segment, freq * k, args.rate)
            for k in range(THD_FIRST_HARMONIC, THD_LAST_HARMONIC + 1)
            if freq * k < nyquist  # skip harmonics above Nyquist (they alias)
        ]
        harmonic_rss = math.sqrt(sum(x * x for x in harmonics))
        thd_percent = percent_of(harmonic_rss, fundamental)
        print(
            f"Harmonic analysis: MIDI note {longest.note}, {freq:.2f} Hz, {len(segment)} samples"
        )
        print(f"  H1 fundamental: {fundamental:.6f}")
        for k, amp in enumerate(harmonics, THD_FIRST_HARMONIC):
            print(f"  H{k}: {amp:.6f} ({percent_of(amp, fundamental):.3f}% of H1)")
        print(f"  THD (H{THD_FIRST_HARMONIC}-H{THD_LAST_HARMONIC}): {thd_percent:.3f}%")

        if args.plot:
            # Plot the complete held note waveform; the plotter trims its
            # internal harmonic-analysis window to avoid note transients.
            note_samples = [
                (left + right) / 2.0
                for left, right in audio[longest.start : longest.end]
            ]
            plot_waveform_and_harmonics(note_samples, args.rate, longest.note)
    else:
        print(
            "Harmonic analysis: no un-overlapped note held for at least "
            f"{int(MIN_ANALYSIS_NOTE_SECONDS * MILLISECONDS_PER_SECOND)} ms; use a sustained note."
        )


if __name__ == "__main__":
    main()
