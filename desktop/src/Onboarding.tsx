import {FormEvent, ReactNode, useCallback, useEffect, useRef, useState} from 'react';
import {ArrowLeft, KeyRound, Loader2, LogIn, RefreshCw} from 'lucide-react';
import {
  IntroState,
  SetupModel,
  SetupState,
  openExternal,
  setupAuthorize,
  setupChatgptFinish,
  setupChatgptPoll,
  setupChatgptStart,
  setupErrorText,
  setupIntroSave,
  setupIntroSkip,
  setupIntroState,
  setupModels,
  setupSave,
  setupState,
} from './bridge';

export type OnboardingProps = {
  onDone: () => void;
  onSkip: () => void;
  initialStep?: Step;
};

type Step =
  | 'method'
  | 'api-provider'
  | 'api-url'
  | 'api-key'
  | 'api-model'
  | 'chatgpt'
  | 'chatgpt-model'
  | 'context'
  | 'intro-identity'
  | 'intro-brief'
  | 'intro-review';

const STEP_LABELS: Record<Step, string> = {
  method: 'Connect',
  'api-provider': 'Provider',
  'api-url': 'Base URL',
  'api-key': 'API key',
  'api-model': 'Model',
  chatgpt: 'ChatGPT',
  'chatgpt-model': 'Model',
  context: 'Approve',
  'intro-identity': 'Name',
  'intro-brief': 'About you',
  'intro-review': 'Review',
};

const NAME_PATTERN = /^[A-Za-z][A-Za-z-]{0,7}$/;

const PROVIDERS = [
  {key: 'anthropic', label: 'Anthropic (Claude)', hint: 'api.anthropic.com'},
  {key: 'openai_compat', label: 'OpenAI', hint: 'api.openai.com'},
  {key: 'gemini', label: 'Google Gemini', hint: 'generativelanguage.googleapis.com'},
  {key: 'custom', label: 'Custom URL', hint: 'Any Anthropic- or OpenAI-compatible gateway'},
];

function codeText(caught: unknown): string {
  return setupErrorText(typeof caught === 'string' ? caught : 'runtime');
}

