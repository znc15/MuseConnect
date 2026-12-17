// Shared calm motion tokens: lightweight ease-out transitions with zero bounce.

export const EASE_OUT = [0.2, 0, 0, 1] as const;
export const EASE_IN = [0.4, 0, 1, 1] as const;
export const EASE_IN_OUT = [0.4, 0, 0.2, 1] as const;
export const EASE_DRAWER = [0.2, 0, 0, 1] as const;

export const EASE_OUT_CSS = "cubic-bezier(0.2, 0, 0, 1)";

export const SPRING_PRESS = {
  duration: 0.14,
  ease: EASE_OUT,
} as const;

export const SPRING_SWAP = {
  duration: 0.16,
  ease: EASE_OUT,
} as const;

export const SPRING_PANEL = {
  duration: 0.18,
  ease: EASE_OUT,
} as const;

export const SPRING_LAYOUT = {
  duration: 0.18,
  ease: EASE_OUT,
} as const;

export const SPRING_MOUSE = {
  stiffness: 420,
  damping: 42,
  mass: 0.6,
} as const;

export const SPRING_GLIDE = {
  stiffness: 600,
  damping: 50,
  mass: 0.5,
} as const;

export const SPRING_MORPH = {
  duration: 0.18,
  ease: EASE_OUT,
} as const;
