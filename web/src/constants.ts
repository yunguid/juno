import type { Step, VibePreset } from './types'

export const STEPS: { id: Step; label: string; sound?: 'pad' | 'lead' | 'bass' }[] = [
  { id: 'setup', label: '1. Describe' },
  { id: 'pad', label: '2. Chords', sound: 'pad' },
  { id: 'lead', label: '3. Melody', sound: 'lead' },
  { id: 'bass', label: '4. Bass', sound: 'bass' },
  { id: 'complete', label: '5. Export' },
]

export const KEYS = [
  'C major', 'C minor', 'D major', 'D minor',
  'E major', 'E minor', 'F major', 'F minor',
  'G major', 'G minor', 'A major', 'A minor',
  'Bb major', 'Bb minor', 'Eb major', 'Eb minor',
]

export const VIBE_PRESETS: VibePreset[] = [
  {
    id: 'blade-runner-brass',
    title: 'Blade Runner Brass',
    subtitle: 'Cinematic swells & analog lead',
    prompt: 'Vangelis-inspired cinematic synthwave with lush brassy pad swells, an expressive soaring lead melody, and deep pulsing sub bass',
    key: 'C minor',
    bpm: 86,
    bars: 8,
  },
  {
    id: 'midnight-neo-soul',
    title: 'Midnight Neo-Soul',
    subtitle: 'Warm Rhodes chords & pocket groove',
    prompt: 'Late-night neo-soul groove with rich extended electric keyboard chords, lyrical vocal-like synth melody, and warm pocketed bass',
    key: 'Eb major',
    bpm: 84,
    bars: 4,
  },
  {
    id: 'warm-lofi-tape',
    title: 'Warm Lo-Fi Tape',
    subtitle: 'Nostalgic detuned chords & mellow bass',
    prompt: 'Nostalgic analog lo-fi piece with warm tape-saturated chords, sparse dreamy bell melody, and laid-back mellow bassline',
    key: 'F minor',
    bpm: 76,
    bars: 4,
  },
  {
    id: 'deep-analog-pulse',
    title: 'Deep Analog Pulse',
    subtitle: 'Driving Berlin-school electronica',
    prompt: 'Hypnotic analog electronica with evolving dark atmospheric pad, crisp rhythmic arpeggiated melody, and driving octave bass',
    key: 'A minor',
    bpm: 118,
    bars: 8,
  },
]

export const FAVORITES_STORAGE_KEY = 'juno-favorite-patches'
export const RECENTS_STORAGE_KEY = 'juno-recent-patches'
