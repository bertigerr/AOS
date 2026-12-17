import {useCallback, useEffect, useRef, useState} from 'react';

export type CameraZone = -1 | 0 | 1;
export type EdgeCue = 'left' | 'right' | null;

type Options = {
  enabled: boolean;
  edgePan: boolean;
  blocked: boolean;
  onPan?: (from: CameraZone, to: CameraZone, trigger: string) => void;
};

const EDGE_RATIO = 0.065;
const DWELL_MS = 220;
const COOLDOWN_MS = 550;

export function useHudCamera({enabled, edgePan, blocked, onPan}: Options) {
  const [zone, setZoneState] = useState<CameraZone>(0);
  const [edgeCue, setEdgeCue] = useState<EdgeCue>(null);
  const zoneRef = useRef<CameraZone>(0);
  const dwellTimer = useRef<number | null>(null);
  const pendingDir = useRef<EdgeCue>(null);
  const cooldownUntil = useRef<number>(0);
  const onPanRef = useRef(onPan);
  onPanRef.current = onPan;

  const clearDwell = useCallback(() => {
    if (dwellTimer.current !== null) {
      window.clearTimeout(dwellTimer.current);
      dwellTimer.current = null;
    }
    if (pendingDir.current !== null) {
      pendingDir.current = null;
      setEdgeCue(null);
    }
  }, []);

  const panTo = useCallback((next: CameraZone, trigger = 'click') => {
    const clamped: CameraZone = next < 0 ? -1 : next > 0 ? 1 : 0;
    const prev = zoneRef.current;
    if (prev !== clamped) {
      zoneRef.current = clamped;
      setZoneState(clamped);
      onPanRef.current?.(prev, clamped, trigger);
    }
    cooldownUntil.current = performance.now() + COOLDOWN_MS;
    clearDwell();
  }, [clearDwell]);

  const step = useCallback((delta: -1 | 1, trigger = 'click') => {
    panTo((zoneRef.current + delta) as CameraZone, trigger);
  }, [panTo]);

  useEffect(() => {
    if (!enabled) {
      zoneRef.current = 0;
      setZoneState(0);
      clearDwell();
    }
  }, [enabled, clearDwell]);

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

  // Ultra-lightweight edge sensor (zero continuous rAF or DOM mutation during pointermove!)
  useEffect(() => {
    if (!enabled || blocked || !edgePan) {
      clearDwell();
      return;
    }

    const onMove = (e: PointerEvent) => {
      if (e.pointerType !== 'mouse' || e.buttons !== 0 || e.clientY < 66) {
        clearDwell();
        return;
      }
      const w = window.innerWidth || 1;
      const ratio = e.clientX / w;
      const z = zoneRef.current;
      let dir: EdgeCue = null;
      if (ratio <= EDGE_RATIO && z > -1) dir = 'left';
      else if (ratio >= 1 - EDGE_RATIO && z < 1) dir = 'right';

      if (!dir) {
        clearDwell();
        return;
      }
      if (performance.now() < cooldownUntil.current || pendingDir.current === dir) return;

      clearDwell();
      pendingDir.current = dir;
      setEdgeCue(dir);
      dwellTimer.current = window.setTimeout(() => {
        dwellTimer.current = null;
        const nextZone = (zoneRef.current + (dir === 'left' ? -1 : 1)) as CameraZone;
        panTo(nextZone, 'edge');
      }, DWELL_MS);
    };

    window.addEventListener('pointermove', onMove, {passive: true});
    window.addEventListener('pointerleave', clearDwell);
    window.addEventListener('blur', clearDwell);
    return () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerleave', clearDwell);
      window.removeEventListener('blur', clearDwell);
      clearDwell();
    };
  }, [enabled, blocked, edgePan, panTo, clearDwell]);

  return {zone, edgeCue, panTo, step};
}