export function Onboarding({onDone, onSkip, initialStep = 'method'}: OnboardingProps) {
  const [trail, setTrail] = useState<Step[]>([initialStep]);
  const step = trail[trail.length - 1];
  const [current, setCurrent] = useState<SetupState | null>(null);
  const [intro, setIntro] = useState<IntroState | null>(null);
  const [gender, setGender] = useState('Female');
  const [entityName, setEntityName] = useState('');
  const [nickname, setNickname] = useState('');
  const [address, setAddress] = useState('');
  const [occupation, setOccupation] = useState('');
  const [goals, setGoals] = useState<string[]>([]);
  const [style, setStyle] = useState('');
  const [crashOn, setCrashOn] = useState(false);
  const [provider, setProvider] = useState('anthropic');
  const [baseUrl, setBaseUrl] = useState('');
  const [apiKey, setApiKey] = useState('');
  const [protocol, setProtocol] = useState('');
  const [models, setModels] = useState<SetupModel[]>([]);
  const [index, setIndex] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [chatgptUrl, setChatgptUrl] = useState('');
  const [proof, setProof] = useState('');
  const listRef = useRef<HTMLDivElement>(null);

  const push = useCallback((next: Step) => setTrail(prev => [...prev, next]), []);
  const back = useCallback(() => {
    setError('');
    setTrail(prev => (prev.length > 1 ? prev.slice(0, -1) : prev));
  }, []);
  const jump = useCallback((to: number) => {
    setError('');
    setTrail(prev => prev.slice(0, to + 1));
  }, []);

  useEffect(() => {
    void (async () => {
      try {
        setCurrent(await setupState());
      } catch {
        /* the wizard still works without the current configuration */
      }
      try {
        const state = await setupIntroState();
        setIntro(state);
        setGender(state.identity.gender || 'Female');
        setEntityName(state.identity.name || '');
        setNickname(state.profile.nickname || '');
        setAddress(state.profile.address || '');
        setOccupation(state.profile.occupation || '');
        setGoals(state.profile.goals ? state.profile.goals.split(', ').filter(Boolean) : []);
        setStyle(state.profile.style || '');
        setCrashOn(Boolean(state.crash.enabled));
      } catch {
        /* the acquaintance steps stay optional when the state is unavailable */
      }
    })();
  }, []);

  // Poll for the browser sign-in result while the ChatGPT step is open.
  useEffect(() => {
    if (step !== 'chatgpt' || !chatgptUrl) return;
    let cancelled = false;
    const timer = window.setInterval(() => {
      void (async () => {
        try {
          const poll = await setupChatgptPoll();
          if (cancelled) return;
          if (poll.status === 'models' && poll.models?.length) {
            setModels(poll.models);
            setIndex(0);
            push('chatgpt-model');
          } else if (poll.status === 'failed') {
            setChatgptUrl('');
            setError(setupErrorText(poll.error || 'auth'));
          }
        } catch (caught) {
          if (!cancelled) setError(codeText(caught));
        }
      })();
    }, 1500);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [step, chatgptUrl, push]);

  const introMode = initialStep !== 'method';

  const skipIntro = useCallback(async () => {
    setBusy(true);
    setError('');
    try {
      await setupIntroSkip();
      onDone();
    } catch (caught) {
      setError(codeText(caught));
    } finally {
      setBusy(false);
    }
  }, [onDone]);

  const sandboxEscape = useCallback(() => {
    if (introMode) void skipIntro();
    else onSkip();
  }, [introMode, skipIntro, onSkip]);

  const confirmModel = useCallback(
    async (modelId: string) => {
      if (busy || !modelId) return;
      setBusy(true);
      setError('');
      try {
        const saved =
          step === 'chatgpt-model'
            ? await setupChatgptFinish(modelId)
            : await setupSave({
                provider: protocol || provider,
                model: modelId,
                baseUrl: baseUrl.trim(),
                apiKey: apiKey.trim(),
              });
        if (saved.context_held) {
          setProof(saved.proof || '');
          push('context');
          return;
        }
        onDone();
      } catch (caught) {
        setError(codeText(caught));
      } finally {
        setBusy(false);
      }
    },
    [busy, step, protocol, provider, baseUrl, apiKey, push, onDone],
  );

  // Free step navigation: Backspace goes back unless it is editing typed text, Esc skips.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null;
      const editing =
        !!target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA');
      const typed = editing ? String((target as HTMLInputElement).value || '').length > 0 : false;
      if (event.key === 'Escape') {
        event.preventDefault();
        sandboxEscape();
        return;
      }
      if (event.key === 'Backspace' && !typed) {
        event.preventDefault();
        back();
        return;
      }
      if (editing || busy) return;
      if ((step === 'api-model' || step === 'chatgpt-model') && models.length > 0) {
        if (event.key === 'ArrowDown') {
          event.preventDefault();
          setIndex(prev => (prev + 1) % models.length);
        } else if (event.key === 'ArrowUp') {
          event.preventDefault();
          setIndex(prev => (prev - 1 + models.length) % models.length);
        }
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [step, models, busy, back, sandboxEscape]);

  useEffect(() => {
    listRef.current?.querySelector<HTMLElement>('.lg-onboard-model.active')?.scrollIntoView({block: 'nearest'});
  }, [index, step]);

  const submitModels = useCallback(
    async (event?: FormEvent) => {
      event?.preventDefault();
      setError('');
      if (!apiKey.trim()) {
        setError(setupErrorText('invalid'));
        return;
      }
      setBusy(true);
      try {
        const res = await setupModels(provider, provider === 'custom' ? baseUrl.trim() : '', apiKey.trim());
        if (!res.models?.length) {
          setError(setupErrorText(res.error || 'empty'));
          return;
        }
        setProtocol(res.protocol || provider);
        setModels(res.models);
        const keep = res.models.findIndex(m => m.id === current?.model);
        setIndex(keep >= 0 ? keep : 0);
        push('api-model');
      } catch (caught) {
        setError(codeText(caught));
      } finally {
        setBusy(false);
      }
    },
    [apiKey, provider, baseUrl, current, push],
  );

  const submitUrl = useCallback(
    (event?: FormEvent) => {
      event?.preventDefault();
      const value = baseUrl.trim();
      if (!/^https?:\/\/[^\s/]+/i.test(value)) {
        setError(setupErrorText('invalid'));
        return;
      }
      setError('');
      setBaseUrl(value);
      push('api-key');
    },
    [baseUrl, push],
  );

  const startChatgpt = useCallback(async () => {
    setBusy(true);
    setError('');
    try {
      const started = await setupChatgptStart();
      if (!started.url) {
        setError(setupErrorText(started.error || 'network'));
        return;
      }
      setChatgptUrl(started.url);
      await openExternal(started.url);
    } catch (caught) {
      setError(codeText(caught));
    } finally {
      setBusy(false);
    }
  }, []);

  const submitIdentity = useCallback(
    (event?: FormEvent) => {
      event?.preventDefault();
      const name = entityName.trim();
      if (!NAME_PATTERN.test(name) || name.endsWith('-')) {
        setError('Name: 1-8 characters, letters and a single hyphen between parts.');
        return;
      }
      setError('');
      setEntityName(name);
      push('intro-brief');
    },
    [entityName, push],
  );

  const toggleGoal = useCallback((goal: string) => {
    setGoals(prev => (prev.includes(goal) ? prev.filter(g => g !== goal) : [...prev, goal]));
  }, []);

  const submitIntro = useCallback(async () => {
    setBusy(true);
    setError('');
    try {
      await setupIntroSave({
        identity: {gender, name: entityName.trim()},
        profile: {nickname: nickname.trim(), address, occupation, goals, style},
        crash: intro?.crash.available ? crashOn : null,
      });
      onDone();
    } catch (caught) {
      setError(codeText(caught));
    } finally {
      setBusy(false);
    }
  }, [gender, entityName, nickname, address, occupation, goals, style, intro, crashOn, onDone]);

  const authorize = useCallback(async () => {
    setBusy(true);
    setError('');
    try {
      await setupAuthorize(proof);
      onDone();
    } catch (caught) {
      setError(codeText(caught));
    } finally {
      setBusy(false);
    }
  }, [proof, onDone]);

  const modelList = (
    <>
      <div className="lg-onboard-models" ref={listRef} role="listbox" aria-label="Available models">
        {models.map((model, i) => (
          <button
            key={model.id}
            type="button"
            role="option"
            aria-selected={i === index}
            className={`lg-onboard-model${i === index ? ' active' : ''}`}
            onClick={() => {
              setIndex(i);
              void confirmModel(model.id);
            }}
          >
            <span>{model.label}</span>
            <small>{model.id}</small>
          </button>
        ))}
      </div>
      <div className="lg-onboard-actions">
        <button type="submit" className="lg-onboard-btn primary" disabled={busy || !models.length}>
          {busy ? <Loader2 size={14} className="animate-spin" /> : null}
          Use {models[index]?.id ?? 'model'}
        </button>
      </div>
    </>
  );

  let body: ReactNode = null;
  if (step === 'method') {
    body = (
      <>
        <h1 className="lg-onboard-title">How should Entity connect to a model?</h1>
        <p className="lg-onboard-sub">
          Pick a subscription or your own API key. The choice can be changed later by reopening setup.
        </p>
        <div className="lg-onboard-choices">
          <button
            type="button"
            className="lg-onboard-choice"
            onClick={() => {
              push('chatgpt');
              void startChatgpt();
            }}
          >
            <strong>
              <LogIn size={14} /> Continue with ChatGPT
            </strong>
            <span>Eligible ChatGPT plans, no API key. Opens your browser to sign in.</span>
          </button>
          <button type="button" className="lg-onboard-choice" onClick={() => push('api-provider')}>
            <strong>
              <KeyRound size={14} /> API key
            </strong>
            <span>OpenAI, Anthropic, Google Gemini or a custom gateway URL.</span>
          </button>
        </div>
      </>
    );
  } else if (step === 'api-provider') {
    body = (
      <>
        <h1 className="lg-onboard-title">Choose an API provider</h1>
        <p className="lg-onboard-sub">Custom URL asks for an endpoint and detects which protocol it speaks.</p>
        <div className="lg-onboard-choices">
          {PROVIDERS.map(item => (
            <button
              key={item.key}
              type="button"
              className="lg-onboard-choice"
              onClick={() => {
                setProvider(item.key);
                setError('');
                push(item.key === 'custom' ? 'api-url' : 'api-key');
              }}
            >
              <strong>{item.label}</strong>
              <span>{item.hint}</span>
            </button>
          ))}
        </div>
      </>
    );
  } else if (step === 'api-url') {
    body = (
      <form className="lg-onboard-field" onSubmit={submitUrl}>
        <h1 className="lg-onboard-title">Custom API endpoint</h1>
        <p className="lg-onboard-sub">
          Base URL of your gateway, for example https://gateway.example/api — the model list is requested from it.
        </p>
        <label htmlFor="onboard-url">Base URL</label>
        <input
          id="onboard-url"
          name="base-url"
          type="url"
          autoFocus
          spellCheck={false}
          autoComplete="off"
          placeholder="https://gateway.example/api"
          value={baseUrl}
          onChange={e => setBaseUrl(e.target.value)}
        />
        <div className="lg-onboard-actions">
          <button type="submit" className="lg-onboard-btn primary" disabled={!baseUrl.trim()}>
            Next
          </button>
        </div>
      </form>
    );
  } else if (step === 'api-key') {
    const label = PROVIDERS.find(p => p.key === provider)?.label ?? provider;
    body = (
      <form className="lg-onboard-field" onSubmit={submitModels}>
        <h1 className="lg-onboard-title">API key for {label}</h1>
        <p className="lg-onboard-sub">
          The key is stored in a private 0600 file on this computer and is never shown again.
        </p>
        {provider === 'custom' ? <p className="lg-onboard-sub">Endpoint: {baseUrl}</p> : null}
        <label htmlFor="onboard-key">API key</label>
        <input
          id="onboard-key"
          name="api-key"
          type="password"
          autoFocus
          spellCheck={false}
          autoComplete="off"
          placeholder="Paste the key"
          value={apiKey}
          onChange={e => setApiKey(e.target.value)}
        />
        <div className="lg-onboard-actions">
          <button type="submit" className="lg-onboard-btn primary" disabled={busy || !apiKey.trim()}>
            {busy ? <Loader2 size={14} className="animate-spin" /> : null}
            List models
          </button>
        </div>
      </form>
    );
  } else if (step === 'api-model') {
    const label = PROVIDERS.find(p => p.key === provider)?.label ?? provider;
    body = (
      <form className="lg-onboard-field" onSubmit={e => (e.preventDefault(), void confirmModel(models[index]?.id ?? ''))}>
        <h1 className="lg-onboard-title">Default model</h1>
        <p className="lg-onboard-sub">
          {models.length} model(s) available from {label}
          {provider === 'custom' ? ` · detected protocol: ${protocol}` : ''}. Use ↑ ↓ and Enter, or click one.
        </p>
        {modelList}
      </form>
    );
  } else if (step === 'chatgpt') {
    body = (
      <>
        <h1 className="lg-onboard-title">Sign in with ChatGPT</h1>
        <p className="lg-onboard-sub">
          {chatgptUrl
            ? 'Finish the sign-in in the browser window. This screen continues on its own.'
            : 'Starting the one-time local sign-in link…'}
        </p>
        {busy && !chatgptUrl ? (
          <p className="lg-onboard-sub">
            <Loader2 size={14} className="animate-spin" /> Preparing sign-in…
          </p>
        ) : null}
        {chatgptUrl ? (
          <div className="lg-onboard-actions">
            <button
              type="button"
              className="lg-onboard-btn"
              onClick={() => void openExternal(chatgptUrl).catch(() => setError(setupErrorText('runtime')))}
            >
              <RefreshCw size={13} /> Open the browser again
            </button>
          </div>
        ) : null}
      </>
    );
  } else if (step === 'chatgpt-model') {
    body = (
      <form className="lg-onboard-field" onSubmit={e => (e.preventDefault(), void confirmModel(models[index]?.id ?? ''))}>
        <h1 className="lg-onboard-title">Default model</h1>
        <p className="lg-onboard-sub">
          {models.length} model(s) on this ChatGPT plan. Use ↑ ↓ and Enter, or click one.
        </p>
        {modelList}
      </form>
    );
  } else if (step === 'context') {
    body = (
      <>
        <h1 className="lg-onboard-title">Approve the new recipient</h1>
        <p className="lg-onboard-sub">
          Provider, model or endpoint changed, so the old conversation cannot be sent to it. Approving starts a
          fresh epoch; the previous history stays on disk and in local memory search.
        </p>
        <div className="lg-onboard-actions">
          <button type="button" className="lg-onboard-btn primary" disabled={busy} onClick={() => void authorize()}>
            {busy ? <Loader2 size={14} className="animate-spin" /> : null}
            Authorize fresh context
          </button>
        </div>
      </>
    );
  } else if (step === 'intro-identity') {
    body = (
      <form className="lg-onboard-field" onSubmit={submitIdentity}>
        <h1 className="lg-onboard-title">Let's get acquainted</h1>
        <p className="lg-onboard-sub">Pick how Entity introduces itself. Change it later with /settings.</p>
        <div className="lg-onboard-chips">
          {(intro?.options.gender ?? ['Female', 'Male']).map(option => (
            <button
              key={option}
              type="button"
              className={`lg-onboard-pick${gender === option ? ' active' : ''}`}
              onClick={() => setGender(option)}
            >
              {option}
            </button>
          ))}
        </div>
        <label htmlFor="onboard-name">Name</label>
        <input
          id="onboard-name"
          name="entity-name"
          type="text"
          autoFocus
          spellCheck={false}
          autoComplete="off"
          maxLength={8}
          placeholder="Up to 8 characters (a-z, -)"
          value={entityName}
          onChange={e => setEntityName(e.target.value)}
        />
        <div className="lg-onboard-actions">
          <button type="submit" className="lg-onboard-btn primary" disabled={busy}>
            Next
          </button>
          <button type="button" className="lg-onboard-btn" disabled={busy} onClick={() => void skipIntro()}>
            Skip
          </button>
        </div>
      </form>
    );
  } else if (step === 'intro-brief') {
    const addressOptions = intro?.options.address ?? ['Informal', 'Formal'];
    const workOptions = intro?.options.work ?? [];
    const goalOptions = intro?.options.goals ?? [];
    const styleOptions = intro?.options.style ?? [];
    body = (
      <form
        className="lg-onboard-field"
        onSubmit={event => {
          event.preventDefault();
          setError('');
          push('intro-review');
        }}
      >
        <h1 className="lg-onboard-title">About you</h1>
        <p className="lg-onboard-sub">
          Optional. This brief is sent to the model with chat; leave anything empty to skip it.
        </p>
        <label htmlFor="onboard-nick">What should I call you?</label>
        <input
          id="onboard-nick"
          name="nickname"
          type="text"
          autoFocus
          spellCheck={false}
          autoComplete="off"
          maxLength={48}
          value={nickname}
          onChange={e => setNickname(e.target.value)}
        />
        <label htmlFor="onboard-address">How should I address you?</label>
        <select id="onboard-address" value={address} onChange={e => setAddress(e.target.value)}>
          <option value="">Skip</option>
          {addressOptions.map(option => (
            <option key={option} value={option}>
              {option}
            </option>
          ))}
        </select>
        <label htmlFor="onboard-work">What do you do?</label>
        <select id="onboard-work" value={occupation} onChange={e => setOccupation(e.target.value)}>
          <option value="">Skip</option>
          {workOptions.map(option => (
            <option key={option} value={option}>
              {option}
            </option>
          ))}
        </select>
        <label>How can I help? (pick any)</label>
        <div className="lg-onboard-chips">
          {goalOptions.map(goal => (
            <button
              key={goal}
              type="button"
              className={`lg-onboard-pick${goals.includes(goal) ? ' active' : ''}`}
              onClick={() => toggleGoal(goal)}
            >
              {goal}
            </button>
          ))}
        </div>
        <label htmlFor="onboard-style">Preferred style?</label>
        <select id="onboard-style" value={style} onChange={e => setStyle(e.target.value)}>
          <option value="">Skip</option>
          {styleOptions.map(option => (
            <option key={option} value={option}>
              {option}
            </option>
          ))}
        </select>
        <div className="lg-onboard-actions">
          <button type="submit" className="lg-onboard-btn primary" disabled={busy}>
            Next
          </button>
        </div>
      </form>
    );
  } else if (step === 'intro-review') {
    const summary = [
      `${entityName} · ${gender}`,
      nickname ? `Your name: ${nickname}` : '',
      address,
      occupation,
      goals.join(', '),
      style,
    ].filter(Boolean);
    body = (
      <form
        className="lg-onboard-field"
        onSubmit={event => {
          event.preventDefault();
          void submitIntro();
        }}
      >
        <h1 className="lg-onboard-title">Ready to say hello</h1>
        <p className="lg-onboard-sub">Your profile is sent to the model with chat.</p>
        <div className="lg-onboard-review">
          {summary.map(line => (
            <span key={line}>{line}</span>
          ))}
        </div>
        {intro?.crash.available ? (
          <label className="lg-onboard-check">
            <input type="checkbox" checked={crashOn} onChange={e => setCrashOn(e.target.checked)} />
            Send anonymous crash reports: error type, code location, version and OS. No chat, logs or error text.
          </label>
        ) : null}
        <div className="lg-onboard-actions">
          <button type="submit" className="lg-onboard-btn primary" disabled={busy}>
            {busy ? <Loader2 size={14} className="animate-spin" /> : null}
            Save and greet me
          </button>
          <button type="button" className="lg-onboard-btn" disabled={busy} onClick={() => void skipIntro()}>
            Skip
          </button>
        </div>
      </form>
    );
  }

  return (
    <div className="lg-onboard">
      <section className="lg-onboard-card">
        <div className="lg-onboard-steps" aria-label="Setup steps">
          {trail.map((item, i) => {
            const active = i === trail.length - 1;
            return (
              <button
                key={`${item}-${i}`}
                type="button"
                className={`lg-onboard-chip${active ? ' current' : ''}`}
                disabled={active}
                onClick={() => jump(i)}
                title={active ? undefined : 'Go back to this step'}
              >
                {i + 1}. {STEP_LABELS[item]}
              </button>
            );
          })}
          {trail.length > 1 ? (
            <button type="button" className="lg-onboard-chip" onClick={back} title="Backspace">
              <ArrowLeft size={11} /> Back
            </button>
          ) : null}
        </div>

        {body}

        {error ? (
          <div className="lg-onboard-error" role="alert">
            {error}
          </div>
        ) : null}

        <div className="lg-onboard-hint">
          <span>Backspace — back</span>
          <span>Esc — skip</span>
          <span>Enter — next</span>
        </div>
      </section>
    </div>
  );
}
