import {RefObject, useCallback, useEffect, useRef, useState} from 'react';

export type CameraZone = -1 | 0 | 1;
export type EdgeCue = 'left' | 'right' | null;

type Options = {
  stageRef: RefObject<HTMLElement | null>;
  enabled: boolean;
  edgePan: boolean;
  parallax: boolean;
  blocked: boolean;
};

const EDGE_RATIO = 0.075;
const DWELL_MS = 240;
const COOLDOWN_MS = 650;

export function useHudCamera({stageRef, enabled, edgePan, parallax, blocked}: Options) {
  const [zone, setZoneState] = useState<CameraZone>(0);
  const [edgeCue, setEdgeCue] = useState<EdgeCue>(null);
  const zoneRef = useRef<CameraZone>(0);
  const dwellTimer = useRef<number | null>(null);
  const pendingDir = useRef<EdgeCue>(null);
  const cooldownUntil = useRef<number>(0);

  const clearDwell = useCallback(() => {
    if (dwellTimer.current !== null) {
      window.clearTimeout(dwellTimer.current);
      dwellTimer.current = null;
    }
    pendingDir.current = null;
    setEdgeCue(null);
  }, []);

  const panTo = useCallback((next: CameraZone) => {
    const clamped: CameraZone = next < 0 ? -1 : next > 0 ? 1 : 0;
    zoneRef.current = clamped;
    setZoneState(clamped);
    cooldownUntil.current = performance.now() + COOLDOWN_MS;
    clearDwell();
  }, [clearDwell]);

  const step = useCallback((delta: -1 | 1) => {
    panTo((zoneRef.current + delta) as CameraZone);
  }, [panTo]);

  useEffect(() => {
    if (!enabled) {
      zoneRef.current = 0;
      setZoneState(0);
      clearDwell();
    }
  }, [enabled, clearDwell]);

  // Keyboard navigation: Alt+Left / Alt+Right and Ctrl+1/2/3
  useEffect(() => {
    if (!enabled || blocked) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.altKey && !e.ctrlKey && !e.metaKey && e.key === 'ArrowLeft') {
        e.preventDefault();
        step(-1);
      } else if (e.altKey && !e.ctrlKey && !e.metaKey && e.key === 'ArrowRight') {
        e.preventDefault();
        step(1);
      } else if ((e.ctrlKey || e.metaKey) && !e.altKey) {
        if (e.key === '1') { e.preventDefault(); panTo(-1); }
        else if (e.key === '2') { e.preventDefault(); panTo(0); }
        else if (e.key === '3') { e.preventDefault(); panTo(1); }
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [enabled, blocked, panTo, step]);

  // Smooth floating 3D camera parallax + edge-guided panning
  useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return;
    const reducedMedia = window.matchMedia('(prefers-reduced-motion: reduce)');
    let raf = 0;
    let tx = 0, ty = 0, cx = 0, cy = 0;

    const tick = () => {
      raf = 0;
      cx += (tx - cx) * 0.14;
      cy += (ty - cy) * 0.14;
      stage.style.setProperty('--cam-x', `${cx.toFixed(3)}`);
      stage.style.setProperty('--cam-y', `${cy.toFixed(3)}`);
      if (Math.abs(tx - cx) > 0.002 || Math.abs(ty - cy) > 0.002) {
        raf = requestAnimationFrame(tick);
      }
    };

    const schedule = () => {
      if (!raf) raf = requestAnimationFrame(tick);
    };

    const resetLook = () => {
      tx = 0;
      ty = 0;
      schedule();
      clearDwell();
    };

    if (!enabled || blocked) {
      resetLook();
      return () => cancelAnimationFrame(raf);
    }

    const onMove = (e: PointerEvent) => {
      if (e.pointerType !== 'mouse') return;
      const w = window.innerWidth || 1;
      const h = window.innerHeight || 1;
      const nx = Math.max(-1, Math.min(1, (e.clientX / w) * 2 - 1));
      const ny = Math.max(-1, Math.min(1, (e.clientY / h) * 2 - 1));

      if (parallax && !reducedMedia.matches) {
        tx = nx;
        ty = ny;
        schedule();
      } else if (tx !== 0 || ty !== 0) {
        tx = 0;
        ty = 0;
        schedule();
      }

      // Edge-pan only when unlocked, not dragging/selecting, and below top header bar
      if (!edgePan || e.buttons !== 0 || e.clientY < 76) {
        clearDwell();
        return;
      }

      const ratio = e.clientX / w;
      const z = zoneRef.current;
      let dir: EdgeCue = null;
      if (ratio <= EDGE_RATIO && z > -1) dir = 'left';
      else if (ratio >= 1 - EDGE_RATIO && z < 1) dir = 'right';

      if (!dir) {
        clearDwell();
        return;
      }
      if (performance.now() < cooldownUntil.current) return;
      if (pendingDir.current === dir) return;

      clearDwell();
      pendingDir.current = dir;
      setEdgeCue(dir);
      dwellTimer.current = window.setTimeout(() => {
        dwellTimer.current = null;
        const nextZone = (zoneRef.current + (dir === 'left' ? -1 : 1)) as CameraZone;
        panTo(nextZone);
      }, DWELL_MS);
    };

    window.addEventListener('pointermove', onMove, {passive: true});
    window.addEventListener('pointerleave', resetLook);
    window.addEventListener('blur', resetLook);
    return () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerleave', resetLook);
      window.removeEventListener('blur', resetLook);
      clearDwell();
      cancelAnimationFrame(raf);
    };
  }, [stageRef, enabled, edgePan, parallax, blocked, panTo, clearDwell]);

  return {zone, edgeCue, panTo, step};
}
