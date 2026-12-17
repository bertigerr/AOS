import {useCallback, useEffect, useRef, useState} from 'react';
import {emitTelemetry} from './bridge';
import {CameraZone} from './camera';

export type DesktopPerf = {
  bootMs: number | null;
  fps: number | null;
  longFrames: number;
  lastIpcMs: number | null;
  avgIpcMs: number | null;
  renderer: string;
};

type Options = {
  ready: boolean;
  zone: CameraZone;
  mode: string;
  active: boolean;
};

const T_BOOT = performance.now();

function detectRenderer(): string {
  const ua = navigator.userAgent || '';
  if (/Edg\//i.test(ua) || /Windows/i.test(ua)) return 'webview2';
  if (/Chrome\//i.test(ua)) return 'chromium';
  if (/WebKit/i.test(ua) && /Linux/i.test(ua)) return 'webkitgtk';
  return 'unknown';
}

export function useDesktopTelemetry({ready, zone, mode, active}: Options) {
  const renderer = useRef(detectRenderer()).current;
  const [perf, setPerf] = useState<DesktopPerf>({
    bootMs: null,
    fps: null,
    longFrames: 0,
    lastIpcMs: null,
    avgIpcMs: null,
    renderer,
  });
  const bootedRef = useRef(false);
  const ipcSamples = useRef<number[]>([]);
  const zoneRef = useRef(zone);
  const modeRef = useRef(mode);
  zoneRef.current = zone;
  modeRef.current = mode;

  const viewportStr = () => `${window.innerWidth}x${window.innerHeight}`;

  const recordIpc = useCallback((ms: number) => {
    const rounded = Math.round(ms);
    const list = ipcSamples.current;
    list.push(rounded);
    if (list.length > 20) list.shift();
    const avg = Math.round(list.reduce((a, b) => a + b, 0) / list.length);
    setPerf(prev => ({...prev, lastIpcMs: rounded, avgIpcMs: avg}));
  }, []);

  const recordPan = useCallback((from: CameraZone, to: CameraZone, camX: number, trigger: string) => {
    void emitTelemetry({kind: 'camera_pan', from_zone: from, to_zone: to, cam_x: camX, trigger, renderer});
  }, [renderer]);

  const recordError = useCallback((code: string) => {
    void emitTelemetry({kind: 'ui_error', code, renderer});
  }, [renderer]);

  // Log session startup latency once first snapshot arrives
  useEffect(() => {
    if (!ready || bootedRef.current) return;
    bootedRef.current = true;
    const bootMs = Math.round(performance.now() - T_BOOT);
    setPerf(prev => ({...prev, bootMs}));
    void emitTelemetry({
      kind: 'session_start',
      boot_ms: bootMs,
      viewport: viewportStr(),
      mode: modeRef.current,
      renderer,
    });
  }, [ready, renderer]);

  // Burst-sample FPS for 750ms every 15s (zero continuous idle rAF loop!)
  useEffect(() => {
    if (!active) return;
    let disposed = false;
    let rafId = 0;

    const runBurst = () => {
      if (disposed || document.visibilityState !== 'visible') return;
      let frames = 0;
      let slow = 0;
      let start = 0;
      let prev = 0;

      const step = (ts: number) => {
        if (disposed) return;
        if (!start) {
          start = ts;
          prev = ts;
          rafId = requestAnimationFrame(step);
          return;
        }
        frames += 1;
        if (ts - prev > 50) slow += 1;
        prev = ts;
        if (ts - start < 750) {
          rafId = requestAnimationFrame(step);
        } else {
          const elapsed = Math.max(1, ts - start);
          const fps = Math.min(240, Math.round((frames * 1000) / elapsed));
          const list = ipcSamples.current;
          const lastIpc = list.length ? list[list.length - 1] : null;
          const avgIpc = list.length ? Math.round(list.reduce((a, b) => a + b, 0) / list.length) : null;
          setPerf(cur => ({...cur, fps, longFrames: slow}));
          void emitTelemetry({
            kind: 'perf',
            fps,
            long_frames: slow,
            ipc_ms: lastIpc ?? 0,
            avg_ipc_ms: avgIpc ?? 0,
            zone: zoneRef.current,
            mode: modeRef.current,
            viewport: viewportStr(),
            renderer,
          });
        }
      };
      rafId = requestAnimationFrame(step);
    };

    const initialTimer = window.setTimeout(runBurst, 1200);
    const interval = window.setInterval(runBurst, 15000);
    return () => {
      disposed = true;
      window.clearTimeout(initialTimer);
      window.clearInterval(interval);
      cancelAnimationFrame(rafId);
    };
  }, [active, renderer]);

  return {perf, recordIpc, recordPan, recordError};
}
