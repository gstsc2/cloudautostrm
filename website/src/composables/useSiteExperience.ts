import { ref } from 'vue'

export type SiteTheme = 'daylight' | 'cinema'

const OVERRIDE_KEY = 'cloudautostrm_theme_override'
const OVERRIDE_TTL_MS = 8 * 60 * 60 * 1000

function resolveAutoTheme(): SiteTheme {
  if (typeof window === 'undefined') return 'daylight'
  try {
    if (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) {
      return 'cinema'
    }
  } catch {
    // Ignore unsupported matchMedia
  }
  const hour = new Date().getHours()
  return hour >= 6 && hour < 19 ? 'daylight' : 'cinema'
}

function readManualOverride(): SiteTheme | null {
  if (typeof window === 'undefined') return null
  try {
    const raw = window.localStorage.getItem(OVERRIDE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as { theme?: string; at?: number }
    if (
      (parsed.theme === 'daylight' || parsed.theme === 'cinema') &&
      typeof parsed.at === 'number' &&
      Date.now() - parsed.at < OVERRIDE_TTL_MS
    ) {
      return parsed.theme
    }
    window.localStorage.removeItem(OVERRIDE_KEY)
  } catch {
    // Ignore storage errors
  }
  return null
}

function saveManualOverride(next: SiteTheme | null) {
  if (typeof window === 'undefined') return
  try {
    if (!next) {
      window.localStorage.removeItem(OVERRIDE_KEY)
    } else {
      window.localStorage.setItem(OVERRIDE_KEY, JSON.stringify({ theme: next, at: Date.now() }))
    }
  } catch {
    // Ignore storage errors
  }
}

const initialOverride = readManualOverride()
const theme = ref<SiteTheme>(initialOverride ?? resolveAutoTheme())
const isAutoTheme = ref<boolean>(initialOverride === null)
const soundEnabled = ref(false)

let audioCtx: AudioContext | null = null

function getAudioContext(): AudioContext | null {
  if (typeof window === 'undefined') return null
  if (!audioCtx) {
    const Ctx = window.AudioContext || (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext
    if (Ctx) {
      audioCtx = new Ctx()
    }
  }
  if (audioCtx && audioCtx.state === 'suspended') {
    void audioCtx.resume()
  }
  return audioCtx
}

function playTone(freq: number, duration = 0.06, gainPeak = 0.028, type: OscillatorType = 'sine', endFreq?: number) {
  if (!soundEnabled.value) return
  const ctx = getAudioContext()
  if (!ctx) return
  const now = ctx.currentTime
  const osc = ctx.createOscillator()
  const gain = ctx.createGain()
  osc.type = type
  osc.frequency.setValueAtTime(freq, now)
  if (endFreq) {
    osc.frequency.exponentialRampToValueAtTime(endFreq, now + duration)
  }
  gain.gain.setValueAtTime(0.0001, now)
  gain.gain.exponentialRampToValueAtTime(gainPeak, now + 0.008)
  gain.gain.exponentialRampToValueAtTime(0.0001, now + duration)
  osc.connect(gain)
  gain.connect(ctx.destination)
  osc.start(now)
  osc.stop(now + duration + 0.01)
}

export function playTick(freq = 640) {
  playTone(freq, 0.045, 0.018, 'triangle', freq * 0.72)
}

export function playSwitch(isBright = true) {
  playTone(isBright ? 520 : 380, 0.14, 0.026, 'sine', isBright ? 780 : 260)
}

export function playPulse() {
  if (!soundEnabled.value) return
  playTone(220, 0.22, 0.032, 'sine', 110)
  setTimeout(() => playTone(660, 0.12, 0.016, 'triangle', 880), 40)
}

function applyDomTheme(next: SiteTheme) {
  if (typeof document === 'undefined') return
  const root = document.documentElement
  if (next === 'cinema') {
    root.classList.add('theme-cinema')
    root.classList.add('dark')
  } else {
    root.classList.remove('theme-cinema')
    root.classList.remove('dark')
  }
  const metaTheme = document.querySelector('meta[name="theme-color"]')
  if (metaTheme) {
    metaTheme.setAttribute('content', next === 'cinema' ? '#09090b' : '#ebedf0')
  }
}

let autoListenersBound = false

function syncAutoTheme() {
  const override = readManualOverride()
  if (override) {
    isAutoTheme.value = false
    if (theme.value !== override) {
      theme.value = override
      applyDomTheme(override)
    }
    return
  }
  isAutoTheme.value = true
  const autoNext = resolveAutoTheme()
  if (theme.value !== autoNext) {
    theme.value = autoNext
    applyDomTheme(autoNext)
  }
}

if (typeof window !== 'undefined' && !autoListenersBound) {
  autoListenersBound = true
  applyDomTheme(theme.value)
  try {
    const mq = window.matchMedia('(prefers-color-scheme: dark)')
    if (typeof mq.addEventListener === 'function') {
      mq.addEventListener('change', syncAutoTheme)
    }
  } catch {
    // Ignore
  }
  window.setInterval(syncAutoTheme, 60_000)
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) syncAutoTheme()
  })
}

export function useSiteExperience() {
  function toggleSound() {
    soundEnabled.value = !soundEnabled.value
    if (soundEnabled.value) {
      getAudioContext()
      playTone(587.33, 0.11, 0.025, 'sine', 880)
    }
  }

  function toggleTheme(event?: MouseEvent) {
    const next: SiteTheme = theme.value === 'daylight' ? 'cinema' : 'daylight'
    const autoExpected = resolveAutoTheme()
    if (next === autoExpected) {
      saveManualOverride(null)
      isAutoTheme.value = true
    } else {
      saveManualOverride(next)
      isAutoTheme.value = false
    }
    const doc = document as Document & {
      startViewTransition?: (cb: () => void) => { ready: Promise<void> }
    }

    const x = event?.clientX ?? window.innerWidth / 2
    const y = event?.clientY ?? 36
    const maxRadius = Math.hypot(
      Math.max(x, window.innerWidth - x),
      Math.max(y, window.innerHeight - y),
    )

    playSwitch(next === 'daylight')

    if (!doc.startViewTransition || window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      theme.value = next
      applyDomTheme(next)
      return
    }

    const transition = doc.startViewTransition(() => {
      theme.value = next
      applyDomTheme(next)
    })

    transition.ready
      .then(() => {
        document.documentElement.animate(
          {
            clipPath: [
              `circle(0px at ${x}px ${y}px)`,
              `circle(${maxRadius}px at ${x}px ${y}px)`,
            ],
          },
          {
            duration: 520,
            easing: 'cubic-bezier(0.22, 1, 0.36, 1)',
            pseudoElement: '::view-transition-new(root)',
          },
        )
      })
      .catch(() => {
        // Fallback already applied synchronously
      })
  }

  return {
    theme,
    isAutoTheme,
    soundEnabled,
    toggleTheme,
    toggleSound,
    playTick,
    playSwitch,
    playPulse,
  }
}
