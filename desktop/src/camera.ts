import {RefObject, useCallback, useEffect, useRef, useState} from 'react';

export type CameraZone = -1 | 0 | 1;

type Options = {
  stageRef: RefObject<HTMLDivElement | null>;
  reticleRef?: RefObject<HTMLDivElement | null>;
  enabled: boolean;
  edgePan: boolean;
  tiltWings: boolean;
  quiet: boolean;
  blocked: boolean;
  onPan?: (from: CameraZone, to: CameraZone, camX: number, trigger: string) => void;
};

// Generous center deadzone [0.22 .. 0.78] (56% of viewport width) prevents accidental drift.
const DEADZONE_LOW = 0.22;
const DEADZONE_HIGH = 0.78;
const OUTER_EDGE = 0.035;

// Critically damped spring constants for silky 60-165Hz motion.
const STIFFNESS = 140;
const DAMPING = 24;
const SETTLE_POS = 0.0008;
const SETTLE_VEL = 0.0015;

function clamp(v: number, lo: number, hi: number): number {
  return v < lo ? lo : v > hi ? hi : v;
}

function smoothstep(edge0: number, edge1: number, x: number): number {
  const t = clamp((x - edge0) / (edge1 - edge0), 0, 1);
  return t * t * (3 - 2 * t);
}

function zoneOf(x: number, prev: CameraZone): CameraZone {
  // Small hysteresis prevents flickering right on a threshold.
  if (prev === -1) return x > -0.35 ? (x > 0.45 ? 1 : 0) : -1;
  if (prev === 1) return x < 0.35 ? (x < -0.45 ? -1 : 0) : 1;
  if (x <= -0.45) return -1;
  if (x >= 0.45) return 1;
  return 0;
}

function focusedWing(): CameraZone | null {
  const el = document.activeElement;
  if (!el || !(el instanceof HTMLElement)) return null;
  if (!el.matches('input, textarea, select, [contenteditable="true"]')) return null;
  if (el.closest('.wing-left')) return -1;
  if (el.closest('.wing-right')) return 1;
  return null;
}

export function useHudCamera({
  stageRef,
  reticleRef,
  enabled,
  edgePan,
  tiltWings,
  quiet,
  blocked,
  onPan,
}: Options) {
  const [zone, setZoneState] = useState<CameraZone>(0);

  const posRef = useRef(0);
  const velRef = useRef(0);
  const targetRef = useRef(0);
  const pinnedRef = useRef<CameraZone | null>(null);
  const zoneRef = useRef<CameraZone>(0);
  const triggerRef = useRef<string>('glide');
  const rafRef = useRef<number>(0);
  const lastTsRef = useRef<number>(0);

  const tiltRef = useRef(tiltWings);
  tiltRef.current = tiltWings;
  const quietRef = useRef(quiet);
  quietRef.current = quiet;
  const onPanRef = useRef(onPan);
  onPanRef.current = onPan;

  const paint = useCallback((x: number) => {
    const stage = stageRef.current;
    if (stage) {
      stage.style.setProperty('--cam-x', x.toFixed(4));
      const depthScale = tiltRef.current && !quietRef.current ? 1 : 0;
      const leftDist = clamp((x + 1) * 0.5, 0, 1); // 0 when focused left, 1 when far right
      const rightDist = clamp((1 - x) * 0.5, 0, 1); // 0 when focused right, 1 when far left
      const centerDist = Math.abs(x);

      // Flat optical-friendly depth (scale + opacity, no rotateY so WebGL2 Liquid Glass refracts cleanly)
      stage.style.setProperty('--left-scale', (1 - leftDist * 0.03 * depthScale).toFixed(4));
      stage.style.setProperty('--right-scale', (1 - rightDist * 0.03 * depthScale).toFixed(4));
      stage.style.setProperty('--left-op', (1 - leftDist * 0.30).toFixed(3));
      stage.style.setProperty('--right-op', (1 - rightDist * 0.30).toFixed(3));
      stage.style.setProperty('--center-op', (1 - centerDist * 0.22).toFixed(3));
      stage.style.setProperty('--center-scale', (1 - centerDist * 0.025 * depthScale).toFixed(4));
    }
    const reticle = reticleRef?.current;
    if (reticle) {
      reticle.style.setProperty('--cam-pct', `${((x + 1) * 50).toFixed(2)}%`);
    }

    const nextZone = zoneOf(x, zoneRef.current);
    if (nextZone !== zoneRef.current) {
      const prev = zoneRef.current;
      zoneRef.current = nextZone;
      setZoneState(nextZone);
      onPanRef.current?.(prev, nextZone, Number(x.toFixed(2)), triggerRef.current);
    }
  }, [stageRef, reticleRef]);

  const stopLoop = useCallback(() => {
    if (rafRef.current) {
      cancelAnimationFrame(rafRef.current);
      rafRef.current = 0;
    }
    lastTsRef.current = 0;
  }, []);

  const ensureRunning = useCallback(() => {
    if (quietRef.current) {
      stopLoop();
      posRef.current = targetRef.current;
      velRef.current = 0;
      paint(posRef.current);
      return;
    }
    if (rafRef.current) return;

    const tick = (ts: number) => {
      if (!lastTsRef.current) {
        lastTsRef.current = ts;
        rafRef.current = requestAnimationFrame(tick);
        return;
      }
      const dt = Math.min(0.04, Math.max(0.001, (ts - lastTsRef.current) / 1000));
      lastTsRef.current = ts;

      const x = posRef.current;
      const v = velRef.current;
      const target = targetRef.current;
      const force = (target - x) * STIFFNESS - v * DAMPING;
      const nextV = v + force * dt;
      const nextX = clamp(x + nextV * dt, -1, 1);

      if (Math.abs(target - nextX) < SETTLE_POS && Math.abs(nextV) < SETTLE_VEL) {
        posRef.current = target;
        velRef.current = 0;
        paint(target);
        rafRef.current = 0;
        lastTsRef.current = 0;
        return;
      }

      posRef.current = nextX;
      velRef.current = nextV;
      paint(nextX);
      rafRef.current = requestAnimationFrame(tick);
    };

    rafRef.current = requestAnimationFrame(tick);
  }, [paint, stopLoop]);

  const setTarget = useCallback((nextTarget: number, trigger: string, pin: CameraZone | null = null) => {
    targetRef.current = clamp(nextTarget, -1, 1);
    triggerRef.current = trigger;
    pinnedRef.current = pin;
    ensureRunning();
  }, [ensureRunning]);

  const panTo = useCallback((next: CameraZone, trigger = 'click') => {
    const clamped: CameraZone = next < 0 ? -1 : next > 0 ? 1 : 0;
    setTarget(clamped, trigger, clamped === 0 ? null : clamped);
  }, [setTarget]);

  const step = useCallback((delta: -1 | 1, trigger = 'click') => {
    panTo((zoneRef.current + delta) as CameraZone, trigger);
  }, [panTo]);

  // Repaint on mount / tilt toggle / disable
  useEffect(() => {
    if (!enabled) {
      pinnedRef.current = null;
      targetRef.current = 0;
      posRef.current = 0;
      velRef.current = 0;
      stopLoop();
      paint(0);
    } else {
      paint(posRef.current);
    }
  }, [enabled, tiltWings, quiet, paint, stopLoop]);

  useEffect(() => () => stopLoop(), [stopLoop]);

  // Keyboard shortcuts: Alt+Left / Alt+Right, Ctrl+1 / 2 / 3
  useEffect(() => {
    if (!enabled || blocked) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.altKey && !e.ctrlKey && !e.metaKey && e.key === 'ArrowLeft') {
        e.preventDefault();
        step(-1, 'key');
      } else if (e.altKey && !e.ctrlKey && !e.metaKey && e.key === 'ArrowRight') {
        e.preventDefault();
        step(1, 'key');
      } else if ((e.ctrlKey || e.metaKey) && !e.altKey) {
        if (e.key === '1') { e.preventDefault(); panTo(-1, 'key'); }
        else if (e.key === '2') { e.preventDefault(); panTo(0, 'key'); }
        else if (e.key === '3') { e.preventDefault(); panTo(1, 'key'); }
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [enabled, blocked, panTo, step]);

  // Continuous spring glide sensor with generous center deadzone
  useEffect(() => {
    if (!enabled || blocked || !edgePan) return;

    const onMove = (e: PointerEvent) => {
      if (e.pointerType !== 'mouse' || e.buttons !== 0) return;
      // Ignore top bar and bottom glass dock bands so clicking controls never pulls the camera away
      const h = window.innerHeight || 1;
      if (e.clientY < 60 || e.clientY > h - 84) return;

      // Never pull away while user is actively typing in a wing input
      const activeWing = focusedWing();
      if (activeWing !== null) return;

      const w = window.innerWidth || 1;
      const ratio = clamp(e.clientX / w, 0, 1);

      // If user explicitly pinned left/right wing, hold until cursor crosses back toward center
      const pin = pinnedRef.current;
      if (pin === -1) {
        if (ratio < 0.56) return;
        pinnedRef.current = null;
      } else if (pin === 1) {
        if (ratio > 0.44) return;
        pinnedRef.current = null;
      }

      let nextTarget = 0;
      if (ratio < DEADZONE_LOW) {
        nextTarget = -smoothstep(DEADZONE_LOW, OUTER_EDGE, ratio);
      } else if (ratio > DEADZONE_HIGH) {
        nextTarget = smoothstep(DEADZONE_HIGH, 1 - OUTER_EDGE, ratio);
      } else {
        // Inside center deadzone: smoothly settle to 0 if returning from a glide
        nextTarget = 0;
      }

      if (Math.abs(nextTarget - targetRef.current) > 0.008) {
        targetRef.current = nextTarget;
        triggerRef.current = 'glide';
        ensureRunning();
      }
    };

    window.addEventListener('pointermove', onMove, {passive: true});
    return () => window.removeEventListener('pointermove', onMove);
  }, [enabled, blocked, edgePan, ensureRunning]);

  return {zone, panTo, step};
}
